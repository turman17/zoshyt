"""Start, reuse and stop the notebook's kernel, and run cells on it.

A kernel outlives the command that started it. Its connection file and process id sit in
the runtime directory, so any zoshyt process can reconnect. Nothing here prints.

Two locks per notebook, both apart from the store's, which guards the file itself:
- the run lock is held for a whole run or batch, so only one process at a time submits a
  cell, interrupts it and saves its outputs;
- the kernel lock is held briefly while a kernel is started or ended, so `stop` works
  during a run.
Take the run lock first. The system frees both if their holder dies.
"""

import calendar
import fcntl
import json
import os
import shlex
import shutil
import signal
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from contextvars import Context
from enum import Enum
from pathlib import Path
from queue import Empty
from string import Template
from typing import NamedTuple, TextIO

from jupyter_client import BlockingKernelClient
from jupyter_client.connect import write_connection_file
from jupyter_client.kernelspec import KernelSpecManager, NoSuchKernel
from jupyter_client.launcher import launch_kernel
from jupyter_core.utils import ensure_event_loop
from nbformat import NotebookNode
from nbformat.v4 import new_output, output_from_msg

from zoshyt import store
from zoshyt.store import NotebookError

SAVE_SECONDS = 1.0
CHECK_SECONDS = 1.0
DRAIN_SECONDS = 30.0
STOP_SECONDS = 3.0
START_SECONDS = 60.0
CHECK_PYTHON_SECONDS = 10.0

KERNEL_LOCK = ".kernel.lock"


class Outcome(Enum):
    """How a run ended. All but CANCELLED leave the run's outputs in the notebook."""

    OK = "ok"
    FAILED = "failed"
    INTERRUPTED = "interrupted"
    CANCELLED = "cancelled"  # interrupted before the cell was sent to the kernel


class Result(NamedTuple):
    outcome: Outcome
    outputs: list[NotebookNode]  # as saved; the notebook may have changed since


def run_cell(path: str | Path, cell_id: str) -> bool:
    """Run a cell like `execute`. Return True if it succeeded."""
    return execute(path, cell_id).outcome is Outcome.OK


def execute(
    path: str | Path, cell_id: str, stop: Callable[[bool], bool] = lambda started: False
) -> Result:
    """Run a cell, saving its outputs to the notebook while it runs.

    Waits for other runs of this notebook, then starts a kernel if there is none. A cell that
    is not code counts as succeeded. Errors in the cell and a dead kernel end up in the
    outputs. Raises NotebookError if the kernel cannot start or the outputs cannot be saved,
    for example because the cell was edited while it ran.

    Ctrl+C interrupts the cell and keeps the kernel; a second one stops waiting for it. Before
    the cell is sent, Ctrl+C cancels the run and ends a kernel that is still starting.

    `stop` lets another thread end the run. It is called with False just before the cell is sent
    and with True once it has started; returning True then cancels the run, which keeps a kernel
    that was started for it, or interrupts the cell.
    """
    run = _Run(path, cell_id, stop)
    try:
        with _locked(path, store.RUN_LOCK) as lock:
            return run.run(lock)
    except KeyboardInterrupt:
        if run.sent:
            raise
        return Result(Outcome.CANCELLED, [])


def execute_all(path: str | Path) -> Iterator[tuple[int, Result]]:
    """Run all code cells like `execute`, on a fresh kernel, up to the first that fails.

    Yields each cell's number and result. Other runs wait until the whole batch is done.
    After a failure, the results of later cells are marked as earlier ones in the notebook.
    """
    number, run = 1, None
    try:
        with _locked(path, store.RUN_LOCK) as lock:
            nb = store.load(path)
            stop(path)
            for number, cell in enumerate(nb.cells, 1):
                if cell.cell_type != "code":
                    continue
                run = _Run(path, cell.id)
                try:
                    result = run.run(lock)
                except NotebookError as e:
                    raise NotebookError(f"cell {number}: {e}") from e
                if result.outcome is Outcome.FAILED:
                    # Before the result is given: the caller may stop reading there. If the marks
                    # cannot be saved, the error of the cell still matters more.
                    with suppress(NotebookError, OSError):
                        store.mark_skipped(path, nb, number)
                yield number, result
                if result.outcome is not Outcome.OK:
                    return
    except KeyboardInterrupt:
        if run and run.sent:
            raise
        yield number, Result(Outcome.CANCELLED, [])


