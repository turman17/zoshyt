import os
import pty
import signal
import subprocess
import sys
import types
from collections.abc import Callable
from importlib.metadata import version
from pathlib import Path

import pytest

from zoshyt import cli, feed, files, results, runs, store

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


def test_version_is_the_one_of_the_package() -> None:
    result = zoshyt("--version")
    assert result.returncode == 0
    assert result.stdout.decode() == f"zoshyt {version('zoshyt')}\n"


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
        ["run", "--all", "--if-id", "x"],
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
    calls: list[tuple[Path, bool]] = []

    def record(file: Path, *, with_id: bool) -> int:
        calls.append((file, with_id))
        return 7

    fake_module(monkeypatch, "zoshyt.commands", show_selected=record)
    assert cli.main(["show", str(path), "--selected"]) == 7
    assert cli.main(["show", str(path), "--selected", "--with-id"]) == 7
    assert calls == [(path, False), (path, True)]


def test_edit_with_another_id_is_an_error_and_changes_nothing(path: Path) -> None:
    _, first = store.add_cell(path, "a")
    store.add_cell(path, "# Title", markdown=True)
    before = path.read_bytes()
    for about in ([], ["--about", "Sets x."]):  # which also looks at the cell
        result = zoshyt("edit", path, "2", f"--if-id={first}", *about, stdin=b"x = 1")
        assert (result.returncode, result.stdout) == (1, b"")
        problem = f"zoshyt: {path}: cell 2 does not have the id {first}; cell 1 does\n"
        assert result.stderr.decode() == problem
        assert path.read_bytes() == before
    assert zoshyt("edit", path, "1", "--if-id", first, stdin=b"x = 1").returncode == 0
    assert store.load(path).cells[0].source == "x = 1"


def test_add_run_prints_number_then_runs_it(path: Path) -> None:
    code = (
        "import sys, types; m = types.ModuleType('zoshyt.commands');"
        "m.run_added = lambda p, i: print('ran', i) or 5; sys.modules['zoshyt.commands'] = m;"
        "from zoshyt.cli import main; sys.exit(main())"
    )
    argv = [sys.executable, "-c", code, "add", str(path), "--run"]
    result = subprocess.run(argv, input=b"x", capture_output=True, env=ENV, timeout=60)
    assert result.returncode == 5
    assert result.stdout.decode() == f"1\nran {store.load(path).cells[0].id}\n"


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
        ("text.txt", "not an image, a diagram or a Markdown file"),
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

FAILED = Path(__file__).with_name("outputs") / "pytest-failed.txt"


def fail_with(error: BaseException) -> Callable[..., object]:
    def fail(*_: object) -> None:
        raise error

    return fail


def script(path: Path, text: str) -> Path:
    path.write_text(text)
    path.chmod(0o755)
    return path


def test_a_run_makes_a_card_in_the_project_and_adds_nothing(project: Path) -> None:
    code = 'cat "$0"; echo "to stderr" >&2; exit 5'
    done = zoshyt("test", "sh", "-c", code, FAILED, cwd=project / "sub")
    output = FAILED.read_bytes()
    assert (done.returncode, done.stdout, done.stderr) == (5, output, b"to stderr\n")
    [card] = feed.load(project)
    run, read = card.run, results.read(output, 5)
    assert run.command == f"sh -c '{code}' {FAILED}"
    assert (run.folder, run.code, run.interrupted, run.missing) == ("sub", 5, False, 0)
    assert 0 < run.seconds < 60
    assert (run.passed, run.failed) == (read.passed, read.failed)
    assert run.failed and run.passed
    assert run.names == read.names != ()
    assert run.excerpt == read.excerpt != ""
    saved = feed.run_output(project, card)
    assert sorted(saved.splitlines()) == sorted((output + b"to stderr\n").splitlines())


def test_many_failed_tests_are_ten_names_and_a_number(project: Path) -> None:
    lines = [f"FAILED test_a.py::test_{n} - assert 0" for n in range(12)]
    text = "\n".join(["=== short test summary info ===", *lines, "12 failed in 0.10s"])
    zoshyt("test", "sh", "-c", 'echo "$0"; exit 1', text, cwd=project)
    [card] = feed.load(project)
    assert (len(card.run.names), card.run.more, card.run.failed) == (10, 2, 12)


@pytest.mark.parametrize(
    ("args", "command"),
    [
        (["pytest", "--help"], ["pytest", "--help"]),
        (["--", "pytest", "-q"], ["pytest", "-q"]),
        (["--", "-odd"], ["-odd"]),
        (["cargo", "test", "--", "--nocapture"], ["cargo", "test", "--", "--nocapture"]),
        (["--", "npm", "test", "--", "-t", "a"], ["npm", "test", "--", "-t", "a"]),
        (["zoshyt", "test", "-h"], ["zoshyt", "test", "-h"]),
        (["pytest", "", "a b"], ["pytest", "", "a b"]),
    ],
)
def test_everything_after_test_belongs_to_the_command(
    project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
    command: list[str],
) -> None:
    programs = tmp_path / "bin"
    programs.mkdir()
    script(programs / command[0], '#!/bin/sh\nprintf \'<%s>\' "${0##*/}" "$@"\n')
    monkeypatch.setitem(ENV, "PATH", f"{programs}{os.pathsep}{os.environ['PATH']}")
    done = zoshyt("test", *args, cwd=project)
    assert (done.returncode, done.stderr) == (0, b"")
    assert done.stdout.decode() == "".join(f"<{arg}>" for arg in command)


