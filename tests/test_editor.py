import json
import os
import signal
import stat
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from zoshyt.viewer import editor
from zoshyt.viewer.editor import Draft, EditorError


@pytest.fixture(autouse=True)
def bin_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The only folder on PATH, so that no test can find a real editor."""
    folder = tmp_path / "bin"
    folder.mkdir()
    monkeypatch.setenv("PATH", str(folder))
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.delenv("EDITOR", raising=False)
    return folder


@pytest.fixture(autouse=True)
def drafts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "drafts"
    folder.mkdir()
    monkeypatch.setattr(editor, "_FOLDER", str(folder))
    return folder


def _program(folder: Path, name: str) -> None:
    (folder / name).write_text("")
    (folder / name).chmod(0o755)


# Which editor


def test_visual_comes_before_editor_nano_and_vi(
    bin_folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(EditorError, match="no editor"):
        editor.command()
    _program(bin_folder, "vi")
    assert editor.command() == ["vi"]
    _program(bin_folder, "nano")
    assert editor.command() == ["nano"]
    monkeypatch.setenv("EDITOR", "code --wait")
    assert editor.command() == ["code", "--wait"]
    monkeypatch.setenv("VISUAL", "'/my apps/vim' -u NONE")
    assert editor.command() == ["/my apps/vim", "-u", "NONE"]
    monkeypatch.setenv("VISUAL", " ")
    assert editor.command() == ["code", "--wait"]


def test_an_editor_setting_that_cannot_be_read_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EDITOR", "vim 'x")
    with pytest.raises(EditorError, match=r"\$EDITOR"):
        editor.command()


# The private file


def test_the_file_is_private_and_goes_away_if_nothing_was_written(drafts: Path) -> None:
    draft = Draft("x = 1", "cell-3.py")
    assert draft.file.name == "cell-3.py"
    assert draft.file.read_text() == "x = 1\n"
    assert stat.S_IMODE(draft.file.parent.stat().st_mode) == 0o700
    assert draft.close() is None
    assert not list(drafts.iterdir())


@pytest.mark.parametrize("source", ["", "x", "x\n", "x\n\n", "a\r\nb", "зошит", "half \ud800"])
def test_a_file_saved_as_it_was_has_the_same_text(source: str) -> None:
    draft = Draft(source, "cell-1.md")
    draft.file.write_bytes(draft.file.read_bytes())
    if "\ud800" not in source:  # which no notebook can be saved with
        assert draft.text() == source
    assert draft.close() is None


@pytest.mark.parametrize(
    ("written", "text"), [(b"y\n", "y"), (b"y", "y"), (b"y\n\n", "y\n"), (b"\n", ""), (b"", "")]
)
def test_only_the_line_end_that_editors_add_is_removed(written: bytes, text: str) -> None:
    draft = Draft("x", "cell-1.py")
    draft.file.write_bytes(written)
    assert draft.text() == text


def test_text_that_is_not_utf8_or_gone_is_an_error() -> None:
    draft = Draft("x", "cell-1.py")
    draft.file.write_bytes(b"\xff\n")
    with pytest.raises(EditorError, match="UTF-8"):
        draft.text()
    draft.file.unlink()
    with pytest.raises(EditorError, match="cannot read"):
        draft.text()


@pytest.mark.parametrize(
    ("name", "kept"), [("cell-1.py", "cell-1.py"), ("cell-1.py.save", ".")], ids=["file", "beside"]
)
def test_what_the_person_wrote_is_kept_until_it_is_saved(
    drafts: Path, name: str, kept: str
) -> None:
    draft = Draft("x", "cell-1.py")
    draft.file.with_name(name).write_text("mine\n")  # nano saves beside the file when it is ended
    assert draft.close() == draft.file.parent / kept
    assert draft.file.with_name(name).read_text() == "mine\n"
    draft.remove()
    assert not list(drafts.iterdir())


# Running it


@pytest.fixture
def no_terminal() -> Iterator[int]:
    """A descriptor that is no terminal: the panes in the other tests have one."""
    reader, writer = os.pipe()
    yield reader
    os.close(reader)
    os.close(writer)


def _python(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def test_the_editor_gets_the_file_and_its_exit_code_comes_back(
    tmp_path: Path, no_terminal: int
) -> None:
    file = tmp_path / "text"
    argv = _python("import sys; open(sys.argv[1], 'w').write('new'); sys.exit(3)")
    assert editor.run(argv, file, no_terminal, lambda: False) == 3
    assert file.read_text() == "new"


def test_an_editor_that_cannot_start_is_named(tmp_path: Path, no_terminal: int) -> None:
    with pytest.raises(EditorError, match="cannot start no-such-editor"):
        editor.run(["no-such-editor", "-x"], tmp_path / "text", no_terminal, lambda: False)


def test_the_editor_has_normal_signals_and_the_pane_keeps_its_own(
    tmp_path: Path, no_terminal: int
) -> None:
    file = tmp_path / "text"
    code = """
