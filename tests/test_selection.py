"""Tests of the selection that panes share with other zoshyt processes."""

import os
import signal
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from zoshyt import kernel, selection, store
from zoshyt.store import NotebookError

CRASHING_PANE = """
import subprocess, sys, time
from zoshyt.selection import Publisher
pane = Publisher(sys.argv[1])
pane.set("a")
# A kernel outlives the pane that started it, and must not keep its lock.
child = subprocess.Popen(["sleep", "60"], stdout=subprocess.DEVNULL)
print(child.pid, flush=True)
time.sleep(60)
"""


@pytest.fixture
def path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("JUPYTER_RUNTIME_DIR", str(tmp_path / "runtime"))
    return tmp_path / "nb.ipynb"


@pytest.fixture
def crashed(path: Path) -> Iterator[None]:
    """Leave the file of a pane that was killed while its child process lives on."""
    argv = [sys.executable, "-c", CRASHING_PANE, str(path)]
    with subprocess.Popen(argv, stdout=subprocess.PIPE, text=True) as pane:
        child = int(pane.stdout.readline())
        try:
            assert selection.read(path) == "a"
            pane.kill()
            pane.wait(timeout=20)
            yield
        finally:
            pane.kill()
            os.kill(child, signal.SIGKILL)


def files(path: Path) -> list[Path]:
    return list(store.runtime_path(path, "").parent.iterdir())


def test_the_selection_can_be_read_while_the_pane_is_open(path: Path) -> None:
    pane = selection.Publisher(path)
    pane.set("a-long-cell-id")
    assert selection.read(path) == "a-long-cell-id"
    pane.set("b")
    assert selection.read(path) == "b"
    pane.close()
    with pytest.raises(NotebookError, match="not open in a pane"):
        selection.read(path)
    assert files(path) == []


def test_no_pane_is_an_error(path: Path) -> None:
    with pytest.raises(NotebookError, match="not open in a pane"):
        selection.read(path)


def test_a_pane_of_another_notebook_does_not_count(path: Path) -> None:
    pane = selection.Publisher(path.with_name("other.ipynb"))
    pane.set("a")
    with pytest.raises(NotebookError, match="not open in a pane"):
        selection.read(path)
    pane.close()


def test_an_open_pane_without_a_selection_is_another_error(path: Path) -> None:
    pane = selection.Publisher(path)
    with pytest.raises(NotebookError, match="no cell is selected"):
        selection.read(path)
    pane.set("a")
    pane.set(None)
    with pytest.raises(NotebookError, match="no cell is selected"):
        selection.read(path)
    pane.close()


def test_a_crashed_pane_does_not_count(path: Path, crashed: None) -> None:
    with pytest.raises(NotebookError, match="not open in a pane"):
        selection.read(path)


def test_a_new_pane_removes_the_file_of_a_crashed_one(path: Path, crashed: None) -> None:
    assert len(files(path)) == 1
    pane = selection.Publisher(path)
    pane.set("b")
    assert len(files(path)) == 1
    assert selection.read(path) == "b"
    pane.close()


def test_the_pane_where_the_selection_moved_last_counts(path: Path) -> None:
    first, second = selection.Publisher(path), selection.Publisher(path)
    first.set("a")
    second.set("b")
    assert selection.read(path) == "b"
    first.set("c")
    assert selection.read(path) == "c"
    second.set("b")  # did not move
    assert selection.read(path) == "c"
    first.close()
    assert selection.read(path) == "b"
    second.close()


def test_a_pane_that_just_opened_does_not_hide_the_selection_of_another(path: Path) -> None:
    first = selection.Publisher(path)
    first.set("z")
    first.set("a")
    second = selection.Publisher(path)
    assert selection.read(path) == "a"
    second.set("b")  # the cell it starts with; nobody moved there
    assert selection.read(path) == "a"
    second.set("c")
    assert selection.read(path) == "c"
    first.close()
    second.close()


def test_a_first_cell_in_an_empty_notebook_is_not_a_move(path: Path) -> None:
    first, second = selection.Publisher(path), selection.Publisher(path)
    first.set("a")
    first.set("b")
    second.set(None)
    second.set("z")
    assert selection.read(path) == "b"
    first.close()
    second.close()