def interrupt(path: str | Path) -> bool:
    """Interrupt whatever cell is running. Return False if there is no kernel."""
    kernel = _current(path)
    if kernel is None:
        return False
    _signal(kernel, signal.SIGINT)
    return True


def stop(path: str | Path) -> bool:
    """End the kernel, even if it is busy. Return False if there was none."""
    with _locked(path, KERNEL_LOCK):
        kernel = _current(path)
        if kernel is None:
            _forget(path)
            return False
        _end(path, kernel)
        return True


class _Kernel(NamedTuple):
    pid: int
    started: int  # when the process started, in seconds since 1970
    connection_file: Path  # a new name for every launch

    @property
    def ready_file(self) -> Path:
        """Exists once the kernel has answered. From then on, a silent kernel is just busy."""
        return self.connection_file.with_suffix(".ready")


class _Run:
    """One execution of one cell."""

    cell: NotebookNode
    client: BlockingKernelClient
    kernel: _Kernel

    def __init__(
        self, path: str | Path, cell_id: str, stop: Callable[[bool], bool] = lambda started: False
    ) -> None:
        self.path = path
        self.cell_id = cell_id
        self.stop = stop
        self.sent = False
        self.request = ""
        self.outputs: list[NotebookNode] = []
        self.displays: dict[str, list[NotebookNode]] = {}
        self.execution_count: int | None = None
        self.clear_on_next = False
        self.started = False
        self.finished = False
        self.interrupted = False
        self.signalled = False  # whether `stop` or Ctrl+C reached the kernel at the start
        self.dead = False
        self.reply: dict | None = None
        # Later requests of ours: once one is answered, all output of the cell has arrived.
        self.fences: set[str] = set()
        self.drain_until = float("inf")
        # The first save clears the old outputs, so a slow cell does not show stale ones.
        self.unsaved = True
        self.next_save = self.next_check = 0.0

    def run(self, lock: TextIO) -> Result:
        """Run the cell. Call with the run lock held."""
        # Read only now: the cell may have changed while other runs went first.
        nb = store.load(self.path)
        cell = next((c for c in nb.cells if c.id == self.cell_id), None)
        if cell is None:
            raise NotebookError(f"{self.path}: cell {self.cell_id} is no longer in the notebook")
        if cell.cell_type != "code":
            return Result(Outcome.OK, [])
        self.cell = cell
        # jupyter_client keeps an event loop per context and never closes it, which leaks open
        # files. In a context of our own, that loop is not one that the caller uses.
        lock.truncate(0)
        lock.write(self.cell_id)
        lock.flush()
        try:
            return Context().run(self._run_code, nb)
        finally:
            lock.truncate(0)

    def _run_code(self, nb: NotebookNode) -> Result:
        loop = ensure_event_loop()
        try:
            self.client, self.kernel = _connect(self.path, nb)
            try:
                return Result(self._wait(), self.outputs)
            finally:
                self.client.stop_channels()
        finally:
            if not loop.is_running():
                loop.close()

    def _send(self) -> None:
        # Not client.execute(): the request's id must be known even if sending is interrupted.
        content = {
            "code": self.cell.source,
            "silent": False,
            "store_history": True,
            "user_expressions": {},
            "allow_stdin": False,
            # An error must not cancel requests of other clients already in the queue.
            "stop_on_error": False,
        }
        message = self.client.session.msg("execute_request", content)
        self.request = message["header"]["msg_id"]
        self.next_save = time.monotonic() + SAVE_SECONDS
        self.next_check = time.monotonic() + CHECK_SECONDS
        self.sent = True
        self.client.shell_channel.send(message)

    def _wait(self) -> Outcome:
        while not self.finished:
            try:
                if not self.sent:
                    if self.stop(False):
                        return Outcome.CANCELLED
                    self._send()
                self._step()
            except KeyboardInterrupt:
                if self.interrupted or not self.sent:
                    raise
                self.interrupted = True
                if self.started:
                    _signal(self.kernel, signal.SIGINT)
                else:
                    # Not yet: the kernel may be busy with a cell that was abandoned. The
                    # fence ends the wait if the interrupt came just before the request left.
                    self.fences.add(self.client.kernel_info())
        if self.reply is None:
            self._read_reply(timeout=0 if self.dead else 1)
        if self.reply is None and self.dead:
            self._add_output(_died())
        try:
            self._save()
        finally:
            self._end_if_exiting()
        errors = [o.ename for o in self.outputs if o.output_type == "error"]
        if self.interrupted or errors[-1:] == ["KeyboardInterrupt"]:
            return Outcome.INTERRUPTED
        if self.reply is not None and self.reply["content"]["status"] == "ok":
            return Outcome.OK
        # A signal that comes before the code of the cell begins ends it without an error.
        return Outcome.INTERRUPTED if self.signalled and not errors else Outcome.FAILED

    def _end_if_exiting(self) -> None:
        """After `exit()`, end the kernel now: it would briefly go on accepting cells."""
        payload = self.reply["content"].get("payload", []) if self.reply else []
        if any(p.get("source") == "ask_exit" and not p.get("keepkernel") for p in payload):
            with _locked(self.path, KERNEL_LOCK):
                if _current(self.path) == self.kernel:
                    _end(self.path, self.kernel)

    def _step(self) -> None:
        """Do what is due, then handle at most one message."""
        if self.unsaved and time.monotonic() >= self.next_save:
            # The cell may have been edited or deleted, or another program may be halfway
            # through writing. The cell runs on regardless; the last save reports it.
            with suppress(NotebookError, OSError):
                self._save()
            self.next_save = time.monotonic() + SAVE_SECONDS
        # By the clock and not in quiet moments: other output may never pause.
        if time.monotonic() >= self.next_check:
            self._check()
            if self.finished:
                return
            self.next_check = time.monotonic() + CHECK_SECONDS
        due = min(self.next_check, self.next_save) if self.unsaved else self.next_check
        timeout = 0.1 if self.dead else max(0.0, due - time.monotonic())
        try:
            message = self.client.get_iopub_msg(timeout=timeout)
        except Empty:
            self.finished = self.dead
            return
        parent = message["parent_header"].get("msg_id")
        if parent == self.request:
            self._handle(message)
        elif parent in self.fences:
            self.finished = True

    def _check(self) -> None:
        """Notice a finished cell whose "idle" message was lost, and a dead kernel."""
        if self.reply is None:
            self._read_reply(timeout=0)
            self.drain_until = time.monotonic() + DRAIN_SECONDS if self.reply else float("inf")
        if self.reply is not None:
            self.fences.add(self.client.kernel_info())
        self.dead = not _alive(self.kernel)
        if time.monotonic() >= self.drain_until:
            note = "zoshyt: the output may be incomplete\n"
            self.outputs.append(new_output("stream", name="stderr", text=note))
            self.finished = True

    def _read_reply(self, timeout: float) -> None:
        with suppress(Empty):
            message = self.client.get_shell_msg(timeout=timeout)
            if message["parent_header"].get("msg_id") == self.request:
                self.reply = message

    def _handle(self, message: dict) -> None:
        content = message["content"]
        match message["header"]["msg_type"]:
            case "status":
                self.finished = content["execution_state"] == "idle"
            case "execute_input":
                self.started = True
                self.execution_count = content["execution_count"]
                self.unsaved = True
                if self.stop(True) or self.interrupted:
                    self.signalled = True
                    _signal(self.kernel, signal.SIGINT)
            case "clear_output":
                if content["wait"]:
                    self.clear_on_next = True
                else:
                    self._clear()
            case "update_display_data":
                for output in self.displays.get(_display_id(content), []):
                    new = NotebookNode(data=content["data"], metadata=content["metadata"])
                    output.update(new)
                    self.unsaved = True
            case "stream" | "display_data" | "execute_result" | "error":
                output = output_from_msg(message)
                self._add_output(output)
                if display_id := _display_id(content):
                    self.displays.setdefault(display_id, []).append(output)

    def _add_output(self, output: NotebookNode) -> None:
        if self.clear_on_next:
            self._clear()
        last = self.outputs[-1] if self.outputs else None
        if (
            last is not None
            and output.output_type == last.output_type == "stream"
            and output.name == last.name
        ):
            last.text += output.text
        else:
            self.outputs.append(output)
        self.unsaved = True

    def _clear(self) -> None:
        self.outputs.clear()
        self.displays.clear()
        self.clear_on_next = False
        self.unsaved = True

    def _save(self) -> None:
        store.set_outputs(
            self.path, self.cell.id, self.outputs, self.execution_count, source=self.cell.source
        )
        self.unsaved = False