@pytest.mark.parametrize("args", [[], ["--"], ["-q", "touch", "ran"]])
def test_test_needs_a_command(project: Path, args: list[str]) -> None:
    done = zoshyt("test", *args, cwd=project)
    assert (done.returncode, done.stdout) == (2, b"")
    assert done.stderr.startswith(b"usage: zoshyt")
    assert sorted(path.name for path in project.iterdir()) == [".git", "sub"]


@pytest.mark.parametrize("option", ["-h", "--help"])
def test_test_has_help(project: Path, option: str) -> None:
    done = zoshyt("test", option, cwd=project)
    assert (done.returncode, done.stderr) == (0, b"")
    assert done.stdout.startswith(b"usage: zoshyt test")


@pytest.mark.parametrize(
    ("name", "code", "message"),
    [
        ("pyt\x1b[31mst", 127, "pytst: command not found"),
        ("folder", 127, "folder: command not found"),  # there is one here, but not on PATH
        ("./gone", 127, "./gone: command not found"),
        ("./bad", 127, "./bad: cannot be started: its interpreter is missing"),
        ("bad", 127, "bad: cannot be started: its interpreter is missing"),
        ("./plain", 126, "./plain: cannot be started: Permission denied"),
        ("./folder", 126, "./folder: cannot be started: Permission denied"),
        ("./no-line", 126, "./no-line: cannot be started: Exec format error"),
    ],
)
def test_a_command_that_cannot_be_started_makes_no_card(
    project: Path, monkeypatch: pytest.MonkeyPatch, name: str, code: int, message: str
) -> None:
    script(project / "bad", "#!/gone\n")
    script(project / "no-line", "echo hi\n")
    (project / "plain").write_text("#!/bin/sh\n")
    (project / "folder").mkdir()
    path = f"{os.environ['PATH']}{os.pathsep}{project}" if name == "bad" else os.environ["PATH"]
    monkeypatch.setitem(ENV, "PATH", path)
    done = zoshyt("test", name, "-q", cwd=project)
    assert (done.returncode, done.stdout) == (code, b"")
    assert done.stderr.decode() == f"zoshyt: {message}\n"
    assert not (project / ".zoshyt").exists()


@pytest.mark.parametrize("code", [0, 1, 5, 130])
def test_a_feed_that_cannot_be_used_is_one_warning(project: Path, code: int) -> None:
    (project / ".zoshyt").write_text("in the way")
    done = zoshyt("test", "sh", "-c", f"echo hi; exit {code}", cwd=project)
    assert (done.returncode, done.stdout) == (code, b"hi\n")
    assert done.stderr.startswith(b"zoshyt: no card for this run: ")
    assert b"not a folder" in done.stderr
    assert done.stderr.count(b"\n") == 1


def test_a_run_that_git_could_see_is_one_warning_and_no_card(project: Path) -> None:
    (project / ".zoshyt").mkdir()
    (project / ".zoshyt" / ".gitignore").write_text("# mine\n")
    done = zoshyt("test", "sh", "-c", "echo hi; exit 5", cwd=project)
    assert (done.returncode, done.stdout) == (5, b"hi\n")
    assert done.stderr.startswith(b"zoshyt: no card for this run: ")
    assert b".zoshyt/.gitignore" in done.stderr
    assert done.stderr.count(b"\n") == 1
    assert [path.name for path in (project / ".zoshyt").iterdir()] == [".gitignore"]


def test_a_feed_that_git_tracks_is_one_warning_and_unchanged(tmp_path: Path) -> None:
    feed.add_note(tmp_path, "a")
    for args in (["init", "-q"], ["add", "-f", ".zoshyt/feed.jsonl"]):
        subprocess.run(["git", "-C", tmp_path, *args], check=True)
    done = zoshyt("test", "sh", "-c", "echo hi; exit 5", cwd=tmp_path)
    assert (done.returncode, done.stdout) == (5, b"hi\n")
    assert done.stderr.startswith(b"zoshyt: no card for this run: ")
    assert b"rm --cached" in done.stderr
    assert done.stderr.count(b"\n") == 1
    assert [card.note for card in feed.load(tmp_path)] == ["a"]


