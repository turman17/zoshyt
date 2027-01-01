import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import nbformat
import pytest
from nbformat import NotebookNode
from nbformat.v4 import new_code_cell, new_output

from zoshyt import store


@pytest.fixture(autouse=True)
def runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JUPYTER_RUNTIME_DIR", str(tmp_path / "runtime"))


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "nb.ipynb"


def write_v4(path: Path, minor: int, cells: list[dict]) -> None:
    data = {"nbformat": 4, "nbformat_minor": minor, "metadata": {}, "cells": cells}
    path.write_text(json.dumps(data))


def markdown(**extra: str) -> dict:
    return {"cell_type": "markdown", "metadata": {}, "source": "x", **extra}


def test_add_creates_valid_notebook(path: Path) -> None:
    number, cell_id = store.add_cell(path, "x = 1")
    nb = nbformat.read(path, as_version=4)
    nbformat.validate(nb)
    assert (number, nb.cells[0].id, nb.cells[0].source) == (1, cell_id, "x = 1")
    assert nb.metadata.kernelspec.name == "python3"


def test_add_appends_markdown(path: Path) -> None:
    store.add_cell(path, "x = 1")
    number, _ = store.add_cell(path, "# Title", markdown=True)
    assert number == 2
    assert [c.cell_type for c in store.load(path).cells] == ["code", "markdown"]


def test_simultaneous_adds_lose_no_cell(path: Path) -> None:
    code = "import sys; from zoshyt import store; store.add_cell(sys.argv[1], sys.argv[2])"
    procs = [subprocess.Popen([sys.executable, "-c", code, str(path), f"c{i}"]) for i in range(20)]
    assert [p.wait(timeout=60) for p in procs] == [0] * 20
    assert {c.source for c in store.load(path).cells} == {f"c{i}" for i in range(20)}


@pytest.mark.parametrize(
    "content", ["", "[]", "{}", '{"nbformat": 4}', '{"nbformat": 3}', "\udcff"]
)
def test_unreadable_file_raises_clear_error_and_is_untouched(path: Path, content: str) -> None:
    raw = content.encode("utf-8", "surrogateescape")
    path.write_bytes(raw)
    with pytest.raises(store.NotebookError, match="nb.ipynb"):
        store.load(path)
    with pytest.raises(store.NotebookError):
        store.add_cell(path, "x")
    assert path.read_bytes() == raw


