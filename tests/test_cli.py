import os
import pty
import subprocess
import sys
import types
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from zoshyt import cli, feed, files, store

FAKES = """
import subprocess, sys, types
runs, results = types.ModuleType("zoshyt.runs"), types.ModuleType("zoshyt.results")
def run(command):
    done = subprocess.run(command, stdout=subprocess.PIPE)
    sys.stdout.buffer.write(done.stdout)
    sys.stdout.flush()
    values = dict(code=done.returncode, seconds=1.5, interrupted=False, output=done.stdout)
    return types.SimpleNamespace(**values, missing=0)
def read(output, code):
    values = dict(passed=None, failed=None, names=(), more=0, excerpt="")
    return types.SimpleNamespace(**values)
runs.run, results.read = run, read
sys.modules |= {"zoshyt.runs": runs, "zoshyt.results": results}
"""

ENV = {**os.environ, "PYTHONUTF8": "1"}


@pytest.fixture(autouse=True)
def runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(ENV, "JUPYTER_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("JUPYTER_RUNTIME_DIR", str(tmp_path / "runtime"))


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "nb.ipynb"


def zoshyt(
    *args: str | Path, stdin: bytes = b"", cwd: Path | None = None
) -> subprocess.CompletedProcess[bytes]:
    code = "import sys; from zoshyt.cli import main; sys.exit(main())"
    argv = [sys.executable, "-c", code, *map(str, args)]
    return subprocess.run(argv, input=stdin, capture_output=True, env=ENV, timeout=60, cwd=cwd)


def fake_module(monkeypatch: pytest.MonkeyPatch, name: str, **functions: object) -> None:
    module = types.ModuleType(name)
    vars(module).update(functions)
    monkeypatch.setitem(sys.modules, name, module)


def test_add_prints_cell_number_and_keeps_source(path: Path) -> None:
    assert zoshyt("add", path, stdin=b"x = 1\n").stdout == b"1\n"
    result = zoshyt("add", path, "--markdown", stdin="# Зошит\n".encode())
    assert (result.returncode, result.stdout) == (0, b"2\n")
    cells = store.load(path).cells
    assert [(c.cell_type, c.source) for c in cells] == [("code", "x = 1"), ("markdown", "# Зошит")]


def test_edit_replaces_source(path: Path) -> None:
    store.add_cell(path, "old")
    assert zoshyt("edit", path, "1", stdin=b"new\n").returncode == 0
    assert store.load(path).cells[0].source == "new"


def test_store_error_is_one_line_without_traceback(path: Path) -> None:
    path.write_text('{"cells": [')
    result = zoshyt("add", path, stdin=b"x")
    assert result.returncode == 1
    assert result.stderr.startswith(b"zoshyt: ")
    assert b"Traceback" not in result.stderr


def test_missing_folder_is_a_clear_error(tmp_path: Path) -> None:
    result = zoshyt("add", tmp_path / "nope" / "nb.ipynb", stdin=b"x")
    assert result.returncode == 1
    assert b"Traceback" not in result.stderr


def test_stdin_that_is_not_utf8_is_a_clear_error(path: Path) -> None:
    result = zoshyt("add", path, stdin=b"\xff")
    assert result.returncode == 1
    assert b"UTF-8" in result.stderr
    assert not path.exists()


@pytest.mark.parametrize(
    "args",
    [
        ["run"],
        ["run", "2", "--all"],
        ["edit", "0"],
        ["add", "--markdown", "--run"],
        ["show", "2", "--selected"],
        ["show", "--selected", "2"],
    ],
)
def test_bad_arguments_exit_2(path: Path, args: list[str]) -> None:
    assert zoshyt(args[0], path, *args[1:]).returncode == 2


@pytest.mark.parametrize(
    ("module", "args"),
    [
        ("zoshyt.commands", ["run", "1"]),
        ("zoshyt.commands", ["show"]),
        ("zoshyt.commands", ["stop"]),
        ("zoshyt.commands", ["add", "--run"]),
        ("zoshyt.viewer.app", ["open"]),
    ],
)
def test_missing_module_gives_clear_message_and_changes_nothing(
    path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    module: str,
    args: list[str],
) -> None:
    monkeypatch.setitem(sys.modules, module, None)
    assert cli.main([args[0], str(path), *args[1:]]) == 1
    assert "not available" in capsys.readouterr().err
    assert not path.exists()


def test_commands_receive_parsed_arguments_and_set_exit_code(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple] = []

    def record(*args: object, **kwargs: object) -> int:
        calls.append(args)
        return 7

    fake_module(monkeypatch, "zoshyt.commands", run=record, show=record, stop=record)
    fake_module(monkeypatch, "zoshyt.viewer", __path__=[])
    fake_module(monkeypatch, "zoshyt.viewer.app", open=record)
    for args in (["run", "2"], ["run", "--all"], ["show"], ["show", "3"], ["stop"], ["open"]):
        assert cli.main([args[0], str(path), *args[1:]]) == 7
    assert calls == [(path, 2), (path, None), (path, None), (path, 3), (path,), (path,)]


@pytest.mark.parametrize(("flags", "ai"), [([], True), (["--no-ai"], False)])
def test_open_passes_on_whether_the_ai_may_be_asked(
    path: Path, monkeypatch: pytest.MonkeyPatch, flags: list[str], ai: bool
) -> None:
    calls: list[tuple[Path, bool]] = []

    def record(file: Path, *, ai: bool) -> int:
        calls.append((file, ai))
        return 7

    fake_module(monkeypatch, "zoshyt.viewer", __path__=[])
    fake_module(monkeypatch, "zoshyt.viewer.app", open=record)
    assert cli.main(["open", str(path), *flags]) == 7
    assert calls == [(path, ai)]


def test_show_selected_has_its_own_command(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Path] = []
    fake_module(monkeypatch, "zoshyt.commands", show_selected=lambda p: calls.append(p) or 7)
    assert cli.main(["show", str(path), "--selected"]) == 7
    assert calls == [path]


def test_add_run_prints_number_then_runs_it(path: Path) -> None:
    code = (
        "import sys, types; m = types.ModuleType('zoshyt.commands');"
        "m.run = lambda p, n: print('ran', n) or 5; sys.modules['zoshyt.commands'] = m;"
        "from zoshyt.cli import main; sys.exit(main())"
    )
    argv = [sys.executable, "-c", code, "add", str(path), "--run"]
    result = subprocess.run(argv, input=b"x", capture_output=True, env=ENV, timeout=60)
    assert (result.returncode, result.stdout) == (5, b"1\nran 1\n")


@pytest.mark.parametrize("args", [["add"], ["add", "--run"], ["edit", "1"]])
def test_ctrl_c_while_reading_stdin_exits_130_without_traceback(
    path: Path, args: list[str]
) -> None:
    code = (
        "import os, signal, sys, threading; from zoshyt.cli import main;"
        "threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGINT)).start(); sys.exit(main())"
    )
    argv = [sys.executable, "-c", code, args[0], str(path), *args[1:]]
    pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
    with subprocess.Popen(argv, env=ENV, **pipes) as process:
        process.wait(timeout=20)
        assert (process.returncode, process.stdout.read()) == (130, b"")
        assert process.stderr.read() == b"zoshyt: interrupted\n"
    assert not path.exists()


def test_cli_import_stays_light() -> None:
    code = (
        "import sys, zoshyt.cli; "
        "print([m for m in ('nbformat', 'jupyter_client', 'rich') if m in sys.modules])"
    )
    assert subprocess.check_output([sys.executable, "-c", code], env=ENV) == b"[]\n"


@pytest.mark.parametrize("args", [["show"], ["edit", "1"], ["run", "1"], ["show", "1", "FILE"]])
def test_errors_do_not_pass_on_terminal_codes(tmp_path: Path, args: list[str]) -> None:
    file = tmp_path / "a\x1b[31mb\x1b]0;title\x07\x9b1mc.ipynb"
    # The last case is an unknown argument, which argparse reports.
    result = zoshyt(args[0], file, *(str(file) if a == "FILE" else a for a in args[1:]))
    assert result.returncode in (1, 2)
    assert "abc.ipynb" in result.stderr.decode()
    assert not any(code in result.stderr.decode() for code in "\x1b\x07\x9b")


@pytest.mark.parametrize("about", ["Sets x.", "Ставить x.\nThen more."])
def test_add_and_edit_save_the_explanation(path: Path, about: str) -> None:
    assert zoshyt("add", path, "--about", about, stdin=b"x = 1\n").stdout == b"1\n"
    [cell] = store.load(path).cells
    assert (cell.source, store.about(cell)) == ("x = 1", about)
    assert zoshyt("edit", path, "1", "--about", "Sets y.", stdin=b"y = 2\n").returncode == 0
    [cell] = store.load(path).cells
    assert (cell.source, store.about(cell)) == ("y = 2", "Sets y.")


@pytest.mark.parametrize(
    "args",
    [
        ["add", "--markdown", "--about", "text"],
        ["add", "--about", ""],
        ["add", "--about", " \n\t"],
        ["edit", "1", "--about", " "],
        ["add", "--about", b"\xff"],
    ],
)
def test_bad_explanations_exit_2_and_change_nothing(path: Path, args: list[str | bytes]) -> None:
    store.add_cell(path, "x = 1")
    before = path.read_bytes()
    result = zoshyt(args[0], path, *map(os.fsdecode, args[1:]), stdin=b"y")
    assert result.returncode == 2
    assert b"Traceback" not in result.stderr
    assert path.read_bytes() == before


def test_edit_refuses_to_explain_a_markdown_cell(path: Path) -> None:
    store.add_cell(path, "# Title", markdown=True)
    before = path.read_bytes()
    result = zoshyt("edit", path, "1", "--about", "A title.", stdin=b"# New")
    assert result.returncode == 1
    assert result.stderr == f"zoshyt: {path}: cell 1 is markdown; --about is for code\n".encode()
    assert path.read_bytes() == before


# post


@pytest.fixture
def project(tmp_path: Path) -> Path:
    folder = tmp_path / "project"
    (folder / ".git").mkdir(parents=True)
    (folder / "sub").mkdir()
    return folder


def test_post_adds_a_note_to_the_project_and_prints_nothing(project: Path) -> None:
    result = zoshyt("post", stdin="Try $x^2$: зошит\n".encode(), cwd=project / "sub")
    assert (result.returncode, result.stdout, result.stderr) == (0, b"", b"")
    assert [card.note for card in feed.load(project)] == ["Try $x^2$: зошит"]


def test_post_adds_files_in_order_also_from_elsewhere(project: Path, tmp_path: Path) -> None:
    inside, outside = project / "sub" / "a.png", tmp_path / "b.MD"
    for file in (inside, outside):
        file.write_text("x")
    result = zoshyt("post", "a.png", "../../b.MD", cwd=project / "sub")
    assert (result.returncode, result.stdout, result.stderr) == (0, b"", b"")
    cards = feed.load(project)
    assert [card.file for card in cards] == [Path("sub/a.png"), outside.resolve()]
    assert [card.stamp for card in cards] == [files.stamp(inside), files.stamp(outside)]


def test_post_follows_a_link_before_going_up(project: Path, tmp_path: Path) -> None:
    (tmp_path / "far" / "deep").mkdir(parents=True)
    (tmp_path / "far" / "a.png").write_text("x")
    (project / "link").symlink_to(tmp_path / "far" / "deep")
    assert zoshyt("post", "link/../a.png", cwd=project).returncode == 0
    [card] = feed.load(project)
    assert card.file == (tmp_path / "far" / "a.png").resolve()


def test_posting_an_unchanged_file_again_moves_it_to_the_end(project: Path) -> None:
    (project / "a.png").write_text("x")
    zoshyt("post", "a.png", cwd=project)
    zoshyt("post", stdin=b"note", cwd=project)
    zoshyt("post", "a.png", cwd=project)
    assert [card.file for card in feed.load(project)] == [None, Path("a.png")]


@pytest.mark.parametrize(
    ("name", "problem"),
    [
        ("none.png", "not found"),
        ("text.txt", "not an image or a Markdown file"),
        ("folder.png", "not a file"),
    ],
)
def test_post_checks_every_file_before_adding_the_first(
    project: Path, name: str, problem: str
) -> None:
    (project / "a.png").write_text("x")
    (project / "text.txt").write_text("x")
    (project / "folder.png").mkdir()
    result = zoshyt("post", "a.png", name, cwd=project)
    assert (result.returncode, result.stdout) == (1, b"")
    assert result.stderr.decode() == f"zoshyt: {name}: {problem}\n"
    assert feed.load(project) == []


@pytest.mark.parametrize(
    ("stdin", "problem"), [(b" \n", b"the note is empty"), (b"\xff", b"note on stdin is not UTF-8")]
)
def test_post_refuses_a_note_without_text(project: Path, stdin: bytes, problem: bytes) -> None:
    result = zoshyt("post", stdin=stdin, cwd=project)
    assert (result.returncode, result.stdout) == (1, b"")
    assert problem in result.stderr
    assert not (project / ".zoshyt").exists()


def test_post_in_a_terminal_says_what_to_do_instead_of_waiting(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(project)
    ours, theirs = pty.openpty()
    with open(ours, "rb", 0), open(theirs) as terminal:
        monkeypatch.setattr(sys, "stdin", terminal)
        assert cli.main(["post"]) == 1
    assert "zoshyt post FILE" in capsys.readouterr().err


@pytest.mark.parametrize("args", ["['post', 'a.png']", "['post', 'none.png']"])
def test_post_does_not_load_jupyter(project: Path, args: str) -> None:
    (project / "a.png").write_text("x")
    code = (
        f"import sys; from zoshyt.cli import main; main({args}); "
        "print([m for m in ('nbformat', 'jupyter_core', 'jupyter_client', 'rich', 'PIL')"
        " if m in sys.modules])"
    )
    argv = [sys.executable, "-c", code]
    done = subprocess.run(argv, capture_output=True, env=ENV, cwd=project, timeout=60)
    assert done.stdout == b"[]\n"


# watch


@pytest.mark.parametrize("given", [True, False])
def test_watch_opens_the_folder(
    project: Path, monkeypatch: pytest.MonkeyPatch, given: bool
) -> None:
    calls: list[Path] = []
    fake_module(monkeypatch, "zoshyt.viewer", __path__=[])
    fake_module(monkeypatch, "zoshyt.viewer.watch", open=lambda f: calls.append(f) or 7)
    monkeypatch.chdir(project)
    assert cli.main(["watch", str(project)] if given else ["watch"]) == 7
    assert [folder.resolve() for folder in calls] == [project.resolve()]


@pytest.mark.parametrize(("name", "problem"), [("none", "not found"), ("a.png", "not a folder")])
def test_watch_needs_a_folder(project: Path, name: str, problem: str) -> None:
    (project / "a.png").write_text("x")
    result = zoshyt("watch", name, cwd=project)
    assert (result.returncode, result.stdout) == (1, b"")
    assert result.stderr.decode() == f"zoshyt: {name}: {problem}\n"


# test


class Fakes:
    """In place of the modules that run a command and read its output."""

    def __init__(self) -> None:
        self.commands: list[list[str]] = []
        self.ran = {
            "code": 1,
            "seconds": 45.2,
            "interrupted": False,
            "output": b"all of it",
            "missing": 7,
        }
        self.result = {
            "passed": 1346,
            "failed": 12,
            "names": ("test_a", "test_b"),
            "more": 2,
            "excerpt": "E  assert 1 == 2",
        }
        self.while_running: Callable[[], object] = lambda: None

    def run(self, command: Sequence[str]) -> types.SimpleNamespace:
        self.commands.append(list(command))
        self.while_running()
        return types.SimpleNamespace(**self.ran)

    def read(self, output: bytes, code: int) -> types.SimpleNamespace:
        assert (output, code) == (self.ran["output"], self.ran["code"])
        return types.SimpleNamespace(**self.result)


@pytest.fixture
def fakes(project: Path, monkeypatch: pytest.MonkeyPatch) -> Fakes:
    fakes = Fakes()
    fake_module(monkeypatch, "zoshyt.runs", run=fakes.run)
    fake_module(monkeypatch, "zoshyt.results", read=fakes.read)
    monkeypatch.chdir(project / "sub")
    return fakes


def fail_with(error: BaseException) -> Callable[..., object]:
    def fail(*_: object) -> None:
        raise error

    return fail


def test_a_run_makes_a_card_in_the_project_and_prints_nothing(
    project: Path, fakes: Fakes, capfd: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["test", "pytest", "-q", "-k", "a b"]) == 1
    assert capfd.readouterr() == ("", "")
    assert fakes.commands == [["pytest", "-q", "-k", "a b"]]
    [card] = feed.load(project)
    assert card.run == feed.Run(
        command="pytest -q -k 'a b'",
        folder="sub",
        code=1,
        seconds=45.2,
        interrupted=False,
        passed=1346,
        failed=12,
        names=("test_a", "test_b"),
        more=2,
        excerpt="E  assert 1 == 2",
        missing=7,
    )
    assert feed.run_output(project, card) == b"all of it"


@pytest.mark.parametrize(
    ("args", "command"),
    [
        (["pytest", "--help"], ["pytest", "--help"]),
        (["--", "pytest", "-q"], ["pytest", "-q"]),
        (["--", "-odd"], ["-odd"]),
        (["cargo", "test", "--", "--nocapture"], ["cargo", "test", "--", "--nocapture"]),
        (["--", "npm", "test", "--", "-t", "a"], ["npm", "test", "--", "-t", "a"]),
        (["zoshyt", "test", "-h"], ["zoshyt", "test", "-h"]),
        (["a", ""], ["a", ""]),
    ],
)
def test_everything_after_test_belongs_to_the_command(
    fakes: Fakes, args: list[str], command: list[str]
) -> None:
    cli.main(["test", *args])
    assert fakes.commands == [command]


@pytest.mark.parametrize("args", [[], ["--"], ["-q", "pytest"]])
def test_test_needs_a_command(
    project: Path, fakes: Fakes, args: list[str], capfd: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exit_:
        cli.main(["test", *args])
    assert exit_.value.code == 2
    assert "usage: zoshyt" in capfd.readouterr().err
    assert fakes.commands == []
    assert feed.load(project) == []


@pytest.mark.parametrize("option", ["-h", "--help"])
def test_test_has_help(fakes: Fakes, option: str, capfd: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_:
        cli.main(["test", option])
    assert exit_.value.code == 0
    assert "usage: zoshyt test" in capfd.readouterr().out


@pytest.mark.parametrize(
    ("error", "code", "message"),
    [
        (FileNotFoundError(2, "No such file or directory"), 127, "command not found"),
        (PermissionError(13, "Permission denied"), 126, "cannot be started: Permission denied"),
        (OSError(8, "Exec format error"), 126, "cannot be started: Exec format error"),
    ],
)
def test_a_command_that_cannot_be_started_makes_no_card(
    project: Path,
    fakes: Fakes,
    capfd: pytest.CaptureFixture[str],
    error: OSError,
    code: int,
    message: str,
) -> None:
    fakes.while_running = fail_with(error)
    assert cli.main(["test", "pyt\x1b[31mst", "-q"]) == code
    assert capfd.readouterr() == ("", f"zoshyt: pytst: {message}\n")
    assert feed.load(project) == []


def test_a_script_without_its_interpreter_is_not_called_missing(
    fakes: Fakes, capfd: pytest.CaptureFixture[str]
) -> None:
    Path("run.sh").write_text("#!/gone\n")
    fakes.while_running = fail_with(FileNotFoundError(2, "No such file or directory"))
    assert cli.main(["test", "./run.sh"]) == 127
    message = "cannot be started: its interpreter is missing"
    assert capfd.readouterr().err == f"zoshyt: ./run.sh: {message}\n"


@pytest.mark.parametrize("code", [0, 1, 5, 130])
def test_a_feed_that_cannot_be_used_is_one_warning(
    project: Path, fakes: Fakes, capfd: pytest.CaptureFixture[str], code: int
) -> None:
    (project / ".zoshyt").write_text("in the way")
    fakes.ran["code"] = code
    assert cli.main(["test", "a"]) == code
    out, err = capfd.readouterr()
    assert out == ""
    assert err.startswith("zoshyt: no card for this run: ")
    assert "not a folder" in err
    assert err.count("\n") == 1


@pytest.mark.parametrize(
    "error", [OSError(28, "No space left"), ValueError("a\nb"), RecursionError("deep")]
)
def test_no_problem_with_the_card_changes_the_exit_code(
    project: Path,
    fakes: Fakes,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    error: Exception,
) -> None:
    fake_module(monkeypatch, "zoshyt.results", read=fail_with(error))
    fakes.ran["code"] = 0
    assert cli.main(["test", "a"]) == 0
    assert capfd.readouterr().err.count("\n") == 1


def test_a_folder_that_the_command_deleted_is_a_warning(
    fakes: Fakes, capfd: pytest.CaptureFixture[str]
) -> None:
    fakes.while_running = Path.cwd().rmdir
    assert cli.main(["test", "a"]) == 1
    assert capfd.readouterr().err.count("\n") == 1


def test_ctrl_c_while_the_card_is_saved_keeps_the_exit_code(
    fakes: Fakes, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(feed, "add_run", fail_with(KeyboardInterrupt()))
    assert cli.main(["test", "a"]) == 1
    assert capfd.readouterr() == ("", "")


def test_a_warning_that_nobody_reads_keeps_the_exit_code(project: Path) -> None:
    (project / ".zoshyt").write_text("in the way")
    code = f"{FAKES}\nfrom zoshyt.cli import main; sys.exit(main())"
    argv = [sys.executable, "-c", code, "test", "sh", "-c", "exit 5"]
    reader, writer = os.pipe()
    os.close(reader)
    with open(writer, "wb") as closed:
        done = subprocess.run(argv, env=ENV, cwd=project, stderr=closed, timeout=60)
    assert done.returncode == 5


def test_test_loads_neither_jupyter_nor_rich(project: Path) -> None:
    code = (
        f"{FAKES}\nfrom zoshyt.cli import main; code = main()\n"
        "print([m for m in ('nbformat', 'jupyter_core', 'jupyter_client', 'rich', 'PIL')"
        " if m in sys.modules]); sys.exit(code)"
    )
    argv = [sys.executable, "-c", code, "test", "sh", "-c", "echo hi; exit 3"]
    done = subprocess.run(argv, capture_output=True, env=ENV, cwd=project, timeout=60)
    assert (done.returncode, done.stdout, done.stderr) == (3, b"hi\n[]\n", b"")
    [card] = feed.load(project)
    assert (card.run.command, card.run.folder) == ("sh -c 'echo hi; exit 3'", ".")