@pytest.mark.parametrize("step", ["flock", "rename"])
@pytest.mark.parametrize("when", ["before", "after"])
def test_a_pane_that_starts_during_a_clean_up_keeps_its_file(
    path: Path, monkeypatch: pytest.MonkeyPatch, step: str, when: str
) -> None:
    """Another pane opens, and cleans up, right before or after each step of this one's start."""
    module = selection.fcntl if step == "flock" else selection.os
    real = getattr(module, step)
    others = []

    def with_another(*args: object) -> None:
        monkeypatch.setattr(module, step, real)
        if when == "after":
            real(*args)
        others.append(selection.Publisher(path))
        if when == "before":
            real(*args)

    monkeypatch.setattr(module, step, with_another)
    pane = selection.Publisher(path)
    [other] = others
    other.set("other")
    pane.set("first")
    pane.set("mine")
    assert selection.read(path) == "mine"
    pane.close()
    assert selection.read(path) == "other"
    other.close()


def test_the_clean_up_after_a_kernel_keeps_the_selection(path: Path) -> None:
    pane = selection.Publisher(path)
    pane.set("a")
    kernel._forget(path)
    assert selection.read(path) == "a"
    pane.close()


def test_the_same_selection_is_not_written_again(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pane = selection.Publisher(path)
    pane.set("a")
    [file] = files(path)
    before = file.read_bytes()
    pane.set("a")
    assert file.read_bytes() == before
    pane.close()


def test_a_folder_that_cannot_be_used_does_not_stop_the_pane(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path.with_name("file").touch()
    monkeypatch.setenv("JUPYTER_RUNTIME_DIR", str(path.with_name("file")))
    pane = selection.Publisher(path)
    pane.set("a")
    pane.close()


def test_a_failed_write_does_not_stop_the_pane_and_is_tried_again(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*_: object) -> int:
        raise OSError(28, "No space left on device")

    pane = selection.Publisher(path)
    with monkeypatch.context() as patch:
        patch.setattr(selection.os, "pwrite", full)
        pane.set("a")
    pane.set("a")
    assert selection.read(path) == "a"
    pane.close()


def test_closing_twice_and_setting_after_that_are_harmless(path: Path) -> None:
    pane = selection.Publisher(path)
    pane.close()
    pane.close()
    pane.set("a")
    assert files(path) == []


# The zoomed plot


def test_the_zoomed_plot_is_read_with_its_cell_until_it_closes(path: Path) -> None:
    pane = selection.Publisher(path)
    plot = selection.PlotMark.of(b"png", 2, 3)
    pane.set("a", plot)
    assert selection.read_with_plot(path) == ("a", plot)
    assert selection.read(path) == "a"
    pane.set("a")
    assert selection.read_with_plot(path) == ("a", None)
    pane.close()


@pytest.mark.parametrize(
    "record", ["5 b\n", "5 b\nest-of-a-longer-id\n", "5 b\n2 3 short\n", "5 b"]
)
def test_a_record_without_a_whole_plot_has_only_the_cell(path: Path, record: str) -> None:
    """Panes of older versions write one line, and leave the end of a longer one behind it."""
    pane = selection.Publisher(path)
    [file] = files(path)
    file.write_text(record)
    assert selection.read_with_plot(path) == ("b", None)
    pane.close()


def test_an_older_version_still_finds_the_cell_on_the_first_line(path: Path) -> None:
    pane = selection.Publisher(path)
    pane.set("a", selection.PlotMark.of(b"png", 1, 1))
    [file] = files(path)
    assert file.read_text().split("\n")[0] == "0 a"
    pane.close()


def test_a_plot_that_changes_by_itself_does_not_win_over_another_pane(path: Path) -> None:
    first, second = selection.Publisher(path), selection.Publisher(path)
    old, new = selection.PlotMark.of(b"old", 1, 1), selection.PlotMark.of(b"new", 1, 2)
    first.set("a", old, acted=10)
    second.set("b", acted=20)
    first.set("a", new, acted=10)
    assert selection.read_with_plot(path) == ("b", None)
    first.set("c", acted=10)  # nor does a cell
    assert selection.read(path) == "b"
    first.set("c", acted=30)  # the user chose the same cell again
    assert selection.read(path) == "c"
    second.close()
    first.close()


def test_panes_without_an_action_can_be_compared(path: Path) -> None:
    first, second = selection.Publisher(path), selection.Publisher(path)
    first.set("a", selection.PlotMark.of(b"png", 1, 1), acted=0)
    second.set("a", acted=0)
    assert selection.read(path) == "a"
    first.close()
    second.close()


def test_the_plot_of_a_crashed_pane_does_not_count(path: Path, crashed: None) -> None:
    [file] = files(path)
    plot = selection.PlotMark.of(b"png", 1, 1)
    file.write_text(f"99999999999999999999 a\n1 1 {plot.digest}\n")
    pane = selection.Publisher(path)
    pane.set("a")
    assert selection.read_with_plot(path) == ("a", None)
    pane.close()
