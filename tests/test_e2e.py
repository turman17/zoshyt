"""The whole program: the installed `zoshyt` commands and viewer together on a real kernel."""

import base64
import io
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import nbformat
import pytest
from PIL import Image, ImageColor
from test_app import _EDITOR, Pane

from zoshyt import feed, kernel, selection, store

ZOSHYT = str(Path(sys.executable).with_name("zoshyt"))
# The pane's own process only checks the terminal; the viewer is the installed program.
OPEN = f"import subprocess\napp.open = lambda path: subprocess.call([{ZOSHYT!r}, 'open', path])"
WATCH = OPEN.replace("'open'", "'watch'")
SLEEP = "import time\nprint('be' + 'gun', flush=True)\ntime.sleep(60)"
CODE = "first_value = 1\nsecond_value = 2"
ABOUT = "Keeps two small numbers for later."


@pytest.fixture(autouse=True)
def program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No test may open the real editor; this one does what it is told, a line at a time."""
    program = tmp_path / "editor.py"
    program.write_text(_EDITOR)
    monkeypatch.setenv("VISUAL", f"{sys.executable} {program}")


@pytest.fixture
def path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("JUPYTER_RUNTIME_DIR", str(tmp_path / "runtime"))
    notebook = tmp_path / "nb.ipynb"
    yield notebook
    kernel.stop(notebook)


@pytest.fixture
def start() -> Iterator[Callable[..., Pane]]:
    panes: list[Pane] = []

    def start(path: Path, setup: str = OPEN) -> Pane:
        panes.append(Pane(path, setup))
        panes[-1].size(100, 30)
        panes[-1].wait_for(b"q quit")
        return panes[-1]

    yield start
    for pane in panes:
        pane.close()


def zoshyt(*args: str | Path, stdin: str = "", cwd: Path | None = None) -> tuple[int, str, str]:
    argv = [ZOSHYT, *map(str, args)]
    done = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=60, cwd=cwd)
    return done.returncode, done.stdout, done.stderr


def slow_launch(launched: Path) -> str:
    """Setup for a pane that creates this file when a kernel is launched, then takes a while."""
    # The process id is recorded right after this first look at the new process.
    return f"""
import pathlib, time
from zoshyt import kernel
look = kernel._process
def slow(pid):
    pathlib.Path({str(launched)!r}).touch()
    time.sleep(0.5)
    return look(pid)