def test_half_written_file_raises_clear_error(path: Path) -> None:
    store.add_cell(path, "x = 1")
    text = path.read_text()
    path.write_text(text[: len(text) // 2])
    with pytest.raises(store.NotebookError, match="half-written"):
        store.load(path)


def test_missing_file_raises_clear_error(path: Path) -> None:
    with pytest.raises(store.NotebookError, match="not found"):
        store.load(path)
    with pytest.raises(store.NotebookError, match="not found"):
        store.edit_cell(path, 1, "x")
    assert not path.exists()


def test_edit_replaces_source_and_clears_output(path: Path) -> None:
    _, cell_id = store.add_cell(path, "old")
    store.set_outputs(path, cell_id, [new_output("stream", text="hi")], 3, source="old")
    assert store.edit_cell(path, 1, "new") == cell_id
    cell = store.load(path).cells[0]
    assert (cell.id, cell.source, cell.outputs, cell.execution_count) == (cell_id, "new", [], None)


@pytest.mark.parametrize("number", [0, -1, 2])
def test_edit_unknown_number_raises(path: Path, number: int) -> None:
    store.add_cell(path, "x")
    with pytest.raises(store.NotebookError, match=f"no cell {number}"):
        store.edit_cell(path, number, "y")


def test_find_cell_checks_the_id(path: Path) -> None:
    ids = [store.add_cell(path, source)[1] for source in ("a", "b")]
    assert store.find_cell(path, 2).source == "b"
    assert store.find_cell(path, 2, ids[1]).source == "b"
    with pytest.raises(store.NotebookError, match=f"cell 2 does not have the id {ids[0]}; cell 1"):
        store.find_cell(path, 2, ids[0])
    with pytest.raises(store.NotebookError, match="the id gone; no cell does"):
        store.find_cell(path, 2, "gone")
    with pytest.raises(store.NotebookError, match=f"cell 3 does not have the id {ids[1]}; cell 2"):
        store.find_cell(path, 3, ids[1])


def test_a_guarded_edit_of_a_shifted_number_writes_nothing(path: Path) -> None:
    _, cell_id = store.add_cell(path, "old")
    nb = store.load(path)
    nb.cells.insert(0, new_code_cell("by the person"))
    nbformat.write(nb, path)
    before = path.read_bytes(), path.stat()
    with pytest.raises(store.NotebookError, match="; cell 2 does"):
        store.edit_cell(path, 1, "new", if_id=cell_id)
    assert (path.read_bytes(), path.stat()) == before
    assert store.edit_cell(path, 2, "new", if_id=cell_id) == cell_id
    assert [c.source for c in store.load(path).cells] == ["by the person", "new"]


def test_an_id_that_only_says_where_a_cell_is_guards_nothing(path: Path) -> None:
    write_v4(path, 4, [markdown(), markdown()])
    assert store.load(path).cells[0].id == "cell-1"
    before = path.read_bytes()
    with pytest.raises(store.NotebookError, match="no cell does"):
        store.edit_cell(path, 1, "new", if_id="cell-1")
    assert path.read_bytes() == before


def test_set_outputs_follows_a_moved_cell(path: Path) -> None:
    _, cell_id = store.add_cell(path, "first")
    store.add_cell(path, "second")
    nb = nbformat.read(path, as_version=4)
    nb.cells.reverse()
    nbformat.write(nb, path)
    store.set_outputs(path, cell_id, [new_output("stream", text="hi")], 1, source="first")
    assert [len(c.outputs) for c in store.load(path).cells] == [0, 1]


def test_set_outputs_on_deleted_cell_raises(path: Path) -> None:
    store.add_cell(path, "x")
    with pytest.raises(store.NotebookError, match="no longer"):
        store.set_outputs(path, "gone", [], None, source="x")


def test_set_outputs_on_edited_cell_raises_and_writes_nothing(path: Path) -> None:
    _, cell_id = store.add_cell(path, "old")
    store.edit_cell(path, 1, "new")
    before = path.read_bytes()
    with pytest.raises(store.NotebookError, match="edited while it ran"):
        store.set_outputs(path, cell_id, [new_output("stream", text="hi")], 1, source="old")
    assert path.read_bytes() == before


def test_invalid_outputs_are_not_written(path: Path) -> None:
    _, cell_id = store.add_cell(path, "x")
    before = path.read_bytes()
    with pytest.raises(store.NotebookError):
        store.set_outputs(path, cell_id, [{"output_type": "bogus"}], 1, source="x")
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("minor", "cells"),
    [
        (4, [markdown(), markdown()]),
        (5, [markdown(id="cell-2"), markdown(), markdown(id="cell-2")]),
    ],
)
def test_missing_or_duplicate_ids_become_stable_and_unique(
    path: Path, minor: int, cells: list[dict]
) -> None:
    write_v4(path, minor, cells)
    ids = [c.id for c in store.load(path).cells]
    assert len(set(ids)) == len(cells)
    assert ids == [c.id for c in store.load(path).cells]
    store.add_cell(path, "x")
    assert ids == [c.id for c in store.load(path).cells][:-1]


def test_write_keeps_symlink_and_permissions(path: Path, tmp_path: Path) -> None:
    store.add_cell(path, "x")
    path.chmod(0o640)
    link = tmp_path / "link.ipynb"
    link.symlink_to(path)
    store.add_cell(link, "y")
    assert link.is_symlink()
    assert len(store.load(path).cells) == 2
    assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_new_file_respects_umask(path: Path) -> None:
    old = os.umask(0o022)
    try:
        store.add_cell(path, "x")
    finally:
        os.umask(old)
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


def test_no_stray_files_next_to_notebook(path: Path) -> None:
    store.add_cell(path, "x")
    assert {p.name for p in path.parent.iterdir()} == {"nb.ipynb", "runtime"}
    assert stat.S_IMODE(store.runtime_path(path, ".lock").parent.stat().st_mode) == 0o700


def test_runtime_path_is_the_same_through_a_symlink(path: Path, tmp_path: Path) -> None:
    link = tmp_path / "link.ipynb"
    link.symlink_to(path)
    assert store.runtime_path(link, ".json") == store.runtime_path(path, ".json")


def other_spellings(path: Path) -> list[Path]:
    """Names that some file systems treat as the same file."""
    return [path.with_name("ЗОШИТ É.ipynb"), path.with_name("зошит e\u0301.ipynb")]


def test_simultaneous_adds_through_other_spellings_lose_no_cell(tmp_path: Path) -> None:
    path = tmp_path / "Зошит é.ipynb"
    spellings = [path, *other_spellings(path)]
    # Also where they are different files: then each file must get all of its own cells.
    code = "import sys; from zoshyt import store; print(store.add_cell(*sys.argv[1:])[0])"
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", code, str(spellings[i % 3]), f"c{i}"], stdout=subprocess.PIPE
        )
        for i in range(16)
    ]
    numbers = [int(p.communicate(timeout=60)[0]) for p in procs]
    files = list(tmp_path.glob("*.ipynb"))
    assert sum(len(store.load(f).cells) for f in files) == 16
    if len(files) == 1:
        assert sorted(numbers) == list(range(1, 17))


