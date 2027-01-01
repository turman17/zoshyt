"""Tests of `run`, `show` and `stop` through the installed `zoshyt` program, on real kernels."""

import base64
import io
import json
import os
import re
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import nbformat
import pytest
from jupyter_client.channels import ZMQSocketChannel
from nbformat.v4 import new_code_cell, new_output

from zoshyt import cli, commands, feed, files, kernel, store
from zoshyt.selection import PlotMark, Publisher

ZOSHYT = str(Path(sys.executable).with_name("zoshyt"))
PLOT = "import matplotlib.pyplot as plt\nplt.plot([1, 2]);"


@pytest.fixture
def path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("JUPYTER_RUNTIME_DIR", str(tmp_path / "runtime"))
    (tmp_path / "tmp").mkdir()
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    notebook = tmp_path / "nb.ipynb"
    yield notebook
    kernel.stop(notebook)


def zoshyt(*args: str | Path, stdin: str = "") -> tuple[int, str, str]:
    argv = [ZOSHYT, *map(str, args)]
    done = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=60)
    return done.returncode, done.stdout, done.stderr


def with_output(path: Path, source: str, *outputs: dict) -> int:
    """Add a cell that has these outputs without running it."""
    number, cell_id = store.add_cell(path, source)
    store.set_outputs(path, cell_id, [new_output(**o) for o in outputs], 1, source=source)
    return number


def stream(text: str) -> dict:
    return {"output_type": "stream", "name": "stdout", "text": text}


def png(data: str) -> dict:
    return {"output_type": "display_data", "data": {"image/png": data, "text/plain": "<Figure>"}}


def wait_for_file(file: Path) -> None:
    deadline = time.monotonic() + 20
    while not file.exists():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)


def plot_paths(output: str) -> list[Path]:
    return [Path(p) for p in re.findall(r"^\[plot: (/.*\.png)\]$", output, re.MULTILINE)]


# run


def test_run_prints_text_and_shares_variables(path: Path) -> None:
    store.add_cell(path, "x = 41")
    store.add_cell(path, "print('hi')\nx + 1")
    assert zoshyt("run", path, "1") == (0, "(no output)\n", "")
    assert zoshyt("run", path, "2") == (0, "hi\n42\n", "")


def test_run_error_exits_nonzero_with_plain_traceback(path: Path) -> None:
    store.add_cell(path, "print('before')\n1 / 0")
    code, out, err = zoshyt("run", path, "1")
    assert code == 1
    assert out.startswith("before\n")
    assert "ZeroDivisionError: division by zero" in out
    assert "\x1b" not in out
    assert err == "zoshyt: cell 1 failed\n"


def test_add_run_prints_number_then_output(path: Path) -> None:
    assert zoshyt("add", path, "--run", stdin="print('hi')") == (0, "1\nhi\n", "")


def insert_above(path: Path, source: str) -> None:
    nb = store.load(path)
    nb.cells.insert(0, new_code_cell(source))
    nbformat.write(nb, path)


def test_add_run_runs_only_the_new_cell_if_another_gets_its_number(
    path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store.add_cell(path, "print('old')")
    add = store.add_cell

    def add_then_shift(*args: object, **kwargs: object) -> tuple[int, str]:
        added = add(*args, **kwargs)
        insert_above(path, "print('by the person')")
        return added

    monkeypatch.setattr(store, "add_cell", add_then_shift)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"print('new')\n1 / 0")))
    assert cli.main(["add", str(path), "--run"]) == 1
    printed = capsys.readouterr()
    assert printed.out.startswith("2\nnew\n")
    assert printed.err == "zoshyt: cell 3 failed\n"  # where it is now
    assert [len(c.outputs) for c in store.load(path).cells] == [0, 0, 2]


@pytest.mark.parametrize("added", [False, True])
@pytest.mark.parametrize("gone", [False, True])
def test_messages_after_a_run_have_the_number_of_then(
    path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    added: bool,
    gone: bool,
) -> None:
    show = f"display({{'image/png': {plot_data()!r}}}, raw=True)"
    _, cell_id = store.add_cell(path, f"{show}\n1 / 0")
    execute = kernel.execute

    def execute_then_shift(*args: object) -> kernel.Result:
        result = execute(*args)
        insert_above(path, "by the person")
        if gone:
            nb = store.load(path)
            del nb.cells[1]
            nbformat.write(nb, path)
        return result

    monkeypatch.setattr(kernel, "execute", execute_then_shift)
    if added:
        assert commands.run_added(path, cell_id) == 1
    else:
        assert commands.run(path, 1, if_id=cell_id) == 1
    number = 1 if gone else 2  # the last one that it had
    printed = capsys.readouterr()
    assert f"zoshyt show {path} {number}]" in printed.out
    assert printed.err == f"zoshyt: cell {number} failed\n"


def test_added_cell_that_was_deleted_is_not_run(path: Path) -> None:
    store.add_cell(path, "print('other')")
    with pytest.raises(store.NotebookError, match="the new cell is no longer in the notebook"):
        commands.run_added(path, "gone")
    assert not store.load(path).cells[0].outputs