kernel._process = slow
"""


def wait_for_file(file: Path) -> None:
    deadline = time.monotonic() + 20
    while not file.exists():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def assert_clean_exit(pane: Pane, code: int) -> None:
    assert pane.wait_exit() == code
    pane.assert_restored()
    after = pane.output[pane.output.rindex(b"\x1b[?1049l") + len(b"\x1b[?1049l") :]
    assert after.split() == b"settings restored: True".split()  # so no traceback either


def test_the_agent_and_the_viewer_share_a_notebook(path: Path, start: Callable[..., Pane]) -> None:
    pane = start(path)
    pane.wait_for(b"waiting for the file")
    pane.output = b""
    assert zoshyt("add", path, "--run", stdin="x = 20\nprint(x * 2 + 1)") == (0, "1\n41\n", "")
    pane.wait_for(b"41")
    pane.output = b""
    zoshyt("add", path, stdin="print('seen', x + 3)")
    pane.wait_for(b"cell 2/2")
    pane.send(b"r")
    pane.wait_for(b"seen 23")
    pane.wait_for(b"cell 2 done")
    pane.output = b""
    zoshyt("add", path, stdin="y = x\n1 / 0")
    pane.wait_for(b"cell 3/3")
    pane.send(b"r")
    pane.wait_for(b"cell 3 failed: ZeroDivisionError: division by zero")
    assert zoshyt("add", path, "--run", stdin="y + 1") == (0, "4\n21\n", "")
    pane.send(b"q")
    assert_clean_exit(pane, 0)


def test_the_agent_can_show_the_cell_selected_in_the_pane(
    path: Path, start: Callable[..., Pane]
) -> None:
    for source in ("one", "two", "three"):
        store.add_cell(path, source)
    pane = start(path, "")  # the viewer in the pane's own process, to kill just that
    assert zoshyt("show", path, "--selected") == zoshyt("show", path, "1")
    second = store.load(path).cells[1].id
    sent = time.monotonic()
    pane.send(b"j")
    while selection.read(path) != second:
        assert time.monotonic() - sent < 1
        time.sleep(0.01)
    shown = zoshyt("show", path, "--selected")
    assert shown == zoshyt("show", path, "2")
    assert shown[0] == 0 and "two" in shown[1]
    pane.process.kill()  # kill -9
    pane.wait_exit()
    code, out, error = zoshyt("show", path, "--selected")
    assert (code, out) == (1, "")
    assert "not open in a pane" in error


def test_the_agent_can_tell_which_plot_is_zoomed(path: Path, start: Callable[..., Pane]) -> None:
    def image(colour: str) -> bytes:
        file = io.BytesIO()
        Image.new("RGB", (100, 60), colour).save(file, "PNG")
        return file.getvalue()

    def save(*outputs: str | bytes) -> None:
        shown = [
            nbformat.v4.new_output("stream", text=output)
            if isinstance(output, str)
            else nbformat.v4.new_output(
                "display_data", {"image/png": base64.b64encode(output).decode()}
            )
            for output in outputs
        ]
        store.set_outputs(path, cell_id, shown, 1, source="plots")

    def wait_for_mark(png: bytes | None, position: int = 0) -> None:
        """Wait until `show --selected` marks only this plot, and all else is as in `show`."""
        mark = png and selection.PlotMark.of(png, position, 3)
        wait_until(lambda: selection.read_with_plot(path) == (cell_id, mark), 1)
        code, out, error = zoshyt("show", path, "--selected")
        assert (code, error) == (0, "")
        files = re.findall(r"^\[selected plot: (.*)\]$", out, re.MULTILINE)
        assert [Path(file).read_bytes() for file in files] == ([png] if png else [])
        assert out.replace("[selected plot: ", "[plot: ") == zoshyt("show", path, "1")[1]

    def click_second(pane: Pane) -> None:
        places = re.findall(rb"\x1b\[(\d+);(\d+)H\x1b_Ga=p", screen_with(pane, b"_Ga=p"))
        row, column = places[1]
        pane.send(b"\x1b[<0;%d;%dM" % (int(column), int(row)))
        pane.wait_for(b"plot 2 of 3")

    red, green, blue = map(image, ("red", "green", "blue"))
    _, cell_id = store.add_cell(path, "plots")
    save("a\n", red, "b\n", green, "c\n", blue)
    first, second = start(path), start(path)
    click_second(first)
    wait_for_mark(green, 2)
    click_second(second)
    second.send(b"z")
    second.wait_for(b"q quit")
    wait_for_mark(None)  # the other pane still shows the plot, but this one was used last
    first.send(b"z")
    first.wait_for(b"q quit")
    click_second(first)
    wait_for_mark(green, 2)
    first.output = b""
    save(green, blue, red)
    first.wait_for(b"plot 1 of 3")
    wait_for_mark(green, 1)
    first.send(b"z")
    first.wait_for(b"q quit")
    wait_for_mark(None)
    first.output = b""
    save(red, red, red)
    click_second(first)
    wait_for_mark(red, 2)


def test_the_view_does_not_freeze_during_a_run(path: Path, start: Callable[..., Pane]) -> None:
    store.add_cell(path, SLEEP)
    store.add_cell(path, "2")
    pane = start(path)
    pane.send(b"r")
    pane.wait_for(b"running cell 1")
    slowest = 0.0
    # Covers loading the kernel client and starting the kernel, up to the first output.
    while b"begun" not in pane.log:
        for key, shown in ((b"j", b"cell 2/2"), (b"k", b"cell 1/2")):
            sent = time.monotonic()
            pane.send(key)
            pane.wait_for(shown)
            slowest = max(slowest, time.monotonic() - sent)
    assert slowest < 1
    pane.send(b"i")
    pane.wait_for(b"cell 1 was interrupted")


@pytest.mark.parametrize("launch_first", [False, True])
def test_i_while_the_kernel_starts_cancels_the_run(
    path: Path, start: Callable[..., Pane], launch_first: bool
) -> None:
    ran = path.with_name("ran")
    store.add_cell(path, f"open({str(ran)!r}, 'w').close()")
    store.add_cell(path, "'next'")
    launched = path.with_name("launched")
    pane = start(path, slow_launch(launched))
    pane.send(b"r")
    if launch_first:
        wait_for_file(launched)
    pane.send(b"i")
    pane.wait_for(b"cell 1 was cancelled")
    pane.send(b"jr")
    pane.wait_for(b"cell 2 done")
    assert not ran.exists()
    pane.send(b"q")
    assert_clean_exit(pane, 0)


def test_i_interrupts_a_cell_that_a_background_job_started(
    path: Path, start: Callable[..., Pane]
) -> None:
    pane = start(path)
    # Without job control, a shell lets its background jobs ignore SIGINT, and they pass that on
    # to the kernel. Agents often start commands this way.
    script = '"$@" <"$0" & wait $!'
    source = path.with_name("source.py")
    source.write_text(SLEEP)
    argv = ["sh", "-c", script, str(source), ZOSHYT, "add", str(path), "--run"]
    job = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    pane.wait_for(b"begun")
    pane.send(b"i")
    pane.wait_for(b"interrupt sent")
    out, err = job.communicate(timeout=20)
    assert job.returncode == 130
    assert "KeyboardInterrupt" in out
    assert err == "zoshyt: cell 1 was interrupted\n"
    # The kernel is still there, and so are its variables.
    assert zoshyt("add", path, "--run", stdin="time.__name__") == (0, "2\n'time'\n", "")


@pytest.mark.parametrize(
    ("stop", "code"),
    [
        (lambda pane: pane.send(b"q"), 0),
        (lambda pane: pane.send(b"\x03"), 130),
        (lambda pane: pane.process.send_signal(signal.SIGTERM), 143),
    ],
    ids=["q", "ctrl-c", "term"],
)
def test_quitting_during_a_run_leaves_the_kernel(
    path: Path, start: Callable[..., Pane], stop: Callable[[Pane], None], code: int
) -> None:
    source = "import time\nprint('be' + 'gun', flush=True)\ntime.sleep(2)\nprint('late')\nkept = 5"
    store.add_cell(path, source)
    store.add_cell(path, "never = 1")
    pane = start(path, "")  # signals must reach the viewer itself
    pane.send(b"rjr")
    pane.wait_for(b"running cell 1, 1 waiting")
    pane.wait_for(b"begun")
    quitting = time.monotonic()
    stop(pane)
    assert_clean_exit(pane, code)
    assert time.monotonic() - quitting < 1.5
    # The cell runs on, the waiting one never starts, and the late output is not saved.
    assert zoshyt("add", path, "--run", stdin="kept, 'never' in dir()")[1] == "3\n(5, False)\n"
    assert store.load(path).cells[0].outputs[0].text == "begun\n"
    assert not list(path.parent.glob(".*.tmp"))


@pytest.mark.parametrize("delay", [0, 0.1, 0.2, 0.3, 0.5, 0.8])
def test_quitting_while_the_kernel_starts(
    path: Path, start: Callable[..., Pane], delay: float
) -> None:
    store.add_cell(path, "1 + 1")
    pane = start(path)
    pane.send(b"r")
    time.sleep(delay)
    pane.send(b"q")
    assert_clean_exit(pane, 0)
    assert zoshyt("run", path, "1") == (0, "2\n", "")


def test_quitting_never_loses_a_kernel_that_was_just_launched(
    path: Path, start: Callable[..., Pane]
) -> None:
    store.add_cell(path, "1 + 1")
    launched = path.with_name("launched")
    pane = start(path, slow_launch(launched))
    pane.send(b"r")
    wait_for_file(launched)
    pane.send(b"q")
    assert_clean_exit(pane, 0)
    assert kernel.stop(path)


def test_a_cell_is_edited_by_hand_while_the_agent_works(
    path: Path, start: Callable[..., Pane]
) -> None:
    begun, go = path.with_name("begun"), path.with_name("go")
    wait = f"import pathlib, time\npathlib.Path({str(begun)!r}).touch()\n"
    wait += f"while not pathlib.Path({str(go)!r}).exists():\n    time.sleep(0.01)\nprint('ran on')"
    store.add_cell(path, wait)
    store.add_cell(path, "x = 1")
    pane = start(path)
    pane.send(b"r")
    wait_for_file(begun)
    pane.send(b"je")
    pane.wait_for(b"EDITING 'x = 1")
    go.touch()  # the run ends and saves its output while the editor is open
    wait_until(lambda: "ran on" in str(store.load(path).cells[0].outputs), 20)
    assert zoshyt("add", path, "--run", stdin="print('from the agent')")[0] == 0
    pane.send(b"write print(6 * 7)\n")
    pane.wait_for(b"DID write")
    pane.send(b"exit 0\n")
    pane.wait_for(b"cell 2 saved")
    pane.wait_for(b"cell 2/3")
    cells = store.load(path).cells
    assert cells[1].source == "print(6 * 7)"
    assert [cell.outputs[0].text for cell in (cells[0], cells[2])] == [
        "ran on\n",
        "from the agent\n",
    ]
    pane.send(b"r")
    pane.wait_for(b"cell 2 done")
    assert store.load(path).cells[1].outputs[0].text == "42\n"

    pane.send(b"e")
    pane.wait_for(b"EDITING")
    assert zoshyt("edit", path, "2", stdin="y = 2")[0] == 0
    pane.send(b"write mine\n")
    pane.wait_for(b"DID write")
    pane.send(b"exit 0\n")
    status = screen_with(pane, b"your text: ")
    kept = Path(re.search(rb"your text: (/tmp/zoshyt-\S+/cell-2\.py)", status)[1].decode())
    try:
        assert kept.read_text() == "mine\n"
    finally:
        shutil.rmtree(kept.parent)
    assert store.load(path).cells[1].source == "y = 2"
    pane.log = pane.log[pane.log.rindex(b"\x1b[?1049h") :]  # each editor left and came back
    pane.send(b"q")
    assert_clean_exit(pane, 0)


def test_a_cell_is_added_by_hand_while_the_agent_works(
    path: Path, start: Callable[..., Pane]
) -> None:
    store.add_cell(path, "x = 1")
    _, target = store.add_cell(path, "print('old')")
    pane = start(path)
    pane.wait_for(b"cell 1/2")
    pane.send(b"b")
    pane.wait_for(b"EDITING")
    assert zoshyt("add", path, "--run", stdin="print('from the agent')")[:2] == (
        0,
        "3\nfrom the agent\n",
    )
    pane.send(b"write print(x * 42)\n")
    pane.wait_for(b"DID write")
    pane.send(b"exit 0\n")
    pane.wait_for(b"cell 2 added")
    pane.wait_for(b"cell 2/4")
    cells = store.load(path).cells
    assert [c.source for c in cells] == [
        "x = 1",
        "print(x * 42)",
        "print('old')",
        "print('from the agent')",
    ]
    assert cells[1].outputs == []
    assert zoshyt("show", path, "--selected")[1] == "[2] code\nprint(x * 42)\n"

    # The agent still takes its cell for number 2.
    before = path.read_bytes()
    for command in ("edit", "run"):
        code, out, err = zoshyt(command, path, "2", f"--if-id={target}", stdin="wrong")
        assert (code, out) == (1, "") and "; cell 3 does" in err
    assert path.read_bytes() == before
    assert zoshyt("edit", path, "3", f"--if-id={target}", stdin="print('fixed')")[0] == 0
    assert zoshyt("run", path, "3", f"--if-id={target}") == (0, "fixed\n", "")

    assert zoshyt("run", path, "1")[0] == 0
    pane.send(b"r")
    pane.wait_for(b"cell 2 done")
    assert store.load(path).cells[1].outputs[0].text == "42\n"

    pane.send(b"b")
    pane.wait_for(b"EDITING")
    nb = store.load(path)
    del nb.cells[1]
    nbformat.write(nb, path)
    pane.send(b"write mine\n")
    pane.wait_for(b"DID write")
    pane.send(b"exit 0\n")
    status = screen_with(pane, b"your text: ")
    kept = Path(re.search(rb"your text: (/tmp/zoshyt-\S+/new-cell\.py)", status)[1].decode())
    try:
        assert kept.read_text() == "mine\n"
    finally:
        shutil.rmtree(kept.parent)
    assert store.load(path).cells == nb.cells
    pane.log = pane.log[pane.log.rindex(b"\x1b[?1049h") :]  # each editor left and came back
    pane.send(b"q")
    assert_clean_exit(pane, 0)


@pytest.fixture
def claude_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put a stand-in `claude` on PATH, alone, so that the real one cannot be found.

    Return the file that gets a line for each call.
    """
    folder, calls = tmp_path / "bin", tmp_path / "calls"
    folder.mkdir()
    program = folder / "claude"
    program.write_text(f"""#!{sys.executable}
import json, sys
cells = json.load(sys.stdin)
with open({str(calls)!r}, "a") as calls:
    calls.write("called\\n")
print(json.dumps({{"result": json.dumps({{cell["id"]: {ABOUT!r} for cell in cells}})}}))
""")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", str(folder))
    return calls