def test_runtime_path_is_shared_only_by_spellings_of_one_file(tmp_path: Path) -> None:
    folder = tmp_path / "Folder"
    folder.mkdir()
    path = folder / "Зошит é.ipynb"
    store.add_cell(path, "x")
    spellings = other_spellings(path)
    spellings += [tmp_path / "FOLDER" / p.name for p in spellings]
    for other in spellings:
        same_file = other.exists()
        same_key = store.runtime_path(other, ".pid") == store.runtime_path(path, ".pid")
        assert same_key == same_file
        if same_file:
            store.add_cell(other, "y")  # replaces the file, but must not rename it
    assert [p.name for p in folder.iterdir()] == [path.name]


def test_runtime_path_survives_a_listing_that_misses_the_file(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Listing a folder while the file in it is replaced may skip the file."""
    other = path.with_name("NB.ipynb")
    store.add_cell(path, "x")
    if not other.exists():
        pytest.skip("names are case-sensitive here")
    wanted = store.runtime_path(path, "")
    listdir, missed = os.listdir, []

    def miss_once(folder: str) -> list[str]:
        names = listdir(folder)
        if path.name in names and not missed:
            missed.append(names.remove(path.name))
        return names

    monkeypatch.setattr(os, "listdir", miss_once)
    assert store.runtime_path(other, "") == wanted
    assert missed


def test_about_is_kept_until_the_code_changes(path: Path) -> None:
    store.add_cell(path, "x = 1", about="Sets x.")
    assert store.about(store.load(path).cells[0]) == "Sets x."
    store.edit_cell(path, 1, "x = 2")
    assert store.about(store.load(path).cells[0]) is None
    store.edit_cell(path, 1, "x = 3", about="Sets x to three.")
    cell = store.load(path).cells[0]
    assert store.about(cell) == "Sets x to three."
    assert set(cell.metadata) == {"zoshyt"}


def test_cell_without_about_has_no_metadata(path: Path) -> None:
    store.add_cell(path, "x")
    cell = store.load(path).cells[0]
    assert store.about(cell) is None
    assert cell.metadata == {}


FINGERPRINT = hashlib.sha256(b"x").hexdigest()


@pytest.mark.parametrize(
    "ours",
    [
        None,
        "text",
        [1],
        {},
        {"about": "Text."},
        {"source": FINGERPRINT},
        {"about": 5, "source": FINGERPRINT},
        {"about": ["Text."], "source": FINGERPRINT},
        {"about": " \n", "source": FINGERPRINT},
        {"about": "\u202e\x1b[31m\x07\ud800", "source": FINGERPRINT},
        {"about": "Text.", "source": [FINGERPRINT]},
    ],
)
def test_malformed_about_is_ignored_and_can_be_replaced(path: Path, ours: object) -> None:
    cell = {"cell_type": "code", "source": "x", "outputs": [], "execution_count": None, "id": "a"}
    write_v4(path, 5, [{**cell, "metadata": {"zoshyt": ours}}])
    assert store.about(store.load(path).cells[0]) is None
    store.set_abouts(path, {"a": ("x", "New.")})
    assert store.about(store.load(path).cells[0]) == "New."


def test_about_tolerates_code_that_is_not_valid_unicode(path: Path) -> None:
    write_v4(path, 5, [markdown(id="a", source="\ud800")])
    assert store.about(store.load(path).cells[0]) is None


def test_set_abouts_skips_changed_and_missing_cells(path: Path) -> None:
    _, first = store.add_cell(path, "a")
    _, second = store.add_cell(path, "b")
    store.set_abouts(path, {first: ("a", "A."), second: ("old", "B."), "gone": ("c", "C.")})
    assert [store.about(c) for c in store.load(path).cells] == ["A.", None]


def test_set_abouts_writes_nothing_if_no_cell_is_left(path: Path) -> None:
    _, cell_id = store.add_cell(path, "new")
    before = path.stat()
    store.set_abouts(path, {cell_id: ("old", "Old."), "gone": ("x", "X.")})
    after = path.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_set_abouts_keeps_output_and_other_metadata(path: Path) -> None:
    _, cell_id = store.add_cell(path, "x")
    store.set_outputs(path, cell_id, [new_output("stream", text="hi")], 3, source="x")
    nb = nbformat.read(path, as_version=4)
    nb.cells[0].metadata = {"tags": ["t"], "zoshyt": {"other": 1}}
    nbformat.write(nb, path)
    store.set_abouts(path, {cell_id: ("x", "Shows x.")})
    cell = store.load(path).cells[0]
    assert (cell.execution_count, len(cell.outputs), cell.metadata.tags) == (3, 1, ["t"])
    assert (cell.metadata.zoshyt.other, store.about(cell)) == (1, "Shows x.")


def test_set_abouts_keeps_an_explanation_that_is_there_by_now(path: Path) -> None:
    _, first = store.add_cell(path, "a", about="From the agent.")
    _, second = store.add_cell(path, "b")
    store.set_abouts(path, {first: ("a", "Generated."), second: ("b", "B.")})
    assert [store.about(c) for c in store.load(path).cells] == ["From the agent.", "B."]


def test_set_abouts_tells_which_cells_still_had_their_code(path: Path) -> None:
    _, same = store.add_cell(path, "a")
    _, explained = store.add_cell(path, "b", about="Known.")
    _, changed = store.add_cell(path, "c")
    abouts = {same: ("a", "A."), explained: ("b", "B."), changed: ("old", "C."), "gone": ("d", "D")}
    assert store.set_abouts(path, abouts) == {same, explained}


def edit_before_replacing(path: Path, monkeypatch: pytest.MonkeyPatch, times: int) -> list[str]:
    """Let an editor that knows no lock save a new cell just before zoshyt replaces the file."""
    added: list[str] = []
    fsync = os.fsync

    def edit(fd: int) -> None:
        fsync(fd)
        if len(added) < times:
            nb = nbformat.read(path, as_version=4)
            added.append(f"new {len(added)}")
            nb.cells.append(new_code_cell(added[-1]))
            nbformat.write(nb, path)

    monkeypatch.setattr(os, "fsync", edit)
    return added


def test_set_abouts_keeps_a_change_by_another_program(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, cell_id = store.add_cell(path, "x")
    edit_before_replacing(path, monkeypatch, 1)
    store.set_abouts(path, {cell_id: ("x", "Shows x.")})
    cells = store.load(path).cells
    assert [(c.source, store.about(c)) for c in cells] == [("x", "Shows x."), ("new 0", None)]


def test_set_abouts_gives_up_on_a_file_that_keeps_changing(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, cell_id = store.add_cell(path, "x")
    added = edit_before_replacing(path, monkeypatch, 100)
    with pytest.raises(store.NotebookError, match="keeps changing"):
        store.set_abouts(path, {cell_id: ("x", "Shows x.")})
    assert 1 < len(added) < 10
    cells = store.load(path).cells
    assert [c.source for c in cells] == ["x", *added]
    assert store.about(cells[0]) is None
    assert not list(path.parent.glob(".*.tmp"))


def test_about_has_no_codes_and_keeps_its_lines(path: Path) -> None:
    store.add_cell(path, "x", about="Sets\x1b[31m \u202ex.\rThen\u2066 y.\r\nEnd.")
    text = store.about(store.load(path).cells[0])
    assert text is not None
    assert text.split() == ["Sets", "x.", "Then", "y.", "End."]
    assert "\u202e" not in text and "\x1b" not in text


def test_replace_source_follows_a_moved_cell_and_clears_its_output(path: Path) -> None:
    store.add_cell(path, "other")
    _, cell_id = store.add_cell(path, "old", about="Old.")
    store.set_outputs(path, cell_id, [new_output("stream", text="1\n")], 3, source="old")
    nb = store.load(path)
    nb.cells.insert(0, nb.cells.pop())
    nbformat.write(nb, path)

    assert store.replace_source(path, cell_id, "new", expected="old")
    first, second = store.load(path).cells
    assert (first.id, first.source, first.outputs) == (cell_id, "new", [])
    assert first.execution_count is None
    assert store.about(first) is None  # it was about the old code
    assert second.source == "other"


def test_replace_source_works_on_markdown(path: Path) -> None:
    _, cell_id = store.add_cell(path, "# Old", markdown=True)
    assert store.replace_source(path, cell_id, "# New", expected="# Old")
    assert store.load(path).cells[0].source == "# New"


@pytest.mark.parametrize("gone", [False, True])
def test_replace_source_leaves_a_cell_that_changed_or_is_gone(path: Path, gone: bool) -> None:
    _, cell_id = store.add_cell(path, "old")
    store.add_cell(path, "other")
    if gone:
        nb = store.load(path)
        del nb.cells[0]
        nbformat.write(nb, path)
    else:
        store.edit_cell(path, 1, "by the agent")
    before = path.read_bytes()
    assert not store.replace_source(path, cell_id, "mine", expected="old")
    assert path.read_bytes() == before


def test_replace_source_keeps_the_output_of_the_same_change_by_another(path: Path) -> None:
    _, cell_id = store.add_cell(path, "old")
    store.edit_cell(path, 1, "new")
    store.set_outputs(path, cell_id, [new_output("stream", text="1\n")], 1, source="new")
    before = path.read_bytes()
    assert store.replace_source(path, cell_id, "new", expected="old")
    assert path.read_bytes() == before


def test_replace_source_keeps_a_change_by_another_program(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, cell_id = store.add_cell(path, "old")
    edit_before_replacing(path, monkeypatch, 1)
    assert store.replace_source(path, cell_id, "new", expected="old")
    assert [c.source for c in store.load(path).cells] == ["new", "new 0"]


def test_replace_source_gives_up_on_a_file_that_keeps_changing(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, cell_id = store.add_cell(path, "old")
    added = edit_before_replacing(path, monkeypatch, 100)
    with pytest.raises(store.NotebookError, match="keeps changing"):
        store.replace_source(path, cell_id, "new", expected="old")
    assert [c.source for c in store.load(path).cells] == ["old", *added]


def test_insert_below_follows_a_moved_cell_and_leaves_the_others(path: Path) -> None:
    _, anchor = store.add_cell(path, "anchor")
    store.add_cell(path, "other")
    store.set_outputs(path, anchor, [new_output("stream", text="1\n")], 3, source="anchor")
    nb = store.load(path)
    nb.cells.reverse()
    nbformat.write(nb, path)
    store.add_cell(path, "by the agent")
    before = store.load(path).cells

    new_id = store.insert_below(path, anchor, "new")
    cells = store.load(path).cells
    assert [c.source for c in cells] == ["other", "anchor", "new", "by the agent"]
    new = cells.pop(2)
    assert (new.id, new.cell_type, new.outputs, new.execution_count) == (new_id, "code", [], None)
    assert cells == before


def test_insert_below_a_missing_cell_writes_nothing(path: Path) -> None:
    store.add_cell(path, "other")
    before = path.read_bytes()
    assert store.insert_below(path, "gone", "new") is None
    assert path.read_bytes() == before


def test_insert_below_a_cell_without_an_id_needs_the_same_cells(path: Path) -> None:
    write_v4(path, 4, [markdown(), markdown()])
    opened = store.load(path)
    write_v4(path, 4, [markdown(), markdown(), markdown()])
    before = path.read_bytes()
    assert store.insert_below(path, "cell-1", "new", only_in=opened) is None
    assert store.insert_below(path, "cell-1", "new") is None  # it had an id before
    assert path.read_bytes() == before
    write_v4(path, 4, [markdown(), markdown()])
    assert store.insert_below(path, "cell-1", "new", only_in=opened)
    assert [c.source for c in store.load(path).cells] == ["x", "new", "x"]


def test_insert_below_keeps_a_change_by_another_program(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, cell_id = store.add_cell(path, "anchor")
    edit_before_replacing(path, monkeypatch, 1)
    assert store.insert_below(path, cell_id, "new")
    assert [c.source for c in store.load(path).cells] == ["anchor", "new", "new 0"]


def test_insert_below_gives_up_on_a_file_that_keeps_changing(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, cell_id = store.add_cell(path, "anchor")
    added = edit_before_replacing(path, monkeypatch, 100)
    with pytest.raises(store.NotebookError, match="keeps changing"):
        store.insert_below(path, cell_id, "new")
    assert [c.source for c in store.load(path).cells] == ["anchor", *added]


def test_simultaneous_adds_and_insertions_lose_no_cell(path: Path) -> None:
    _, cell_id = store.add_cell(path, "anchor")
    add = "import sys; from zoshyt import store; store.add_cell(sys.argv[1], 'added')"
    procs = [subprocess.Popen([sys.executable, "-c", add, str(path)]) for _ in range(8)]
    for _ in range(8):
        assert store.insert_below(path, cell_id, "inserted")
    assert [p.wait(timeout=60) for p in procs] == [0] * 8
    sources = [c.source for c in store.load(path).cells]
    assert sources == ["anchor"] + ["inserted"] * 8 + ["added"] * 8


def with_result(path: Path, source: str, text: str = "1\n", about: str | None = None) -> str:
    """Add a cell that has run, and return its id."""
    _, cell_id = store.add_cell(path, source, about=about)
    store.set_outputs(path, cell_id, [new_output("stream", text=text)], 1, source=source)
    return cell_id


def skip_notes(path: Path) -> list[str | None]:
    return [store.skip_note(cell) for cell in store.load(path).cells]


NOTE = "Earlier output · run stopped at cell 2"


def test_mark_skipped_marks_only_later_code_cells_with_output(path: Path) -> None:
    for source in "abc":
        with_result(path, source)
    store.add_cell(path, "# Text", markdown=True)
    store.add_cell(path, "never run")
    before = store.load(path)
    with_result(path, "added meanwhile")
    store.mark_skipped(path, before, 2)
    assert skip_notes(path) == [None, None, NOTE, None, None, None]
    nbformat.validate(nbformat.read(path, as_version=4))


def test_mark_skipped_keeps_results_and_other_metadata(path: Path) -> None:
    with_result(path, "a")
    with_result(path, "b")
    with_result(path, "c", about="Shows c.")
    nb = store.load(path)
    nb.cells[2].metadata.tags = ["mine"]
    nb.cells[2].metadata.zoshyt.other = 1
    nbformat.write(nb, path)
    before = store.load(path)
    store.mark_skipped(path, before, 2)
    cell = store.load(path).cells[2]
    assert store.skip_note(cell) == NOTE
    assert (cell.outputs, cell.execution_count) == (before.cells[2].outputs, 1)
    assert (cell.metadata.tags, cell.metadata.zoshyt.other) == (["mine"], 1)
    assert store.about(cell) == "Shows c."


def test_mark_skipped_leaves_a_result_that_changed_meanwhile(path: Path) -> None:
    with_result(path, "a")
    changed = with_result(path, "b")
    edited = with_result(path, "c")
    before = store.load(path)
    store.set_outputs(path, changed, [new_output("stream", text="2\n")], 1, source="b")
    assert store.replace_source(path, edited, "new", expected="c")
    content = path.read_bytes()
    store.mark_skipped(path, before, 1)
    assert path.read_bytes() == content


def test_mark_skipped_keeps_a_change_by_another_program(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for source in "abc":
        with_result(path, source)
    edit_before_replacing(path, monkeypatch, 1)
    store.mark_skipped(path, store.load(path), 2)
    assert [c.source for c in store.load(path).cells] == ["a", "b", "c", "new 0"]
    assert skip_notes(path) == [None, None, NOTE, None]


def marked(path: Path) -> NotebookNode:
    """A notebook whose third and last cell was skipped."""
    for source in "abc":
        with_result(path, source, about=f"Shows {source}.")
    store.mark_skipped(path, store.load(path), 2)
    return store.load(path)


def test_skip_note_stays_with_a_moved_cell(path: Path) -> None:
    nb = marked(path)
    nb.cells.insert(0, nb.cells.pop())
    nbformat.write(nb, path)
    assert skip_notes(path) == [NOTE, None, None]


@pytest.mark.parametrize("change", ["id", "source", "execution_count", "outputs"])
def test_skip_note_is_ignored_if_the_cell_differs(path: Path, change: str) -> None:
    nb = marked(path)
    new = {"id": "copy", "source": "d", "execution_count": 2}
    nb.cells[2][change] = new.get(change, [new_output("stream", text="2\n")])
    nbformat.write(nb, path)
    assert skip_notes(path) == [None, None, None]


@pytest.mark.parametrize("number", [0, -1, True, "2", 2.5, None])
def test_skip_note_ignores_an_invalid_number(path: Path, number: object) -> None:
    nb = marked(path)
    nb.cells[2].metadata.zoshyt.skipped.stopped_at = number
    assert store.skip_note(nb.cells[2]) is None


@pytest.mark.parametrize("ours", ["text", {"skipped": "text"}, {"skipped": {}}])
def test_skip_note_ignores_metadata_of_another_form(path: Path, ours: object) -> None:
    nb = marked(path)
    nb.cells[2].metadata.zoshyt = ours
    assert store.skip_note(nb.cells[2]) is None


def test_new_outputs_clear_the_mark_even_if_identical(path: Path) -> None:
    cell = marked(path).cells[2]
    store.set_outputs(path, cell.id, cell.outputs, cell.execution_count, source="c")
    after = store.load(path).cells[2]
    assert "skipped" not in after.metadata.zoshyt
    assert store.about(after) == "Shows c."


def test_new_source_clears_the_mark(path: Path) -> None:
    marked(path)
    store.edit_cell(path, 3, "c")
    assert "skipped" not in store.load(path).cells[2].metadata.zoshyt


def test_a_cleared_mark_leaves_no_empty_metadata(path: Path) -> None:
    with_result(path, "a")
    cell_id = with_result(path, "b")
    store.mark_skipped(path, store.load(path), 1)
    store.set_outputs(path, cell_id, [], None, source="b")
    assert store.load(path).cells[1].metadata == {}


def test_a_new_explanation_keeps_the_mark(path: Path) -> None:
    with_result(path, "a")
    cell_id = with_result(path, "b")
    store.mark_skipped(path, store.load(path), 1)
    store.set_abouts(path, {cell_id: ("b", "Shows b.")})
    assert skip_notes(path) == [None, "Earlier output · run stopped at cell 1"]