def _display_id(content: dict) -> str | None:
    return content.get("transient", {}).get("display_id")


def _died() -> NotebookNode:
    reason = "the kernel stopped while the cell was running; its variables are lost"
    return new_output(
        "error", ename="KernelDied", evalue=reason, traceback=[f"KernelDied: {reason}"]
    )


# Connecting


def _connect(path: str | Path, nb: NotebookNode) -> tuple[BlockingKernelClient, _Kernel]:
    """Return a client that receives output, and its kernel. Call with the run lock held."""
    while True:
        with _locked(path, KERNEL_LOCK):
            kernel = _current(path)
            if kernel and not kernel.connection_file.exists():
                # A kernel deletes its connection file as it exits; let it finish.
                _end(path, kernel)
                kernel = None
        if kernel and kernel.ready_file.exists():
            if client := _listen(kernel):
                return client, kernel
            continue  # It ended just as we connected: look again.
        launch = kernel is None
        connection_file = (
            store.runtime_path(path, f"-{uuid.uuid4().hex}.json")
            if kernel is None
            else kernel.connection_file
        )
        try:
            if kernel is None:
                # Outside the kernel lock, because it may take a while.
                command, env = _command(path, nb)
                with _locked(path, KERNEL_LOCK):
                    kernel = _launch(path, connection_file, command, env)
            if client := _listen(kernel, START_SECONDS):
                kernel.ready_file.touch()
                return client, kernel
            if launch:
                raise NotebookError(f"{path}: the kernel did not start{_log_tail(path)}")
        except BaseException:
            _discard(path, connection_file)
            raise
        # Its launcher was killed and it never became ready: start another.
        _discard(path, connection_file)