import json, os, signal, sys
names = ["SIGINT", "SIGTSTP", "SIGTTOU", "SIGTERM"]
ignored = [n for n in names if signal.getsignal(getattr(signal, n)) == signal.SIG_IGN]
json.dump([ignored, os.getpgrp() == os.getpid()], open(sys.argv[1], "w"))
"""
    old = signal.signal(signal.SIGTSTP, signal.SIG_IGN)  # as in a pane
    try:
        assert editor.run(_python(code), file, no_terminal, lambda: False) == 0
        assert signal.getsignal(signal.SIGTSTP) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGTSTP, old)
    assert json.loads(file.read_text()) == [[], True]


def test_an_editor_that_suspends_itself_goes_on(tmp_path: Path, no_terminal: int) -> None:
    file = tmp_path / "text"
    code = "import os, signal, sys; os.kill(0, signal.SIGSTOP); open(sys.argv[1], 'w').write('on')"
    assert editor.run(_python(code), file, no_terminal, lambda: False) == 0
    assert file.read_text() == "on"


@pytest.mark.parametrize("stubborn", [False, True])
def test_the_editor_ends_with_the_pane(
    tmp_path: Path, no_terminal: int, monkeypatch: pytest.MonkeyPatch, stubborn: bool
) -> None:
    monkeypatch.setattr(editor, "_END_SECONDS", 0.3)
    file = tmp_path / "text"
    ignore = "signal.signal(signal.SIGTERM, signal.SIG_IGN);" if stubborn else ""
    code = f"import signal, sys, time; {ignore} open(sys.argv[1], 'w'); time.sleep(60)"
    began = time.monotonic()
    ended = editor.run(_python(code), file, no_terminal, file.exists)
    assert ended == -(signal.SIGKILL if stubborn else signal.SIGTERM)
    assert time.monotonic() - began < 20


@pytest.mark.parametrize("stubborn", [False, True])
def test_what_the_editor_started_gets_time_to_save_too(
    tmp_path: Path, no_terminal: int, monkeypatch: pytest.MonkeyPatch, stubborn: bool
) -> None:
    """Some editors are a small program that starts the real one, and ends at once."""
    monkeypatch.setattr(editor, "_END_SECONDS", 1.0)
    file, saved, late = (tmp_path / name for name in ("text", "saved", "late"))
    child = (
        "import pathlib, signal, sys, time\n"
        "def end(*_):\n"
        "    time.sleep(0.2)\n"
        f"    pathlib.Path({str(saved)!r}).touch()\n"
        f"    time.sleep({30 if stubborn else 0})\n"
        f"    pathlib.Path({str(late)!r}).touch()\n"
        "    sys.exit()\n"
        "signal.signal(signal.SIGTERM, end)\n"
        "pathlib.Path(sys.argv[1]).touch()\n"
        "time.sleep(60)\n"
    )
    code = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {child!r}, sys.argv[1]])"
    began = time.monotonic()
    assert editor.run(_python(code), file, no_terminal, file.exists) == -signal.SIGTERM
    assert saved.exists()
    assert late.exists() != stubborn
    assert time.monotonic() - began < 20