def screen_with(pane: Pane, text: bytes) -> bytes:
    """Wait for a whole frame that shows the text, and return that frame."""

    def frame() -> bytes:
        whole = pane.output[: pane.output.rfind(b"\x1b[?2026l") + 1]
        return whole[whole.rfind(b"\x1b[?2026h") :]

    pane._read(lambda: text in frame(), repr(text))
    return frame()


def test_c_explains_hidden_code_once_and_keeps_it(
    path: Path, start: Callable[..., Pane], claude_calls: Path
) -> None:
    store.add_cell(path, CODE)
    for first in (True, False):
        pane = start(path)
        assert b"second_value" in screen_with(pane, b"first_value")
        pane.send(b"c")
        if first:
            frame = screen_with(pane, b"Send code via Claude? y/n")
            assert b"Anthropic" in frame
            assert b"second_value" not in frame
            assert not claude_calls.exists()
            pane.send(b"\x1b[200~y\x1b[201~")
            pane.wait_for(b"Paste ignored")
            assert not claude_calls.exists()
            time.sleep(0.1)
            pane.send(b"y")
        shown = screen_with(pane, ABOUT.encode())
        assert b"first_value" not in shown and b"second_value" not in shown
        assert b"explaining" not in shown and b"Send code" not in shown
        pane.send(b"q")
        assert_clean_exit(pane, 0)
        assert store.about(store.load(path).cells[0]) == ABOUT
        assert claude_calls.read_text() == "called\n"