# A stand-in for `results.read`: no output is known that makes it fail.
@pytest.mark.parametrize(
    "error", [OSError(28, "No space left"), ValueError("a\nb"), RecursionError("deep")]
)
def test_no_problem_with_the_card_changes_the_exit_code(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    error: Exception,
) -> None:
    monkeypatch.chdir(project)
    monkeypatch.setattr(results, "read", fail_with(error))
    assert cli.main(["test", "true"]) == 0
    out, err = capfd.readouterr()
    assert (out, err.count("\n")) == ("", 1)


def test_a_folder_that_the_command_deleted_is_a_warning(project: Path) -> None:
    done = zoshyt("test", "sh", "-c", 'rmdir "$PWD"; exit 4', cwd=project / "sub")
    assert done.returncode == 4
    assert done.stderr.startswith(b"zoshyt: no card for this run: ")
    assert done.stderr.count(b"\n") == 1


# A stand-in for `add_run`: a key at just this moment cannot be timed.
def test_ctrl_c_while_the_card_is_saved_keeps_the_exit_code(
    project: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(project)
    monkeypatch.setattr(feed, "add_run", fail_with(KeyboardInterrupt()))
    assert cli.main(["test", "sh", "-c", "exit 3"]) == 3
    assert capfd.readouterr() == ("", "")


def test_ctrl_c_ends_the_command_and_the_card_says_so(project: Path) -> None:
    code = "import sys; from zoshyt.cli import main; sys.exit(main())"
    argv = [sys.executable, "-c", code, "test", "sh", "-c", "echo ready; exec sleep 60"]
    pipes = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
    with subprocess.Popen(argv, env=ENV, cwd=project, start_new_session=True, **pipes) as process:
        assert process.stdout.readline() == b"ready\n"
        os.killpg(process.pid, signal.SIGINT)  # as a terminal does
        assert process.wait(timeout=20) == 130
        assert (process.stdout.read(), process.stderr.read()) == (b"", b"")
    [card] = feed.load(project)
    assert (card.run.interrupted, card.run.code) == (True, 130)


def test_a_warning_that_nobody_reads_keeps_the_exit_code(project: Path) -> None:
    (project / ".zoshyt").write_text("in the way")
    code = "import sys; from zoshyt.cli import main; sys.exit(main())"
    argv = [sys.executable, "-c", code, "test", "sh", "-c", "exit 5"]
    reader, writer = os.pipe()
    os.close(reader)
    with open(writer, "wb") as closed:
        done = subprocess.run(argv, env=ENV, cwd=project, stderr=closed, timeout=60)
    assert done.returncode == 5


def test_what_was_printed_before_the_command_stays_before_it(project: Path) -> None:
    code = "from zoshyt.cli import main; print('before'); main(['test', 'echo', 'after'])"
    argv = [sys.executable, "-c", code]
    done = subprocess.run(argv, capture_output=True, env=ENV, cwd=project, timeout=60)
    assert done.stdout == b"before\nafter\n"


@pytest.mark.parametrize("closed", [">&-", "2>&-", ">&- 2>&-"])
def test_test_works_with_closed_outputs(project: Path, closed: str) -> None:
    code = "import sys; from zoshyt.cli import main; sys.exit(main())"
    argv = ["sh", "-c", f'"$@" {closed}', "sh", sys.executable, "-c", code]
    done = subprocess.run([*argv, "test", "sh", "-c", "exit 3"], env=ENV, cwd=project, timeout=60)
    assert done.returncode == 3
    assert [card.run.code for card in feed.load(project)] == [3]


def test_counts_of_an_output_with_a_cut_middle_are_not_shown(project: Path) -> None:
    # The first of two runs of tests is in the part that is cut: nothing tells that it was there.
    filler = f"print('x' * 99 + chr(10), end='') or 0 for _ in range({runs.KEPT // 50})"
    code = f"""
list({filler})
print('=== 7 passed in 0.10s ===')
list({filler})
print('=== short test summary info ===')
print('FAILED test_b.py::test_b - assert 0')
print('=== 1 failed, 2 passed in 0.10s ===')
raise SystemExit(1)
"""
    assert zoshyt("test", sys.executable, "-c", code, cwd=project).returncode == 1
    [card] = feed.load(project)
    assert card.run.missing > 0
    assert (card.run.passed, card.run.failed) == (None, None)
    assert card.run.names == ("test_b.py::test_b",)


def test_test_loads_neither_jupyter_nor_rich(project: Path) -> None:
    code = (
        "import sys; from zoshyt.cli import main; code = main()\n"
        "print([m for m in ('nbformat', 'jupyter_core', 'jupyter_client', 'rich', 'PIL')"
        " if m in sys.modules]); sys.exit(code)"
    )
    argv = [sys.executable, "-c", code, "test", "sh", "-c", "echo hi; exit 3"]
    done = subprocess.run(argv, capture_output=True, env=ENV, cwd=project, timeout=60)
    assert (done.returncode, done.stdout, done.stderr) == (3, b"hi\n[]\n", b"")
    [card] = feed.load(project)
    assert (card.run.command, card.run.folder) == ("sh -c 'echo hi; exit 3'", ".")