def test_run_checks_the_id_first(path: Path) -> None:
    _, cell_id = store.add_cell(path, "print('mine')")
    insert_above(path, "print('by the person')")
    before = path.read_bytes()
    problem = f"zoshyt: {path}: cell 1 does not have the id {cell_id}; cell 2 does\n"
    assert zoshyt("run", path, "1", f"--if-id={cell_id}") == (1, "", problem)
    assert path.read_bytes() == before
    assert zoshyt("run", path, "2", f"--if-id={cell_id}") == (0, "mine\n", "")


def test_run_mentions_a_plot_and_show_exports_it(path: Path) -> None:
    store.add_cell(path, PLOT)
    code, out, _ = zoshyt("run", path, "1")
    assert code == 0
    # Matplotlib may first report that it builds its font cache.
    assert out.endswith(f"[1 plot; save as PNG: zoshyt show {path} 1]\n")
    code, out, _ = zoshyt("show", path, "1")
    assert code == 0
    [saved] = plot_paths(out)
    import matplotlib.image

    assert matplotlib.image.imread(saved).shape[2] == 4


def test_run_markdown_cell_says_there_is_nothing_to_run(path: Path) -> None:
    store.add_cell(path, "# Title", markdown=True)
    assert zoshyt("run", path, "1") == (0, "cell 1 is markdown; nothing to run\n", "")


def test_run_unknown_cell_is_a_clear_error(path: Path) -> None:
    store.add_cell(path, "1")
    code, out, err = zoshyt("run", path, "5")
    assert (code, out) == (1, "")
    assert "no cell 5" in err


def test_run_all_uses_a_fresh_kernel_and_numbers_cells(path: Path) -> None:
    store.add_cell(path, "# Title", markdown=True)
    store.add_cell(path, "print('old' in globals())")
    store.add_cell(path, "y = 1")
    store.add_cell(path, "print(y)")
    _, old = store.add_cell(path, "old = 1")
    kernel.run_cell(path, old)
    assert zoshyt("run", path, "--all") == (0, "[2]\nFalse\n[4]\n1\nran 4 cells\n", "")


def test_run_all_stops_at_the_first_failure(path: Path) -> None:
    for source in ("print(1)", "1 / 0", "print(3)"):
        store.add_cell(path, source)
    code, out, err = zoshyt("run", path, "--all")
    assert code == 1
    assert out.startswith("[1]\n1\n[2]\n")
    assert err == "zoshyt: cell 2 failed; later cells were not run\n"
    assert store.load(path).cells[2].outputs == []


@pytest.mark.parametrize("presses", [1, 2])
def test_ctrl_c_exits_nonzero_without_python_traceback(path: Path, presses: int) -> None:
    # The cell survives the first interrupt only in the two-press case.
    markers = [path.with_name("started"), path.with_name("ignored")][:presses]
    after = f"touch({str(markers[-1])!r}); time.sleep(60)" if presses == 2 else "raise"
    store.add_cell(
        path,
        "import time, pathlib\ndef touch(p): pathlib.Path(p).touch()\n"
        f"try: touch({str(markers[0])!r}); time.sleep(60)\nexcept KeyboardInterrupt: {after}",
    )
    argv = [ZOSHYT, "run", str(path), "--all"]
    process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    for marker in markers:
        wait_for_file(marker)
        process.send_signal(signal.SIGINT)
    out, err = process.communicate(timeout=20)
    assert process.returncode == 130
    assert "Traceback" not in err
    assert err.startswith("zoshyt: ") and "interrupted" in err
    assert ("KeyboardInterrupt" in out) == (presses == 1)