def test_open_with_no_ai_never_calls_claude(
    path: Path, start: Callable[..., Pane], claude_calls: Path
) -> None:
    store.add_cell(path, CODE)
    pane = start(path, OPEN.replace("path])", "path, '--no-ai'])"))
    screen_with(pane, b"second_value")
    pane.send(b"c")
    pane._read(lambda: b"\x1b[?2026l" in pane.output, "a frame with the code hidden")
    frame = screen_with(pane, b"first_value")
    assert b"second_value" not in frame and b"Send code" not in frame
    time.sleep(2)  # longer than the pane waits before it asks
    pane.send(b"q")
    assert_clean_exit(pane, 0)
    assert not claude_calls.exists()
    assert store.about(store.load(path).cells[0]) is None


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A git repository that ignores `build/`."""
    monkeypatch.setenv("JUPYTER_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    folder = tmp_path / "project"
    (folder / "build").mkdir(parents=True)
    subprocess.run(["git", "init", "--quiet"], cwd=folder, check=True)
    (folder / ".gitignore").write_text("build/\n")
    return folder


def write_image(path: Path, colour: str) -> None:
    Image.new("RGB", (200, 100), colour).save(path)


def descendants(pid: int) -> dict[int, str]:
    """Return the commands of all running processes that this one started, also indirectly."""
    argv = ["ps", "-A", "-o", "pid=,ppid=,command="]
    lines = subprocess.run(argv, capture_output=True, text=True, check=True).stdout.splitlines()
    rows = [
        (int(p), int(parent), command) for p, parent, command in (x.split(None, 2) for x in lines)
    ]
    found: dict[int, str] = {}
    parents = {pid}
    while parents:
        new = {p: command for p, parent, command in rows if parent in parents}
        found |= new
        parents = set(new)
    return found


def is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def wait_until(condition: Callable[[], bool], seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.02)


def wait_for_image(pane: Pane, colour: str, whole: bool = True) -> None:
    """Wait until an image in this colour is placed, not only sent.

    All of the image must have it, or with `whole=False` at least a hundredth.
    """
    upload = rb"\x1b_Ga=t,f=100,i=(\d+),m=[01],q=2;(.*?)\x1b\\((?:\x1b_Gm=[01],q=2;.*?\x1b\\)*)"

    def is_placed() -> bool:
        for number, first, rest in re.findall(upload, pane.output):
            if b"a=p,i=%s," % number not in pane.output:
                continue  # perhaps not even all of it was sent
            data = first + b"".join(re.findall(rb"\x1b_Gm=[01],q=2;(.*?)\x1b\\", rest))
            with Image.open(io.BytesIO(base64.b64decode(data))) as image:
                counts = image.convert("RGB").getcolors(1 << 24) or []
                needed = image.width * image.height // (1 if whole else 100)
            if any(c == ImageColor.getrgb(colour) and n >= needed for n, c in counts):
                return True
        return False

    pane._read(is_placed, f"a {colour} image")


def test_zoom_keeps_its_picture_during_a_cli_rerun(path: Path, start: Callable[..., Pane]) -> None:
    image, wait, release = (path.with_name(name) for name in ("plot.png", "wait", "release"))
    write_image(image, "red")
    source = f"""from IPython.display import display, Image
