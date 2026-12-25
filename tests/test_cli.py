import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

from zoshyt import cli, store

ENV = {**os.environ, "PYTHONUTF8": "1"}


@pytest.fixture(autouse=True)
def runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(ENV, "JUPYTER_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("JUPYTER_RUNTIME_DIR", str(tmp_path / "runtime"))


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "nb.ipynb"


def zoshyt(*args: str | Path, stdin: bytes = b"") -> subprocess.CompletedProcess[bytes]:
    code = "import sys; from zoshyt.cli import main; sys.exit(main())"
    argv = [sys.executable, "-c", code, *map(str, args)]
    return subprocess.run(argv, input=stdin, capture_output=True, env=ENV, timeout=60)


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
