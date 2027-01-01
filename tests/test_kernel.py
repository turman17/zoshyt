"""Every test runs a real kernel; the fixtures stop all kernels they start."""

import gc
import json
import os
import signal
import subprocess
import sys
import threading
import time
import venv
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from pathlib import Path
from queue import Empty

import pytest
from jupyter_client import BlockingKernelClient
from jupyter_core.utils import ensure_event_loop
from nbformat import NotebookNode

from zoshyt import kernel, store

RUN = (
    "import sys; from zoshyt import kernel; kernel.SAVE_SECONDS = kernel.CHECK_SECONDS = 0.1;"
    "sys.exit(not kernel.run_cell(*sys.argv[1:]))"
)


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    """Save and check more often than in real use, so that tests need not wait for it."""
    monkeypatch.setattr(kernel, "SAVE_SECONDS", 0.1)
    monkeypatch.setattr(kernel, "CHECK_SECONDS", 0.1)


def runtime_for(folder: Path) -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("JUPYTER_RUNTIME_DIR", str(folder / "runtime"))
        yield
        for notebook in folder.rglob("*.ipynb"):
            kernel.stop(notebook)


@pytest.fixture(scope="module")
def shared(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """A notebook whose kernel stays up for the whole module, to keep the tests fast."""
    folder = tmp_path_factory.mktemp("shared")
    for _ in runtime_for(folder):
        yield folder / "nb.ipynb"


@pytest.fixture
def path(tmp_path: Path) -> Iterator[Path]:
    """A notebook with no kernel yet."""
    for _ in runtime_for(tmp_path):
        yield tmp_path / "nb.ipynb"


def add(path: Path, source: str) -> str:
    return store.add_cell(path, source)[1]


def cell(path: Path, cell_id: str) -> NotebookNode:
    return next(c for c in store.load(path).cells if c.id == cell_id)


def run(path: Path, source: str) -> tuple[bool, list[NotebookNode]]:
    cell_id = add(path, source)
    ok = kernel.run_cell(path, cell_id)
    return ok, cell(path, cell_id).outputs


def text(path: Path, cell_id: str) -> str:
    return "".join(o.get("text", "") for o in cell(path, cell_id).outputs)


def spawn(path: Path, cell_id: str) -> subprocess.Popen[bytes]:
    argv = [sys.executable, "-c", RUN, str(path), cell_id]
    return subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


def exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def finish(process: subprocess.Popen[bytes]) -> tuple[int, bytes]:
    output, _ = process.communicate(timeout=30)
    return process.returncode, output


def wait_for(condition: Callable[[], object]) -> None:
    deadline = time.monotonic() + 20
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def in_thread(path: Path, cell_id: str) -> Future[bool]:
    """Run a cell in a daemon thread, so that a hang fails one test and not the whole suite."""
    future: Future[bool] = Future()

    def work() -> None:
        try:
            future.set_result(kernel.run_cell(path, cell_id))
        except Exception as e:
            future.set_exception(e)

    threading.Thread(target=work, daemon=True).start()
    return future


def run_with_ctrl_c(path: Path, cell_id: str, ready: Callable[[], object]) -> bool:
    """Run a cell here and press Ctrl+C once `ready` is true."""

    def press() -> None:
        wait_for(ready)
        os.kill(os.getpid(), signal.SIGINT)

    thread = threading.Thread(target=press)
    thread.start()
    try:
        return kernel.run_cell(path, cell_id)
    except KeyboardInterrupt:
        pytest.fail("Ctrl+C escaped from run_cell")
    finally:
        thread.join()


def after(seconds: float) -> Callable[[], bool]:
    end = time.monotonic() + seconds
    return lambda: time.monotonic() >= end


# Outputs


def test_saves_text_result_and_execution_count_without_printing(
    shared: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    cell_id = add(shared, "print('a'); print('b')\n6 * 7")
    assert kernel.run_cell(shared, cell_id) is True
    saved = cell(shared, cell_id)
    assert [o.output_type for o in saved.outputs] == ["stream", "execute_result"]
    assert saved.outputs[0].text == "a\nb\n"
    assert saved.outputs[1].data["text/plain"] == "42"
    assert saved.execution_count == saved.outputs[1].execution_count > 0
    assert capfd.readouterr() == ("", "")


def test_error_returns_false_and_saves_traceback(shared: Path) -> None:
    ok, outputs = run(shared, "print('before')\n1 / 0")
    assert ok is False
    assert [o.output_type for o in outputs] == ["stream", "error"]
    assert outputs[1].ename == "ZeroDivisionError"


def test_plot_is_saved_as_png(shared: Path) -> None:
    ok, outputs = run(shared, "import matplotlib.pyplot as plt\nplt.plot([1, 2]);")
    assert ok
    assert "image/png" in outputs[-1].data


def test_clear_output(shared: Path) -> None:
    source = "from IPython.display import clear_output\nprint(1); clear_output(); print(2)"
    assert run(shared, source)[1][0].text == "2\n"


def test_clear_output_wait_keeps_output_until_the_next_one(shared: Path) -> None:
    source = "from IPython.display import clear_output\nprint(1); clear_output(wait=True)"
    assert [o.text for o in run(shared, source)[1]] == ["1\n"]
    assert [o.text for o in run(shared, source + "; print(2)")[1]] == ["2\n"]


def test_display_update_replaces_the_displayed_output(shared: Path) -> None:
    source = (
        "from IPython.display import display\n"
        "h = display('old', display_id=True); print('x'); h.update('new')"
    )
    _, outputs = run(shared, source)
    assert [o.output_type for o in outputs] == ["display_data", "stream"]
    assert outputs[0].data["text/plain"] == "'new'"


def test_markdown_cell_is_nothing_to_run(shared: Path) -> None:
    _, cell_id = store.add_cell(shared, "# Title", markdown=True)
    assert kernel.run_cell(shared, cell_id) is True


def test_unknown_cell_is_a_clear_error(shared: Path) -> None:
    add(shared, "1")
    with pytest.raises(store.NotebookError, match="no longer in the notebook"):
        kernel.run_cell(shared, "nope")


# While a cell runs


def test_output_appears_in_the_file_while_the_cell_runs(shared: Path) -> None:
    cell_id = add(shared, "import time\nprint('early')\ntime.sleep(1)\nprint('late')")
    process = spawn(shared, cell_id)
    wait_for(lambda: text(shared, cell_id) == "early\n")
    assert process.poll() is None
    assert finish(process) == (0, b"")
    assert text(shared, cell_id) == "early\nlate\n"


def test_simultaneous_cells_keep_their_own_output(shared: Path) -> None:
    ids = [
        add(shared, f"import time\nfor _ in range(3): print({n}); time.sleep(0.1)")
        for n in range(3)
    ]
    # A failing cell must not cancel the cells queued behind it.
    ids.insert(1, add(shared, "1 / 0"))
    processes = [spawn(shared, i) for i in ids]
    codes = [finish(p)[0] for p in processes]
    assert codes == [0, 1, 0, 0]
    assert [text(shared, i) for i in ids] == ["0\n" * 3, "", "1\n" * 3, "2\n" * 3]


@pytest.mark.parametrize("change", ["edited", "deleted"])
def test_cell_changed_while_it_runs_is_reported_after_it_finishes(
    shared: Path, change: str
) -> None:
    started, done = shared.with_name(f"{change}.started"), shared.with_name(f"{change}.done")
    source = (
        f"import time, pathlib\npathlib.Path({str(started)!r}).touch()\n"
        f"time.sleep(0.5)\npathlib.Path({str(done)!r}).touch()"
    )
    number, cell_id = store.add_cell(shared, source)
    process = spawn(shared, cell_id)
    wait_for(started.exists)
    if change == "edited":
        store.edit_cell(shared, number, "new")
    else:
        nb = store.load(shared)
        del nb.cells[number - 1]
        store._write(shared, nb)
    code, output = finish(process)
    assert code == 1
    assert (b"edited while it ran" if change == "edited" else b"no longer in") in output
    assert done.exists()
    assert all(c.source != "new" or c.outputs == [] for c in store.load(shared).cells)


# One run at a time


def test_older_run_does_not_overwrite_a_newer_one(
    shared: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cell_id = add(shared, "runs = globals().get('runs', 0) + 1\nprint(runs)")
    real, saving, release = store.set_outputs, threading.Event(), threading.Event()

    def paused(*args: object, **kwargs: object) -> None:
        saving.set()
        release.wait(20)
        real(*args, **kwargs)

    monkeypatch.setattr(store, "set_outputs", paused)
    older = in_thread(shared, cell_id)
    assert saving.wait(20)
    newer = spawn(shared, cell_id)
    try:
        newer.wait(timeout=0.7)
    except subprocess.TimeoutExpired:
        pass  # it waits for the older run
    release.set()
    assert older.result(20) is True
    assert finish(newer) == (0, b"")
    assert text(shared, cell_id) == "2\n"


def test_late_ctrl_c_does_not_hit_the_next_cell(
    shared: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = add(shared, "1")
    marker = shared.with_name("second.started")
    second = add(
        shared, f"import pathlib, time\npathlib.Path({str(marker)!r}).touch()\ntime.sleep(0.5)"
    )
    real = BlockingKernelClient.get_iopub_msg
    others: list[subprocess.Popen[bytes]] = []

    def slow_to_hear(self: BlockingKernelClient, timeout: float) -> dict:
        message = real(self, timeout=timeout)
        if is_idle(message) and not others:
            # The kernel is done with the first cell, but this client does not know yet.
            others.append(spawn(shared, second))
            limit = after(0.7)
            while not (marker.exists() or limit()):
                time.sleep(0.02)
            raise KeyboardInterrupt
        return message

    monkeypatch.setattr(BlockingKernelClient, "get_iopub_msg", slow_to_hear)
    assert kernel.run_cell(shared, first) is False
    assert finish(others[0]) == (0, b"")


def is_idle(message: dict) -> bool:
    return (
        message["header"]["msg_type"] == "status"
        and message["content"]["execution_state"] == "idle"
        and message["parent_header"].get("msg_type") == "execute_request"
    )


def test_waiting_run_uses_the_code_as_it_is_when_its_turn_comes(shared: Path) -> None:
    marker = shared.with_name("first.started")
    first = in_thread(
        shared,
        add(
            shared, f"import pathlib, time\npathlib.Path({str(marker)!r}).touch(); time.sleep(0.8)"
        ),
    )
    wait_for(marker.exists)  # else the second run may be the first to get the kernel
    number, cell_id = store.add_cell(shared, "print('old')")
    second = in_thread(shared, cell_id)
    time.sleep(0.3)
    store.edit_cell(shared, number, "print('new')")
    assert (first.result(20), second.result(20)) == (True, True)
    assert text(shared, cell_id) == "new\n"


def test_ctrl_c_while_waiting_leaves_the_running_cell_alone(shared: Path) -> None:
    marker = shared.with_name("holder.started")
    holder = in_thread(
        shared,
        add(shared, f"import pathlib, time\npathlib.Path({str(marker)!r}).touch(); time.sleep(1)"),
    )
    wait_for(marker.exists)
    waiting = add(shared, "never = 1")
    assert run_with_ctrl_c(shared, waiting, after(0.3)) is False
    assert not holder.done()
    assert holder.result(20) is True
    assert run(shared, "print('never' in globals())")[1][0].text == "False\n"


def test_lost_idle_message_does_not_wait_for_silence(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another client keeps the shared output channel busy with status messages."""
    run(path, "1")
    client = kernel._client(kernel._current(path))
    quiet = threading.Event()

    def noise() -> None:
        while not quiet.wait(0.05):
            client.control_channel.send(client.session.msg("kernel_info_request"))

    thread = threading.Thread(target=noise)
    thread.start()
    real = BlockingKernelClient.get_iopub_msg

    def lossy(self: BlockingKernelClient, timeout: float) -> dict:
        message = real(self, timeout=timeout)
        return real(self, timeout=timeout) if is_idle(message) else message

    monkeypatch.setattr(BlockingKernelClient, "get_iopub_msg", lossy)
    cell_id = add(path, "print('mine')")
    try:
        assert in_thread(path, cell_id).result(8) is True
    finally:
        quiet.set()
        thread.join()
        client.stop_channels()
    assert text(path, cell_id) == "mine\n"


def test_output_that_never_completes_is_saved_and_marked(
    shared: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(kernel, "DRAIN_SECONDS", 0.3)
    real, seen = BlockingKernelClient.get_iopub_msg, threading.Event()

    def lossy(self: BlockingKernelClient, timeout: float) -> dict:
        """Lose every status message once the cell has started."""
        message = real(self, timeout=timeout)
        if message["header"]["msg_type"] == "execute_input":
            seen.set()
        if seen.is_set() and message["header"]["msg_type"] == "status":
            raise Empty
        return message

    monkeypatch.setattr(BlockingKernelClient, "get_iopub_msg", lossy)
    cell_id = add(shared, "print('mine')")
    assert in_thread(shared, cell_id).result(8) is True
    first, last = cell(shared, cell_id).outputs
    assert first.text == "mine\n"
    assert last.name == "stderr" and "may be incomplete" in last.text


def test_event_loop_of_the_caller_stays_open(shared: Path) -> None:
    loop = ensure_event_loop()
    _, markdown = store.add_cell(shared, "# Title", markdown=True)
    assert kernel.run_cell(shared, markdown)
    assert kernel.run_cell(shared, add(shared, "1"))
    assert not loop.is_closed()
    loop.close()


# Interrupt


def test_ctrl_c_interrupts_the_cell_and_keeps_the_kernel(shared: Path) -> None:
    run(shared, "kept = 'still here'")
    cell_id = add(shared, "import time\nprint('go')\ntime.sleep(60)")
    process = spawn(shared, cell_id)
    wait_for(lambda: text(shared, cell_id) == "go\n")
    process.send_signal(signal.SIGINT)
    assert finish(process) == (1, b"")
    assert cell(shared, cell_id).outputs[-1].ename == "KeyboardInterrupt"
    assert run(shared, "print(kept)")[1][0].text == "still here\n"


def test_interrupt_from_another_thread(shared: Path) -> None:
    cell_id = add(shared, "import time\nprint('go')\ntime.sleep(60)")
    results: list[bool] = []
    thread = threading.Thread(target=lambda: results.append(kernel.run_cell(shared, cell_id)))
    thread.start()
    wait_for(lambda: text(shared, cell_id) == "go\n")
    assert kernel.interrupt(shared) is True
    thread.join(timeout=20)
    assert results == [False]


def test_runs_in_new_threads_leave_no_open_files(shared: Path) -> None:
    cell_id = add(shared, "1")

    def open_files_after_run() -> int:
        thread = threading.Thread(target=kernel.run_cell, args=(shared, cell_id))
        thread.start()
        thread.join()
        return len(os.listdir("/dev/fd"))

    gc.disable()
    try:
        first = open_files_after_run()
        assert [open_files_after_run() for _ in range(3)] == [first] * 3
    finally:
        gc.enable()


# Kernel life


def test_variable_survives_between_processes(path: Path) -> None:
    first, second = add(path, "x = 41"), add(path, "print(x + 1)")
    assert finish(spawn(path, first)) == (0, b"")
    assert finish(spawn(path, second)) == (0, b"")
    assert text(path, second) == "42\n"


def test_simultaneous_first_runs_start_one_kernel(tmp_path: Path, path: Path) -> None:
    launches = tmp_path / "launches"
    fake_python(tmp_path, f'[ "$1" = -m ] && echo x >> "{launches}"\nexec "{sys.executable}" "$@"')
    ids = [add(path, "import os; print(os.getpid())") for _ in range(4)]
    code = RUN.replace("sys.exit", "print('ready', flush=True); sys.stdin.readline(); sys.exit")
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", code, str(path), i],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        for i in ids
    ]
    for process in processes:
        assert process.stdout.readline() == b"ready\n"
    for process in processes:
        process.stdin.write(b"\n")
        process.stdin.flush()
    assert [finish(p) for p in processes] == [(0, b"")] * 4
    assert len({int(text(path, i)) for i in ids}) == 1
    assert launches.read_text() == "x\n"


def test_dead_kernel_is_replaced(path: Path) -> None:
    pid = int(run(path, "x = 1; import os; print(os.getpid())")[1][0].text)
    os.kill(pid, signal.SIGKILL)
    ok, outputs = run(path, "print('x' in globals())")
    assert ok
    assert outputs[0].text == "False\n"


def test_stop_clears_the_records_of_a_dead_kernel(path: Path) -> None:
    pid = int(run(path, "import os; print(os.getpid())")[1][0].text)
    os.kill(pid, signal.SIGKILL)
    wait_for(lambda: not kernel.interrupt(path))
    assert kernel.stop(path) is False
    folder = store.runtime_path(path, "").parent
    assert [f.name for f in folder.iterdir() if f.suffix not in (".lock", ".log")] == []


def test_reads_a_process_from_proc_without_ps(tmp_path: Path) -> None:
    ticks = os.sysconf("SC_CLK_TCK")
    (tmp_path / "stat").write_text("cpu  1 2 3\nbtime 1700000000\nprocesses 9\n")
    (tmp_path / "7").mkdir()
    # The name in brackets can hold spaces and brackets itself.
    fields = ["S", *["0"] * 18, str(60 * ticks), "0", "0"]
    (tmp_path / "7" / "stat").write_text(f"7 (a) b (c) {' '.join(fields)}\n")
    (tmp_path / "7" / "cmdline").write_bytes(b"python\0-f\0/run/kernel-1.json\0")
    assert kernel._from_proc(7, tmp_path) == (1700000060, "python -f /run/kernel-1.json ")
    assert kernel._from_proc(8, tmp_path) == (0, "")


def test_reused_process_id_is_left_alone(path: Path) -> None:
    pid = int(run(path, "import os; print(os.getpid())")[1][0].text)
    os.kill(pid, signal.SIGKILL)
    file = store.runtime_path(path, ".pid")
    record = json.loads(file.read_text())
    # Even the exact name of the connection file proves nothing, for example in a backup.
    argv = [sys.executable, "-c", "import time; time.sleep(60)", record["connection_file"]]
    stranger = subprocess.Popen(argv, start_new_session=True)
    try:
        # The kernel was started long before the stranger.
        file.write_text(json.dumps(record | {"pid": stranger.pid, "started": time.time() - 100}))
        assert kernel.interrupt(path) is False
        assert kernel.stop(path) is False
        assert stranger.poll() is None
    finally:
        stranger.kill()
        stranger.wait()


def test_kernel_that_dies_mid_run_is_reported_and_replaced(path: Path) -> None:
    ok, outputs = run(
        path, "import os, time\nprint('last words', flush=True); time.sleep(0.5); os._exit(1)"
    )
    assert ok is False
    assert outputs[0].text == "last words\n"
    assert outputs[-1].ename == "KernelDied"
    assert run(path, "print('new')")[1][0].text == "new\n"


def test_exit_in_a_cell_then_run_starts_a_new_kernel(path: Path) -> None:
    assert run(path, "x = 1; exit()")[0] is True
    assert run(path, "print('x' in globals())")[1][0].text == "False\n"


def test_stop_ends_even_a_busy_kernel(path: Path) -> None:
    assert kernel.stop(path) is False
    assert kernel.interrupt(path) is False
    cell_id = add(path, "import os, time\nprint(os.getpid())\ntime.sleep(60)")
    process = spawn(path, cell_id)
    wait_for(lambda: text(path, cell_id))
    pid = int(text(path, cell_id))
    assert kernel.stop(path) is True
    # Checked once its parent is gone; until then the ended kernel is a zombie.
    assert finish(process) == (1, b"")
    wait_for(lambda: not exists(pid))
    assert kernel.stop(path) is False


# Choosing Python


def fake_python(folder: Path, script: str) -> None:
    """Make `.venv/bin/python` a shell script."""
    python = folder / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(f"#!/bin/sh\n{script}\n")
    python.chmod(0o755)


def make_venv(folder: Path, *, with_packages: bool) -> Path:
    venv.create(folder / ".venv", symlinks=True)
    if with_packages:
        import ipykernel

        site = next((folder / ".venv/lib").glob("python*/site-packages"))
        (site / "dev.pth").write_text(str(Path(ipykernel.__file__).parents[1]))
    return folder / ".venv"


def test_uses_nearest_venv_and_the_notebook_folder(tmp_path: Path, path: Path) -> None:
    expected = make_venv(tmp_path, with_packages=True)
    notebook = tmp_path / "deep" / "er" / "nb.ipynb"
    notebook.parent.mkdir(parents=True)
    ok, outputs = run(
        notebook, "import os, sys\nprint(sys.prefix, os.environ['VIRTUAL_ENV'], os.getcwd())"
    )
    assert ok
    assert outputs[0].text.split() == [
        os.path.realpath(p) for p in (expected, expected, notebook.parent)
    ]


def test_missing_ipykernel_gives_the_install_command(tmp_path: Path, path: Path) -> None:
    python = make_venv(tmp_path, with_packages=False) / "bin" / "python"
    cell_id = add(path, "1")
    with pytest.raises(store.NotebookError, match="install") as error:
        kernel.run_cell(path, cell_id)
    assert os.path.realpath(python.parent) in str(error.value)


def test_unknown_kernelspec_is_a_clear_error(path: Path) -> None:
    cell_id = add(path, "1")
    nb = store.load(path)
    nb.metadata.kernelspec.name = "no-such-kernel"
    store._write(path, nb)
    with pytest.raises(store.NotebookError, match="no-such-kernel"):
        kernel.run_cell(path, cell_id)


def test_kernel_that_cannot_start_shows_why(tmp_path: Path, path: Path) -> None:
    folder = make_venv(tmp_path, with_packages=True)
    site = next(folder.glob("lib/python*/site-packages"))
    (site / "ipykernel_launcher.py").write_text("raise SystemExit('broken install')")
    cell_id = add(path, "1")
    with pytest.raises(store.NotebookError, match="broken install"):
        kernel.run_cell(path, cell_id)


HANGS_AT_START = '[ "$1" = -c ] && exit 0\necho $$ > "{0}.new"; mv "{0}.new" "{0}"\nsleep 60'


def test_kernel_that_hangs_at_start_is_ended(
    tmp_path: Path, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(kernel, "START_SECONDS", 0.5, raising=False)
    pid = tmp_path / "pid"
    fake_python(tmp_path, HANGS_AT_START.format(pid))
    with pytest.raises(store.NotebookError, match="did not start"):
        in_thread(path, add(path, "1")).result(5)
    assert not kernel_process(int(pid.read_text()))


def test_ctrl_c_during_start_ends_the_new_kernel(tmp_path: Path, path: Path) -> None:
    pid = tmp_path / "pid"
    fake_python(tmp_path, HANGS_AT_START.format(pid))
    assert run_with_ctrl_c(path, add(path, "1"), pid.exists) is False
    assert not kernel_process(int(pid.read_text()))


def test_interrupt_right_after_launch_ends_the_new_kernel(
    tmp_path: Path, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = tmp_path / "pid"
    fake_python(tmp_path, HANGS_AT_START.format(pid))
    real = kernel._launch

    def interrupted(*args: object) -> None:
        real(*args)
        wait_for(pid.exists)
        raise KeyboardInterrupt

    monkeypatch.setattr(kernel, "_launch", interrupted)
    assert kernel.run_cell(path, add(path, "1")) is False
    assert not kernel_process(int(pid.read_text()))


def test_kernel_that_never_became_ready_is_replaced(
    tmp_path: Path, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = tmp_path / "pid"
    real = f'exec "{sys.executable}" "$@"'
    fake_python(tmp_path, f'[ -e "{pid}" ] && {real}\n{HANGS_AT_START.format(pid)}')
    cell_id = add(path, "print('ran')")
    launcher = spawn(path, cell_id)
    wait_for(lambda: pid.exists() and store.runtime_path(path, ".pid").exists())
    launcher.kill()
    launcher.communicate()
    real_launch = kernel._launch

    def patient(*args: object) -> object:
        # Only the hung kernel gets the short limit; the new one may start slowly.
        monkeypatch.setattr(kernel, "START_SECONDS", 60)
        return real_launch(*args)

    monkeypatch.setattr(kernel, "_launch", patient)
    monkeypatch.setattr(kernel, "START_SECONDS", 0.5)
    assert in_thread(path, cell_id).result(10) is True
    assert text(path, cell_id) == "ran\n"
    assert not kernel_process(int(pid.read_text()))


def test_ready_kernel_is_never_ended_for_being_slow(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run(path, "kept = 1")
    monkeypatch.setattr(kernel, "START_SECONDS", 0.2)
    marker = path.with_name("busy")
    client = kernel._client(kernel._current(path))
    # Holding the interpreter lock keeps the kernel from answering anything.
    client.execute(
        f"import ctypes, pathlib; pathlib.Path({str(marker)!r}).touch()\n"
        "ctypes.PyDLL(None).usleep(900000)"
    )
    wait_for(marker.exists)
    assert run(path, "print(kept)")[1][0].text == "1\n"
    client.stop_channels()


def test_python_that_hangs_is_reported_and_does_not_block_stop(
    tmp_path: Path, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(kernel, "CHECK_PYTHON_SECONDS", 1, raising=False)
    started = tmp_path / "started"
    fake_python(tmp_path, f'touch "{started}"\nexec sleep 8')
    result = in_thread(path, add(path, "1"))
    wait_for(started.exists)
    assert kernel.stop(path) is False
    assert not result.done()
    with pytest.raises(store.NotebookError, match="did not answer"):
        result.result(5)


def test_kernel_that_cannot_be_recorded_is_ended(
    tmp_path: Path, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = tmp_path / "pid"
    fake_python(tmp_path, HANGS_AT_START.format(pid))
    real = Path.write_text

    def disk_full(self: Path, *args: object, **kwargs: object) -> int:
        if self.suffix == ".pid":
            wait_for(pid.exists)
            raise OSError("disk full")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", disk_full)
    cell_id = add(path, "1")
    with pytest.raises(OSError, match="disk full"):
        kernel.run_cell(path, cell_id)
    assert not kernel_process(int(pid.read_text()))


def kernel_process(pid: int) -> str:
    """Return the command of a live process; an ended child of ours counts as gone."""
    argv = ["ps", "-o", "command=", "-p", str(pid)]
    command = subprocess.run(argv, capture_output=True, text=True).stdout
    return command if "ipykernel_launcher" in command else ""


def test_other_spelling_of_the_name_uses_the_same_kernel(path: Path) -> None:
    first, second = add(path, "import os; x = os.getpid(); print(x)"), add(path, "print(x)")
    other = path.with_name("NB.ipynb")
    if not other.exists():
        pytest.skip("names are case-sensitive here")
    assert kernel.run_cell(path, first)
    assert kernel.run_cell(other, second)
    assert text(path, first) == text(path, second)
    assert kernel.stop(other)
    assert not kernel.stop(path)


# Cancelling from another thread


def test_a_run_cancelled_before_it_is_sent_never_executes(path: Path) -> None:
    cell_id = add(path, "print('ran')")
    asked: list[bool] = []

    def stop(started: bool) -> bool:
        asked.append(started)
        return True

    assert kernel.execute(path, cell_id, stop) == (kernel.Outcome.CANCELLED, [])
    assert asked == [False]
    ok, outputs = run(path, "print(len(In))")
    assert ok
    assert outputs[0].text == "2\n"  # In[0] is always empty, so this is the first cell
    assert cell(path, cell_id).outputs == []


def test_a_run_stopped_while_it_is_sent_is_interrupted_when_it_starts(shared: Path) -> None:
    cell_id = add(shared, "import time; time.sleep(60)")
    begun = time.monotonic()
    result = kernel.execute(shared, cell_id, lambda started: started)
    assert result.outcome is kernel.Outcome.INTERRUPTED
    assert time.monotonic() - begun < 30


def test_a_run_stopped_before_its_code_begins_is_interrupted(
    shared: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The kernel can get the signal so early that it sends no error."""
    add_output = kernel._Run._add_output

    def without_errors(run: kernel._Run, output: NotebookNode) -> None:
        if output.output_type != "error":
            add_output(run, output)

    monkeypatch.setattr(kernel._Run, "_add_output", without_errors)
    cell_id = add(shared, "import time; time.sleep(60)")
    result = kernel.execute(shared, cell_id, lambda started: started)
    assert (result.outcome, result.outputs) == (kernel.Outcome.INTERRUPTED, [])


def batch(path: Path, *sources: str) -> list[str]:
    """Add cells, run them all and return their ids."""
    ids = [add(path, source) for source in sources]
    assert all(result.outcome is kernel.Outcome.OK for _, result in kernel.execute_all(path))
    return ids


def skip_notes(path: Path) -> list[str | None]:
    return [store.skip_note(cell) for cell in store.load(path).cells]


def test_failed_batch_marks_later_results_before_it_yields_the_failure(path: Path) -> None:
    _, _, last = batch(path, "print(1)", "print(2)", "print(3)")
    before = cell(path, last)
    store.edit_cell(path, 2, "1 / 0")
    for _, result in kernel.execute_all(path):
        if result.outcome is kernel.Outcome.FAILED:
            break  # as the command does
    note = "Earlier output · run stopped at cell 2"
    assert skip_notes(path) == [None, None, note]
    after = cell(path, last)
    assert (after.outputs, after.execution_count) == (before.outputs, before.execution_count)

    # A successful batch clears the mark, although the output is identical.
    store.edit_cell(path, 2, "print(2)")
    assert [number for number, _ in kernel.execute_all(path)] == [1, 2, 3]
    assert skip_notes(path) == [None, None, None]
    assert cell(path, last).outputs == before.outputs


def test_marked_cell_that_fails_does_not_keep_the_mark(path: Path) -> None:
    _, last = batch(path, "value = 1", "print(value)")
    store.edit_cell(path, 1, "1 / 0")
    list(kernel.execute_all(path))
    assert skip_notes(path)[1]
    assert not kernel.run_cell(path, last)  # the new kernel does not have the value
    assert cell(path, last).outputs[-1].ename == "NameError"
    assert skip_notes(path) == [None, None]


def test_cell_added_during_a_failed_batch_is_not_marked(path: Path) -> None:
    batch(path, "print(1)", "print(2)")
    store.edit_cell(path, 1, "import time; time.sleep(1); 1 / 0")
    with_batch = threading.Thread(target=lambda: list(kernel.execute_all(path)))
    with_batch.start()
    wait_for(lambda: store.running_cell(path))
    new = add(path, "print('new')")
    outputs = cell(path, store.load(path).cells[1].id).outputs
    store.set_outputs(path, new, outputs, 1, source="print('new')")
    with_batch.join(timeout=60)
    assert skip_notes(path) == [None, "Earlier output · run stopped at cell 1", None]


def test_interrupted_batch_marks_nothing(path: Path) -> None:
    batch(path, "print(1)", "print(2)")
    store.edit_cell(path, 1, "raise KeyboardInterrupt")
    assert [r.outcome for _, r in kernel.execute_all(path)] == [kernel.Outcome.INTERRUPTED]
    assert skip_notes(path) == [None, None]


def test_failure_is_reported_even_if_the_marks_cannot_be_saved(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    batch(path, "print(1)", "print(2)")
    store.edit_cell(path, 1, "1 / 0")

    def fail(*_: object) -> None:
        raise store.NotebookError("keeps changing")

    monkeypatch.setattr(store, "mark_skipped", fail)
    assert [r.outcome for _, r in kernel.execute_all(path)] == [kernel.Outcome.FAILED]