def _discard(path: str | Path, connection_file: Path) -> None:
    """End a kernel that never became ready, unless another has taken its place."""
    with _locked(path, KERNEL_LOCK):
        kernel = _current(path)
        if kernel and kernel.connection_file == connection_file:
            _end(path, kernel, grace=0)


def _client(kernel: _Kernel) -> BlockingKernelClient | None:
    """Return a client for the kernel, or None if its connection file is gone."""
    client = BlockingKernelClient(connection_file=str(kernel.connection_file))
    try:
        client.load_connection_file()
    except FileNotFoundError:
        return None
    client.start_channels(stdin=False, hb=False)
    return client


def _listen(kernel: _Kernel, limit: float = float("inf")) -> BlockingKernelClient | None:
    """Return a client once the kernel's output reaches it, or None if it dies or time is up.

    Output sent before the subscription is in place is lost, so provoke some until any
    arrives. The control channel answers even while a cell is running.
    """
    client = _client(kernel)
    if client is None:
        return None
    deadline = time.monotonic() + limit
    listening = False
    try:
        while not listening and time.monotonic() < deadline:
            client.control_channel.send(client.session.msg("kernel_info_request"))
            try:
                client.get_iopub_msg(timeout=0.2)
                listening = True
            except Empty:
                if not _alive(kernel):
                    break
    finally:
        if not listening:
            client.stop_channels()
    return client if listening else None


# The kernel process