from pathlib import Path
from time import sleep
while Path({str(wait)!r}).exists() and not Path({str(release)!r}).exists():
    sleep(0.05)
display(Image(filename={str(image)!r}))
"""
    code, out, err = zoshyt("add", path, "--run", stdin=source)
    assert code == 0, out + err
    pane = start(path)
    wait_for_image(pane, "red")
    pane.send(b"z")
    pane.wait_for(b"any key closes")
    pane.output = b""
    write_image(image, "blue")
    wait.touch()
    with subprocess.Popen([ZOSHYT, "run", str(path), "1"], stdout=subprocess.DEVNULL) as job:
        try:
            frame = screen_with(pane, b"old plot")
            assert b"a=p" in frame
        finally:
            release.touch()
        assert job.wait(timeout=20) == 0
    pane.output = b""
    wait_for_image(pane, "blue")
    assert b"any key closes" in pane.output
    pane.send(b"qq")
    assert_clean_exit(pane, 0)


def wait_for_selected(project: Path, text: str) -> None:
    """Wait until `show --selected` prints this."""
    wait_until(lambda: zoshyt("show", project, "--selected") == (0, f"{text}\n", ""), 5)


def test_watch_shows_what_the_agent_makes(project: Path, start: Callable[..., Pane]) -> None:
    pane = start(project, WATCH)

    note = "Trying **ridge** first:\n\n$$x^2 + y$$"
    assert zoshyt("post", stdin=note, cwd=project) == (0, "", "")
    pane.wait_for(b"ridge")
    pane.wait_for(b"a=p")  # the formula, as an image
    wait_for_selected(project, note)

    pane.output = b""
    plot = project / "plot.png"
    write_image(plot, "red")
    pane.wait_for(b"plot.png")
    wait_for_image(pane, "red")
    wait_for_selected(project, str(plot.resolve()))

    ignored = project / "build" / "secret.png"
    write_image(ignored, "blue")
    # Written later, so once it is there the ignored one would be too.
    (project / "plan.md").write_text("# Next\n\nMeasure everything twice.")
    pane.wait_for(b"plan.md")
    pane.wait_for(b"twice")
    assert b"secret.png" not in pane.log
    assert zoshyt("post", "build/secret.png", cwd=project) == (0, "", "")
    pane.wait_for(b"secret.png")
    wait_for_selected(project, str(ignored.resolve()))
    pane.send(b"k")
    wait_for_selected(project, str(project.resolve() / "plan.md"))
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=project, capture_output=True, text=True, check=True
    )
    assert ".zoshyt" not in status.stdout

    started = descendants(pane.process.pid)
    assert any("zoshyt.pictures" in command for command in started.values())
    pane.send(b"q")
    assert_clean_exit(pane, 0)
    wait_until(lambda: not any(map(is_running, started)), 2)
    assert zoshyt("show", project, "--selected")[0] == 1
    assert [card.file for card in feed.load(project)] == [
        None,
        Path("plot.png"),
        Path("plan.md"),
        Path("build/secret.png"),
    ]


def flowchart(colour: str) -> str:
    return f"flowchart LR\n    A[Start] --> B[Stop]\n    style A fill:{colour}"


def test_diagrams_are_drawn_in_the_watch_pane(project: Path, start: Callable[..., Pane]) -> None:
    pane = start(project, WATCH)

    note = f"The plan:\n\n```mermaid\n{flowchart('#ff8000')}\n```"
    assert zoshyt("post", stdin=note, cwd=project) == (0, "", "")
    wait_for_image(pane, "#ff8000", whole=False)
    wait_for_selected(project, note)

    pane.output = b""
    file = project / "build" / "flow.mmd"
    file.write_text(flowchart("#0080ff"))
    assert zoshyt("post", "build/flow.mmd", cwd=project) == (0, "", "")
    wait_for_image(pane, "#0080ff", whole=False)
    wait_for_selected(project, str(file.resolve()))
    assert b"flowchart" not in pane.log

    pane.output = b""
    # In a folder that git sees, so it appears by itself.
    (project / "broken.mermaid").write_text("flowchart LR\n    A[Start --> B")
    shown = screen_with(pane, b"line 2: ")
    assert b"flowchart LR" in shown
    pane.send(b"q")
    assert_clean_exit(pane, 0)


def test_a_diagram_is_drawn_in_a_notebook(path: Path, start: Callable[..., Pane]) -> None:
    pane = start(path)
    source = f"The plan:\n\n```mermaid\n{flowchart('#ff8000')}\n```"
    assert zoshyt("add", path, "--markdown", stdin=source) == (0, "1\n", "")
    wait_for_image(pane, "#ff8000", whole=False)
    pane.wait_for(b"The plan")
    assert b"flowchart" not in screen_with(pane, b"The plan")
    pane.send(b"q")
    assert_clean_exit(pane, 0)


def test_a_failed_test_turns_green_in_the_watch_pane(
    project: Path, start: Callable[..., Pane], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The `pytest` beside the installed program, started as an agent would.
    monkeypatch.setenv("PATH", f"{Path(ZOSHYT).parent}{os.pathsep}{os.environ['PATH']}")
    tests = project / "test_sum.py"
    tests.write_text("def test_a():\n    pass\n\ndef test_sum():\n    assert 1 + 1 == 3\n")
    pane = start(project, WATCH)

    code, out, err = zoshyt("test", "pytest", "-q", cwd=project)
    assert (code, err) == (1, "")
    assert "1 failed, 1 passed" in out
    shown = screen_with(pane, "✗ failed · 1 of 2 tests".encode())
    assert re.search("\x1b\\[[0-9;]*31m✗ failed".encode(), shown)
    assert b"assert (1 + 1) == 3" in shown
    assert b"short test summary" not in shown  # only the part about the failure
    [red] = feed.load(project)
    wait_until(lambda: zoshyt("show", project, "--selected")[0] == 0, 5)
    code, text, _ = zoshyt("show", project, "--selected")
    assert text.startswith("pytest -q\n✗ failed · 1 of 2 tests · ")
    assert "\n- test_sum.py::test_sum\n--- output\n" in text
    saved = Path(text.rpartition("[whole output: ")[2].rstrip("]\n"))
    assert saved.read_text() == out

    pane.send(b"z")
    assert b"1 failed, 1 passed" in screen_with(pane, b"short test summary")
    pane.send(b"q")
    screen_with(pane, "✗ failed".encode())

    tests.write_text(tests.read_text().replace("== 3", "== 2  # fixed"))
    code, out, err = zoshyt("test", "pytest", "-q", cwd=project)
    assert (code, err) == (0, "")
    shown = screen_with(pane, "✓ passed · 2 tests".encode())
    assert re.search("\x1b\\[[0-9;]*32m✓ passed".encode(), shown)
    assert "✗".encode() not in shown and b"assert" not in shown
    [green] = feed.load(project)
    assert green.id == red.id
    assert not saved.exists()
    text = zoshyt("show", project, "--selected")[1]
    assert text.startswith("pytest -q\n✓ passed · 2 tests · ")
    assert text.count("\n") == 3

    code, out, err = zoshyt("test", "no-such-command", cwd=project)
    assert (code, out, err) == (127, "", "zoshyt: no-such-command: command not found\n")
    assert feed.load(project) == [green]
    pane.send(b"q")
    assert_clean_exit(pane, 0)


def test_pasting_shortcuts_and_control_bytes_does_nothing(
    path: Path, start: Callable[..., Pane]
) -> None:
    assert zoshyt("add", path, stdin="print('should' + ' never run')")[0] == 0
    pane = start(path)
    pane.send(b"\x1b[20")
    os.write(pane.master, b"0~")
    pane.wait_for(b"Paste ignored")
    pane.send(b"r\x03e\r\x1b[<0;2;1Mq\x1b[201~r")
    os.write(pane.master, b"qe\x1b[20")
    os.write(pane.master, b"1~")
    time.sleep(0.15)
    pane.send(b"q")
    assert_clean_exit(pane, 0)
    assert b"should never run" not in pane.log
    assert b"EDITING" not in pane.log
    assert store.load(path).cells[0].execution_count is None


def test_watch_recovers_from_a_paste_with_no_end(
    tmp_path: Path, start: Callable[..., Pane]
) -> None:
    pane = start(tmp_path, WATCH)
    pane.send(b"\x1b[200~q")
    pane.wait_for(b"Paste ignored")
    time.sleep(2.2)
    pane.send(b"q")
    assert_clean_exit(pane, 0)


@pytest.mark.parametrize(
    ("name", "error"),
    [("bad.ipynb", b"not valid JSON"), ("evil\x1b]2;PWN\x07.ipynb", b"waiting for the file")],
)
def test_the_pane_omits_unsuitable_add_commands(
    path: Path, start: Callable[..., Pane], name: str, error: bytes
) -> None:
    notebook = path.with_name(name)
    if name == "bad.ipynb":
        notebook.write_text('{"cells": [')
    pane = start(notebook)
    frame = screen_with(pane, error)
    assert b"zoshyt add" not in frame
    assert b"\x1b]2;PWN" not in frame
    pane.send(b"q")
    assert_clean_exit(pane, 0)


@pytest.mark.parametrize("kind", ["missing", "empty", "watch"])
@pytest.mark.parametrize("columns", [32, 100])
def test_the_empty_pane_command_works_as_shown(
    path: Path, start: Callable[..., Pane], kind: str, columns: int
) -> None:
    folder = path.parent / "a folder"
    folder.mkdir()
    notebook = folder / "-reader's notes for the first notebook.ipynb"
    if kind == "empty":
        nbformat.write(nbformat.v4.new_notebook(), notebook)
    watch = kind == "watch"
    pane = start(folder if watch else notebook, WATCH if watch else OPEN)
    pane.output = b""
    pane.size(columns, 29)
    frame = screen_with(pane, b"\x1b[29;1H")
    assert b"another terminal" in frame
    shown = [
        line for line in re.sub(rb"\x1b\[[0-?]*[ -/]*[@-~]", b"\n", frame).splitlines() if line
    ]
    start_row = shown.index(b"Nothing here yet.") + 1
    end_row = next(i for i, line in enumerate(shown) if line.startswith(b"Run this"))
    example = b"\n".join(shown[start_row:end_row]).decode()
    result = subprocess.run(
        ["/bin/sh", "-c", example],
        cwd=folder,
        env={**os.environ, "PATH": os.pathsep.join([str(Path(ZOSHYT).parent), os.environ["PATH"]])},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    if watch:
        screen_with(pane, b"Hello from Zoshyt")
    else:
        (cell,) = store.load(notebook).cells
        assert cell.source == "print(1)"
        assert cell.execution_count is None
        screen_with(pane, b"print(1)")
    pane.send(b"q")
    assert_clean_exit(pane, 0)
