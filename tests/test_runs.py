"""Each command is run directly and through `run`, in a process of its own, and compared."""

import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from zoshyt.runs import KEPT, _Copy

WRAPPER = """
import json, sys
from zoshyt.runs import run
try:
    ran = run(sys.argv[2:])
except OSError as error:
    ran = None
    print(type(error).__name__, file=sys.stderr)
if ran:
    info = {"code": ran.code, "seconds": ran.seconds, "interrupted": ran.interrupted,
            "output": ran.output.decode("latin-1"), "missing": ran.missing}
    open(sys.argv[1], "w").write(json.dumps(info))
    sys.exit(ran.code)
sys.exit(99)
"""


def python(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def wrapped(info: Path, command: list[str]) -> list[str]:
    return [sys.executable, "-c", WRAPPER, str(info), *command]


def report(info: Path) -> dict[str, Any]:
    return json.loads(info.read_text())


def until(condition: Callable[[], object], seconds: float = 10) -> None:
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "waited too long"
        time.sleep(0.01)


def gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


@pytest.fixture
def info(tmp_path: Path) -> Path:
    return tmp_path / "info.json"


@pytest.mark.parametrize(
    "command",
    [
        ["true"],
        ["false"],
        ["sh", "-c", "echo out; echo err >&2; exit 7"],
        ["sh", "-c", "printf 'no line end'"],
        ["cat"],
        python("import os; os.write(1, bytes(range(256)) * 999); os.write(2, b'\\xff\\x00' * 9)"),
        python("import os; [os.write(1 + n % 2, b'%d\\n' % n) for n in range(5000)]"),
    ],
    ids=["true", "false", "both", "no-line-end", "stdin", "binary", "mixed"],
)
def test_the_same_as_a_direct_run(command: list[str], info: Path) -> None:
    given = b"typed\n\x00\xff" * 50_000
    direct = subprocess.run(command, input=given, capture_output=True, timeout=30)
    ours = subprocess.run(wrapped(info, command), input=given, capture_output=True, timeout=30)
    assert (ours.returncode, ours.stdout, ours.stderr) == (
        direct.returncode,
        direct.stdout,
        direct.stderr,
    )
    ran = report(info)
    assert (ran["code"], ran["interrupted"], ran["missing"]) == (direct.returncode, False, 0)
    assert len(ran["output"]) == len(direct.stdout) + len(direct.stderr)


def test_the_copy_is_in_the_order_of_arrival(info: Path) -> None:
    code = "import os, time\nfor n in range(6): os.write(1 + n % 2, b'%d' % n); time.sleep(0.05)"
    subprocess.run(wrapped(info, python(code)), capture_output=True, timeout=30)
    assert report(info)["output"] == "012345"


def test_bytes_are_passed_on_at_once(info: Path) -> None:
    code = "import os; os.write(1, b'Continue? '); os.read(0, 1); os.write(2, b'yes')"
    with subprocess.Popen(
        wrapped(info, python(code)),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:
        assert process.stdin and process.stdout and process.stderr
        assert os.read(process.stdout.fileno(), 100) == b"Continue? "
        process.stdin.write(b"y")
        process.stdin.close()
        assert process.stderr.read() == b"yes"
    assert report(info)["code"] == 0


def test_both_streams_to_one_file(info: Path, tmp_path: Path) -> None:
    with open(tmp_path / "log", "wb") as log:
        command = ["sh", "-c", "echo out; sleep 0.1; echo err >&2"]
        subprocess.run(wrapped(info, command), stdout=log, stderr=log, timeout=30)
    assert (tmp_path / "log").read_bytes() == b"out\nerr\n"


ALTERNATING = "import os\nfor n in range(400): os.write(1 + n % 2, b'%d\\n' % n)"
IN_ORDER = b"".join(b"%d\n" % n for n in range(400))


@pytest.mark.parametrize("to", ["pipe", "file", "file opened twice to append"])
def test_one_destination_keeps_the_order(to: str, info: Path, tmp_path: Path) -> None:
    def output(command: list[str]) -> bytes:
        if to == "pipe":
            options = {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT}
            return subprocess.run(command, timeout=30, **options).stdout
        log = tmp_path / "log"
        log.unlink(missing_ok=True)
        line = '"$@" >"$0" 2>&1' if to == "file" else '"$@" >>"$0" 2>>"$0"'
        subprocess.run(["sh", "-c", line, str(log), *command], timeout=30)
        return log.read_bytes()

    assert output(python(ALTERNATING)) == IN_ORDER
    assert output(wrapped(info, python(ALTERNATING))) == IN_ORDER
    assert report(info)["output"].encode() == IN_ORDER


@pytest.mark.parametrize("readable", ["stdout", "stderr"])
def test_an_output_that_is_only_readable_does_not_take_the_other(
    readable: str, info: Path, tmp_path: Path
) -> None:
    log = tmp_path / "log"
    log.touch()
    with log.open("rb") as closed, log.open("ab") as opened:
        outputs = {"stdout": opened, "stderr": opened, readable: closed}
        command = ["sh", "-c", "(echo out); (echo err >&2); exit 3"]
        ours = subprocess.run(wrapped(info, command), timeout=30, **outputs)
    assert ours.returncode == 3
    assert log.read_bytes() == (b"err\n" if readable == "stdout" else b"out\n")


def test_two_sockets_stay_two_destinations(info: Path) -> None:
    """macOS gives every network socket the same number."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        ends = [socket.create_connection(server.getsockname()) for _ in range(2)]
        readers = [server.accept()[0] for _ in range(2)]
    command = wrapped(info, ["sh", "-c", "echo out; echo err >&2"])
    subprocess.run(command, stdout=ends[0], stderr=ends[1], timeout=30)
    for end in ends:
        end.close()
    found = []
    for reader in readers:
        with reader, reader.makefile("rb") as f:
            found.append(f.read())
    assert found == [b"out\n", b"err\n"]


def test_open_files_of_the_shell_reach_the_command(info: Path) -> None:
    read, write = os.pipe()
    os.write(write, b"from the shell")
    os.close(write)
    ours = subprocess.run(
        wrapped(info, ["cat", f"/dev/fd/{read}"]), pass_fds=[read], capture_output=True, timeout=30
    )
    os.close(read)
    assert ours.stdout == b"from the shell"


@pytest.mark.parametrize("name", ["KILL", "TERM", "SEGV", "INT"])
def test_a_killed_command_has_the_code_of_a_shell(name: str, info: Path) -> None:
    ours = subprocess.run(wrapped(info, ["sh", "-c", f"kill -{name} $$"]), timeout=30)
    assert ours.returncode == 128 + signal.Signals[f"SIG{name}"]
    assert report(info)["code"] == ours.returncode


def test_a_command_that_cannot_be_started(info: Path, tmp_path: Path) -> None:
    (tmp_path / "plain").write_text("no program")
    for command, error in [("/no/such", "FileNotFoundError"), ("plain", "PermissionError")]:
        ours = subprocess.run(
            wrapped(info, [str(tmp_path / command)]), capture_output=True, text=True, timeout=30
        )
        assert (ours.returncode, ours.stdout, ours.stderr) == (99, "", f"{error}\n")


def test_50_mb_arrive_whole_and_the_copy_is_cut(info: Path) -> None:
    code = "import os\nfor n in range(50): os.write(1, (b'%06d ' % n + b'x' * 92 + b'\\n') * 10486)"
    # Both numbers are far above what this takes, and far below 50 MB of memory.
    limited = "import resource, sys, runpy\n" + WRAPPER.replace(
        "    sys.exit(ran.code)",
        "    print(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss, file=sys.stderr)\n"
        "    sys.exit(ran.code)",
    )
    command = python(code)
    direct = subprocess.run(command, capture_output=True, timeout=60)
    ours = subprocess.run(
        [sys.executable, "-c", limited, str(info), *command], capture_output=True, timeout=60
    )
    assert len(direct.stdout) > 50_000_000
    assert ours.stdout == direct.stdout
    used = int(ours.stderr) // (1024 if sys.platform == "darwin" else 1)  # KB
    assert used < 45_000
    ran = report(info)
    lines = ran["output"].split("\n")
    assert 990_000 < len(ran["output"]) < 1_001_000
    assert lines[0].startswith("000000 x") and lines[-2].startswith("000049 x")
    [cut] = [line for line in lines[:-1] if not line.endswith("x")]
    assert f"{ran['missing']:,} bytes" in cut
    assert len(ran["output"]) - len(cut) - 1 + ran["missing"] == len(direct.stdout)


@pytest.mark.parametrize("size", [1, 7, 1000, KEPT, 3 * KEPT])
def test_the_copy_adds_up_whatever_the_pieces(size: int) -> None:
    text = b"".join(b"line %d\n" % n for n in range(200_000))
    text = text[: 2 * KEPT + 5000]
    if size == 1:
        text = text[:3000]
    copy = _Copy()
    for start in range(0, len(text), size):
        copy.add(text[start : start + size])
    output, missing = copy.finish()
    if len(text) <= 2 * KEPT:
        assert (output, missing) == (text, 0)
        return
    lines = output.split(b"\n")
    assert all(line.startswith(b"line ") for line in lines[:-2] if b"missing" not in line)
    assert text.startswith(output.partition(b"\xe2\x80\xa6")[0])
    assert 5000 <= missing < 5100


def test_the_copy_of_exactly_the_limit_is_whole() -> None:
    copy = _Copy()
    copy.add(b"a" * KEPT)
    copy.add(b"b" * KEPT)
    assert copy.finish() == (b"a" * KEPT + b"b" * KEPT, 0)


def test_one_endless_line_is_cut_anywhere() -> None:
    copy = _Copy()
    copy.add(b"first\n" + b"x" * 3 * KEPT + b"\nlast\n")
    output, missing = copy.finish()
    assert output.startswith(b"first\nxxx") and output.endswith(b"xxx\nlast\n")
    assert missing == 3 * KEPT + 12 - 2 * KEPT
    assert output.count(b"\n") == 5


# Signals. The wrapper and the command get a process group of their own, as from a shell.

COUNTS = """
import os, signal, sys, time
seen = []
for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
    signal.signal(number, lambda n, _: seen.append(n))
os.write(1, b"ready %d %d\\n" % (os.getpid(), os.getpgrp()))
while not seen: time.sleep(0.01)
time.sleep(0.4)
print("seen", *map(int, seen), flush=True)
sys.exit(5)
"""


def start(command: list[str], **options: Any) -> tuple[subprocess.Popen[bytes], list[bytes]]:  # noqa: ANN401
    process = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, process_group=0, **options
    )
    assert process.stdout
    return process, os.read(process.stdout.fileno(), 1000).split()


def test_ctrl_c_reaches_the_command_once_and_we_return(info: Path) -> None:
    process, ready = start(wrapped(info, python(COUNTS)))
    assert int(ready[2]) == process.pid  # the same group
    os.killpg(process.pid, signal.SIGINT)
    assert process.communicate(timeout=10) == (b"seen 2\n", b"")
    assert process.returncode == 5
    ran = report(info)
    assert (ran["code"], ran["interrupted"]) == (5, True)
    assert ran["output"].endswith("seen 2\n")


def test_ctrl_c_that_kills_the_command(info: Path) -> None:
    process, _ = start(wrapped(info, ["sh", "-c", "echo ready; exec sleep 30"]))
    os.killpg(process.pid, signal.SIGINT)
    assert process.communicate(timeout=10) == (b"", b"")
    assert (report(info)["code"], report(info)["interrupted"]) == (130, True)


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGHUP])
def test_other_signals_are_passed_on(number: signal.Signals, info: Path) -> None:
    process, _ = start(wrapped(info, python(COUNTS)))
    process.send_signal(number)
    assert process.communicate(timeout=10) == (b"seen %d\n" % number, b"")
    assert (report(info)["code"], report(info)["interrupted"]) == (5, False)


def test_sigterm_ends_a_run_whose_reader_is_stuck(info: Path) -> None:
    process, _ = start(wrapped(info, python("import os\nwhile True: os.write(1, b'x' * 9999)")))
    time.sleep(0.3)
    process.terminate()
    until(info.exists, 5)
    process.wait(5)  # without reading a byte
    assert report(info)["code"] == 128 + signal.SIGTERM
    process.communicate()


STATES = """
import signal
print([signal.getsignal(n) == signal.SIG_IGN for n in (signal.SIGINT, signal.SIGTERM,
    signal.SIGHUP)], signal.pthread_sigmask(signal.SIG_BLOCK, []))
"""


@pytest.mark.parametrize(
    ("before", "ignored"), [("", 0), ("trap '' INT; ", 1), ("trap '' HUP TERM; ", 2)]
)
def test_the_command_starts_with_the_same_signals(before: str, ignored: int, info: Path) -> None:
    def output(command: list[str]) -> bytes:
        shell = ["sh", "-c", before + 'exec "$@"', "sh", *command]
        return subprocess.run(shell, capture_output=True, timeout=30).stdout

    direct = output(python(STATES))
    assert direct.count(b"True") == ignored
    assert output(wrapped(info, python(STATES))) == direct


def test_an_ignored_ctrl_c_is_no_interruption(info: Path) -> None:
    command = wrapped(info, ["sh", "-c", "echo ready; sleep 0.5; echo end"])
    process, _ = start(["sh", "-c", "trap '' INT; exec \"$@\"", "sh", *command])
    os.killpg(process.pid, signal.SIGINT)
    assert process.communicate(timeout=10) == (b"end\n", b"")
    assert (report(info)["code"], report(info)["interrupted"]) == (0, False)


# Readers


def test_a_closed_reader_ends_an_endless_command(info: Path) -> None:
    process, _ = start(wrapped(info, ["yes"]))
    assert process.stdout and process.stderr
    process.stdout.close()
    process.wait(10)
    assert process.returncode == 128 + signal.SIGPIPE
    assert process.stderr.read() == b""
    process.stderr.close()


def test_the_next_write_after_the_reader_closed_fails(info: Path) -> None:
    code = """
import os, sys
os.write(1, b"first")
os.read(0, 1)
try:
    os.write(1, b"second")
except BrokenPipeError:
    os.write(2, b"broken")
"""
    for command in (python(code), wrapped(info, python(code))):
        process, _ = start(command, stdin=subprocess.PIPE)
        assert process.stdin and process.stdout and process.stderr
        process.stdout.close()
        time.sleep(0.3)
        process.stdin.write(b"x")
        process.stdin.close()
        assert process.stderr.read() == b"broken"
        assert process.wait(10) == 0
        process.stderr.close()


def test_a_command_that_does_not_mind_a_closed_reader_goes_on(info: Path) -> None:
    process, _ = start(wrapped(info, ["sh", "-c", "echo ready; sleep 0.5; echo log >&2; exit 3"]))
    assert process.stdout and process.stderr
    process.stdout.close()
    assert process.stderr.read() == b"log\n"
    assert process.wait(10) == 3
    process.stderr.close()


def test_a_slow_reader_slows_the_command_and_gets_everything(info: Path, tmp_path: Path) -> None:
    done = tmp_path / "done"
    code = f"import os; os.write(1, b'x' * 600_000); open({str(done)!r}, 'w')"
    process = subprocess.Popen(wrapped(info, python(code)), stdout=subprocess.PIPE)
    time.sleep(0.5)
    assert not done.exists()
    assert process.communicate(timeout=10)[0] == b"x" * 600_000
    assert done.exists() and report(info)["code"] == 0


def test_a_reader_slower_than_the_end_of_the_command(info: Path) -> None:
    """What the command wrote is passed on, however long its reader takes."""
    process = subprocess.Popen(
        wrapped(info, python("import os; os.write(1, b'x' * 150_000)")), stdout=subprocess.PIPE
    )
    time.sleep(1.4)  # longer than we wait for processes left behind
    assert process.communicate(timeout=10)[0] == b"x" * 150_000


def test_an_output_that_never_blocks(info: Path) -> None:
    """Some programs, such as Node, hand on a pipe where a full one is an error."""
    read, write = os.pipe()
    os.set_blocking(write, False)
    code = "import os; os.write(1, b'x' * 900_000)"
    process = subprocess.Popen(wrapped(info, python(code)), stdout=write)
    os.close(write)
    time.sleep(0.5)
    with open(read, "rb") as f:
        assert f.read() == b"x" * 900_000
    assert process.wait(10) == 0


# Processes that outlive the command


def test_a_silent_process_left_behind_is_not_waited_for(info: Path) -> None:
    began = time.monotonic()
    process, out = start(wrapped(info, ["sh", "-c", "sleep 20 & echo $!; exit 4"]))
    try:
        assert process.wait(10) == 4
        assert time.monotonic() - began < 4
        assert not gone(int(out[0]))
        assert report(info)["seconds"] < 1
    finally:
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate()


def test_a_busy_process_left_behind_is_not_waited_for(info: Path) -> None:
    command = ["sh", "-c", "yes & echo $!; exit 4"]
    process, out = start(wrapped(info, command))
    began = time.monotonic()
    process.communicate(timeout=10)
    assert time.monotonic() - began < 4
    assert process.returncode == 4
    until(lambda: gone(int(out[0])))  # its write failed


def test_what_is_written_shortly_after_the_end_is_kept(info: Path) -> None:
    command = wrapped(info, ["sh", "-c", "(sleep 0.3; echo late) & echo end"])
    assert subprocess.run(command, capture_output=True, timeout=10).stdout == b"end\nlate\n"