def _launch(
    path: str | Path, connection_file: Path, command: list[str], env: dict[str, str]
) -> _Kernel:
    """Start a detached kernel and record it. Call with the kernel lock held."""
    _forget(path)
    key = uuid.uuid4().hex.encode()
    write_connection_file(str(connection_file), ip="127.0.0.1", key=key)
    with store.runtime_path(path, ".log").open("wb") as log:
        process = launch_kernel(
            [part.replace("{connection_file}", str(connection_file)) for part in command],
            stdin=subprocess.DEVNULL,
            stdout=log.fileno(),
            stderr=log.fileno(),
            env=env,
            independent=True,
            cwd=str(_folder(path)),
        )
    try:
        started, _ = _process(process.pid)
        record = {"pid": process.pid, "started": started, "connection_file": str(connection_file)}
        _record_file(path).write_text(json.dumps(record))
    except BaseException:
        # Nobody could find this kernel again.
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        raise
    return _Kernel(process.pid, started, connection_file)


def _command(path: str | Path, nb: NotebookNode) -> tuple[list[str], dict[str, str]]:
    """Return the kernel's command and environment.

    The nearest `.venv` at or above the notebook wins over the notebook's kernelspec, so
    cells see the project's packages and not the ones zoshyt was installed with.
    """
    env = dict(os.environ)
    # Another environment's VIRTUAL_ENV would make IPython import that one's packages.
    env.pop("VIRTUAL_ENV", None)
    # Set if zoshyt itself was started from a kernel; ours must not end with that one.
    env.pop("JPY_PARENT_PID", None)
    folder = _folder(path)
    for parent in (folder, *folder.parents):
        python = parent / ".venv" / "bin" / "python"
        if python.exists():
            env["VIRTUAL_ENV"] = str(parent / ".venv")
            env["PATH"] = f"{python.parent}{os.pathsep}{env.get('PATH', os.defpath)}"
            command = [str(python), "-m", "ipykernel_launcher", "-f", "{connection_file}"]
            break
    else:
        name = nb.metadata.get("kernelspec", {}).get("name", "python3")
        try:
            spec = KernelSpecManager().get_kernel_spec(name)
        except NoSuchKernel:
            venv = shlex.quote(str(folder / ".venv"))
            raise NotebookError(
                f"{path}: no .venv at or above the notebook, and no Jupyter kernel named "
                f"{name!r}. Create one:\n"
                f"  uv venv {venv} && uv pip install --python {venv}/bin/python ipykernel"
            ) from None
        command = [part.replace("{resource_dir}", spec.resource_dir) for part in spec.argv]
        # ipykernel installs its spec in <prefix>/share/jupyter/kernels/ with a bare "python".
        beside = Path(spec.resource_dir).parents[3] / "bin" / command[0]
        if beside.exists():
            command[0] = str(beside)
        env.update({k: Template(v).safe_substitute(os.environ) for k, v in spec.env.items()})
    if command[1:3] == ["-m", "ipykernel_launcher"]:
        _require_ipykernel(path, command[0])
    return command, env


def _require_ipykernel(path: str | Path, python: str) -> None:
    code = "import importlib.util, sys; sys.exit(not importlib.util.find_spec('ipykernel'))"
    try:
        # Not captured: a pipe could stay open after the time limit, held by a grandchild.
        done = subprocess.run(
            [python, "-c", code],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=CHECK_PYTHON_SECONDS,
        )
    except subprocess.TimeoutExpired:
        limit = f"{CHECK_PYTHON_SECONDS:g} seconds"
        raise NotebookError(f"{path}: {python} did not answer within {limit}") from None
    if done.returncode == 0:
        return
    quoted = shlex.quote(python)
    # Environments made by uv have no pip.
    pip = f"uv pip install --python {quoted}" if shutil.which("uv") else f"{quoted} -m pip install"
    raise NotebookError(f"{path}: {python} has no ipykernel. Install it:\n  {pip} ipykernel")