def test_ctrl_c_while_waiting_does_not_report_old_output(
    path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = {"output_type": "error", "ename": "OldError", "evalue": "", "traceback": ["OldError"]}
    number = with_output(path, "1", old)
    started = path.with_name("started")
    source = f"import pathlib, time\npathlib.Path({str(started)!r}).touch(); time.sleep(0.8)"
    _, busy = store.add_cell(path, source)
    holder = threading.Thread(target=kernel.run_cell, args=(path, busy))
    holder.start()
    wait_for_file(started)
    threading.Timer(0.2, os.kill, (os.getpid(), signal.SIGINT)).start()
    assert commands.run(path, number) == 130
    holder.join()
    assert capsys.readouterr() == ("", "zoshyt: interrupted; cell 1 was not run\n")


def test_run_prints_its_own_output_and_not_that_of_a_later_run(
    path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    number, cell_id = store.add_cell(path, "print('mine')")
    real = kernel.execute

    def then_somebody_else(*args: object) -> object:
        result = real(*args)
        later = [new_output(**stream("later\n"))]
        store.set_outputs(path, cell_id, later, 2, source="print('mine')")
        return result

    monkeypatch.setattr(kernel, "execute", then_somebody_else)
    assert commands.run(path, number) == 0
    assert capsys.readouterr() == ("mine\n", "")


def test_run_all_lets_no_other_run_in_between(path: Path) -> None:
    started = path.with_name("started")
    source = f"import pathlib, time\npathlib.Path({str(started)!r}).touch(); time.sleep(0.5)"
    store.add_cell(path, source)
    store.add_cell(path, "print('intruder' in globals())")
    argv = [ZOSHYT, "run", str(path), "--all"]
    process = subprocess.Popen(argv, stdout=subprocess.PIPE, text=True)
    wait_for_file(started)
    _, other = store.add_cell(path, "intruder = 1")
    assert kernel.run_cell(path, other) is True
    assert process.communicate(timeout=20)[0] == "[2]\nFalse\nran 2 cells\n"


def test_stop_ends_run_all(path: Path) -> None:
    started = path.with_name("started")
    source = f"import pathlib, time\npathlib.Path({str(started)!r}).touch(); time.sleep(60)"
    store.add_cell(path, source)
    store.add_cell(path, "print('later')")
    argv = [ZOSHYT, "run", str(path), "--all"]
    process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    wait_for_file(started)
    assert zoshyt("stop", path) == (0, "kernel stopped\n", "")
    out, err = process.communicate(timeout=20)
    assert process.returncode != 0
    assert "later cells were not run" in err
    assert "[2]" not in out


def test_ctrl_c_while_sending_counts_as_interrupted(
    path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    number, _ = store.add_cell(path, "import time; time.sleep(30)")
    real, sent = ZMQSocketChannel.send, []

    def interrupted(self: ZMQSocketChannel, message: dict) -> None:
        real(self, message)
        if message["header"]["msg_type"] == "execute_request" and not sent:
            sent.append(message)
            raise KeyboardInterrupt

    monkeypatch.setattr(ZMQSocketChannel, "send", interrupted)
    assert commands.run(path, number) == 130
    assert capsys.readouterr().err == "zoshyt: cell 1 was interrupted\n"


# show


def test_show_prints_cells_with_numbers_source_and_output(path: Path) -> None:
    store.add_cell(path, "# Title", markdown=True)
    with_output(path, "print('hi')", stream("hi\n"))
    store.add_cell(path, "x = 1")
    everything = (
        "[1] markdown\n# Title\n\n[2] code\nprint('hi')\n--- output\nhi\n\n[3] code\nx = 1\n"
    )
    assert zoshyt("show", path) == (0, everything, "")
    assert zoshyt("show", path, "3") == (0, "[3] code\nx = 1\n", "")


def test_show_prints_saved_ids_on_request(path: Path, pane: Publisher) -> None:
    first, second = (store.add_cell(path, source)[1] for source in ("a", "b"))
    every = f"[1] code · id {first}\na\n\n[2] code · id {second}\nb\n"
    assert zoshyt("show", path, "--with-id") == (0, every, "")
    one = (0, f"[2] code · id {second}\nb\n", "")
    assert zoshyt("show", path, "2", "--with-id") == one
    pane.set(second)
    assert zoshyt("show", path, "--selected", "--with-id") == one

    nb = store.load(path)
    nb.nbformat_minor = 4
    for cell in nb.cells:
        del cell["id"]
    nbformat.write(nb, path)
    assert zoshyt("show", path, "1", "--with-id") == (0, "[1] code · no saved id\na\n", "")


@pytest.fixture
def pane(path: Path) -> Iterator[Publisher]:
    publisher = Publisher(path)
    yield publisher
    publisher.close()


def test_show_selected_prints_the_cell_like_show_with_its_number(
    path: Path, pane: Publisher
) -> None:
    store.add_cell(path, "x = 1")
    number = with_output(path, "plot", stream("hi\n"), png(plot_data()))
    pane.set(store.load(path).cells[1].id)
    code, out, err = zoshyt("show", path, "--selected")
    assert (code, err) == (0, "")
    assert out.startswith("[2] code\nplot\n--- output\nhi\n[plot: /")
    assert out == zoshyt("show", path, str(number))[1]


def test_show_selected_follows_the_cell_when_others_go(path: Path, pane: Publisher) -> None:
    for source in ("a", "b", "c"):
        store.add_cell(path, source)
    nb = store.load(path)
    pane.set(nb.cells[2].id)
    del nb.cells[0]
    nbformat.write(nb, path)
    assert zoshyt("show", path, "--selected") == (0, "[2] code\nc\n", "")


def test_show_selected_after_the_cell_was_deleted_is_a_clear_error(
    path: Path, pane: Publisher
) -> None:
    store.add_cell(path, "a")
    pane.set("deleted")
    code, out, err = zoshyt("show", path, "--selected")
    assert (code, out) == (1, "")
    assert err == f"zoshyt: {path}: the selected cell is no longer in the notebook\n"


def test_show_selected_without_a_pane_is_a_clear_error(path: Path) -> None:
    store.add_cell(path, "a")
    code, out, err = zoshyt("show", path, "--selected")
    assert (code, out) == (1, "")
    assert err == f"zoshyt: {path}: not open in a pane\n"


def test_show_selected_of_a_missing_notebook_says_so(path: Path) -> None:
    assert zoshyt("show", path, "--selected") == (1, "", f"zoshyt: {path}: not found\n")


@pytest.fixture
def project(path: Path) -> Path:
    """A project folder; it needs the notebook fixture's own runtime directory."""
    folder = path.parent / "project"
    (folder / ".git").mkdir(parents=True)
    (folder / "sub").mkdir()
    return folder


@pytest.fixture
def watch(project: Path) -> Iterator[Publisher]:
    publisher = Publisher(feed.feed_path(feed.project_root(project)))
    yield publisher
    publisher.close()


def test_show_selected_prints_a_note(project: Path, watch: Publisher) -> None:
    note = feed.add_note(project, "# Idea\n\n\x1b[31mred\x1b[0m $x$\n")
    feed.add_note(project, "other")
    watch.set(note.id)
    for folder in (project, project / "sub"):
        assert zoshyt("show", folder, "--selected") == (0, "# Idea\n\nred $x$\n", "")


def test_show_selected_prints_the_absolute_path_of_a_file(project: Path, watch: Publisher) -> None:
    file = project / "sub" / "a  b.png"
    watch.set(feed.add_file(project, file, (1,)).id)
    assert zoshyt("show", project, "--selected") == (0, f"{file.resolve()}\n", "")
    outside = project.parent / "b.png"
    watch.set(feed.add_file(project, outside, (1,)).id)
    assert zoshyt("show", project, "--selected") == (0, f"{outside.resolve()}\n", "")


@pytest.mark.parametrize(
    "name",
    [
        *("a\rb.png", "a\nb.png", "a\tb.png", "\x1b[31mred.png", "a\x9bb.png"),
        *("a\u202egnp.md", "a\u200bb.png", os.fsdecode(b"caf\xe9.png")),
    ],
)
def test_show_selected_prints_an_unusual_path_as_json(
    project: Path, watch: Publisher, name: str
) -> None:
    watch.set(feed.add_file(project, project / name, (1,)).id)
    code, out, _ = zoshyt("show", project, "--selected")
    assert code == 0
    assert out.isascii() and out.count("\n") == 1 and out[:-1].isprintable()
    path = json.loads(out)
    assert os.fsencode(path) == os.fsencode(project.resolve() / name)


def test_show_selected_prints_a_readable_path_as_it_is(project: Path, watch: Publisher) -> None:
    file = project.resolve() / "зошит β é 📈.png"
    watch.set(feed.add_file(project, file, (1,)).id)
    assert zoshyt("show", project, "--selected") == (0, f"{file}\n", "")


def test_show_selected_says_that_a_path_cannot_be_followed(project: Path, watch: Publisher) -> None:
    for number in range(1500):
        (project / f"{number}.png").symlink_to(f"{number + 1}.png")
    feed.add_note(project, "a")
    line = {"v": 1, "id": "x", "time": 5.0, "file": "0.png", "stamp": [1]}
    with feed.feed_path(project).open("a") as f:
        f.write(json.dumps(line) + "\n")
    watch.set("x")
    message = "the path of the selected file cannot be followed"
    assert zoshyt("show", project, "--selected") == (1, "", f"zoshyt: {project}: {message}\n")


def test_post_allows_only_the_file_that_it_checked(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    checked, other = project.parent.resolve() / "a.png", project.parent.resolve() / "b.png"
    checked.write_text("a")
    other.write_text("other")
    link = project / "link.png"
    link.symlink_to(checked)
    real = files.stamp

    def stamp(path: Path) -> feed.Stamp | None:
        found = real(path)
        link.unlink()
        link.symlink_to(other)
        return found

    monkeypatch.setattr(files, "stamp", stamp)
    monkeypatch.chdir(project)
    assert cli.main(["post", "link.png"]) == 0
    (card,) = feed.load(project)
    assert (card.file, card.stamp) == (Path("link.png"), real(checked))
    assert feed.allowed(project, card) is None
    assert feed.allowed(project, replace(card, file=other)) is None
    assert feed.allowed(project, replace(card, file=checked)) == checked


def test_post_of_a_path_that_cannot_be_followed_is_a_short_error(project: Path) -> None:
    for number in range(1500):
        (project / f"{number}.png").symlink_to(f"{number + 1}.png")
    (project / "loop.png").symlink_to("loop.png")
    for name in ("0.png", "0.png/a.png", "loop.png", "a" * 300 + ".png"):
        result = zoshyt("post", project / name)
        assert result == (1, "", f"zoshyt: {project / name}: not found\n")


def test_show_selected_does_not_print_a_path_that_is_not_allowed(
    project: Path, watch: Publisher
) -> None:
    (project / "link.png").symlink_to(project.parent / "secret.png")
    feed.add_note(project, "a")
    line = {"v": 1, "id": "x", "time": 5.0, "file": "link.png", "stamp": [1]}
    with feed.feed_path(project).open("a") as f:
        f.write(json.dumps(line) + "\n")
    watch.set("x")
    message = "the selected file is outside the project; `zoshyt post` it to allow it"
    assert zoshyt("show", project, "--selected") == (1, "", f"zoshyt: {project}: {message}\n")


def test_show_selected_prints_a_count(project: Path, watch: Publisher) -> None:
    watch.set(feed.add_count(project, 34).id)
    assert zoshyt("show", project, "--selected") == (0, "34 files changed\n", "")


def run_of(command: str = "pytest -q", **changes: object) -> feed.Run:
    values = {
        "folder": ".",
        "code": 1,
        "seconds": 45.2,
        "interrupted": False,
        "passed": 1346,
        "failed": 2,
        "names": ("tests/test_a.py::test_x", "test_β"),
        "more": 0,
        "excerpt": "\x1b[31mE  assert 1 == 2\x1b[0m\r\nend\n",
        "missing": 0,
    }
    return feed.Run(command, **{**values, **changes})


def show_run(project: Path, watch: Publisher, run: feed.Run) -> list[str]:
    """Return the lines that are printed for a run, without the last one, the output's path."""
    card = feed.add_run(project, run, b"all")
    watch.set(card.id)
    code, out, err = zoshyt("show", project, "--selected")
    assert (code, err) == (0, "")
    assert not set("\x1b\r\x07") & set(out)
    [saved] = project.resolve().glob(f".zoshyt/{card.id}-*.out")
    *lines, last = out.splitlines()
    assert last.startswith(f"[whole output: {saved}")
    return [*lines, last.removeprefix(f"[whole output: {saved}")]


def test_show_selected_prints_a_failed_run(project: Path, watch: Publisher) -> None:
    assert show_run(project, watch, run_of(more=3)) == [
        "pytest -q",
        "✗ failed · 2 of 1,348 tests · 45 s",
        "- tests/test_a.py::test_x",
        "- test_β",
        "- … 3 more",
        "--- output",
        "E  assert 1 == 2",
        "end",
        "]",
    ]


def test_show_selected_prints_a_passed_run(project: Path, watch: Publisher) -> None:
    run = run_of(folder="sub", code=0, passed=1348, failed=0, names=(), excerpt="")
    lines = ["pytest -q  (in sub)", "✓ passed · 1,348 tests · 45 s", "]"]
    assert show_run(project, watch, run) == lines


@pytest.mark.parametrize(
    ("changes", "line"),
    [
        ({"passed": None, "failed": None}, "✗ failed · 45 s"),
        ({"passed": None, "failed": 1}, "✗ failed · 1 test failed · 45 s"),
        ({"failed": None}, "✗ failed · 1,346 tests passed · 45 s"),
        ({"code": 101}, "✗ failed · 2 of 1,348 tests · exit 101 · 45 s"),
        ({"passed": 0, "failed": 1}, "✗ failed · 1 of 1 test · 45 s"),
        ({"code": 0, "passed": 1, "failed": 0, "seconds": 0.04}, "✓ passed · 1 test · 0.1 s"),
        ({"code": 0, "passed": 0, "failed": 0, "seconds": 9.96}, "✓ passed · 0 tests · 10 s"),
        ({"code": 0, "passed": 5, "failed": None}, "✓ passed · 5 tests · 45 s"),
        ({"code": 0, "passed": None, "failed": 0}, "✓ passed · 45 s"),
        ({"interrupted": True, "code": 130}, "interrupted · 45 s"),
        ({"interrupted": True, "code": 0}, "interrupted · 45 s"),
        ({"seconds": 9.94}, "✗ failed · 2 of 1,348 tests · 9.9 s"),
        ({"seconds": 59.7}, "✗ failed · 2 of 1,348 tests · 1 min 0 s"),
        ({"seconds": 3725}, "✗ failed · 2 of 1,348 tests · 1 h 2 min"),
    ],
)
def test_the_result_of_a_run_is_one_line(
    project: Path, watch: Publisher, changes: dict[str, object], line: str
) -> None:
    run = run_of(**changes)
    assert show_run(project, watch, run)[1] == line


def test_show_selected_prints_no_failures_of_an_interrupted_run(
    project: Path, watch: Publisher
) -> None:
    lines = show_run(project, watch, run_of(interrupted=True, code=130, more=3))
    assert lines == ["pytest -q", "interrupted · 45 s", "]"]  # like the card


def test_show_selected_says_how_much_of_the_output_is_missing(
    project: Path, watch: Publisher
) -> None:
    last = show_run(project, watch, run_of(missing=1234567))[-1]
    assert last == "; 1,234,567 bytes in the middle were not kept]"


def test_show_selected_cleans_the_text_of_a_run(project: Path, watch: Publisher) -> None:
    run = run_of("a\x1b[31m b\x07 '1\n2'", names=("x\ny \x1b[1mz \udce9",), excerpt="\n")
    lines = show_run(project, watch, run)
    assert lines[:2] == ["a b '1", "2'"]
    assert lines[3:] == ["- x y z \\udce9", "]"]


def test_show_selected_prints_a_run_without_its_output(project: Path, watch: Publisher) -> None:
    card = feed.add_run(project, run_of(), b"all")
    watch.set(card.id)
    [saved] = project.glob(".zoshyt/*.out")
    saved.unlink()
    saved.symlink_to("/etc/hosts")
    code, out, _ = zoshyt("show", project, "--selected")
    assert code == 0
    assert out.endswith("end\n[the whole output is no longer there]\n")


def test_show_selected_survives_a_note_that_is_not_unicode(project: Path, watch: Publisher) -> None:
    watch.set(feed.add_note(project, "a \ud800").id)
    assert zoshyt("show", project, "--selected") == (0, "a \\ud800\n", "")


def test_show_selected_without_a_watch_pane_is_a_clear_error(project: Path) -> None:
    feed.add_note(project, "a")
    message = f"zoshyt: {project}: no card is selected; is `zoshyt watch` open and not empty?\n"
    assert zoshyt("show", project, "--selected") == (1, "", message)


def test_show_selected_after_the_card_went_is_a_clear_error(
    project: Path, watch: Publisher
) -> None:
    watch.set("gone")
    message = f"zoshyt: {project}: the selected card is no longer in the feed\n"
    assert zoshyt("show", project, "--selected") == (1, "", message)


def test_show_selected_reports_a_feed_that_cannot_be_used(project: Path, watch: Publisher) -> None:
    (project / ".zoshyt").write_text("not a folder")
    watch.set("a")
    code, out, err = zoshyt("show", project, "--selected")
    assert (code, out) == (1, "")
    assert err == f"zoshyt: {project.resolve()}/.zoshyt: not a folder\n"


@pytest.mark.parametrize("number", [[], ["3"]])
def test_show_of_a_folder_needs_selected(project: Path, number: list[str]) -> None:
    message = f"zoshyt: {project}: a folder; only `show FOLDER --selected` works\n"
    assert zoshyt("show", project, *number) == (1, "", message)


STYLER = "<pandas.io.formats.style.Styler at 0x1>"
STYLED = (
    "<style>#T { color: red }</style><table><caption>Spend\x1b[2J</caption><thead>"
    "<tr><th>&nbsp;</th><th>spend</th><th>on</th></tr></thead><tbody>"
    "<tr><th>JK  \x1b[31mBOOST\x1b[0m</th><td>$6,291</td><td>yes</td></tr>"
    "<tr><th>日本</th><td>$42</td><td></td></tr></tbody></table>"
)
STYLED_TEXT = "Spend\n          spend   on\nJK BOOST  $6,291  yes\n日本      $42\n"


def html(html: str, **plain: str) -> dict:
    data = {"text/html": html} | {f"text/{kind}": text for kind, text in plain.items()}
    return {"output_type": "display_data", "data": data}


@pytest.mark.parametrize("text", [{"plain": STYLER}, {}], ids=["repr", "missing"])
def test_show_prints_a_styled_table_as_text(path: Path, text: dict[str, str]) -> None:
    with_output(path, "table", html(STYLED, **text))
    assert zoshyt("show", path) == (0, f"[1] code\ntable\n--- output\n{STYLED_TEXT}", "")


@pytest.mark.parametrize(
    ("count", "note"), [(60, []), (61, ["… 1 more row"]), (100, ["… 40 more rows"])]
)
def test_show_prints_both_ends_of_a_long_styled_table(
    path: Path, count: int, note: list[str]
) -> None:
    names = [f"name {i}" for i in range(count)]
    rows = "".join(f"<tr><td>{name}</td></tr>" for name in names)
    head = "<thead><tr><th>head</th></tr></thead>"
    with_output(path, "table", html(f"<table>{head}{rows}</table>", plain=STYLER))
    shown = zoshyt("show", path)[1].splitlines()[3:]
    assert shown == ["head", *names[:30], *note, *names[-30:]]


def test_show_does_not_pad_a_column_to_a_very_long_cell(path: Path) -> None:
    long = "x" * 5000
    rows = "".join(f"<tr><td>{name}</td><td>1</td></tr>" for name in ("a", "b" * 100, long))
    with_output(path, "table", html(f"<table>{rows}</table>", plain=STYLER))
    shown = zoshyt("show", path)[1].splitlines()[3:]
    assert shown == [f"a{' ' * 99}  1", f"{'b' * 100}  1", f"{long}  1"]


def test_show_prints_the_text_beside_a_table(path: Path) -> None:
    beside = f"<p>only\npartial\x1b[2J data</p>{STYLED}<p>100 rows × 3 columns</p>"
    with_output(path, "table", html(beside, plain=STYLER))
    shown = zoshyt("show", path)[1].split("--- output\n")[1]
    assert shown == f"only partial data\n{STYLED_TEXT}100 rows × 3 columns\n"


@pytest.mark.parametrize(
    ("output", "shown"),
    [
        (html(STYLED, plain="   a\n0  1"), "   a\n0  1"),
        (html("<b>bold</b>", plain="<Thing at 0x1>"), "<Thing at 0x1>"),
        (html("<b>bold</b>"), "[output without text: text/html]"),
        (html("<table><tr><td><![note]</td></tr></table>", plain=STYLER), STYLER),
    ],
    ids=["data frame", "no table", "no table or text", "broken"],
)
def test_show_prints_other_html_as_its_text(path: Path, output: dict, shown: str) -> None:
    with_output(path, "x", output)
    assert zoshyt("show", path)[1] == f"[1] code\nx\n--- output\n{shown}\n"


def test_run_prints_a_styled_table_as_text(path: Path) -> None:
    source = "from IPython.display import display\n"
    source += f"display({{'text/html': {STYLED!r}, 'text/plain': {STYLER!r}}}, raw=True)"
    store.add_cell(path, source)
    assert zoshyt("run", path, "1") == (0, STYLED_TEXT, "")


def test_show_plots_have_stable_private_files_and_old_ones_go(path: Path) -> None:
    good = plot_data()
    number, cell_id = store.add_cell(path, "plots")
    two = [new_output(**png(good)), new_output(**png(good))]
    store.set_outputs(path, cell_id, two, 1, source="plots")
    first = plot_paths(zoshyt("show", path)[1])
    assert len(first) == 2
    assert plot_paths(zoshyt("show", path, str(number))[1]) == first
    folder = first[0].parent
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert stat.S_IMODE(folder.parent.stat().st_mode) == 0o700
    store.set_outputs(path, cell_id, two[:1], 1, source="plots")
    zoshyt("show", path)
    assert list(folder.iterdir()) == first[:1]


def test_show_one_cell_keeps_the_plots_of_others(path: Path) -> None:
    for _ in range(11):
        with_output(path, "plot", png(plot_data()))
    paths = plot_paths(zoshyt("show", path)[1])
    assert len(set(paths)) == 11
    zoshyt("show", path, "1")
    assert all(p.exists() for p in paths)


@pytest.mark.parametrize("data", ["not base64!", "aGVsbG8=", "é", "truncated"])
def test_show_reports_invalid_png_and_goes_on(path: Path, data: str) -> None:
    bad = plot_data()[:40] if data == "truncated" else data
    with_output(path, "plot", png(bad), stream("after\n"))
    code, out, err = zoshyt("show", path)
    assert (code, err) == (0, "")
    assert out.endswith("[plot: invalid PNG data, not saved]\nafter\n")
    assert plot_paths(out) == []


def test_show_refuses_a_plot_folder_that_others_can_write(path: Path, tmp_path: Path) -> None:
    folder = tmp_path / "tmp" / f"zoshyt-{os.getuid()}"
    folder.mkdir()
    folder.chmod(0o777)
    with_output(path, "plot", png(plot_data()))
    code, _, err = zoshyt("show", path)
    assert code == 1
    assert str(folder) in err


def test_show_deletes_nothing_through_a_planted_link(path: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    (other / store.runtime_path(path, "").name).mkdir(parents=True)
    precious = other / store.runtime_path(path, "").name / "1-1.png"
    precious.touch()
    (tmp_path / "tmp" / f"zoshyt-{os.getuid()}").symlink_to(other)
    store.add_cell(path, "1")
    assert zoshyt("show", path)[0] == 0
    assert precious.exists()


def test_show_does_not_load_jupyter_client_or_rich(path: Path) -> None:
    with_output(path, "1", html(STYLED, plain=STYLER))
    code = (
        "import sys; from zoshyt.cli import main; main(sys.argv[1:]);"
        "sys.exit(any(m in sys.modules for m in ('jupyter_client', 'rich')))"
    )
    argv = [sys.executable, "-c", code, "show", str(path)]
    assert subprocess.run(argv, capture_output=True).returncode == 0


def plot_data() -> str:
    """Return a valid 1x1 PNG in base64."""
    return (
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJ"
        "RU5ErkJggg=="
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("\x1b[31mred\x1b[0m", "red"),
        ("\x1b]8;;http://x\x07link\x1b]8;;\x1b\\", "link"),
        ("\x1b(Bplain\x1b7\x07\x00", "plain"),
        ("10%\r50%\r100%\ndone", "100%\ndone"),
        ("10%\r100%\r", "100%"),
        ("10%\r\x1b[K100%", "100%"),
        ("windows\r\nlines\r\n", "windows\nlines\n"),
        ("tab\tand зошит", "tab\tand зошит"),
    ],
)
def test_plain_text(raw: str, expected: str) -> None:
    assert commands.plain(raw) == expected


# stop


def test_stop_ends_the_kernel(path: Path) -> None:
    _, cell_id = store.add_cell(path, "x = 1")
    kernel.run_cell(path, cell_id)
    assert zoshyt("stop", path) == (0, "kernel stopped\n", "")
    assert kernel.interrupt(path) is False
    assert zoshyt("stop", path) == (0, "no kernel was running\n", "")


@pytest.mark.parametrize(
    ("name", "shown"),
    [("my plots.ipynb", "'{folder}/my plots.ipynb'"), ("a\x1b[31mb.ipynb", "'{folder}/ab.ipynb'")],
)
def test_the_plot_hint_is_a_clean_command(path: Path, name: str, shown: str) -> None:
    outputs = [new_output(**png("x"))]
    [line] = commands._run_lines(path.with_name(name), 2, outputs)
    command = f"zoshyt show {shown.format(folder=path.parent)} 2"
    assert line == f"[1 plot; save as PNG: {command}]"


def test_show_prints_the_explanation_on_its_own_line_before_the_code(path: Path) -> None:
    store.add_cell(path, "x = 1\ny = 2", about="Sets\x1b[31m two\n\u202evalues.\x07")
    store.add_cell(path, "z = 3")
    shown = "[1] code\nabout: Sets two values.\nx = 1\ny = 2\n\n[2] code\nz = 3\n"
    assert zoshyt("show", path) == (0, shown, "")


def test_show_leaves_out_an_explanation_of_older_code_or_of_text(path: Path) -> None:
    store.add_cell(path, "x = 1", about="Sets x.")
    store.edit_cell(path, 1, "x = 2")
    store.add_cell(path, "# Title", markdown=True, about="A title.")
    assert zoshyt("show", path) == (0, "[1] code\nx = 2\n\n[2] markdown\n# Title\n", "")


# The zoomed plot in `show --selected`

ONE = base64.b64decode(plot_data())
RED, GREEN, BLUE = ONE + b"red", ONE + b"green", ONE + b"blue"  # readers stop at the PNG's end
CUT = ONE[:30]  # the pane shows it, as it has a size, and `show` does not save it
NO_SIZE = ONE[:16] + bytes(8) + ONE[24:]  # the other way round


def zoomed(path: Path, pane: Publisher, *outputs: bytes | dict, zoom: PlotMark) -> str:
    """Return what `show --selected` prints for a cell with these PNGs and other outputs."""
    shown = [png(base64.b64encode(o).decode()) if isinstance(o, bytes) else o for o in outputs]
    number = with_output(path, "plots", *shown)
    pane.set(store.load(path).cells[number - 1].id, zoom)
    code, out, err = zoshyt("show", path, "--selected")
    assert (code, err) == (0, "")
    # Apart from the mark, it is what `show` prints.
    assert out.replace("[selected plot: ", "[plot: ") == zoshyt("show", path, str(number))[1]
    return out


def marked(output: str) -> list[Path]:
    return [Path(p) for p in re.findall(r"^\[selected plot: (/.*\.png)\]$", output, re.MULTILINE)]


def test_show_selected_marks_the_zoomed_plot(path: Path, pane: Publisher) -> None:
    outputs = [stream("a\n"), RED, stream("b\n"), stream("c\n"), GREEN, BLUE]
    out = zoomed(path, pane, *outputs, zoom=PlotMark.of(GREEN, 2, 3))
    [file] = marked(out)
    assert file.name == "1-2.png"
    assert file.read_bytes() == GREEN
    assert len(plot_paths(out)) == 2


def test_show_selected_marks_one_of_equal_plots(path: Path, pane: Publisher) -> None:
    out = zoomed(path, pane, RED, RED, RED, zoom=PlotMark.of(RED, 2, 3))
    assert [file.name for file in marked(out)] == ["1-2.png"]


@pytest.mark.parametrize(
    "outputs",
    [
        [GREEN, RED, BLUE],  # moved
        [RED, BLUE, BLUE],  # changed
        [RED, GREEN],  # others came or went
        [RED, GREEN, BLUE, BLUE],
        [RED],
        [],
    ],
)
def test_show_selected_marks_nothing_if_the_plots_changed(
    path: Path, pane: Publisher, outputs: list[bytes]
) -> None:
    assert marked(zoomed(path, pane, *outputs, zoom=PlotMark.of(GREEN, 2, 3))) == []


def test_show_selected_does_not_count_what_is_no_plot_anywhere(path: Path, pane: Publisher) -> None:
    out = zoomed(path, pane, b"hello", RED, GREEN, zoom=PlotMark.of(GREEN, 2, 2))
    assert [file.read_bytes() for file in marked(out)] == [GREEN]


@pytest.mark.parametrize(
    "outputs",
    [[CUT, RED, RED, NO_SIZE], [CUT, RED, RED], [RED, RED, NO_SIZE]],
)
def test_show_selected_marks_nothing_if_the_pane_counts_other_plots(
    path: Path, pane: Publisher, outputs: list[bytes]
) -> None:
    """With the first, both count three, but the second of them is not the same one."""
    count = sum(png != NO_SIZE for png in outputs)
    assert marked(zoomed(path, pane, *outputs, zoom=PlotMark.of(RED, 2, count))) == []


def test_show_warns_above_results_that_a_failed_batch_skipped(path: Path, pane: Publisher) -> None:
    for source in ("print(1)", "print(2)", "print(3)"):
        store.add_cell(path, source)
    assert zoshyt("run", path, "--all")[0] == 0
    store.edit_cell(path, 2, "1 / 0")
    assert zoshyt("run", path, "--all")[0] == 1
    pane.set(store.load(path).cells[2].id)
    skipped = "[3] code\nprint(3)\n--- output\nEarlier output · run stopped at cell 2\n3\n"
    everything = zoshyt("show", path)[1]
    assert everything.endswith(f"\n\n{skipped}")
    assert everything.count("Earlier output") == 1
    assert zoshyt("show", path, "3")[1] == skipped
    assert zoshyt("show", path, "--selected")[1] == skipped

    zoshyt("run", path, "3")
    assert "Earlier output" not in zoshyt("show", path)[1]


@pytest.mark.parametrize("output", [{"output_type": "display_data", "data": {}}, stream("")])
def test_show_does_not_warn_if_the_skipped_output_is_empty(path: Path, output: dict) -> None:
    store.add_cell(path, "1 / 0")
    with_output(path, "x", output)
    store.mark_skipped(path, store.load(path), 1)
    assert store.skip_note(store.load(path).cells[1])
    assert "Earlier output" not in zoshyt("show", path)[1]