def _end(path: str | Path, kernel: _Kernel, grace: float = STOP_SECONDS) -> None:
    """End the kernel, by force after `grace` seconds. Call with the kernel lock held."""
    client = _client(kernel) if grace else None
    if client:
        # A busy kernel shuts down only once its cell is interrupted.
        _signal(kernel, signal.SIGINT)
        client.shutdown()
    deadline = time.monotonic() + grace
    while _alive(kernel):
        if time.monotonic() >= deadline:
            _signal(kernel, signal.SIGKILL)
        time.sleep(0.05)
    if client:
        client.stop_channels()
    _forget(path)


def _current(path: str | Path) -> _Kernel | None:
    """Return the notebook's kernel if it is alive."""
    try:
        record = json.loads(_record_file(path).read_text())
        kernel = _Kernel(
            int(record["pid"]), int(record["started"]), Path(record["connection_file"])
        )
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        return None
    return kernel if _alive(kernel) else None


def _forget(path: str | Path) -> None:
    """Delete the files of kernels that have ended. Call with the kernel lock held."""
    _record_file(path).unlink(missing_ok=True)
    everything = store.runtime_path(path, "")
    for file in everything.parent.glob(f"{everything.name}-*"):
        file.unlink(missing_ok=True)


def _alive(kernel: _Kernel) -> bool:
    """Tell whether the kernel's process still runs.

    A reused process id has another start time and command line, and a zombie has no command
    line. A heartbeat would not do: a kernel can be alive and too busy to answer.
    """
    started, command = _process(kernel.pid)
    # Linux derives the start time from the clock, so it can differ slightly between calls.
    return abs(started - kernel.started) <= 2 and kernel.connection_file.name in command


def _process(pid: int) -> tuple[int, str]:
    """Return a process's start time and command line, or (0, "") if there is none."""
    # Linux, where small systems such as containers often have no `ps`.
    if (proc := Path("/proc")).joinpath("stat").exists():
        return _from_proc(pid, proc)
    result = subprocess.run(
        ["ps", "-ww", "-o", "lstart=", "-o", "command=", "-p", str(pid)],
        capture_output=True,
        text=True,
        errors="replace",
        # The time is local, and the format depends on the language.
        env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
    )
    if result.stderr:
        # Guessing "dead" here would start a second kernel and lose the first one's variables.
        raise NotebookError(f"cannot check the kernel process: {result.stderr.strip()}")
    date, command = result.stdout[:24], result.stdout[24:]
    if not date:
        return 0, ""
    return calendar.timegm(time.strptime(date, "%a %b %d %H:%M:%S %Y")), command


def _from_proc(pid: int, proc: Path) -> tuple[int, str]:
    """Do the same as `_process` with the files of Linux."""
    try:
        stat = (proc / str(pid) / "stat").read_text(errors="replace")
        command = (proc / str(pid) / "cmdline").read_text(errors="replace")
    except (FileNotFoundError, ProcessLookupError):
        return 0, ""
    # The fields after the name, which is in brackets and can hold any character.
    ticks = int(stat.rpartition(")")[2].split()[19])
    lines = (proc / "stat").read_text().splitlines()
    booted = next(int(line.split()[1]) for line in lines if line.startswith("btime "))
    return booted + ticks // os.sysconf("SC_CLK_TCK"), command.replace("\0", " ")


def _signal(kernel: _Kernel, number: signal.Signals) -> None:
    # The kernel leads its own process group, so this also reaches commands run by a cell.
    if _alive(kernel):
        with suppress(ProcessLookupError):
            os.killpg(kernel.pid, number)


def _folder(path: str | Path) -> Path:
    return Path(os.path.realpath(path)).parent


def _record_file(path: str | Path) -> Path:
    return store.runtime_path(path, ".pid")


def _log_tail(path: str | Path) -> str:
    lines = store.runtime_path(path, ".log").read_text(errors="replace").splitlines()[-20:]
    return ":\n" + "\n".join(lines) if lines else ""


@contextmanager
def _locked(path: str | Path, suffix: str) -> Iterator[TextIO]:
    with store.runtime_path(path, suffix).open("a+", encoding="ascii") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield lock
