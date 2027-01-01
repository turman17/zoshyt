import base64
import fcntl
import os
import queue
import select
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
import zlib
from collections.abc import Callable, Iterator
from itertools import pairwise
from pathlib import Path

import nbformat
import pytest
from nbformat import NotebookNode
from nbformat.v4 import new_code_cell, new_markdown_cell, new_notebook, new_output
from rich.cells import cell_len
from rich.segment import Segment

from zoshyt import explain, kernel, selection, store
from zoshyt.explain import ExplainError
from zoshyt.pictures import Picture, PictureError
from zoshyt.store import NotebookError
from zoshyt.viewer import app, editor, texts
from zoshyt.viewer.app import Click, Keys, View, draw
from zoshyt.viewer.kitty import Images
from zoshyt.viewer.layout import CellSize, Size, Slice
from zoshyt.viewer.pane import Pane as BasePane
from zoshyt.viewer.render import Full, Output, Page, Plot, Row

CELL = CellSize(10, 20)


def _png(width: int = 400, height: int = 200) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    pixels = zlib.compress(b"\0" * (width + 1) * height)
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")
    )


def _code(name: str, lines: int = 3) -> NotebookNode:
    cell = new_code_cell("\n".join(f"{name}_{i}" for i in range(lines)))
    cell.id = name
    return cell


def _plot(name: str, *pngs: bytes) -> NotebookNode:
    cell = _code(name, 1)
    cell.outputs = [
        new_output("display_data", {"image/png": base64.b64encode(p).decode()}) for p in pngs
    ]
    return cell


def _printed(name: str, *texts: str) -> NotebookNode:
    """A cell whose outputs are texts, each one apart from the others."""
    cell = _code(name, 1)
    cell.outputs = [new_output("display_data", {"text/plain": text}) for text in texts]
    return cell


def _numbered(count: int, name: str = "line") -> str:
    return "\n".join(f"{name} {i}" for i in range(count))


def _table(name: str, rows: int, *, head: int = 1, text: str = "n") -> NotebookNode:
    """A cell with a table of two columns; `head` is how many rows its head has."""
    top = "".join(f"<tr><th>head{i}</th><th>value</th></tr>" for i in range(head))
    body = "".join(f"<tr><td>{text}{i}</td><td>{i}</td></tr>" for i in range(rows))
    cell = _code(name, 1)
    html = f"<table><thead>{top}</thead><tbody>{body}</tbody></table>"
    cell.outputs = [new_output("display_data", {"text/html": html, "text/plain": "x"})]
    return cell


def _save(path: Path, *cells: NotebookNode) -> None:
    """Replace the file as zoshyt does, so that its inode changes."""
    temp = path.with_suffix(".tmp")
    nbformat.write(new_notebook(cells=list(cells)), temp)
    temp.replace(path)


def _open(path: Path, columns: int = 60, lines: int = 11, cell: CellSize | None = CELL) -> View:
    view = View(path)
    view.resize(columns, lines, cell)
    view.poll()
    return view


def _text(view: View) -> list[str]:
    """The pane without colours; the last line is the status line."""
    lines = view.lines()
    return [
        "".join(part.partition("m")[2] if i else part for i, part in enumerate(line.split("\x1b[")))
        for line in lines
    ]


def _press(view: View, *keys: str) -> None:
    """Press keys. "row" is none: it scrolls the page by one row, to test places exactly."""
    for key in keys:
        if key == "row":
            view._scroll_to(view.scroll + 1)
        else:
            view.press(key)


@pytest.fixture(autouse=True)
def bin_folder(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The only folder on PATH, also for panes, so that nothing here can start a real `claude`."""
    folder = tmp_path_factory.mktemp("bin")
    monkeypatch.setenv("PATH", str(folder))
    # Nor the real editor.
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.delenv("EDITOR", raising=False)
    return folder


@pytest.fixture
def path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("JUPYTER_RUNTIME_DIR", str(tmp_path / "runtime"))
    return tmp_path / "demo.ipynb"


@pytest.fixture
def ten(path: Path) -> Path:
    """Ten cells of 3 rows, each followed by a blank row: 39 rows."""
    _save(path, *(_code(f"c{i}") for i in range(10)))
    return path


# Keys


@pytest.mark.parametrize(
    ("data", "key"),
    [
        (b"\x1b[A", "up"),
        (b"\x1bOB", "down"),
        (b"\x1b[C", "right"),
        (b"\x1bOD", "left"),
        (b"\x1b[5~", "pageup"),
        (b"\x1b[6~", "pagedown"),
        (b"\r", "enter"),
        (b"\n", "enter"),
        (b"j", "j"),
    ],
)
def test_keys_are_read_even_one_byte_at_a_time(data: bytes, key: str) -> None:
    keys = Keys()
    assert keys.feed(data) == [key]
    assert [k for i in range(len(data)) for k in keys.feed(data[i : i + 1])] == [key]
    assert not keys.pending


def test_several_keys_in_one_read() -> None:
    assert Keys().feed(b"j\x1b[Bk\x1b[") == ["j", "down", "k"]


def test_a_lone_escape_is_a_key_only_after_a_pause() -> None:
    keys = Keys()
    assert keys.feed(b"\x1b") == []
    assert keys.pending
    assert keys.flush() == ["esc"]
    assert not keys.pending


def test_a_late_terminal_reply_is_not_read_as_keys() -> None:
    keys = Keys()
    assert keys.feed(b"\x1b_Gi=31;O") == []
    assert keys.feed(b"K\x1b") == []
    assert keys.feed(b"\\\x1b[6;20;10tj") == ["j"]


_COLOUR = b"\x1b]11;rgb:1c1c/1c1c/1c1c"


@pytest.mark.parametrize("end", [b"\x07", b"\x1b\\"])
@pytest.mark.parametrize("at", range(1, len(_COLOUR) + 1))
def test_a_reply_split_by_a_pause_is_never_read_as_keys(at: int, end: bytes) -> None:
    keys = Keys()
    reply = _COLOUR + end
    events = keys.feed(reply[:at]) + keys.flush()
    events += keys.feed(reply[at : at + 3]) + keys.flush()  # and by a second one
    events += keys.feed(reply[at + 3 :]) + keys.flush()
    # After the first byte alone, nothing tells it from the Esc key.
    assert events == (["esc"] if at == 1 else [])
    assert keys.feed(b"j") == ["j"]


@pytest.mark.parametrize("start", [b"\x1bP1+r", b"\x1b_Gi=31;", b"\x1bXr", b"\x1b^r"])
def test_every_kind_of_string_is_skipped_across_pauses(start: bytes) -> None:
    keys = Keys()
    assert keys.feed(start) + keys.flush() == []
    assert keys.feed(b"rrc") + keys.flush() == []
    assert keys.feed(b"r\x1b") == []
    assert keys.feed(b"\\j") == ["j"]


def test_a_reply_without_an_end_gives_the_keyboard_back(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 100.0
    monkeypatch.setattr(app.time, "monotonic", lambda: now)
    keys = Keys()
    assert keys.feed(_COLOUR) + keys.feed(b"r") == []
    now += app._STRING_SECONDS + 0.1
    assert keys.feed(b"j") == ["j"]
    assert keys.feed(_COLOUR + b"r" * app._STRING_BYTES) == []  # dropped, not read as keys
    assert keys.feed(b"j") == ["j"]
    assert keys.feed(_COLOUR) + keys.feed(b"\x1b") + keys.flush() == []  # Esc gives up too
    assert keys.feed(b"j") == ["j"]
    assert keys.feed(_COLOUR) + keys.feed(b"\x1b[Aj") == ["up", "j"]


@pytest.mark.parametrize("key", [b"]", b"P", b"X", b"^", b"_"])
def test_alt_with_a_key_that_starts_a_string_does_not_hold_up_the_next(key: bytes) -> None:
    keys = Keys()
    assert keys.feed(b"\x1b" + key) + keys.flush() == []
    assert keys.feed(b"r") == ["r"]


def test_keys_after_escape_and_alt_work() -> None:
    keys = Keys()
    assert keys.feed(b"\x1b") + keys.flush() + keys.feed(b"r") == ["esc", "r"]
    assert keys.feed(b"\x1bj") == ["esc", "j"]


def test_unknown_sequences_are_ignored() -> None:
    assert Keys().feed(b"\x1b[1;5C\x1b[299~\xd0\xb9j") == ["j"]


@pytest.mark.parametrize(
    ("data", "event"),
    [
        (b"\x1b[<64;5;7M", "wheelup"),
        (b"\x1b[<65;5;7M", "wheeldown"),
        (b"\x1b[<81;5;7M", "wheeldown"),  # with Ctrl
        (b"\x1b[<66;5;7M", "wheelleft"),
        (b"\x1b[<67;5;7M", "wheelright"),
        (b"\x1b[<0;5;7M", Click(row=6, column=4)),
        (b"\x1b[<0;223;1000M", Click(row=999, column=222)),
    ],
)
def test_mouse_events_are_read_even_one_byte_at_a_time(data: bytes, event: str | Click) -> None:
    keys = Keys()
    assert keys.feed(data) == [event]
    assert [e for i in range(len(data)) for e in keys.feed(data[i : i + 1])] == [event]


@pytest.mark.parametrize(
    "data",
    [
        b"\x1b[<0;5;7m",  # release
        b"\x1b[<1;5;7M",  # middle button
        b"\x1b[<2;5;7M",  # right button
        b"\x1b[<4;5;7M",  # Shift
        b"\x1b[<8;5;7M",  # Alt
        b"\x1b[<16;5;7M",  # Ctrl
        b"\x1b[<32;5;7M",  # motion
        b"\x1b[<128;5;7M",  # extra button
        b"\x1b[<0;5M",
        b"\x1b[<0;" + b"9" * 5000 + b";7M",
    ],
)
def test_other_mouse_events_are_ignored(data: bytes) -> None:
    assert Keys().feed(data + b"j") == ["j"]


def test_paste_markers_split_one_byte_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 100.0
    monkeypatch.setattr(app.time, "monotonic", lambda: now)
    keys = Keys()
    events = []
    for byte in b"\x1b[200~r\x03q\x1b[201~":
        now += 0.01
        events.extend(keys.feed(bytes([byte])))
    assert events == ["paste"]
    assert keys.feed(b"q") == []
    now += 0.051
    assert keys.feed(b"q") == ["q"]


@pytest.mark.parametrize(
    ("data", "event"),
    [(b"q", "q"), (b"\x03", "interrupt-terminal"), (b"\x1b[<00065;12345;12345M", "wheeldown")],
)
def test_a_paste_without_an_end_recovers_during_steady_input(
    monkeypatch: pytest.MonkeyPatch, data: bytes, event: str
) -> None:
    now = 100.0
    monkeypatch.setattr(app.time, "monotonic", lambda: now)
    keys = Keys()
    assert keys.feed(b"\x1b[200~bar") == ["paste"]
    now += 1
    assert keys.feed(data) == []
    now += 1
    assert keys.feed(data) == [event]
    now += 1
    assert keys.feed(data) == [event]


def test_wheel_events_do_not_extend_the_delay_after_a_paste(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 100.0
    monkeypatch.setattr(app.time, "monotonic", lambda: now)
    keys = Keys()
    wheel = b"\x1b[<65;5;7M"
    assert keys.feed(b"\x1b[200~bar\x1b[201~" + wheel) == ["paste"]
    now = 100.030
    assert keys.feed(wheel) == []
    now = 100.049
    assert keys.feed(b"r") == []
    now = 100.050
    assert keys.feed(wheel) == ["wheeldown"]


def test_a_long_paste_can_keep_arriving_across_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 100.0
    monkeypatch.setattr(app.time, "monotonic", lambda: now)
    keys = Keys()
    read = b"r" * 1024
    assert keys.feed(b"\x1b[200~" + read[:1018]) == ["paste"]
    now = 101.5
    assert keys.feed(read) == []
    now = 102.1  # already more than two seconds since the opener
    assert keys.feed(b"e\x03q\x1b[20") == []
    now = 102.2
    assert keys.feed(b"1~") == []
    now = 102.251
    assert keys.feed(b"j") == ["j"]


def test_ctrl_z_does_not_send_a_pane_key() -> None:
    assert Keys().feed(b"\x1a") == []


# Scrolling and selection


def test_opens_at_the_top_with_the_first_cell_selected(ten: Path) -> None:
    text = _text(_open(ten))
    assert len(text) == 11
    assert "c0_0" in text[0]
    assert "demo.ipynb" in text[-1]
    assert "cell 1/10" in text[-1]
    assert "q quit" in text[-1]


def test_scrolling_stops_at_both_ends(ten: Path) -> None:
    view = _open(ten)
    _press(view, "up")
    assert view.scroll == 0
    _press(view, "row", "row")
    assert view.scroll == 2
    _press(view, *["pagedown"] * 9)
    assert view.scroll == 39 - 10
    assert "c9_2" in _text(view)[-2]
    _press(view, *["pageup"] * 9)
    assert view.scroll == 0


def test_j_and_k_select_a_cell_and_show_all_of_it(ten: Path) -> None:
    view = _open(ten)
    _press(view, "j", "j")
    assert "cell 3/10" in _text(view)[-1]
    assert "c2_2" in _text(view)[-2]
    _press(view, "j", "j", "k", "k", "k")
    assert "cell 2/10" in _text(view)[-1]
    assert "c1_0" in _text(view)[0]


def test_j_shows_the_start_of_a_cell_taller_than_the_pane(path: Path) -> None:
    _save(path, _code("a"), _code("tall", 30), _code("b"))
    view = _open(path)
    _press(view, "j")
    assert "tall_0" in _text(view)[0]


def test_g_and_shift_g_go_to_the_ends(ten: Path) -> None:
    view = _open(ten)
    _press(view, "G")
    assert "cell 10/10" in _text(view)[-1]
    assert "c9_2" in _text(view)[-2]
    _press(view, "g")
    assert "cell 1/10" in _text(view)[-1]
    assert "c0_0" in _text(view)[0]


def test_the_selection_stays_inside_the_pane_when_scrolling(ten: Path) -> None:
    view = _open(ten)
    _press(view, "pagedown", "pagedown")
    assert "cell 5/10" in _text(view)[-1]
    _press(view, "G", "pageup", "pageup")
    assert "cell 6/10" in _text(view)[-1]


def test_every_row_of_the_selected_cell_is_marked(ten: Path) -> None:
    view = _open(ten)
    _press(view, "j")
    assert ["▌" in line for line in _text(view)[:-1]] == [False] * 4 + [True] * 3 + [False] * 3


def test_the_selected_cell_is_marked_without_a_number_column(ten: Path) -> None:
    view = _open(ten, columns=10)
    before = view.lines()
    _press(view, "j")
    assert [a != b for a, b in zip(before, view.lines(), strict=True)][:5] == [
        True,
        False,
        False,
        False,
        True,
    ]


# Folding


def test_enter_folds_and_unfolds_code(ten: Path) -> None:
    view = _open(ten)
    _press(view, "enter")
    assert "3 lines" in _text(view)[0]
    assert "c1_0" in _text(view)[2]
    _press(view, "enter")
    assert "c0_2" in _text(view)[2]


def test_folding_a_cell_whose_start_is_above_the_pane_shows_it(path: Path) -> None:
    _save(path, _code("a"), _code("tall", 40), _code("b", 20))
    view = _open(path)
    _press(view, "j", "pagedown", "enter")
    assert "tall_0" in _text(view)[0]
    assert "40 lines" in _text(view)[0]


def test_markdown_does_not_fold(path: Path) -> None:
    _save(path, new_markdown_cell("one\n\ntwo"))
    view = _open(path)
    before = view.lines()
    _press(view, "enter")
    assert view.lines() == before


# Hiding all code


def test_c_hides_all_code_and_shows_it_again(path: Path) -> None:
    _save(path, _code("a"), new_markdown_cell("one\n\ntwo"), _printed("b", "out"), _code("d"))
    view = _open(path, lines=40)
    before = view.lines()
    _press(view, "c")
    text = "\n".join(_text(view))
    assert text.count("… 3 lines") == 2
    assert all(part in text for part in ("one", "two", "out"))
    _press(view, "c")
    assert view.lines() == before


def test_c_folds_or_shows_cells_that_were_toggled_alone_too(ten: Path) -> None:
    view = _open(ten, lines=60)
    _press(view, "enter", "c")
    assert "\n".join(_text(view)).count("3 lines") == 10
    _press(view, "j", "enter", "c")
    assert "3 lines" not in "\n".join(_text(view))


def test_enter_toggles_one_cell_while_code_is_hidden(ten: Path) -> None:
    view = _open(ten, lines=60)
    _press(view, "c", "j", "enter")
    text = "\n".join(_text(view))
    assert "c1_2" in text
    assert text.count("3 lines") == 9
    _press(view, "enter")
    assert "\n".join(_text(view)).count("3 lines") == 10


def test_a_cell_that_arrives_while_code_is_hidden_is_folded(ten: Path) -> None:
    view = _open(ten, lines=60)
    _press(view, "c", "enter")
    _save(ten, *(_code(f"c{i}") for i in range(10)), _code("new"))
    view.poll()
    text = "\n".join(_text(view))
    assert "new_0 … 3 lines" in text
    assert "c0_2" in text


def test_code_can_be_hidden_before_there_are_cells(path: Path) -> None:
    view = _open(path)
    _press(view, "c")
    _save(path, _code("a"))
    view.poll()
    assert "a_0 … 3 lines" in _text(view)[0]


def test_the_selected_cell_keeps_its_line_when_code_is_hidden(ten: Path) -> None:
    view = _open(ten)
    _press(view, "pagedown", "j", "j")
    [line] = [i for i, row in enumerate(_text(view)) if "c4_0" in row]
    _press(view, "c")
    assert "cell 5/10" in _text(view)[-1]
    assert "c4_0" in _text(view)[line]
    _press(view, "c")
    assert "c4_0" in _text(view)[line]


@pytest.mark.parametrize("keys", [["G"], ["g"], ["j"] * 4, ["pagedown", "pagedown", "up"]])
def test_the_selected_cell_stays_in_view_when_code_is_hidden(ten: Path, keys: list[str]) -> None:
    view = _open(ten)
    _press(view, *keys)
    chosen = _text(view)[-1].split(" · ")[1]
    for _ in range(3):
        _press(view, "c")
        assert _text(view)[-1].split(" · ")[1] == chosen
        assert any("▌" in row and "_0" in row for row in _text(view)[:-1])


def test_a_narrow_pane_shows_the_keys_that_matter_most(ten: Path) -> None:
    status = _text(_open(ten, columns=47))[-1]
    assert "z open  c code" in status


# Reload


def test_follows_new_cells_from_the_bottom(ten: Path) -> None:
    view = _open(ten)
    _press(view, "G")
    _save(ten, *(_code(f"c{i}") for i in range(12)))
    view.poll()
    assert "c11_2" in _text(view)[-2]
    assert "cell 12/12" in _text(view)[-1]


def test_follows_when_everything_fits(path: Path) -> None:
    _save(path, _code("a"))
    view = _open(path)
    _save(path, _code("a"), _code("b", 20))
    view.poll()
    assert "b_19" in _text(view)[-2]


def test_keeps_its_place_when_cells_are_added_below(ten: Path) -> None:
    view = _open(ten)
    _press(view, "row", "row")
    before = _text(view)[:-1]
    _save(ten, *(_code(f"c{i}") for i in range(12)))
    view.poll()
    assert _text(view)[:-1] == before
    assert "cell 1/12" in _text(view)[-1]


@pytest.mark.parametrize("steps", [12, 13, 15])
def test_keeps_its_place_when_cells_above_change(ten: Path, steps: int) -> None:
    view = _open(ten)
    _press(view, *["row"] * steps)
    before = [line[4:] for line in _text(view)[:-1]]
    _save(ten, _code("new"), _code("c0", 9), *(_code(f"c{i}") for i in range(2, 10)))
    view.poll()
    assert [line[4:] for line in _text(view)[:-1]] == before


def test_keeps_its_place_when_the_cell_cut_by_the_top_edge_grows_above(ten: Path) -> None:
    view = _open(ten)
    _press(view, *["row"] * 14)
    assert "c4_0" in _text(view)[2]
    changed = _code("c3")
    changed.source = "x\ny\nz\n" + changed.source
    _save(ten, *(changed if i == 3 else _code(f"c{i}") for i in range(10)))
    view.poll()
    assert "c4_0" in _text(view)[2]


def test_output_growing_below_does_not_move_the_text_being_read(path: Path) -> None:
    def cells(lines: int) -> list[NotebookNode]:
        run = _code("run", 1)
        text = "".join(f"out {i}\n" for i in range(lines))
        run.outputs = [new_output("stream", text=text)]
        return [run, _code("after", 30)]

    _save(path, *cells(10))
    view = _open(path)
    _press(view, *["row"] * 5)
    top = _text(view)[0]
    _save(path, *cells(20))
    view.poll()
    assert _text(view)[0] == top


def test_the_selection_follows_its_cell(ten: Path) -> None:
    view = _open(ten)
    _press(view, "j")
    _save(ten, _code("new"), *(_code(f"c{i}") for i in range(10)))
    view.poll()
    assert "cell 3/11" in _text(view)[-1]


@pytest.mark.parametrize("exists", [False, True])
def test_an_empty_notebook_keeps_the_quit_hint(path: Path, exists: bool) -> None:
    if exists:
        _save(path)
    view = _open(path, columns=16)
    assert "q quit" in _text(view)[-1]


@pytest.mark.parametrize("name", ["evil\x1b]2;PWN\x07\x1b[31m.ipynb", "with\ta tab.ipynb"])
@pytest.mark.parametrize("exists", [False, True])
def test_unprintable_notebook_names_have_no_example(path: Path, name: str, exists: bool) -> None:
    notebook = path.with_name(name)
    if exists:
        _save(notebook)
    view = _open(notebook, columns=100)
    frame = "\n".join(view.lines())
    assert "\x1b]2;PWN" not in frame
    assert "zoshyt add" not in frame
    assert "q quit" in frame


@pytest.mark.parametrize("start_missing", [False, True])
def test_a_broken_notebook_offers_no_add_command(path: Path, start_missing: bool) -> None:
    if start_missing:
        view = _open(path)
        assert "zoshyt add" in "\n".join(_text(view))
    path.write_text('{"cells": [')
    if not start_missing:
        view = _open(path)
    view.poll()
    assert not any(line.strip() for line in _text(view)[:-1])
    assert "not valid JSON" in _text(view)[-1]
    path.unlink()
    view.poll()
    assert "zoshyt add" in "\n".join(_text(view))


def test_all_cells_can_disappear(ten: Path) -> None:
    view = _open(ten)
    _press(view, "G", "enter")
    _save(ten)
    view.poll()
    assert "cell 0/0" in _text(view)[-1]
    _press(view, "j", "k", "g", "G", "enter", "z", "up", "down", "pageup", "pagedown")
    assert len(view.lines()) == 11


def test_a_broken_file_keeps_the_last_view_and_recovers(ten: Path) -> None:
    view = _open(ten)
    good = ten.read_bytes()
    before = _text(view)
    ten.write_bytes(good[: len(good) // 2])
    view.poll()
    assert _text(view)[:-1] == before[:-1]
    assert "not valid JSON" in _text(view)[-1]
    ten.unlink()
    view.poll()
    assert _text(view)[:-1] == before[:-1]
    assert "missing" in _text(view)[-1]
    ten.write_bytes(good)
    view.poll()
    assert _text(view) == before


def test_waits_for_a_file_that_does_not_exist_yet(path: Path) -> None:
    view = _open(path)
    assert "waiting" in _text(view)[-1]
    _save(path, _code("a", 30))
    view.poll()
    assert "waiting" not in _text(view)[-1]
    assert "a_29" in _text(view)[-2]


def test_only_real_changes_ask_for_a_new_frame(ten: Path) -> None:
    view = _open(ten)
    view.changed = False
    view.poll()
    _press(view, "up", "k", "x")
    assert not view.changed
    _press(view, "j")
    assert view.changed
    view.changed = False
    _save(ten, _code("a"))
    view.poll()
    assert view.changed
    ten.write_text("{")
    view.poll()
    view.changed = False
    view.poll()
    assert not view.changed


# Resize, status line


def test_resize_keeps_the_top_cell(ten: Path) -> None:
    view = _open(ten)
    _press(view, *["row"] * 12)
    view.resize(30, 8, CELL)
    text = _text(view)
    assert len(text) == 8
    assert "c3_0" in text[0]


def test_resize_stays_at_the_bottom(ten: Path) -> None:
    view = _open(ten)
    _press(view, "G")
    view.resize(60, 6, CELL)
    assert "c9_2" in _text(view)[-2]


@pytest.mark.parametrize("columns", [1, 5, 13, 200])
@pytest.mark.parametrize("lines", [1, 2, 40])
def test_any_pane_size(ten: Path, columns: int, lines: int) -> None:
    view = _open(ten, columns, lines)
    _press(view, "j", "G", "k", "enter", "z", "pageup", "g")
    assert len(view.lines()) == lines
    assert len(_text(view)[-1]) == columns


def test_the_file_name_cannot_control_the_terminal(tmp_path: Path) -> None:
    path = tmp_path / "a\x1b]0;x\x07\u202e\n.ipynb"
    _save(path, _code("a"))
    status = _open(path).lines()[-1]
    assert not any(code in status for code in ("\x1b]", "\x07", "\u202e", "\n"))
    assert ".ipynb" in status


def test_a_long_file_name_leaves_room_for_the_cell_number(tmp_path: Path) -> None:
    path = tmp_path / ("n" * 100 + ".ipynb")
    _save(path, _code("a"))
    assert "cell 1/1" in _text(_open(path, columns=40))[-1]


# Plots


def test_plots_scroll_with_the_text(path: Path) -> None:
    _save(path, _plot("p", _png()), _code("b", 30))
    view = _open(path)
    [(png, column, part)] = view.plots()
    assert (png, column, part.row) == (_png(), 4, 2)
    _press(view, "row", "row", "row")
    [(_, _, part)] = view.plots()
    assert part.row == 0
    assert part.y > 0
    _press(view, "G")
    assert view.plots() == []


def test_zoom_fills_the_pane_and_closes(path: Path) -> None:
    _save(path, _plot("p", _png()))
    view = _open(path)
    small = view.plots()[0][2]
    _press(view, "z")
    [(_, _, part)] = view.plots()
    assert part.rows > small.rows
    assert part.row + part.rows <= 10
    assert not any(line.strip() for line in _text(view)[:-1])
    _press(view, "z")
    assert view.plots()[0][2] == small


def test_zoom_takes_the_first_plot_in_view(path: Path) -> None:
    first, second = _png(400, 200), _png(400, 210)
    _save(path, _plot("p", first, second, first))
    view = _open(path)
    _press(view, "G", "z")
    assert [png for png, _, _ in view.plots()] == [second]


def test_zoom_stays_on_its_plot_when_others_come_and_go(path: Path) -> None:
    red, green, blue = _png(400, 200), _png(400, 210), _png(400, 220)
    _save(path, _plot("p", red, green, blue))
    view = _open(path, lines=61)
    [_, (_, column, part), _] = view.plots()
    view.click(part.row, column)
    for pngs in ([green, blue], [blue, red, red, green]):
        _save(path, _plot("p", *pngs))
        view.poll()
        assert [png for png, _, _ in view.plots()] == [green]
    _save(path, _plot("p", red, blue))  # which of them took its place is not clear
    view.poll()
    assert [png for png, _, _ in view.plots()] == [red, blue]


def test_zoom_shows_the_new_plot_after_a_reload(path: Path) -> None:
    _save(path, _plot("p", _png()))
    view = _open(path)
    _press(view, "z")
    _save(path, _plot("p", _png(300, 200)))
    view.poll()
    assert [png for png, _, _ in view.plots()] == [_png(300, 200)]
    _save(path, _code("p"))
    view.poll()
    assert "p_0" in _text(view)[0]


@pytest.mark.parametrize("cell", [CELL, None])
def test_zoom_without_a_plot_says_so(ten: Path, cell: CellSize | None) -> None:
    view = _open(ten, cell=cell)
    _press(view, "z")
    assert "plot" in _text(view)[-1] or "images" in _text(view)[-1]
    assert "c0_0" in _text(view)[0]
    _press(view, "j")
    assert "no plot" not in _text(view)[-1]


def test_a_pane_of_one_row_shows_only_the_status_line(path: Path) -> None:
    _save(path, _plot("p", _png()))
    view = _open(path, lines=1)
    for key in ("down", "down", "z"):
        assert view.plots() == []
        _press(view, key)
    assert view.plots() == []
    assert "demo.ipynb" in _text(view)[0]


def test_a_frame_is_synchronized_with_text_before_images(path: Path) -> None:
    _save(path, _plot("p", _png()))
    view, images = _open(path), Images()
    frame = draw(view, images)
    assert frame.startswith(b"\x1b[?2026h")
    assert frame.endswith(b"\x1b[?2026l")
    assert frame.index(b"demo.ipynb") < frame.index(b"a=p")
    _save(path, _code("p"))
    view.poll()
    assert b"a=d,d=I" in draw(view, images)


# Opened tables and text


def test_z_opens_a_long_table_and_its_head_stays_in_view(path: Path) -> None:
    _save(path, _code("a", 2), _table("t", 100))
    view = _open(path)
    _press(view, "row", "z")
    text = _text(view)
    assert text[0].split() == ["head0", "value"]
    assert [row.split()[0] for row in text[2:-1]] == [f"n{i}" for i in range(8)]
    _press(view, "pagedown")
    text = _text(view)
    assert text[0].split() == ["head0", "value"]
    assert text[2].split() == ["n7", "7"]
    _press(view, "z")
    assert "a_1" in _text(view)[0]


@pytest.mark.parametrize("key", ["z", "esc", "q"])
def test_an_opened_text_closes_at_the_same_place(path: Path, key: str) -> None:
    _save(path, _code("a", 9), _printed("p", _numbered(50)), _code("b", 30))
    view = _open(path)
    _press(view, "j", "row", "row")
    before = view.lines()
    _press(view, "z")
    assert view.opened
    _press(view, "G", "l", key)
    assert not view.opened
    assert view.lines() == before


def test_arrows_go_from_cell_to_cell(ten: Path) -> None:
    view = _open(ten)
    seen = []
    for key in ["down"] * 10 + ["up"] * 10:
        _press(view, key)
        seen.append(view.selected)
        assert any("▌" in line for line in _text(view)[:-1])  # the cell is in view
    ids = [f"c{i}" for i in range(10)]
    assert seen == [*ids[1:], "c9", *ids[8::-1], "c0"]


def test_arrows_leave_a_short_cell_that_is_partly_in_view_at_once(ten: Path) -> None:
    view = _open(ten)
    _press(view, "row")
    view.click(8, 10)  # cell 3, whose last row is below the view
    _press(view, "down")
    assert view.selected == "c3"
    _press(view, "g", "wheeldown", "wheeldown", "pagedown", "up")
    before = view.selected
    _press(view, "up")
    assert view._ids.index(view.selected) == view._ids.index(before) - 1


def test_arrows_show_all_of_a_tall_cell_before_they_leave_it(path: Path) -> None:
    _save(path, _code("a", 1), _code("tall", 25), _code("b", 1))
    view = _open(path)
    _press(view, "down")
    tops = [view.scroll]
    while view.selected == "tall":
        _press(view, "down")
        tops.append(view.scroll)
    assert view.selected == "b"
    assert tops[0] == 2  # its first row
    assert all(0 < after - before <= 3 for before, after in pairwise(tops[:-1]))
    bottom = 2 + 25 - 10
    assert bottom in tops
    _press(view, "up")
    assert (view.selected, view.scroll) == ("tall", bottom)
    while view.selected == "tall":
        assert 2 <= view.scroll
        _press(view, "up")
    assert (view.selected, view.scroll) == ("a", 0)


def test_an_opened_text_scrolls_up_and_down(path: Path) -> None:
    _save(path, _printed("p", _numbered(50)))
    view = _open(path)
    _press(view, "z")
    for keys, first in [
        (["down", "j"], 2),
        (["up"], 1),
        (["k", "k"], 0),
        (["wheeldown"], 3),
        (["wheelup"], 0),
        (["pagedown"], 9),
        (["pageup"], 0),
        (["G", "down"], 40),
        (["g"], 0),
    ]:
        _press(view, *keys)
        assert _text(view)[0] == f"line {first}"


def test_an_opened_text_scrolls_sideways_up_to_its_widest_line(path: Path) -> None:
    wide = "".join(f"{i:<10}" for i in range(9)) + "end"
    _save(path, _printed("p", f"{wide}\nshort\n{_numbered(40)}"))
    view = _open(path)
    _press(view, "z", "left")
    assert _text(view)[0] == wide[:60]
    _press(view, "right")
    assert _text(view)[:2] == [wide[8:68], ""]
    _press(view, "h", "l", "l")
    assert _text(view)[0] == wide[16:76]
    _press(view, *["right"] * 9)
    assert _text(view)[0] == wide[-60:]


def test_a_sideways_scroll_keeps_wide_characters_whole_and_rows_aligned(path: Path) -> None:
    lines = ["日本" * 30 + "|", "a日本" * 24 + "|", "👩‍👩‍👧e\u0301" * 30 + "|", "x" * 120 + "|"]
    _save(path, _printed("p", "\n".join(lines) + "\n" + _numbered(40)))
    for columns in (31, 32):
        view = _open(path, columns=columns)
        _press(view, "z")
        for step in range(20):
            rows = _text(view)[:4]
            assert cell_len(rows[2]) <= columns
            assert (cell_len(rows[3]), cell_len(rows[0])) == (columns, columns)
            at = min(8 * step, 121 - columns)
            if at % 2:
                assert rows[0].startswith(" ")
            _press(view, "right")
        assert rows[0].endswith("|") and rows[3].endswith("|")


def test_z_opens_the_first_output_in_view_and_selects_its_cell(path: Path) -> None:
    _save(
        path,
        _printed("short", "one"),
        _printed("p", _numbered(50, "first"), _numbered(50, "second")),
        _plot("q", _png()),
    )
    view = _open(path, lines=80)
    _press(view, "z")
    assert _text(view)[0] == "first 0"
    assert "cell 2/3" in _text(view)[-1]
    _press(view, "z")
    view.resize(60, 11, CELL)
    _press(view, "g", *["row"] * 27, "z")
    assert _text(view)[0] == "second 0"


def test_moving_one_way_keeps_the_place_the_other_way(path: Path) -> None:
    wide = "x" * 200
    _save(path, _printed("p", f"{wide}\n{_numbered(50)}"))
    view = _open(path)
    _press(view, "z", *["down"] * 20, *["right"] * 5)
    _save(path, _printed("p", "short"))  # the first line of a new run
    view.poll()
    _press(view, "right")  # nowhere to go, and row 20 is not there yet
    _save(path, _printed("p", f"{wide}\n{_numbered(50)}"))
    view.poll()
    assert "lines 21–30/51" in _text(view)[-1]
    _press(view, *["right"] * 5)
    view.resize(300, 11, CELL)  # wide enough to need no sideways scroll
    _press(view, "down")
    view.resize(60, 11, CELL)
    status = _text(view)[-1]
    assert "lines 22–31/51" in status
    assert "columns 41–" in status


def test_g_during_a_short_new_run_goes_to_the_top_and_stays_there(path: Path) -> None:
    text = f"{'x' * 200}\n{_numbered(50)}"
    _save(path, _printed("p", text))
    view = _open(path)
    _press(view, "z", *["down"] * 20, *["right"] * 5)
    _save(path, _printed("p", "short"))
    view.poll()
    _press(view, "g")
    _save(path, _printed("p", text))
    view.poll()
    assert "lines 1–10/51 · columns 41–" in _text(view)[-1]


def test_the_wheel_scrolls_an_opened_text_sideways(path: Path) -> None:
    wide = "".join(f"{i:<10}" for i in range(20))
    _save(path, _printed("p", f"{wide}\n{_numbered(50)}"))
    view = _open(path)
    _press(view, "z", "wheelright", "wheelright")
    assert _text(view)[0] == wide[6:66]
    _press(view, "wheelleft")
    assert _text(view)[0] == wide[3:63]
    _press(view, "wheelleft", "wheelleft")
    assert _text(view)[0] == wide[:60]


def test_a_sideways_wheel_does_nothing_elsewhere(path: Path) -> None:
    _save(path, _plot("p", _png()), _code("b"))
    view = _open(path)
    _press(view, "j")
    view._message = "a message"
    view.changed = False
    _press(view, "wheelleft", "wheelright")
    assert not view.changed
    assert "a message" in _text(view)[-1]
    _press(view, "k", "z")
    view.changed = False
    _press(view, "wheelleft", "wheelright")
    assert view.opened
    assert not view.changed


def test_a_tiny_pane_shows_the_column_names_and_not_the_rule(path: Path) -> None:
    _save(path, _table("t", 50))
    view = _open(path)
    _press(view, "z")
    view.resize(60, 3, CELL)
    assert [line.split() for line in _text(view)[:2]] == [["head0", "value"], ["n0", "0"]]


@pytest.mark.parametrize(
    ("cell", "hint"),
    [(_printed("p", _numbered(50)), "z close"), (_plot("p", _png()), "any key closes")],
    ids=["text", "plot"],
)
def test_the_end_of_a_run_leaves_the_close_hint(
    path: Path, fake: "FakeKernel", cell: NotebookNode, hint: str
) -> None:
    _save(path, cell)
    view = _open(path, columns=40)
    _press(view, "r", "z")
    _wait_for(lambda: fake.started)
    error = new_output("error", ename="ValueError", evalue="a long message " * 5, traceback=[])
    fake.finish(kernel.Outcome.FAILED, error)
    _wait_for(lambda: view.poll() or "failed" in _text(view)[-1])
    assert hint in _text(view)[-1]
    assert "cell 1 failed" in _text(view)[-1]


@pytest.mark.parametrize("sizes", [[(60, 4)], [(60, 60)], [(60, 4), (60, 60), (60, 3)]])
@pytest.mark.parametrize("down", [0, 4, 9, 99])
def test_an_opened_output_closes_at_the_same_place_after_resizes(
    path: Path, sizes: list[tuple[int, int]], down: int
) -> None:
    _save(path, _code("a", 9), _code("b", 1), _printed("p", _numbered(50)), _code("c", 1))
    view = _open(path, lines=18)
    _press(view, *["row"] * down, "z")
    assert view.opened
    _press(view, "z")
    before = view.lines()
    _press(view, "z")
    for columns, lines in sizes:
        view.resize(columns, lines, CELL)
        assert "cell 3/4" in _text(view)[-1]
    view.resize(60, 18, CELL)
    _press(view, "z")
    assert view.lines() == before


def test_z_prefers_the_selected_cell(path: Path) -> None:
    _save(
        path,
        _printed("a", _numbered(50, "a")),
        _printed("b", "short", _numbered(50, "b first"), _numbered(50, "b second")),
        _code("c", 30),
    )
    view = _open(path, lines=100)
    _press(view, "j", "z")
    assert _text(view)[0] == "b first 0"
    _press(view, "z", "j", "z")  # c has nothing to open
    assert _text(view)[0] == "a 0"


def test_z_opens_an_output_of_the_selected_cell_that_is_out_of_view(path: Path) -> None:
    tall = _printed("tall", _numbered(50, "first"), _numbered(50, "second"))
    tall.source = "\n".join(["x"] * 30)
    _save(path, _code("a"), tall)
    view = _open(path)
    _press(view, "j")
    before = view.lines()
    _press(view, "z")
    assert _text(view)[0] == "first 0"
    _press(view, "z")
    assert view.lines() == before


def test_z_opens_a_plot_that_is_first_in_view(path: Path) -> None:
    _save(path, _code("a", 1), _plot("p", _png()), _printed("t", _numbered(50)))
    view = _open(path, lines=40)
    _press(view, "z")
    assert [png for png, _, _ in view.plots()] == [_png()]
    assert "any key closes" in _text(view)[-1]


def test_a_click_opens_the_output_and_another_closes_it(path: Path) -> None:
    _save(path, _table("t", 3, text="long name " * 9), _printed("p", "short"))
    view = _open(path)
    before = view.lines()
    view.click(4, 30)
    assert view.opened
    _press(view, *["right"] * 9)
    assert _text(view)[4].endswith("long name 2      2")
    view.click(4, 30)
    assert view.lines() == before
    view.click(9, 10)  # shown whole, so there is nothing to open
    assert not view.opened


def test_other_keys_do_nothing_in_an_opened_text(path: Path, fake: "FakeKernel") -> None:
    _save(path, _printed("p", _numbered(50)))
    view = _open(path)
    _press(view, "z", "down")
    view.changed = False
    before = view.lines()
    _press(view, "x", "r", "i", "enter", "c")
    assert not view.changed
    assert view.lines() == before
    assert fake.asked == []


def test_sideways_keys_do_nothing_in_the_notebook(ten: Path) -> None:
    view = _open(ten)
    view.changed = False
    _press(view, "left", "right", "h", "l")
    assert not view.changed


def test_the_status_line_of_an_opened_output_says_where_and_how(path: Path) -> None:
    _save(path, _table("t", 100, text="long name " * 9))
    view = _open(path, columns=100)
    assert "z open" in _text(view)[-1]
    view.resize(80, 11, CELL)
    _press(view, "z", "down")
    status = _text(view)[-1]
    assert "cell 1/1" in status
    assert "rows 2–9/100" in status
    assert "columns 1–80/99" in status
    assert "z close" in status
    assert "scroll" in status
    assert "r run" not in status
    view.resize(40, 11, CELL)
    assert "z close" in _text(view)[-1]
    assert "rows 2–9/100" in _text(view)[-1]


def test_a_tall_head_leaves_rows_of_the_body(path: Path) -> None:
    _save(path, _table("t", 50, head=20))
    for lines in (2, 3, 5, 11):
        view = _open(path, lines=60)
        _press(view, "z")
        view.resize(60, lines, CELL)
        _press(view, "G")
        assert _text(view)[-2].split() == ["n49", "49"]
        _press(view, "g")
        assert any(line.startswith("n0 ") for line in _text(view)[:-1])


def _between_texts(rows: int, above: int) -> NotebookNode:
    """A cell whose table has lines of text before it and one after it."""
    cell = _table("t", rows)
    data = cell.outputs[0].data
    lines = "".join(f"<p>above {i}</p>" for i in range(above))
    data["text/html"] = f"{lines}{data['text/html']}<p>below</p>"
    return cell


def test_text_above_an_opened_table_scrolls_away_and_its_head_stays(path: Path) -> None:
    _save(path, _between_texts(50, above=3))
    view = _open(path)
    _press(view, "z")
    everything = [f"above {i}" for i in range(3)] + ["head0", "───────"]
    everything += [f"n{i}" for i in range(50)] + ["below"]

    def firsts() -> list[str]:
        return [line[:7].strip() for line in _text(view)[:-1]]

    for offset in range(4):
        assert firsts() == everything[offset : offset + 10]
        _press(view, "down")
    assert firsts() == ["head0", "───────", *(f"n{i}" for i in range(1, 9))]
    _press(view, "G")
    assert firsts() == ["head0", "───────", *(f"n{i}" for i in range(43, 50)), "below"]


def test_only_rows_of_the_table_are_counted(path: Path) -> None:
    _save(path, _between_texts(50, above=3))
    view = _open(path)
    _press(view, "z")
    assert "rows 1–5/50" in _text(view)[-1]
    _press(view, *["down"] * 4)
    assert "rows 2–9/50" in _text(view)[-1]
    _press(view, "G")
    assert "rows 44–50/50" in _text(view)[-1]
    _press(view, "g")
    view.resize(60, 3, CELL)  # only the text above fits
    assert "rows 0–0/50" in _text(view)[-1]


def test_an_opened_output_survives_a_resize(path: Path) -> None:
    _save(path, _table("t", 3, text="long name " * 9))
    view = _open(path)
    _press(view, "z", "right")
    view.resize(200, 11, CELL)  # wide enough to show it whole
    assert view.opened
    assert _text(view)[2].startswith("long name")
    for columns, lines in [(1, 1), (1, 2), (5, 3)]:
        view.resize(columns, lines, CELL)
        assert len(view.lines()) == lines
        assert all(cell_len(line) <= columns for line in _text(view))


def test_a_new_run_updates_the_opened_text_and_keeps_the_position(path: Path) -> None:
    _save(path, _printed("p", _numbered(50, "old")))
    view = _open(path)
    _press(view, "z", *["down"] * 20)
    _save(path, _printed("p"))  # a run starts by clearing the outputs
    view.poll()
    assert _text(view)[0] == "old 20"
    assert "old output" in _text(view)[-1]
    _save(path, _printed("p", "new 0\nnew 1"))
    view.poll()
    assert _text(view)[:3] == ["new 0", "new 1", ""]
    assert "old output" not in _text(view)[-1]
    _save(path, _code("above"), _printed("p", _numbered(60, "new")))
    view.poll()
    assert _text(view)[0] == "new 20"


def test_an_opened_output_is_followed_when_others_come_before_it(path: Path) -> None:
    text = _numbered(50)
    _save(path, _printed("p", text))
    view = _open(path)
    _press(view, "z", "down")
    _save(path, _printed("p", "other", text))
    view.poll()
    assert _text(view)[0] == "line 1"


def _failed() -> NotebookNode:
    cell = _code("p", 1)
    cell.outputs = [new_output("error", ename="E", evalue="bad", traceback=[])]
    return cell


@pytest.mark.parametrize(
    "cells",
    [
        [_code("other")],
        [_code("p", 2)],
        [_table("p", 50)],
        [_plot("p", _png())],
        [_failed()],
    ],
    ids=["cell gone", "source changed", "table", "plot", "error"],
)
def test_an_opened_text_closes_when_it_is_really_gone(
    path: Path, cells: list[NotebookNode]
) -> None:
    _save(path, _printed("p", _numbered(50)))
    view = _open(path)
    _press(view, "z")
    _save(path, *cells)
    view.poll()
    assert not view.opened


def test_an_opened_output_stays_when_the_source_and_the_output_change(path: Path) -> None:
    _save(path, _printed("p", _numbered(50, "old")))
    view = _open(path)
    _press(view, "z")
    changed = _printed("p", _numbered(50, "new"))
    changed.source = "changed"
    _save(path, changed)
    view.poll()
    assert _text(view)[0] == "new 0"
    changed.outputs = []
    _save(path, changed)
    view.poll()
    assert _text(view)[0] == "new 0"


# Publishing the selection


def test_the_selection_is_published_once_the_notebook_is_there(path: Path) -> None:
    view = _open(path)
    view.publish()
    with pytest.raises(NotebookError, match="not open in a pane"):
        selection.read(path)
    _save(path)
    view.poll()
    view.publish()
    with pytest.raises(NotebookError, match="no cell is selected"):
        selection.read(path)
    _save(path, _code("a"), _code("b"))
    view.poll()
    _press(view, "g")
    view.publish()
    assert selection.read(path) == "a"
    _press(view, "j")
    view.publish()
    assert selection.read(path) == "b"
    _save(path, _code("new"), _code("a"), _code("b"))
    view.poll()
    view.publish()
    assert selection.read(path) == "b"
    view.close()
    with pytest.raises(NotebookError, match="not open in a pane"):
        selection.read(path)


@pytest.mark.parametrize("cell", [_printed("p", _numbered(50)), _plot("p", _png())])
def test_the_cell_of_an_opened_output_stays_selected(path: Path, cell: NotebookNode) -> None:
    _save(path, _code("a"), cell)
    view = _open(path)
    _press(view, "G", "z")
    assert view.opened
    _save(path, _code("a"), cell, _code("new", 30))  # the pane would follow this one
    view.poll()
    assert "cell 2/3" in _text(view)[-1]
    view.resize(60, 4, CELL)
    assert "cell 2/3" in _text(view)[-1]
    _press(view, "z")
    assert "cell 2/3" in _text(view)[-1]
    assert any("▌" in line for line in _text(view)[:-1])


def _published(view: View) -> tuple[str, selection.PlotMark | None]:
    view.publish()
    return selection.read_with_plot(view.path)


def test_the_zoomed_plot_is_counted_and_published_until_it_closes(path: Path) -> None:
    red, green, blue = _png(400, 200), _png(400, 210), _png(400, 220)
    cell = _plot("p", red, green, blue)
    for at in (2, 1, 0):  # texts and tables are not counted
        cell.outputs.insert(at, new_output("stream", text=f"text {at}\n"))
    cell.outputs.insert(1, _table("t", 2).outputs[0])
    _save(path, _code("a"), cell)
    view = _open(path, lines=81)
    _, column, part = view.plots()[1]
    view.click(part.row, column)
    assert "plot 2 of 3" in _text(view)[-1]
    assert _published(view) == ("p", selection.PlotMark.of(green, 2, 3))
    _press(view, "z")
    assert "plot 2 of 3" not in _text(view)[-1]
    assert _published(view) == ("p", None)
    _press(view, "z")
    assert "plot 1 of 3" in _text(view)[-1]
    assert _published(view) == ("p", selection.PlotMark.of(red, 1, 3))
    view.close()


def test_the_number_of_the_zoomed_plot_can_be_read_in_a_narrow_pane(path: Path) -> None:
    _save(path, _plot("p", _png()))
    view = _open(path, columns=32)
    _press(view, "z")
    assert "plot 1 of 1" in _text(view)[-1]


def test_a_zoomed_plot_that_moved_or_changed_is_published_again(path: Path) -> None:
    red, green, blue = _png(400, 200), _png(400, 210), _png(400, 220)
    _save(path, _plot("p", red, green))
    view = _open(path, lines=61)
    _, column, part = view.plots()[1]
    view.click(part.row, column)
    for pngs, mark in (
        ([green, red, blue], selection.PlotMark.of(green, 1, 3)),
        ([blue, red, red], selection.PlotMark.of(blue, 1, 3)),
    ):
        _save(path, _plot("p", *pngs))
        view.poll()
        assert view.changed
        assert f"plot {mark.position} of 3" in _text(view)[-1]
        assert _published(view) == ("p", mark)
    _save(path, _plot("p", red, red))
    view.poll()
    assert _published(view) == ("p", None)
    view.close()


def test_only_the_user_moves_the_selection_to_another_pane(path: Path) -> None:
    red, green = _png(400, 200), _png(400, 210)
    _save(path, _plot("p", red), _code("b"))
    first, second = _open(path, lines=61), _open(path, lines=61)
    _press(first, "z")
    assert _published(first) == ("p", selection.PlotMark.of(red, 1, 1))
    _press(second, "G")
    assert _published(second) == ("b", None)
    _save(path, _plot("p", green), _code("b"), _code("new"))
    for view in (first, second):
        view.poll()
        assert _published(view)[0] == second.selected
    _press(first, "z")  # closing is the user's too
    assert _published(first) == ("p", None)
    _press(second, "wheeldown")  # does nothing there
    assert _published(second) == ("p", None)
    second.changed = False
    second.click(second._page.starts[second._selected], 20)  # the cell that is selected already
    assert second.changed
    assert _published(second) == (second.selected, None)
    for view in (first, second):
        view.close()


def test_a_pane_that_follows_new_cells_does_not_take_the_selection(path: Path) -> None:
    _save(path, _code("a"), _code("b"))
    chosen, follower = _open(path), _open(path)
    _press(chosen, "j", "k")
    assert _published(chosen) == ("a", None)
    _press(follower, "G")
    assert _published(follower) == ("b", None)
    _press(chosen, "j", "k")
    assert _published(chosen) == ("a", None)
    _save(path, _code("a"), _code("b"), _code("new"))
    follower.poll()
    assert follower.selected == "new"
    assert _published(follower) == ("a", None)
    for view in (chosen, follower):
        view.close()


# Mouse


def test_the_wheel_scrolls_three_rows(ten: Path) -> None:
    view = _open(ten)
    _press(view, "wheeldown", "wheeldown")
    assert view.scroll == 6
    _press(view, "wheelup")
    assert view.scroll == 3
    _press(view, "wheelup", "wheelup")
    assert view.scroll == 0


def test_a_click_selects_without_moving_the_view(ten: Path) -> None:
    view = _open(ten, lines=12)
    _press(view, "row", "row")
    view.changed = False
    view.click(10, 20)  # the last row in view, where only the start of cell 4 is visible
    assert view.changed
    assert "cell 4/10" in _text(view)[-1]
    assert view.scroll == 2
    view.click(0, 20)  # the last visible row of cell 1
    assert "cell 1/10" in _text(view)[-1]
    assert view.scroll == 2


@pytest.mark.parametrize("column", [1, 20])
def test_clicks_outside_the_cells_do_nothing(path: Path, column: int) -> None:
    _save(path, _code("a"), _code("b"))
    view = _open(path)
    _press(view, "j", "z")  # leaves a message in the status line
    before = view.lines()
    view.changed = False
    for row in (3, 7, 9, 10, 500):  # between the cells, below them, the status line, outside
        view.click(row, column)
    assert not view.changed
    assert view.lines() == before


def test_clicks_on_an_empty_view_do_nothing(path: Path) -> None:
    view = _open(path)
    view.click(0, 0)
    _press(view, "wheeldown", "wheelup")
    assert "cell 0/0" in _text(view)[-1]


def test_a_click_on_a_plot_zooms_that_plot(path: Path) -> None:
    first, second = _png(400, 200), _png(400, 210)
    _save(path, _code("a", 1), _plot("p", first, second, first))
    view = _open(path, lines=61)
    shown = view.plots()
    assert [png for png, _, _ in shown] == [first, second, first]
    _, column, part = shown[1]
    corners = [
        (part.row, column),
        (part.row + part.rows - 1, column + part.columns - 1),
    ]
    for row, col in corners:
        view.click(row, col)
        assert [png for png, _, _ in view.plots()] == [second]
        assert "cell 2/2" in _text(view)[-1]
        view.click(row, col)
        assert view.plots() == shown


def test_a_click_beside_a_narrow_plot_only_selects(path: Path) -> None:
    _save(path, _code("a", 1), _plot("p", _png(100, 400)))
    view = _open(path)
    [(_, column, part)] = shown = view.plots()
    view.click(part.row, column + part.columns)
    assert view.plots() == shown
    assert "cell 2/2" in _text(view)[-1]


@pytest.mark.parametrize("row", [0, 9, 10])
def test_any_click_closes_the_zoom_but_the_wheel_does_nothing(path: Path, row: int) -> None:
    _save(path, _plot("p", _png()), _code("b", 30))
    view = _open(path)
    small = view.plots()
    _press(view, "z")
    view.changed = False
    _press(view, "wheeldown", "wheelup", "wheeldown")
    assert not view.changed
    assert view.plots() != small
    view.click(row, 1)
    assert view.changed
    assert view.plots() == small
    assert "cell 1/2" in _text(view)[-1]
    assert "p_0" in _text(view)[0]


def test_a_click_on_the_number_column_folds_and_unfolds(ten: Path) -> None:
    view = _open(ten)
    view.click(4, 3)
    assert "3 lines" in _text(view)[4]
    assert "cell 2/10" in _text(view)[-1]
    view.click(4, 0)
    assert "c1_2" in _text(view)[6]
    view.click(4, 4)  # the first column of the code
    assert "c1_2" in _text(view)[6]


def test_a_click_on_the_number_of_a_markdown_cell_only_selects(path: Path) -> None:
    _save(path, _code("a"), new_markdown_cell("one\n\ntwo"))
    view = _open(path)
    before = _text(view)
    view.click(4, 1)
    assert "cell 2/2" in _text(view)[-1]
    assert [line[4:] for line in _text(view)[:-1]] == [line[4:] for line in before[:-1]]


def test_a_click_does_not_fold_without_a_number_column(ten: Path) -> None:
    view = _open(ten, columns=10)
    view.click(4, 0)
    assert "c1_2" in _text(view)[6]


# Running cells. The kernel is replaced here; tests/test_e2e.py uses a real one.


class FakeKernel:
    """Runs a cell until `finish` says how it ended."""

    def __init__(self) -> None:
        self.ran: list[str] = []
        self.asked: list[str] = []
        self.started: list[str] = []
        self.may_start = threading.Event()
        self.may_start.set()
        self.interrupts = 0
        self.alive = True
        self._ends: queue.Queue[kernel.Result | Exception] = queue.Queue()

    def execute(self, _: Path, cell_id: str, stop: Callable[[bool], bool]) -> kernel.Result:
        self.asked.append(cell_id)
        assert self.may_start.wait(10)
        if stop(False):
            return kernel.Result(kernel.Outcome.CANCELLED, [])
        self.ran.append(cell_id)
        stop(True)
        self.started.append(cell_id)
        end = self._ends.get(timeout=10)
        if isinstance(end, Exception):
            raise end
        return end

    def interrupt(self, _: Path) -> bool:
        self.interrupts += 1
        return self.alive

    def finish(self, end: kernel.Outcome | Exception, *outputs: NotebookNode) -> None:
        self._ends.put(end if isinstance(end, Exception) else kernel.Result(end, list(outputs)))


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeKernel:
    fake = FakeKernel()
    monkeypatch.setattr(kernel, "execute", fake.execute)
    monkeypatch.setattr(kernel, "interrupt", fake.interrupt)
    return fake


def _wait_for(done: Callable[[], object]) -> None:
    deadline = time.monotonic() + 10
    while not done():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def _status_with(view: View, text: str) -> str:
    """Poll as the loop does until the status line has `text`."""
    deadline = time.monotonic() + 10
    while text not in (status := _text(view)[-1]):
        assert time.monotonic() < deadline, f"no {text!r} in {status!r}"
        time.sleep(0.01)
        view.poll()
    return status


def _error(name: str, value: str) -> NotebookNode:
    return new_output("error", ename=name, evalue=value, traceback=[])


def test_r_runs_the_selected_cell_without_blocking(ten: Path, fake: FakeKernel) -> None:
    view = _open(ten, columns=100)
    _press(view, "j")
    view.changed = False
    _press(view, "r")
    assert view.changed
    assert "running cell 2" in _text(view)[-1]
    _press(view, "j", "j")
    assert "cell 4/10 · running cell 2" in _text(view)[-1]
    view.changed = False
    fake.finish(kernel.Outcome.OK)
    status = _status_with(view, "cell 2 done")
    assert view.changed
    assert "running" not in status
    assert fake.ran == ["c1"]
    _press(view, "j")
    assert "done" not in _text(view)[-1]


def _first_rows(view: View) -> dict[int, str]:
    """The number column beside the first row of the cells in view, without the number."""
    labels = [line[:4] for line in _text(view)[:-1]]
    return {
        int(digits): label.replace(digits, "").strip(" ▌")
        for label in labels
        if (digits := "".join(filter(str.isdigit, label)))
    }


def test_a_mark_turns_beside_the_running_cell(path: Path, fake: FakeKernel) -> None:
    _save(path, *(_code(f"c{i}", 1) for i in range(3)))
    view = _open(path)
    assert view.tick(0.0) is None
    _press(view, "r", "j", "r")
    marks = {view.tick(i / 10) for i in range(10)}
    assert len(marks) == 10
    assert {row for row, _ in marks} == {0}
    shown = _first_rows(view)
    assert shown[1] in app.SPINNER
    assert (shown[2], shown[3]) == ("*", "")  # as a cell that waits has in Jupyter
    fake.finish(kernel.Outcome.OK)
    _status_with(view, "cell 1 done")
    shown = _first_rows(view)
    assert shown[1] == "✓"
    assert shown[2] in app.SPINNER
    fake.finish(kernel.Outcome.FAILED, _error("ValueError", "no"))
    _status_with(view, "cell 2 failed")
    assert _first_rows(view) == {1: "", 2: "✗", 3: ""}
    assert view.tick(0.0) is None
    _press(view, "j")
    assert set(_first_rows(view).values()) == {""}


@pytest.mark.parametrize("new_plot", [False, True])
def test_zoom_keeps_old_plot_until_a_rerun_finishes(
    path: Path, fake: FakeKernel, new_plot: bool
) -> None:
    old, new = _png(400, 200), _png(300, 200)
    _save(path, _plot("p", old))
    view = _open(path)
    try:
        _press(view, "r", "z")
        _wait_for(lambda: fake.started)
        _save(path, _code("p", 1))
        view.poll()
        assert view.opened
        assert [png for png, _, _ in view.plots()] == [old]
        assert old in view.pngs()
        assert "old plot" in _text(view)[-1]
        if new_plot:
            _save(path, _plot("p", new))
            view.poll()
            assert view.opened
            assert [png for png, _, _ in view.plots()] == [new]
            assert "old plot" not in _text(view)[-1]
    finally:
        fake.finish(kernel.Outcome.OK)
    _status_with(view, "cell 1 done")
    assert view.opened == new_plot


def test_an_old_plot_is_not_published(path: Path, fake: FakeKernel) -> None:
    old, new = _png(400, 200), _png(300, 200)
    _save(path, _plot("p", old))
    view = _open(path)
    try:
        _press(view, "r", "z")
        _wait_for(lambda: fake.started)
        assert _published(view)[1] is not None
        _save(path, _code("p", 1))
        view.poll()
        assert view.opened
        assert " of " not in _text(view)[-1]
        assert _published(view) == ("p", None)
        _save(path, _plot("p", new))
        view.poll()
        assert _published(view) == ("p", selection.PlotMark.of(new, 1, 1))
    finally:
        fake.finish(kernel.Outcome.OK)
        view.close()


def test_a_pinned_plot_is_compared_while_its_cell_runs_again(path: Path, fake: FakeKernel) -> None:
    old, new = _png(400, 200), _png(300, 200)
    _save(path, _plot("p", old))
    view = _open(path)
    try:
        _press(view, "r", "z", "p")
        assert _text(view)[-1].startswith(" current · plot pinned · plot 1 of 1")
        _wait_for(lambda: fake.started)
        _save(path, _code("p", 1))
        view.poll()
        assert _text(view)[-1].startswith(" current · plot pinned · old plot")
        _press(view, " ")
        assert _text(view)[-1].startswith(" pinned")
        assert "old plot" not in _text(view)[-1]
        _save(path, _plot("p", new))
        view.poll()
        for png, status in ((old, " pinned"), (new, " current · plot 1 of 1"), (old, " pinned")):
            assert [shown for shown, _, _ in view.plots()] == [png]
            assert _text(view)[-1].startswith(status)
            _press(view, " ")
    finally:
        fake.finish(kernel.Outcome.OK)
        view.close()


def test_the_pin_does_not_stand_in_for_a_plot_that_is_gone(path: Path, fake: FakeKernel) -> None:
    old = _png(400, 200)
    _save(path, _plot("p", old))
    view = _open(path)
    try:
        _press(view, "r", "z", "p", " ")
        _wait_for(lambda: fake.started)
        _save(path, _code("p", 1))
        view.poll()
        assert view.opened
    finally:
        fake.finish(kernel.Outcome.OK)
    _status_with(view, "cell 1 done")
    assert not view.opened
    assert view.plots() == []
    _save(path, _plot("p", _png(300, 200)))
    view.poll()
    _press(view, "z")
    assert [png for png, _, _ in view.plots()] == [_png(300, 200)]
    _press(view, " ")
    assert [png for png, _, _ in view.plots()] == [old]
    view.close()


def test_the_pinned_plot_is_never_published(path: Path) -> None:
    red, green = _png(400, 200), _png(400, 210)
    _save(path, _plot("p", red), _plot("q", green))
    view = _open(path, lines=61)
    _press(view, "z", "p")
    assert _published(view) == ("p", selection.PlotMark.of(red, 1, 1))
    _press(view, "z", "j", "z")
    live = ("q", selection.PlotMark.of(green, 1, 1))
    assert _published(view) == live
    _press(view, " ")
    assert _published(view) == ("q", None)
    _save(path, _plot("p", red), _plot("q", red))  # also if the live plot is the same now
    view.poll()
    assert _published(view) == ("q", None)
    _press(view, " ")
    assert _published(view) == ("q", selection.PlotMark.of(red, 1, 1))
    view.close()


def test_pinning_and_flipping_count_as_using_the_pane(path: Path) -> None:
    _save(path, _plot("p", _png()), _code("b"))
    first, second = _open(path, lines=61), _open(path, lines=61)
    _press(first, "z")
    for key in ("p", " ", " "):
        _press(second, "G", "g", "G")
        assert _published(second) == ("b", None)
        _press(first, key)
        assert _published(first)[0] == "p"
    for view in (first, second):
        view.close()


def test_p_on_a_plot_that_is_pinned_already_counts_as_using_the_pane(path: Path) -> None:
    _save(path, _plot("p", _png()), _code("b"))
    first, second = _open(path, lines=61), _open(path, lines=61)
    _press(first, "z", "p")
    for _ in range(2):  # the second time, the status line is the same too
        _press(second, "G", "g", "G")
        assert _published(second) == ("b", None)
        first.changed = False
        _press(first, "p")
        assert first.changed  # or the loop would not publish it
        assert _published(first)[0] == "p"
    for view in (first, second):
        view.close()


def test_p_on_the_pinned_side_keeps_the_pin_and_says_nothing_new(path: Path) -> None:
    red, green = _png(400, 200), _png(400, 210)
    _save(path, _plot("p", red), _plot("q", green))
    view = _open(path, columns=100, lines=61)
    _press(view, "z", "p", "z", "j", "z", " ")
    before = _text(view)[-1], view._acted
    _press(view, "p")
    assert (_text(view)[-1], view._acted) == before
    assert [png for png, _, _ in view.plots()] == [red]
    _press(view, " ")
    assert [png for png, _, _ in view.plots()] == [green]


def test_a_new_pane_has_no_pin(path: Path) -> None:
    _save(path, _plot("p", _png()))
    view = _open(path)
    _press(view, "z", "p")
    view.close()
    view = _open(path)
    _press(view, "z", " ")
    assert not view.opened
    view.close()


def test_the_mark_is_drawn_only_where_the_running_cell_is(ten: Path, fake: FakeKernel) -> None:
    view = _open(ten)
    _press(view, "r", "G")
    assert view.tick(0.0) is None  # out of view
    _press(view, "g")
    row, text = view.tick(0.0)
    assert row == 0
    assert text in view.lines()[0]
    view.resize(12, 11, CELL)  # too narrow for the number column
    assert view.tick(0.0) is None


def test_the_mark_takes_the_place_of_a_long_number(path: Path, fake: FakeKernel) -> None:
    _save(path, *(_code(f"c{i}", 1) for i in range(100)))
    view = _open(path, lines=500)
    _press(view, "G", "r")
    line = next(line for line in _text(view) if "c99_0" in line)
    assert line[0:2].strip() == "" and line[2] in app.SPINNER


def test_no_mark_is_drawn_over_an_opened_output(path: Path, fake: FakeKernel) -> None:
    _save(path, _plot("p", _png()))
    view = _open(path)
    _press(view, "r", "z")
    assert view.opened
    assert view.tick(0.0) is None


def test_the_running_cell_is_named_by_its_current_number(ten: Path, fake: FakeKernel) -> None:
    view = _open(ten, columns=100)
    _press(view, "r")
    _save(ten, _code("new"), _code("c0"))
    view.poll()
    assert "running cell 2" in _text(view)[-1]
    _save(ten, _code("new"))
    view.poll()
    assert "running a deleted cell" in _text(view)[-1]
    _save(ten, _code("new"), _code("newer"), _code("c0"))
    fake.finish(kernel.Outcome.OK)
    _status_with(view, "cell 3 done")


def test_r_on_a_running_or_waiting_cell_only_says_so(ten: Path, fake: FakeKernel) -> None:
    view = _open(ten, columns=100)
    _press(view, "r", "r")
    assert "cell 1 is already running" in _text(view)[-1]
    _press(view, "j", "r")
    assert "running cell 1, 1 waiting" in _text(view)[-1]
    _press(view, "r")
    assert "cell 2 is already waiting" in _text(view)[-1]
    fake.finish(kernel.Outcome.OK)
    _status_with(view, "running cell 2")
    fake.finish(kernel.Outcome.OK)
    _status_with(view, "cell 2 done")
    assert fake.ran == ["c0", "c1"]
    _press(view, "r")
    fake.finish(kernel.Outcome.OK)
    _status_with(view, "cell 2 done")
    assert fake.ran == ["c0", "c1", "c1"]


def test_r_on_markdown_says_there_is_nothing_to_run(path: Path, fake: FakeKernel) -> None:
    _save(path, new_markdown_cell("text"))
    view = _open(path, columns=100)
    _press(view, "r")
    assert "cell 1 is markdown; nothing to run" in _text(view)[-1]
    assert "running" not in _text(view)[-1]


@pytest.mark.parametrize(
    ("end", "outputs", "expected"),
    [
        (kernel.Outcome.FAILED, [_error("ValueError", "bad")], "cell 1 failed: ValueError: bad"),
        (
            kernel.Outcome.FAILED,
            [_error("E", "\x1b[31mred\x1b[0m\x1b]0;title\x07\nsecond\u202e line")],
            "cell 1 failed: E: red ·",
        ),
        (kernel.Outcome.FAILED, [_error("AssertionError", "")], "cell 1 failed: AssertionError ·"),
        (kernel.Outcome.FAILED, [], "cell 1 failed ·"),
        (
            kernel.Outcome.INTERRUPTED,
            [_error("KeyboardInterrupt", "")],
            "cell 1 was interrupted ·",
        ),
        (
            NotebookError("{path}: cell c0 was edited while it ran; output not saved"),
            [],
            "cell 1: the cell was edited while it ran; output not saved",
        ),
        (
            NotebookError("{path}: {folder}/.venv/bin/python has no ipykernel. Install it:\n  uv"),
            [],
            "cell 1: .venv/bin/python has no ipykernel. Install it ·",
        ),
        (RuntimeError(""), [], "cell 1: RuntimeError ·"),
    ],
)
def test_the_result_of_a_run_is_short_and_clean(
    ten: Path,
    fake: FakeKernel,
    end: kernel.Outcome | Exception,
    outputs: list[NotebookNode],
    expected: str,
) -> None:
    if isinstance(end, Exception):
        text = str(end).replace("{path}", str(ten))
        end = type(end)(text.replace("{folder}", os.path.realpath(ten.parent)))
    view = _open(ten, columns=120)
    _press(view, "r")
    fake.finish(end, *outputs)
    _status_with(view, expected)


def test_a_long_error_fits_on_the_status_line_of_a_narrow_pane(
    tmp_path: Path, fake: FakeKernel
) -> None:
    path = tmp_path / "a-rather-long-notebook-name.ipynb"
    _save(path, _code("c0"))
    view = _open(path, columns=40)
    _press(view, "r")
    fake.finish(kernel.Outcome.FAILED, _error("ValueError", "x" * 5000))
    status = _status_with(view, "failed")
    assert len(status) == 40
    assert "cell 1 failed: ValueError: xx" in status


def test_i_interrupts_without_blocking(ten: Path, fake: FakeKernel) -> None:
    view = _open(ten, columns=100)
    _press(view, "i")  # the CLI may have started the running cell, so this always tries
    assert "interrupting" in _text(view)[-1]
    _status_with(view, "interrupt sent")
    assert fake.interrupts == 1
    fake.alive = False
    _press(view, "i")
    _status_with(view, "no kernel is running")


def test_i_cancels_the_first_run_that_has_not_begun(ten: Path, fake: FakeKernel) -> None:
    view = _open(ten, columns=100)
    fake.may_start.clear()  # as while a kernel starts, or another process runs a cell
    _press(view, "r", "j", "r", "i")
    status = _status_with(view, "cell 1 was cancelled")
    assert "running cell 2 ·" in status
    _press(view, "k", "r")  # the same cell again, behind the other one
    assert "running cell 2, 1 waiting" in _text(view)[-1]
    fake.may_start.set()
    fake.finish(kernel.Outcome.OK)
    _status_with(view, "cell 2 done")
    fake.finish(kernel.Outcome.OK)
    _status_with(view, "cell 1 done")
    assert fake.ran == ["c1", "c0"]
    assert fake.interrupts == 0


def test_a_second_i_interrupts_the_cell_that_was_waited_for(ten: Path, fake: FakeKernel) -> None:
    view = _open(ten, columns=100)
    fake.may_start.clear()
    _press(view, "r", "i")
    _status_with(view, "cell 1 was cancelled")
    _press(view, "i")
    _status_with(view, "interrupt sent")
    assert fake.interrupts == 1
    fake.may_start.set()
    _press(view, "j", "r")
    fake.finish(kernel.Outcome.OK)
    _status_with(view, "cell 2 done")
    assert fake.ran == ["c1"]


def test_i_interrupts_the_executing_cell_and_not_a_waiting_one(ten: Path, fake: FakeKernel) -> None:
    view = _open(ten, columns=100)
    _press(view, "r", "j", "r")
    _wait_for(lambda: fake.started)
    _press(view, "i")
    _status_with(view, "interrupt sent")
    assert fake.interrupts == 1
    fake.finish(kernel.Outcome.INTERRUPTED)
    assert "running cell 2" in _status_with(view, "cell 1 was interrupted")


def test_a_run_that_fails_to_start_after_it_was_cancelled_is_silent(
    ten: Path, fake: FakeKernel, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(_: Path, cell_id: str, stop: Callable[[bool], bool]) -> kernel.Result:
        fake.asked.append(cell_id)
        assert fake.may_start.wait(10)
        raise NotebookError("no ipykernel")

    monkeypatch.setattr(kernel, "execute", fail)
    fake.may_start.clear()
    view = _open(ten, columns=100)
    _press(view, "r")
    _wait_for(lambda: fake.asked)
    _press(view, "i")
    _status_with(view, "cell 1 was cancelled")
    fake.may_start.set()
    time.sleep(0.1)
    view.poll()
    assert "no ipykernel" not in _text(view)[-1]


def test_an_interrupt_that_fails_says_why(
    ten: Path, fake: FakeKernel, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(_: Path) -> bool:
        raise NotebookError("cannot check the kernel process: no\x1b[31m way")

    monkeypatch.setattr(kernel, "interrupt", fail)
    view = _open(ten, columns=100)
    _press(view, "i")
    _status_with(view, "cannot check the kernel process: no way")


def test_the_view_is_only_changed_by_its_own_thread(ten: Path, fake: FakeKernel) -> None:
    view = _open(ten, columns=100)
    _press(view, "r")
    before = {t for t in threading.enumerate() if t.daemon}
    assert before  # a run can never keep the process alive
    view.changed = False
    fake.finish(kernel.Outcome.OK)
    time.sleep(0.1)
    assert not view.changed
    assert "running cell 1" in _text(view)[-1]


# Explaining code. `claude` is replaced here, by a function or by a program.


class FakeClaude:
    """Explains cells as soon as it may, unless cancelled."""

    def __init__(self) -> None:
        self.asked: list[list[str]] = []  # the ids of each request
        self.sources: list[str] = []
        self.cancelled = 0
        self.may_answer = threading.Event()
        self.may_answer.set()
        self.error: Exception | None = None
        self.silent: set[str] = set()  # cells without an answer
        self.words = 1
        self.over = False

    def explain(self, cells: list[tuple[str, str]], cancelled: threading.Event) -> dict[str, str]:
        self.asked.append([cell_id for cell_id, _ in cells])
        self.sources += [source for _, source in cells]
        while not self.may_answer.wait(0.01):
            if cancelled.is_set() or self.over:
                self.cancelled += 1
                return {}
        if self.error:
            raise self.error
        more = " word" * (self.words - 1)
        return {name: f"About_{name}{more}" for name, _ in cells if name not in self.silent}


@pytest.fixture
def claude(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeClaude]:
    claude = FakeClaude()
    monkeypatch.setattr(explain, "explain", claude.explain)
    monkeypatch.setattr(app, "_SETTLE_SECONDS", 0.2)
    yield claude
    claude.over = True


def _poll_until(view: View, done: Callable[[], object]) -> None:
    """Poll as the loop does until something is true."""
    deadline = time.monotonic() + 10
    while not done():
        assert time.monotonic() < deadline, f"timed out: {_text(view)}"
        time.sleep(0.01)
        view.poll()


def _poll_for(view: View, seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        view.poll()
        time.sleep(0.01)


def _idle(view: View) -> bool:
    return "explaining" not in _text(view)[-1]


def _abouts(path: Path) -> list[str | None]:
    return [store.about(cell) for cell in store.load(path).cells]


def test_declining_keeps_code_folded_without_sending_later_cells(
    path: Path, claude: FakeClaude
) -> None:
    _save(path, _code("a"))
    view = _open(path)
    _press(view, "c")
    _status_with(view, "Send code via Claude? y/n")
    assert "a_0 … 3 lines" in _text(view)[0]
    assert not claude.asked
    _press(view, "n", "c", "c")
    _save(path, _code("a"), _code("b"))
    _poll_for(view, 1.5)
    assert "b_0 … 3 lines" in "\n".join(_text(view))
    assert "Send code" not in _text(view)[-1]
    assert not claude.asked


@pytest.mark.parametrize("zoom", [False, True])
@pytest.mark.parametrize(
    ("columns", "prompt"), [(24, "Claude · send code y/n"), (40, "Send code via Claude? y/n")]
)
def test_paste_keeps_the_consent_question_readable_in_a_narrow_pane(
    path: Path, claude: FakeClaude, zoom: bool, columns: int, prompt: str
) -> None:
    _save(path, _plot("p", _png()))
    view = _open(path, columns=columns)
    _press(view, "c")
    view.poll()
    if zoom:
        _press(view, "z")
        assert view.opened
    view.paste_ignored()
    assert prompt in _text(view)[-1]
    assert not claude.asked


def _permit_explanations(view: View) -> None:
    _status_with(view, "Send code via Claude? y/n")
    _press(view, "y")


def test_c_explains_code_batch_by_batch_without_blocking(path: Path, claude: FakeClaude) -> None:
    _save(path, *(_code(f"c{i}") for i in range(12)))
    view = _open(path, columns=100, lines=60)
    claude.may_answer.clear()
    _press(view, "c")
    _permit_explanations(view)
    assert "explaining 12 cells" in _text(view)[-1]
    _poll_until(view, lambda: claude.asked)
    _press(view, "j")
    assert "cell 2/12 · explaining 12 cells" in _text(view)[-1]
    assert "c0_0 … 3 lines" in _text(view)[0]
    claude.may_answer.set()
    _wait_for(lambda: _abouts(path)[9])
    claude.may_answer.clear()
    view.changed = False
    status = _status_with(view, "explaining 2 cells")
    assert view.changed
    assert "cell 2/12" in status
    assert "About_c0" in _text(view)[0]
    assert "c10_0 … 3 lines" in "\n".join(_text(view))
    claude.may_answer.set()
    _poll_until(view, lambda: _idle(view))
    assert _abouts(path) == [f"About_c{i}" for i in range(12)]
    assert claude.asked == [[f"c{i}" for i in range(10)], ["c10", "c11"]]


def test_only_code_without_an_explanation_is_sent(path: Path, claude: FakeClaude) -> None:
    _save(path, new_markdown_cell("note"), _code("a"), _code("b"), new_code_cell(" \n"))
    store.set_abouts(path, {"a": (_code("a").source, "Known.")})
    view = _open(path, columns=100)
    _poll_for(view, 0.1)
    _press(view, "enter", "j", "enter")  # a cell alone is folded without asking
    _poll_for(view, 0.3)
    assert "Known." in "\n".join(_text(view))
    assert claude.asked == []
    _press(view, "c")
    _permit_explanations(view)
    assert "explaining 1 cell ·" in _text(view)[-1]
    _poll_until(view, lambda: _idle(view))
    assert claude.asked == [["b"]]


def test_nothing_is_asked_without_ai(ten: Path, claude: FakeClaude) -> None:
    view = View(ten, ai=False)
    view.resize(100, 11, CELL)
    view.poll()
    _press(view, "c")
    assert _idle(view)
    _poll_for(view, 0.3)
    assert claude.asked == []


def test_a_cell_without_an_answer_is_asked_again_only_after_c(
    path: Path, claude: FakeClaude
) -> None:
    _save(path, _code("a"), _code("b"))
    claude.silent = {"b"}
    view = _open(path, columns=100)
    _press(view, "c")
    _permit_explanations(view)
    _poll_until(view, lambda: _idle(view))
    _poll_for(view, 0.4)
    assert claude.asked == [["a", "b"]]
    assert "b_0 … 3 lines" in _text(view)[2]
    _press(view, "c", "c")
    _poll_until(view, lambda: _idle(view))
    assert claude.asked == [["a", "b"], ["b"]]


def test_changed_and_new_cells_are_explained_once_they_settle(
    path: Path, claude: FakeClaude
) -> None:
    _save(path, _code("a"))
    view = _open(path, columns=100)
    _press(view, "c")
    _permit_explanations(view)
    _poll_until(view, lambda: _idle(view))
    claude.sources.clear()
    for lines in range(4, 8):  # someone is still writing
        _save(path, _code("a", lines), _code("b", lines))
        _poll_for(view, 0.08)
        assert claude.sources == []
        assert f"a_0 … {lines} lines" in _text(view)[0]
        assert "explaining 2 cells" in _text(view)[-1]
    _poll_until(view, lambda: _idle(view))
    assert claude.sources == [_code("a", 7).source, _code("b", 7).source]
    assert _abouts(path) == ["About_a", "About_b"]


def test_an_answer_for_code_that_changed_meanwhile_is_not_used(
    path: Path, claude: FakeClaude
) -> None:
    _save(path, _code("a"))
    view = _open(path, columns=100)
    claude.may_answer.clear()
    _press(view, "c")
    _permit_explanations(view)
    _poll_until(view, lambda: claude.asked)
    _save(path, _code("a", 4))
    view.poll()
    claude.may_answer.set()
    _poll_until(view, lambda: _idle(view))
    assert claude.sources == [_code("a").source, _code("a", 4).source]
    assert _abouts(path) == ["About_a"]


def test_code_that_was_away_when_its_answer_came_is_asked_for_again(
    path: Path, claude: FakeClaude
) -> None:
    _save(path, _code("a"))
    view = _open(path, columns=100)
    claude.may_answer.clear()
    _press(view, "c")
    _permit_explanations(view)
    _poll_until(view, lambda: claude.asked)
    _save(path, new_markdown_cell("note"))
    view.poll()
    claude.may_answer.set()
    _poll_for(view, 0.3)
    assert len(claude.asked) == 1
    _save(path, _code("a"))
    view.poll()
    assert "explaining 1 cell ·" in _text(view)[-1]
    _poll_until(view, lambda: _idle(view))
    assert _abouts(path) == ["About_a"]
    assert len(claude.asked) == 2


def test_a_cell_whose_code_is_shown_is_not_explained(path: Path, claude: FakeClaude) -> None:
    _save(path, _code("a"), _code("b"))
    view = _open(path, columns=100)
    _press(view, "c", "enter")
    _permit_explanations(view)
    assert "explaining 1 cell ·" in _text(view)[-1]
    _poll_until(view, lambda: _idle(view))
    _poll_for(view, 0.3)
    assert claude.asked == [["b"]]
    _press(view, "enter")
    assert "explaining 1 cell ·" in _text(view)[-1]
    _poll_until(view, lambda: _idle(view))
    assert claude.asked == [["b"], ["a"]]


def test_a_failure_is_shown_and_not_tried_again_until_c(ten: Path, claude: FakeClaude) -> None:
    claude.error = ExplainError("claude is not logged in")
    view = _open(ten, columns=100)
    _press(view, "c")
    _permit_explanations(view)
    _status_with(view, "claude is not logged in")
    assert _idle(view)
    _press(view, "row", "j")  # reading on must not hide the reason
    _save(ten, _code("new"))
    _poll_for(view, 0.4)
    assert "claude is not logged in" in _text(view)[-1]
    assert len(claude.asked) == 1
    claude.error = None
    _press(view, "c")
    assert "logged in" not in _text(view)[-1]
    _poll_for(view, 0.1)
    assert len(claude.asked) == 1
    _press(view, "c")
    _poll_until(view, lambda: _abouts(ten) == ["About_new"])


@pytest.mark.parametrize(
    ("error", "shown"),
    [
        (NotebookError("{path}: not valid JSON"), "· not valid JSON"),
        (OSError(28, "No space left on device"), "No space left on device"),
        (RuntimeError(""), "RuntimeError"),
    ],
)
def test_a_failed_save_is_shown_and_stops(
    ten: Path,
    claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    shown: str,
) -> None:
    def fail(*_: object) -> None:
        raise type(error)(*(str(a).replace("{path}", str(ten)) for a in error.args))

    monkeypatch.setattr(store, "set_abouts", fail)
    view = _open(ten, columns=120)
    _press(view, "c")
    _permit_explanations(view)
    _status_with(view, shown)
    _poll_for(view, 0.3)
    assert len(claude.asked) == 1


def test_showing_code_again_cancels(ten: Path, claude: FakeClaude) -> None:
    claude.may_answer.clear()
    view = _open(ten, columns=100)
    _press(view, "c")
    _permit_explanations(view)
    _poll_until(view, lambda: claude.asked)
    _press(view, "c")
    assert _idle(view)
    _wait_for(lambda: claude.cancelled)
    _poll_for(view, 0.3)
    assert len(claude.asked) == 1
    _press(view, "c")
    assert "explaining 10 cells" in _text(view)[-1]
    claude.may_answer.set()
    _poll_until(view, lambda: _idle(view))
    assert None not in _abouts(ten)


def test_nothing_is_asked_while_the_file_is_broken(path: Path, claude: FakeClaude) -> None:
    _save(path, _code("a"))
    view = _open(path, columns=100)
    path.write_text("{")
    view.poll()
    _press(view, "c")
    _poll_for(view, 0.1)
    assert claude.asked == []
    assert _idle(view)
    _save(path, _code("a"))
    _permit_explanations(view)
    _poll_until(view, lambda: _abouts(path) == ["About_a"])


def test_closing_cancels_and_waits(ten: Path, claude: FakeClaude) -> None:
    claude.may_answer.clear()
    view = _open(ten)
    _press(view, "c")
    _permit_explanations(view)
    _poll_until(view, lambda: claude.asked)
    view.close()
    assert claude.cancelled == 1


def test_closing_does_not_hang_on_a_stuck_request(
    ten: Path, claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    stuck = threading.Event()
    monkeypatch.setattr(explain, "explain", lambda *_: stuck.wait(10) and {})
    monkeypatch.setattr(app, "_QUIT_SECONDS", 0.1)
    view = _open(ten)
    _press(view, "c")
    _permit_explanations(view)
    view.poll()
    began = time.monotonic()
    view.close()
    assert time.monotonic() - began < 2
    stuck.set()


# Keeping the place when explanations arrive


def test_a_short_notebook_does_not_jump_to_its_end(ten: Path, claude: FakeClaude) -> None:
    claude.words = 30
    view = _open(ten, lines=25)
    _press(view, "c", "j", "j")  # all ten cells fit now, and will not when explained
    _permit_explanations(view)
    _poll_until(view, lambda: _idle(view))
    assert "About_c0" in _text(view)[0]
    assert "cell 3/10" in _text(view)[-1]


def test_one_cell_that_grows_out_of_the_pane_keeps_its_top(path: Path, claude: FakeClaude) -> None:
    claude.words = 80
    _save(path, _code("a"))
    view = _open(path, columns=40, lines=6)
    _press(view, "c")
    _permit_explanations(view)
    _poll_until(view, lambda: _abouts(path)[0] and _idle(view))
    assert "About_a" in _text(view)[0]


@pytest.mark.parametrize(("keys", "top"), [("G", False), ("Gg", True)])
def test_only_going_to_the_end_makes_a_short_notebook_follow(
    path: Path, claude: FakeClaude, keys: str, top: bool
) -> None:
    claude.words = 80
    _save(path, _code("a"))
    view = _open(path, columns=40, lines=6)
    _press(view, "c", *keys)
    _permit_explanations(view)
    _poll_until(view, lambda: _abouts(path)[0] and _idle(view))
    assert ("About_a" in _text(view)[0]) == top


def test_the_selected_cell_stays_selected_and_in_view(ten: Path, claude: FakeClaude) -> None:
    claude.words = 30
    view = _open(ten, lines=25)
    _press(view, "c", *"jjjjjjj")
    _permit_explanations(view)
    _poll_until(view, lambda: _idle(view))
    assert "cell 8/10" in _text(view)[-1]
    assert any("▌" in row and "About_c7" in row for row in _text(view))


def test_the_end_stays_in_view_for_new_cells(path: Path, claude: FakeClaude) -> None:
    claude.words = 30
    _save(path, _code("a"), _code("b"))
    view = _open(path, lines=6)  # explained, the last cell would only begin in view
    _press(view, "c", "G")
    _permit_explanations(view)
    _poll_until(view, lambda: _idle(view))
    assert "cell 2/2" in _text(view)[-1]
    assert "word" in _text(view)[-2]
    _save(path, *store.load(path).cells, _code("new"))
    view.poll()
    assert "new_0" in _text(view)[-2]


def test_a_long_output_does_not_move_when_its_cell_is_explained(
    path: Path, claude: FakeClaude
) -> None:
    claude.words = 30
    _save(path, _printed("p", _numbered(28)), _code("q"))
    view = _open(path)
    claude.may_answer.clear()
    _press(view, "c", *["row"] * 6)
    _permit_explanations(view)
    before = _text(view)[:-1]
    assert "line 4" in before[0]
    claude.may_answer.set()
    _poll_until(view, lambda: _idle(view))
    assert _text(view)[:-1] == before


def test_an_opened_output_stays_open_when_explanations_arrive(
    path: Path, claude: FakeClaude
) -> None:
    _save(path, _code("a"), _printed("p", _numbered(50)), _code("b"))
    view = _open(path, columns=100)
    claude.may_answer.clear()
    _press(view, "c", "j", "z", "down", "down")
    _permit_explanations(view)
    before = _text(view)[:-1]
    assert "line 2" in before[0]
    claude.may_answer.set()
    _poll_until(view, lambda: _idle(view))
    assert view.opened
    assert _text(view)[:-1] == before
    _press(view, "z")
    assert "cell 2/3" in _text(view)[-1]
    assert "About_p" in "\n".join(_text(view))


# The real loop in a pseudo-terminal

# Formulas


class FakePictures:
    """Has only the formulas and diagrams that a test puts there."""

    def __init__(self) -> None:
        self.there: dict[str, Picture | PictureError] = {}
        self.asked: set[str] = set()
        self.new = self.closed = False

    def add(self, source: str, rows: int) -> bytes:
        png = _png(100, rows * CELL.height)
        self.there[source] = Picture(png, 100, rows * CELL.height)
        self.new = True
        return png

    def draw(self, source: str, width: int, height: int) -> bytes:
        """Add a diagram of this own size."""
        png = _png(2 * width, 2 * height)
        self.there[source] = Picture(png, 2 * width, 2 * height, 2.0)
        self.new = True
        return png

    def formula(self, source: str, *_: object) -> Picture | PictureError | None:
        self.asked.add(source)
        return self.there.get(source)

    def diagram(self, source: str, *_: object) -> Picture | PictureError | None:
        return self.formula(source)

    def poll(self) -> bool:
        new, self.new = self.new, False
        return new

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def formulas(monkeypatch: pytest.MonkeyPatch) -> FakePictures:
    fake = FakePictures()
    monkeypatch.setattr(app, "Pictures", lambda: fake)
    return fake


def _words(name: str, source: str) -> NotebookNode:
    cell = new_markdown_cell(source)
    cell.id = name
    return cell


def test_a_formula_appears_once_it_is_drawn(path: Path, formulas: FakePictures) -> None:
    _save(path, _words("m", "Before\n\n$$x$$\n\nafter $a^2$"), _code("c"))
    view = _open(path)
    assert [line.rstrip()[4:] for line in _text(view)[:5]] == [
        "Before",
        "",
        "drawing…",
        "",
        "after a²",
    ]
    assert view.plots() == []
    view.changed = False
    view.poll()
    assert not view.changed
    png = formulas.add("x", 3)
    view.poll()
    assert view.changed
    assert view.plots() == [(png, 4, Slice(2, 10, 3, 0, 100, 60))]
    assert "after a²" in _text(view)[6]
    assert png in view.pngs()
    _press(view, "z")
    assert not view.opened
    view.close()
    assert formulas.closed


def test_only_formulas_near_the_view_are_drawn(path: Path, formulas: FakePictures) -> None:
    far = [_code(f"c{i}", 9) for i in range(4)]
    _save(path, _words("a", "$$x$$"), *far, _words("b", "$$y$$"))
    view = _open(path)
    assert formulas.asked == {"x"}
    _press(view, "G")
    assert formulas.asked == {"x", "y"}
    formulas.add("x", 4)
    formulas.add("y", 2)
    view.poll()
    assert [size.rows for *_, size in view.plots()] == [2]
    assert len(view.pngs()) == 1
    assert "cell 6/6" in _text(view)[-1]
    _press(view, "g")
    assert [size.rows for *_, size in view.plots()] == [4]


def test_a_notebook_without_formulas_asks_for_nothing(path: Path, formulas: FakePictures) -> None:
    _save(path, _words("m", "costs $5"), new_code_cell("$$x$$"), _words("n", "so $x^2$"))
    _open(path)
    assert formulas.asked == set()


def test_the_source_is_shown_without_image_support(path: Path, formulas: FakePictures) -> None:
    _save(path, _words("m", "$$\\frac{a}{b}$$"))
    view = _open(path, cell=None)
    assert "\\frac{a}{b}" in _text(view)[0]
    assert formulas.asked == set()


def test_formulas_above_the_view_do_not_move_it(path: Path, formulas: FakePictures) -> None:
    text = "\n\n".join(["$$x$$", *(f"line {i}" for i in range(20)), "$$y$$", "end"])
    _save(path, _words("m", text), _code("c", 30))
    view = _open(path)
    _press(view, *["row"] * 36)
    top = _text(view)[0]
    assert "line" in top
    formulas.add("x", 5)
    formulas.add("y", 4)
    view.poll()
    assert _text(view)[0] == top
    view.resize(50, 11, CELL)
    assert _text(view)[0].rstrip() == top.rstrip()


def test_a_short_notebook_stays_at_its_top_when_formulas_arrive(
    path: Path, formulas: FakePictures
) -> None:
    _save(path, _words("a", "first\n\n$$x$$"), _code("c"))
    view = _open(path)
    _press(view, "j")
    formulas.add("x", 6)
    view.poll()
    assert "first" in _text(view)[0]
    assert view.selected == "c"
    formulas.add("x", 6)
    _press(view, "G")
    assert "c_2" in _text(view)[-2]


def test_explanations_do_not_move_a_view_whose_selected_cell_was_pushed_out(
    path: Path, formulas: FakePictures
) -> None:
    cells = [_words("a", "first\n\n$$x$$\n\n$$y$$"), _code("c"), _code("d")]
    _save(path, *cells)
    view = _open(path)
    _press(view, "j", "c")
    formulas.add("x", 6)
    formulas.add("y", 6)
    view.poll()
    assert "first" in _text(view)[0]
    store.set_abouts(path, {"d": (cells[2].source, "It does something.")})
    view.poll()
    assert "first" in _text(view)[0]
    assert view.selected == "c"


def test_a_run_and_a_formula_that_arrive_together_keep_the_place(
    path: Path, formulas: FakePictures
) -> None:
    text = "\n\n".join(["$$x$$", *(f"line {i}" for i in range(20))])
    _save(path, _words("m", text), _printed("p", "one"))
    view = _open(path)
    _press(view, *["row"] * 12)
    top = _text(view)[0]
    formulas.add("x", 6)
    _save(path, _words("m", text), _printed("p", _numbered(20)))
    view.poll()
    assert _text(view)[0] == top


# Diagrams

FLOW = "graph LR\n  a --> b\n"
FENCE = f"```mermaid\n{FLOW}```"


def test_a_diagram_in_a_cell_is_drawn_in_its_place(path: Path, formulas: FakePictures) -> None:
    _save(path, _words("m", f"Before\n\n{FENCE}\n\nafter"), _code("c"))
    view = _open(path)
    assert "drawing…" in _text(view)[2]
    png = formulas.draw(FLOW, 200, 60)
    view.poll()
    assert view.plots() == [(png, 4, Slice(2, 20, 3, 0, 400, 120))]
    assert "after" in _text(view)[6]


def test_a_diagram_far_away_is_drawn_when_it_comes_near(path: Path, formulas: FakePictures) -> None:
    far = [_code(f"c{i}", 9) for i in range(4)]
    _save(path, _words("a", "words"), *far, _words("b", FENCE))
    view = _open(path)
    assert formulas.asked == set()
    _press(view, "G")
    assert formulas.asked == {FLOW}


def test_only_markdown_cells_have_diagrams(path: Path, formulas: FakePictures) -> None:
    shown = new_code_cell("x")
    shown.outputs = [new_output("display_data", {"text/markdown": FENCE})]
    _save(path, new_code_cell(FENCE), shown, _words("m", "say `mermaid`\n\n```\nmermaid\n```"))
    view = _open(path, lines=30)
    assert formulas.asked == set()
    assert not any(output.openable for output in view._page.outputs)


def test_a_broken_diagram_is_code_and_does_not_open(path: Path, formulas: FakePictures) -> None:
    _save(path, _words("m", FENCE))
    formulas.there[FLOW] = PictureError("line 2: no")
    view = _open(path)
    text = [line.rstrip()[4:].strip() for line in _text(view)]
    assert text[:3] == ["graph LR", "a --> b", "[line 2: no]"]
    _press(view, "z")
    assert not view.opened
    assert "graph LR" in _text(_open(path, cell=None))[0]


def test_z_and_a_click_open_a_cell_with_a_diagram(path: Path, formulas: FakePictures) -> None:
    formulas.draw(FLOW, 100, 50)
    formulas.add("x", 2)
    _save(path, _words("f", "$$x$$"), _words("m", f"{FENCE}\n\n![a plot](a.png)\n\nend"))
    view = _open(path, lines=21)
    view.click(0, 6)  # a cell with only a formula
    assert not view.opened
    _press(view, "z")
    assert view.opened
    assert view.selected == "m"
    ((_, column, part),) = view.plots()
    assert (column, part.columns) == (0, 60)  # as wide as the pane
    shown = [line.strip() for line in _text(view)]
    assert shown[part.rows : part.rows + 4] == ["", "🌆 a plot", "", "end"]  # only named
    _press(view, "esc")
    assert not view.opened
    view.click(3, 6)
    assert view.opened


def test_a_diagram_with_no_room_is_there_once_the_pane_is_wider(
    path: Path, formulas: FakePictures
) -> None:
    formulas.draw(FLOW, 100, 50)
    _save(path, _words("m", ">>> " + FENCE.replace("\n", "\n>>> ")))
    view = _open(path, columns=20)
    view.resize(64, 11, CELL)
    assert view.plots()


def test_the_pictures_of_one_cell_have_a_limit(
    path: Path, formulas: FakePictures, monkeypatch: pytest.MonkeyPatch
) -> None:
    sources = [f"graph LR\n  a --> b{i}\n" for i in range(4)]
    pngs = [formulas.draw(source, 100, 20) for source in sources]
    monkeypatch.setattr(texts, "MAX_OPENED", 2 * len(pngs[0]) + 1)
    _save(path, _words("m", "\n\n".join(f"```mermaid\n{s}```" for s in sources)))
    view = _open(path, lines=30)
    assert view.pngs() == pngs[:2]
    assert len(view._formulas._held) == 2
    shown = " ".join(_text(view))
    assert "b2" in shown
    assert "b3" in shown
    view.changed = False
    view.poll()
    assert not view.changed


def test_a_long_diagram_keeps_its_size_and_scrolls(path: Path, formulas: FakePictures) -> None:
    formulas.draw(FLOW, 200, 1000)  # 20 columns and 50 rows
    _save(path, _words("m", FENCE))
    view = _open(path)
    assert view.plots()[0][2].rows == 6  # 60 % of the pane
    _press(view, "z")
    assert view.plots()[0][2][:5] == (0, 20, 10, 0, 400)
    _press(view, "pagedown")
    assert view.plots()[0][2].y == 9 * 40
    assert "lines 10–19/50" in _text(view)[-1]


def test_an_opened_cell_follows_the_file_and_the_size(path: Path, formulas: FakePictures) -> None:
    def cell(last: str, source: str = FLOW) -> NotebookNode:
        lines = "\n\n".join(f"line {i}" for i in range(30))
        return _words("m", f"one\n\n```mermaid\n{source}```\n\n{lines}\n\n{last}")

    formulas.draw(FLOW, 200, 100)
    _save(path, cell("end"))
    view = _open(path)
    _press(view, "z", *["down"] * 50)
    if not _text(view)[0].strip():  # between two lines
        _press(view, "down")
    top = _text(view)[0].rstrip()
    assert "line" in top
    for columns in (40, 90, 60):
        view.resize(columns, 11, CELL)
        assert _text(view)[0].rstrip() == top
    _save(path, _code("new"), cell("the last"))
    view.poll()
    assert _text(view)[0].rstrip() == top
    _press(view, "G")
    assert "the last" in _text(view)[-2]
    _press(view, "g")
    assert "one" in _text(view)[0]
    # A new version of the diagram, first being drawn, then broken, then there.
    _save(path, cell("end", "graph TD\n"))
    view.poll()
    assert "drawing…" in _text(view)[2]
    formulas.there["graph TD\n"] = PictureError("line 1: no")
    formulas.new = True
    view.poll()
    assert view.opened
    assert "[line 1: no]" in _text(view)[3]
    png = formulas.draw("graph RL\n", 200, 100)
    _save(path, cell("end", "graph RL\n"))
    view.poll()
    assert view.plots()[0][0] == png
    assert png in view.pngs()


@pytest.mark.parametrize(
    "after",
    [[], [_words("m", "words")], [_printed("m", _numbered(50))]],
    ids=["deleted", "words", "code"],
)
def test_an_opened_cell_closes_when_its_diagram_is_gone(
    path: Path, formulas: FakePictures, after: list[NotebookNode]
) -> None:
    formulas.draw(FLOW, 200, 100)
    _save(path, _words("m", FENCE), _code("c"))
    view = _open(path)
    _press(view, "z")
    assert view.opened
    _save(path, *after, _code("c"))
    view.poll()
    assert not view.opened


def test_a_real_diagram_in_a_notebook(path: Path) -> None:
    _save(path, _words("m", f"Before\n\n{FENCE}\n\nafter"), _code("c"))
    view = _open(path, lines=30)
    try:
        deadline = time.monotonic() + 30
        while not view.plots():
            assert time.monotonic() < deadline
            time.sleep(0.02)
            view.poll()
        small = view.plots()[0][2]
        assert small.columns < 56
        _press(view, "z")
        assert view.plots()[0][2].columns > small.columns
    finally:
        view.close()


_START = """
import fcntl, sys, termios
from itertools import pairwise
from pathlib import Path
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
from zoshyt.viewer import app
{setup}
def settings():
    found = termios.tcgetattr(0)
    found[3] &= ~termios.PENDIN  # set by the driver itself on the way back to line input
    return found
before = settings()
try:
    code = app.open(Path(sys.argv[1]))
finally:
    # Checked here because macOS revokes the terminal when its session leader exits.
    print("settings restored:", settings() == before, flush=True)
sys.exit(code)
"""
_REPLY = b"\x1b_Gi=31;OK\x1b\\\x1b[6;20;10t"


class Pane:
    """The viewer in a pseudo-terminal that supports images."""

    def __init__(self, path: Path, setup: str, typed: bytes = b"", colour: bytes = b"") -> None:
        self.master, self.slave = os.openpty()
        self.size(60, 11)
        self.output = b""  # since the last `send`
        self.log = b""  # everything
        self.typed = typed  # sent once, just before the answer to the next size query
        self.colour = colour  # the answer to the query for the background, if any
        self.process = subprocess.Popen(
            [sys.executable, "-c", _START.format(setup=setup), str(path)],
            stdin=self.slave,
            stdout=self.slave,
            stderr=self.slave,
            start_new_session=True,
        )

    def size(self, columns: int, lines: int) -> None:
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("4H", lines, columns, 0, 0))

    def send(self, data: bytes) -> None:
        self.output = b""
        os.write(self.master, data)

    def _read(self, done: Callable[[], bool], what: str) -> None:
        deadline = time.monotonic() + 20  # starting a kernel is slow on a busy computer
        while not done():
            assert time.monotonic() < deadline, f"no {what} in {self.output[-2000:]!r}"
            if select.select([self.master], [], [], 0.02)[0]:
                data = os.read(self.master, 65536)
                self.output += data
                self.log += data
                if b"\x1b[16t" in data:
                    os.write(self.master, self.typed + _REPLY)
                    self.typed = b""
                if b"\x1b]11;?" in data and self.colour:
                    os.write(self.master, self.colour)

    def wait_for(self, text: bytes) -> None:
        self._read(lambda: text in self.output, repr(text))

    def wait_exit(self) -> int:
        self._read(lambda: self.process.poll() is not None, "exit")
        while select.select([self.master], [], [], 0)[0]:
            data = os.read(self.master, 65536)
            if not data:
                break
            self.output += data
            self.log += data
        return self.process.returncode

    def assert_restored(self) -> None:
        assert self.output.count(b"\x1b[?1049l") == 1
        assert b"\x1b[?25h" in self.output
        for mode in (b"1000", b"1006", b"2004"):
            assert self.log.count(b"\x1b[?%sh" % mode) == 1
            assert self.log.rindex(b"\x1b[?%sl" % mode) > self.log.index(b"\x1b[?%sh" % mode)
        assert b"settings restored: True" in self.output

    def close(self) -> None:
        self.process.kill()
        # Closed first: a process cannot exit while its output waits to be read.
        os.close(self.master)
        os.close(self.slave)
        self.process.wait(10)


@pytest.fixture
def start() -> Iterator[Callable[..., Pane]]:
    panes: list[Pane] = []

    def start(path: Path, setup: str = "", typed: bytes = b"", colour: bytes = b"") -> Pane:
        panes.append(Pane(path, setup, typed, colour))
        return panes[-1]

    yield start
    for pane in panes:
        pane.close()


def _assert_not_published(path: Path) -> None:
    folder = store.runtime_path(path, "").parent
    assert [file for file in folder.iterdir() if "selection" in file.name] == []


def test_pane_reloads_survives_a_broken_file_and_quits(
    path: Path, start: Callable[..., Pane]
) -> None:
    pane = start(path)
    pane.wait_for(b"waiting")
    _save(path, _code("first"))
    pane.wait_for(b"first_2")
    good = path.read_bytes()
    pane.output = b""
    path.write_bytes(good[:50])
    pane.wait_for(b"not valid JSON")
    assert b"first_2" in pane.output
    pane.output = b""
    changed = time.monotonic()
    _save(path, _code("first"), _plot("second", _png()))
    pane.wait_for(b"a=p")
    assert time.monotonic() - changed < 1
    assert selection.read(path) == "second"
    pane.send(b"q")
    assert pane.wait_exit() == 0
    _assert_not_published(path)
    assert pane.output.index(b"a=d,d=I") < pane.output.index(b"\x1b[?1049l")
    pane.assert_restored()


def test_q_closes_an_opened_output_before_it_quits(path: Path, start: Callable[..., Pane]) -> None:
    _save(path, _printed("p", _numbered(50)))
    pane = start(path)
    pane.wait_for(b"line 1")
    pane.send(b"z")
    pane.wait_for(b"z close")
    pane.send(b"q")
    pane.wait_for(b"q quit")
    pane.send(b"q")
    assert pane.wait_exit() == 0


def test_pane_redraws_after_a_resize(ten: Path, start: Callable[..., Pane]) -> None:
    pane = start(ten)
    pane.wait_for(b"cell 1/10")
    pane.output = b""
    pane.size(60, 20)
    pane.wait_for(b"c4_2")
    pane.wait_for(b"\x1b[20;1H")


def test_pane_takes_keys_typed_during_the_size_query(ten: Path, start: Callable[..., Pane]) -> None:
    pane = start(ten, typed=b"j\x1b[6~")
    pane.wait_for(b"c4_0")  # the page below, so the keys came after the notebook was loaded
    pane.send(b"\x1b")
    pane.typed = b"[5~"
    pane.size(60, 12)
    pane.wait_for(b"\x1b[12;1H")
    pane.wait_for(b"c0_0")
    pane.output = b""
    pane.typed = b"q"
    pane.size(60, 13)
    assert pane.wait_exit() == 0


def test_pane_shades_code_and_keeps_a_key_typed_during_the_colour_query(
    ten: Path, start: Callable[..., Pane]
) -> None:
    pane = start(ten, colour=b"j\x1b]11;rgb:1f1f/1f1f/2828\x1b\\\x1b[?62;c")
    pane.wait_for(b"cell 2/10")
    assert b"48;2;44;44;53m" in pane.output  # #2c2c35


@pytest.mark.parametrize("at", [2, 5, 9])
def test_pane_does_not_run_a_cell_for_a_late_split_reply(
    ten: Path, start: Callable[..., Pane], at: int
) -> None:
    pane = start(ten, "app.Runner.run = lambda *_: print('RAN', flush=True)")
    pane.wait_for(b"cell 1/10")
    pane.send(_COLOUR[:at])
    time.sleep(0.2)
    pane.send(_COLOUR[at:])
    time.sleep(0.2)
    pane.send(b"\x07j")
    pane.wait_for(b"cell 2/10")
    assert b"RAN" not in pane.log
    assert b"3 lines" not in pane.log


def test_ctrl_c_works_while_a_reply_is_skipped(ten: Path, start: Callable[..., Pane]) -> None:
    pane = start(ten)
    pane.wait_for(b"cell 1/10")
    pane.send(_COLOUR)
    time.sleep(0.1)
    pane.send(b"\x03")
    assert pane.wait_exit() == 130


def test_pane_joins_an_arrow_key_split_over_reads(ten: Path, start: Callable[..., Pane]) -> None:
    pane = start(ten)
    pane.wait_for(b"cell 1/10")
    pane.send(b"\x1b")
    os.write(pane.master, b"[6~")
    pane.wait_for(b"c4_0")


def test_pane_draws_a_burst_of_wheel_events_together(ten: Path, start: Callable[..., Pane]) -> None:
    pane = start(ten)
    pane.wait_for(b"cell 1/10")
    pane.send(b"\x1b[<65;5;5M" * 9)
    pane.wait_for(b"c9_0")
    assert pane.output.count(b"\x1b[?2026h") < 4


def test_pane_joins_a_click_split_over_reads(ten: Path, start: Callable[..., Pane]) -> None:
    pane = start(ten)
    pane.wait_for(b"cell 1/10")
    pane.send(b"\x1b[<0;1")
    os.write(pane.master, b"0;5M")
    pane.wait_for(b"cell 2/10")


@pytest.mark.parametrize(
    ("stop", "code"),
    [
        (lambda pane: pane.send(b"\x03"), 130),
        (lambda pane: pane.process.send_signal(signal.SIGTERM), 143),
        (lambda pane: pane.process.send_signal(signal.SIGHUP), 129),
    ],
    ids=["ctrl-c", "term", "hup"],
)
def test_signals_restore_the_terminal(
    path: Path, start: Callable[..., Pane], stop: Callable[[Pane], None], code: int
) -> None:
    _save(path, _plot("p", _png()))
    pane = start(path)
    pane.wait_for(b"a=p")
    assert selection.read(path) == "p"
    stop(pane)
    assert pane.wait_exit() == code
    _assert_not_published(path)
    assert b"a=d,d=I" in pane.output
    pane.assert_restored()


@pytest.mark.parametrize("stop", [b"q", b"\x03"])
def test_quitting_ends_a_running_claude(
    ten: Path, bin_folder: Path, start: Callable[..., Pane], stop: bytes
) -> None:
    pid = bin_folder / "pid"
    program = bin_folder / "claude"
    program.write_text(
        f"#!{sys.executable}\nimport os, time\n"
        f"open({str(pid) + '.new'!r}, 'w').write(str(os.getpid()))\n"
        f"os.rename({str(pid) + '.new'!r}, {str(pid)!r})\ntime.sleep(60)\n"
    )
    program.chmod(0o755)
    pane = start(ten)
    pane.wait_for(b"cell 1/10")
    pane.send(b"c")
    pane.wait_for(b"Send code via Claude? y/n")
    pane.send(b"y")
    pane.wait_for(b"explaining 10")
    _wait_for(pid.exists)
    asked = time.monotonic()
    pane.send(stop)
    pane.wait_exit()
    assert time.monotonic() - asked < 3
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)
    pane.assert_restored()


def test_a_crash_restores_the_terminal_and_shows_the_error(
    ten: Path, start: Callable[..., Pane]
) -> None:
    pane = start(ten, "def boom(*_): raise RuntimeError('boom')\napp.View.press = boom")
    pane.wait_for(b"cell 1/10")
    assert selection.read(ten) == "c0"
    pane.send(b"j")
    assert pane.wait_exit() == 1
    _assert_not_published(ten)
    assert pane.output.index(b"\x1b[?1049l") < pane.output.index(b"boom")
    pane.assert_restored()


_HELPER = """
import zoshyt.pictures
close = zoshyt.pictures.Pictures.close
def end(pictures):
    print(f"helper {pictures.helper_pid}.", flush=True)
    close(pictures)
zoshyt.pictures.Pictures.close = end
"""


@pytest.mark.parametrize("stop", [b"q", b"\x03"])
def test_the_helper_draws_in_the_text_colour_and_ends_with_the_pane(
    path: Path, start: Callable[..., Pane], stop: bytes
) -> None:
    _save(path, _words("m", "$$x^2$$"))
    pane = start(path, _HELPER)
    pane.wait_for(b"\x1b]10;?")
    pane.wait_for(b"a=p")
    pane.send(stop)
    pane.wait_exit()
    pid = int(pane.output.partition(b"helper ")[2].partition(b".")[0])
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    pane.assert_restored()


def test_no_helper_is_started_without_a_formula(path: Path, start: Callable[..., Pane]) -> None:
    _save(path, _words("m", "so $x^2$, for $5"))
    pane = start(path, _HELPER)
    pane.wait_for("so x²".encode())
    pane.send(b"q")
    assert pane.wait_exit() == 0
    assert b"helper None." in pane.output


def test_opening_does_not_load_the_kernel_client() -> None:
    code = "import sys, zoshyt.viewer.app; sys.exit('jupyter_client' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0


def test_open_needs_a_terminal(ten: Path) -> None:
    code = "import sys; from zoshyt.cli import main; sys.exit(main(['open', sys.argv[1]]))"
    done = subprocess.run([sys.executable, "-c", code, str(ten)], capture_output=True, input=b"")
    assert done.returncode == 1
    assert b"needs a terminal" in done.stderr


@pytest.mark.parametrize(
    ("background", "shade"),
    [((0x1F, 0x1F, 0x28), "#2c2c35"), ((255, 255, 255), "#f0f0f0"), ((0, 0, 0), "#0f0f0f")],
)
def test_code_background_stays_close_to_the_terminals(
    background: tuple[int, int, int], shade: str
) -> None:
    assert app._shade(background) == shade


# Panes that show something else than a notebook


class Feed(BasePane):
    """Two cards: a line of text, and a document with rows of text around each picture."""

    _ITEM = "card"

    def __init__(self, *pngs: bytes) -> None:
        super().__init__("feed")
        self.pngs_in_document = pngs
        output = Output("doc", 0, range(2, 3), range(0, 60), "# Plan", True)
        rows = [[Segment("a note")], [], [Segment("a document")]]
        self._show(["note", "doc"], Page(rows, [], [0, 2], [output]), follow=True)

    def _full(self, output: Output) -> Full:
        """Pictures of 4 rows, each after 6 rows of text, and 6 more rows of text."""
        body: list[Row] = []
        images = []
        for number, png in enumerate(self.pngs_in_document):
            body += [[Segment(f"text {number}.{i}")] for i in range(6)]
            images.append(Plot(png, len(body), 3, Size(20, 4)))
            body += [[] for _ in range(4)]
        body += [[Segment(f"end {i}")] for i in range(6)]
        return Full([], body, 8, 0, len(body), images)


def _open_document(*pngs: bytes) -> Feed:
    feed = Feed(*pngs)
    feed.resize(60, 9, CELL)  # 8 rows and the status line
    _press(feed, "j", "z")
    assert feed.opened
    return feed


def test_a_pane_works_without_a_notebook() -> None:
    feed = Feed()
    feed.resize(60, 9, CELL)
    assert _text(feed)[:3] == ["a note", "", "a document"]
    assert "feed · card 2/2" in _text(feed)[-1]  # it followed to the end
    _press(feed, "g", "c", "r", "i", "enter")  # keys about code do nothing
    assert feed.selected == "note"
    _press(feed, "z")
    assert "end 0" in _text(feed)[0]
    _press(feed, "esc")
    assert feed.selected == "doc"


def test_an_opened_document_scrolls_through_its_pictures() -> None:
    first, second = _png(200, 80), _png(200, 160)
    feed = _open_document(first, second)
    # 8 rows show 6 of text and the first 2 of the picture.
    assert feed.plots() == [(first, 3, Slice(6, 20, 2, 0, 200, 40))]
    _press(feed, "down", "down")
    assert feed.plots() == [(first, 3, Slice(4, 20, 4, 0, 200, 80))]
    assert _text(feed)[3:5] == ["text 0.5", ""]
    _press(feed, *["down"] * 6)  # its top 2 rows are gone
    assert feed.plots() == [(first, 3, Slice(0, 20, 2, 40, 200, 40))]
    _press(feed, "down", "down")
    assert feed.plots() == [(second, 3, Slice(6, 20, 2, 0, 200, 80))]
    _press(feed, "G")
    assert feed.plots() == [(second, 3, Slice(0, 20, 2, 80, 200, 80))]


def test_two_pictures_of_a_document_can_be_in_view() -> None:
    first, second = _png(200, 80), _png(200, 160)
    feed = _open_document(first, second)
    feed.resize(60, 31, CELL)
    assert [(png, part.row) for png, _, part in feed.plots()] == [(first, 6), (second, 16)]


def test_pictures_of_an_opened_document_stay_in_the_terminal() -> None:
    feed = _open_document(_png())
    images = Images()
    assert b"a=t" in draw(feed, images)
    _press(feed, "down")
    frame = draw(feed, images)
    assert b"a=p" in frame
    assert b"a=t" not in frame  # not sent again
    _press(feed, "esc")
    assert b"a=d,d=I" in draw(feed, images)  # and freed when it is closed


def test_a_document_has_no_pictures_when_the_status_line_has_the_only_row() -> None:
    feed = _open_document(_png())
    feed.resize(60, 1, CELL)
    assert feed.plots() == []


_OTHER = """
from rich.segment import Segment
from zoshyt.viewer import pane, render
class Feed(pane.Pane):
    def __init__(self):
        super().__init__("feed")
        self.polls = 0
    def poll(self):
        self.polls = min(self.polls + 1, 3)
        cards = range(self.polls)
        rows = [row for n in cards for row in ([Segment(f"card {n}")], [])][:-1]
        page = render.Page(rows, [], [2 * n for n in cards], [])
        self._show([str(n) for n in cards], page, follow=True)
        self.changed = True
    def close(self):
        print("closed", self.selected is not None, flush=True)
app.open = lambda _: app.open_pane(Feed, "watch")
"""


def test_the_loop_runs_any_pane(path: Path, start: Callable[..., Pane]) -> None:
    pane = start(path, _OTHER)
    pane.wait_for(b"card 2")
    pane.send(b"\x1b[<0;1;1M")  # a click on the first line
    pane.wait_for(b"item 1/3")
    pane.send(b"q")
    assert pane.wait_exit() == 0
    assert b"closed True" in pane.output
    pane.assert_restored()


def test_a_pane_without_a_terminal_names_its_command(capsys: pytest.CaptureFixture[str]) -> None:
    assert app.open_pane(Feed, "watch") == 1
    assert capsys.readouterr().err == "zoshyt: watch needs a terminal\n"


@pytest.mark.parametrize(
    ("colour", "background", "used"),
    [
        ((1, 2, 255), (0, 0, 0), "#0102ff"),
        (None, (20, 20, 20), "#dddddd"),
        (None, (250, 250, 240), "#222222"),
        (None, None, "#dddddd"),
    ],
)
def test_the_text_colour_can_always_be_read(
    colour: tuple[int, int, int] | None, background: tuple[int, int, int] | None, used: str
) -> None:
    assert app._text_colour(colour, background) == used


@pytest.mark.parametrize(
    ("background", "colour", "used"),
    [
        ((1, 2, 255), "#dddddd", "#0102ff"),
        (None, "#dddddd", "#000000"),
        (None, "#222222", "#ffffff"),
    ],
)
def test_an_unknown_background_is_unlike_the_text(
    background: tuple[int, int, int] | None, colour: str, used: str
) -> None:
    assert app._background(background, colour) == used


def test_the_background_reaches_the_formulas(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _save(path, _words("m", "$$x^2$$"))
    seen = []
    real = app.Formulas.lay_out

    def lay_out(*args: object) -> object:
        seen.append(args[-1])
        return real(*args)

    monkeypatch.setattr(app.Formulas, "lay_out", lay_out)
    view = app.View(path)
    view.background = "#123456"
    view.resize(60, 20, None)
    view.poll()
    view.close()
    assert set(seen) == {"#123456"}


# Editing


@pytest.fixture
def drafts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The folder for edited files, and an editor that is set but never started by a view."""
    folder = tmp_path / "drafts"
    folder.mkdir()
    monkeypatch.setattr(editor, "_FOLDER", str(folder))
    monkeypatch.setenv("EDITOR", "no-such-editor")
    return folder


def _sources(path: Path) -> list[str]:
    return [cell.source for cell in store.load(path).cells]


def _edited(view: View, text: str, problem: str = "") -> None:
    """Press `e`, write this in the editor and close it."""
    _press(view, "e")
    assert view.edit
    view.edit.draft.file.write_text(text)
    view.finish_edit(problem)


def test_e_gives_the_text_of_the_cell_to_the_editor(path: Path, drafts: Path) -> None:
    _save(path, _code("first"), _words("second", "# Title"))
    view = _open(path)
    _press(view, "e")
    assert view.edit and view.edit.argv == ["no-such-editor"]
    assert view.edit.draft.file.name == "cell-1.py"
    assert view.edit.draft.file.read_text() == "first_0\nfirst_1\nfirst_2\n"
    view.finish_edit("")
    assert view.edit is None
    assert "cell 1 not changed" in _text(view)[-1]
    _press(view, "j", "e")
    assert view.edit and view.edit.draft.file.name == "cell-2.md"
    view.close()
    assert not list(drafts.iterdir())


def test_the_edited_text_replaces_the_cell_and_clears_its_output(path: Path, drafts: Path) -> None:
    _save(path, _printed("a", "old output"), _printed("b", "other output"))
    view = _open(path)
    _edited(view, "new_code\n")
    text = "\n".join(_text(view))
    assert "new_code" in text and "old output" not in text and "other output" in text
    assert "cell 1 saved" in text
    assert _sources(path) == ["new_code", "b_0"]
    assert not list(drafts.iterdir())


@pytest.mark.parametrize("problem", ["", "not saved: the editor ended with 1"])
def test_without_a_change_nothing_is_written(path: Path, drafts: Path, problem: str) -> None:
    _save(path, _printed("a", "output"))
    before = path.stat()
    view = _open(path)
    _press(view, "e")
    view.finish_edit(problem)
    assert path.stat() == before
    assert problem in _text(view)[-1]
    assert not list(drafts.iterdir())


def test_an_editor_that_fails_changes_nothing_but_the_text_is_kept(
    path: Path, drafts: Path
) -> None:
    _save(path, _printed("a", "output"))
    before = path.read_bytes()
    view = _open(path, columns=200)
    _edited(view, "mine\n", "not saved: the editor ended with 1")
    assert path.read_bytes() == before
    [kept] = drafts.glob("*/cell-1.py")
    assert kept.read_text() == "mine\n"
    assert str(kept) in _text(view)[-1] and "not saved: the editor ended with 1" in _text(view)[-1]


@pytest.mark.parametrize("gone", [False, True])
def test_a_cell_that_the_agent_changed_stays_and_the_text_is_kept(
    path: Path, drafts: Path, gone: bool
) -> None:
    _save(path, _code("a", 1), _code("b", 1))
    view = _open(path, columns=200)
    _press(view, "e")
    assert view.edit
    view.edit.draft.file.write_text("mine\n")
    if gone:
        _save(path, _code("b", 1))
    else:
        store.edit_cell(path, 1, "by the agent")
    view.finish_edit("")
    assert _sources(path) == (["b_0"] if gone else ["by the agent", "b_0"])
    [kept] = drafts.glob("*/cell-1.py")
    assert kept.read_text() == "mine\n"
    status = _text(view)[-1]
    assert str(kept) in status
    assert ("was deleted meanwhile" if gone else "cell 1 changed meanwhile") in status


def test_where_a_text_was_kept_fits_a_narrow_pane_and_stays_until_a_key(
    ten: Path, drafts: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    view = _open(ten, columns=60)
    _press(view, "e")
    assert view.edit
    # As long as it is in reality; the folder of a test has a longer path.
    monkeypatch.setattr(view.edit.draft, "close", lambda: Path("/tmp/zoshyt-abcdefgh/cell-1.py"))
    store.edit_cell(ten, 1, "by the agent")
    view.edit.draft.file.write_text("mine\n")
    view.finish_edit("")
    where = "your text: /tmp/zoshyt-abcdefgh/cell-1.py"
    assert where in _text(view)[-1]
    _press(view, "wheeldown")  # a trackpad moves by accident
    view.click(0, 10)
    view.resize(44, 11, CELL)
    assert where in _text(view)[-1]
    view.resize(24, 11, CELL)  # the folder is enough to find it
    assert "/tmp/zoshyt-abcdefgh" in _text(view)[-1]
    _press(view, "j")
    assert "your text" not in _text(view)[-1]


def test_kept_draft_path_takes_priority_over_consent_in_a_narrow_pane(
    ten: Path, drafts: Path, claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    view = _open(ten, columns=60)
    _press(view, "c")
    _status_with(view, "Send code via Claude? y/n")
    _press(view, "e")
    assert view.edit
    # Match the length of a real draft path because the test's folder is longer.
    where = Path("/tmp/zoshyt-abcdefgh/cell-1.py")
    monkeypatch.setattr(view.edit.draft, "close", lambda: where)
    view.edit.draft.file.write_text("mine\n")
    store.edit_cell(ten, 1, "by the agent")
    view.finish_edit("")
    view.poll()
    assert str(where) in _text(view)[-1]
    _press(view, "j")
    assert "Send code via Claude? y/n" in _text(view)[-1]
    assert not claude.asked


@pytest.mark.parametrize("change", ["", "deleted", "swapped"])
def test_a_text_never_replaces_a_twin_in_a_notebook_without_ids(
    path: Path, drafts: Path, change: str
) -> None:
    """There an id is only a place, so after a deletion the next cell has it."""

    def save(*names: str) -> None:
        cells = [
            new_code_cell(name.rstrip("12"), outputs=[new_output("stream", text=name)])
            for name in names
        ]
        nb = new_notebook(cells=cells)
        nb.nbformat_minor = 4
        for cell in nb.cells:
            del cell["id"]
        nbformat.write(nb, path)

    save("same1", "same2", "other")
    view = _open(path)
    _press(view, "e")
    assert view.edit
    view.edit.draft.file.write_text("mine\n")
    if change:
        save(*{"deleted": ["same2", "other"], "swapped": ["same2", "same1", "other"]}[change])
    before = path.read_bytes()
    view.finish_edit("")
    if change:
        assert path.read_bytes() == before
    else:
        assert _sources(path) == ["mine", "same", "other"]
    assert len(list(drafts.glob("*/cell-1.py"))) == bool(change)


def test_twins_with_ids_are_told_apart_even_by_ids_like_places(path: Path, drafts: Path) -> None:
    first, second = _code("cell-1", 1), _code("cell-2", 1)
    second.source = first.source
    _save(path, first, second, _code("other", 1))
    view = _open(path)
    _press(view, "e")
    assert view.edit
    view.edit.draft.file.write_text("mine\n")
    store.edit_cell(path, 3, "by the agent")
    view.finish_edit("")
    assert _sources(path) == ["mine", second.source, "by the agent"]


def test_changes_to_other_cells_meanwhile_are_kept(path: Path, drafts: Path) -> None:
    _save(path, _code("a", 1), _code("b", 1))
    view = _open(path)
    _press(view, "j", "e")
    assert view.edit
    view.edit.draft.file.write_text("mine\n")
    _save(path, _code("new", 1), _code("a", 1), _code("b", 1))
    store.edit_cell(path, 2, "by the agent")
    view.finish_edit("")
    assert _sources(path) == ["new_0", "by the agent", "mine"]
    assert view.selected == "b"
    assert "cell 3 saved" in _text(view)[-1]


def test_a_notebook_that_cannot_be_saved_keeps_the_text(path: Path, drafts: Path) -> None:
    _save(path, _code("a"))
    view = _open(path, columns=200)
    _press(view, "e")
    assert view.edit
    view.edit.draft.file.write_text("mine\n")
    path.write_text("{")
    view.finish_edit("")
    assert path.read_text() == "{"
    [kept] = drafts.glob("*/cell-1.py")
    assert str(kept) in _text(view)[-1] and "not valid JSON" in _text(view)[-1]


def test_a_cell_that_grows_keeps_its_place_and_nothing_new_is_followed(
    path: Path, drafts: Path
) -> None:
    _save(path, _code("a", 1), _code("b", 1), _code("c", 1))
    view = _open(path)  # all of it fits, so the view is at its end too
    _press(view, "j", "e")
    assert view.edit
    view.edit.draft.file.write_text(_numbered(30))
    store.add_cell(path, "by the agent")
    view.finish_edit("")
    assert (view.scroll, view.selected) == (0, "b")
    view.poll()
    assert (view.scroll, view.selected) == (0, "b")


def test_the_edited_cell_stays_selected_and_in_view_after_a_resize(ten: Path, drafts: Path) -> None:
    view = _open(ten)
    _press(view, "G", "k", "k", "e")
    assert view.edit and view.selected == "c7"
    view.edit.draft.file.write_text("mine\n")
    view.resize(60, 5, CELL)
    view.finish_edit("")
    assert view.selected == "c7"
    assert any("mine" in line for line in _text(view))


def test_e_says_why_there_is_nothing_to_edit(
    path: Path, drafts: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    view = _open(path)
    _press(view, "e")
    assert view.edit is None  # no notebook yet
    raw = nbformat.v4.new_raw_cell("x")
    _save(path, raw, _code("a"))
    view.poll()
    _press(view, "g", "e")
    assert view.edit is None and "cell 1 is raw" in _text(view)[-1]
    monkeypatch.delenv("EDITOR")
    _press(view, "j", "e")
    assert view.edit is None and "no editor found" in _text(view)[-1]
    monkeypatch.setenv("EDITOR", "x")
    monkeypatch.setattr(editor, "_FOLDER", str(path.parent / "missing"))
    _press(view, "e")
    assert view.edit is None and "cannot write a file" in _text(view)[-1]


# Adding a cell


def _begin_insert(view: View, text: str) -> None:
    """Press `b` and write this in the editor."""
    _press(view, "b")
    assert view.edit
    view.edit.draft.file.write_text(text)


def test_b_inserts_a_cell_below_the_selected_one_and_selects_it(path: Path, drafts: Path) -> None:
    _save(path, _printed("a", "output a"), _printed("b", "output b"))
    view = _open(path)
    _press(view, "b")
    assert view.edit and view.edit.argv == ["no-such-editor"]
    assert view.edit.draft.file.name == "new-cell.py"
    assert view.edit.draft.file.read_text().strip() == ""
    assert view.edit.draft.file.parent.stat().st_mode & 0o077 == 0
    view.edit.draft.file.write_text("variation\n")
    before = view._acted
    view.finish_edit("")
    assert _sources(path) == ["a_0", "variation", "b_0"]
    cells = store.load(path).cells
    assert [len(c.outputs) for c in cells] == [1, 0, 1]
    assert view.selected == cells[1].id
    assert view._acted > before  # so `show --selected` means this pane
    assert "cell 2 added" in _text(view)[-1]
    assert not view._runs
    assert not list(drafts.iterdir())


@pytest.mark.parametrize("text", ["", "\n", " \n\t\n"])
def test_whitespace_alone_adds_nothing(path: Path, drafts: Path, text: str) -> None:
    _save(path, _code("a"))
    before = path.stat()
    view = _open(path)
    _begin_insert(view, text)
    view.finish_edit("")
    assert path.stat() == before
    assert "nothing added" in _text(view)[-1]
    assert not list(drafts.iterdir())


def test_an_unchanged_draft_of_a_failed_editor_is_not_kept(path: Path, drafts: Path) -> None:
    _save(path, _code("a"))
    view = _open(path)
    _press(view, "b")
    view.finish_edit("not saved: the editor ended with 1")
    assert "the editor ended with 1" in _text(view)[-1]
    assert "your text" not in _text(view)[-1]
    assert not list(drafts.iterdir())


@pytest.mark.parametrize("failure", ["editor", "deleted", "broken", "not written"])
def test_a_cell_that_cannot_be_added_is_kept_as_a_file(
    path: Path, drafts: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    _save(path, _code("a", 1), _code("b", 1))
    view = _open(path, columns=200)
    _begin_insert(view, "mine\n")
    problem = reason = ""
    match failure:
        case "editor":
            problem = reason = "not saved: the editor ended with 1"
        case "deleted":
            _save(path, _code("b", 1))
            reason = "the cell was deleted meanwhile"
        case "broken":
            path.write_text("{")
            reason = "not valid JSON"
        case _:

            def fail(*_: object) -> None:
                raise OSError("No space left on device")

            monkeypatch.setattr(os, "fsync", fail)
            reason = "No space left on device"
    before = path.read_bytes()
    view.finish_edit(problem)
    assert path.read_bytes() == before
    [kept] = drafts.glob("*/new-cell.py")
    assert kept.read_text() == "mine\n"
    assert str(kept) in _text(view)[-1] and reason in _text(view)[-1]


def test_the_folder_of_a_new_cell_that_was_kept_fits_a_narrow_pane(
    ten: Path, drafts: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    view = _open(ten, columns=24)
    _begin_insert(view, "mine\n")
    assert view.edit
    # As long as it is in reality; the folder of a test has a longer path.
    kept = Path("/tmp/zoshyt-abcdefgh") / view.edit.draft.file.name
    monkeypatch.setattr(view.edit.draft, "close", lambda: kept)
    view.finish_edit("not saved: the editor ended with 1")
    assert "/tmp/zoshyt-abcdefgh" in _text(view)[-1]


def test_a_cell_is_added_below_one_that_moved_and_changed(path: Path, drafts: Path) -> None:
    _save(path, _code("a", 1), _code("b", 1))
    view = _open(path)
    _begin_insert(view, "mine\n")
    _save(path, _code("new", 1), _code("b", 1), _code("a", 1))
    store.edit_cell(path, 3, "by the agent")
    store.add_cell(path, "appended")
    view.finish_edit("")
    assert _sources(path) == ["new_0", "b_0", "by the agent", "mine", "appended"]
    assert "cell 4 added" in _text(view)[-1]
    assert view.selected == store.load(path).cells[3].id


@pytest.mark.parametrize("changed", [False, True])
def test_a_notebook_without_ids_must_be_the_same_to_add_a_cell(
    path: Path, drafts: Path, changed: bool
) -> None:
    def save(*names: str) -> None:
        nb = new_notebook(cells=[new_code_cell(name) for name in names])
        nb.nbformat_minor = 4
        for cell in nb.cells:
            del cell["id"]
        nbformat.write(nb, path)

    save("a", "b")
    view = _open(path, columns=200)
    _begin_insert(view, "mine\n")
    if changed:
        save("new", "a", "b")
    view.finish_edit("")
    assert _sources(path) == (["new", "a", "b"] if changed else ["a", "mine", "b"])
    assert len(list(drafts.glob("*/new-cell.py"))) == changed
    assert ("the notebook changed meanwhile" in _text(view)[-1]) == changed


def test_b_does_nothing_without_a_cell_or_in_an_opened_output(path: Path, drafts: Path) -> None:
    view = _open(path)
    _press(view, "b")
    assert view.edit is None  # no notebook yet
    _save(path, _plot("p", _png()), _table("t", 100))
    view.poll()
    _press(view, "g", "z")
    assert view.opened
    _press(view, "b")  # any key closes a plot
    assert not view.opened and view.edit is None
    _press(view, "j", "z")
    assert view.opened
    _press(view, "b")
    assert view.opened and view.edit is None
    assert not list(drafts.iterdir())


def test_an_added_cell_comes_into_view(ten: Path, drafts: Path) -> None:
    view = _open(ten)
    _press(view, "j", "j")
    _begin_insert(view, "mine_1\nmine_2\n")
    view.finish_edit("")
    assert view._ids.index(view.selected) == 3
    assert any("mine_2" in line for line in _text(view))


@pytest.mark.parametrize("key", ["b", "e"])
def test_a_resize_after_the_editor_keeps_the_cell_selected_and_in_view(
    path: Path, drafts: Path, key: str
) -> None:
    """Herdr takes a column for its scroll bar from some editors, and gives it back afterwards."""
    _save(path, new_code_cell("\n".join(["y" * 50] * 6), id="tall"), _code("a", 1), _code("b", 12))
    view = _open(path)
    if key == "e":
        _press(view, "j")
    _press(view, key)
    assert view.edit
    view.edit.draft.file.write_text("mine\n")
    view.finish_edit("")
    chosen = view.selected
    assert view._ids.index(chosen) == 1
    for columns in (50, 60, 50):  # where the lines above are wrapped, and are not
        view.resize(columns, 11, CELL)
        view.poll()
        assert view.selected == chosen
        assert any("mine" in line for line in _text(view))


@pytest.mark.parametrize("key", ["b", "e"])
def test_a_resize_after_the_editor_keeps_all_of_the_cell_in_view(
    path: Path, drafts: Path, key: str
) -> None:
    _save(path, new_code_cell("\n".join(["y" * 50] * 4), id="tall"), _code("a", 1), _code("b", 12))
    view = _open(path)
    if key == "e":
        _press(view, "j")
    _press(view, key)
    assert view.edit
    view.edit.draft.file.write_text("mine_1\nmine_2\nmine_3\n")
    view.finish_edit("")
    view.resize(50, 11, CELL)  # 4 more rows above, so only the first line would be in view
    text = "\n".join(_text(view))
    assert all(f"mine_{i}" in text for i in (1, 2, 3))


def test_a_resize_after_the_editor_keeps_the_place_in_a_cell_that_does_not_fit(
    path: Path, drafts: Path
) -> None:
    _save(path, _code("a", 1), _code("b", 40))
    view = _open(path)
    _press(view, "j", *["row"] * 15)
    top = _text(view)[0]
    _press(view, "e")
    view.finish_edit("")
    view.resize(59, 11, CELL)
    assert _text(view)[0].split() == top.split()


# A program that does what it is told, a line at a time, and like vim has its own screen.
_EDITOR = """
import os, signal, sys, tty
signal.signal(signal.SIGINT, lambda *_: print("GOT-INT", flush=True))
signal.signal(signal.SIGCONT, lambda *_: print("GOT-CONT", flush=True))
with open(sys.argv[1]) as file:
    print("EDITING", repr(file.read()), flush=True)
for line in sys.stdin:
    word, _, rest = line.strip().partition(" ")
    if word == "write":
        with open(sys.argv[1], "w") as file:
            file.write(rest + "\\n")
    elif word == "raw":
        tty.setraw(0)
    elif word == "exit":
        print("EXITING", flush=True)
        sys.exit(int(rest))
    print("DID", word, flush=True)
"""


@pytest.fixture
def edit_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Make that the editor, and return the setup of a pane that keeps its files here."""
    program, folder = tmp_path / "editor.py", tmp_path / "drafts"
    program.write_text(_EDITOR)
    folder.mkdir()
    monkeypatch.setenv("EDITOR", f"{sys.executable} {program}")
    return f"from zoshyt.viewer import editor; editor._FOLDER = {str(folder)!r}"


def test_the_editor_has_the_terminal_and_the_pane_comes_back(
    path: Path, start: Callable[..., Pane], edit_setup: str
) -> None:
    _save(path, _code("a", 1), _plot("p", _png()), _code("z", 1))
    pane = start(path, edit_setup)
    pane.wait_for(b"a=p")
    pane.send(b"ejr")  # what came with it was not meant for the pane
    pane.wait_for(b"EDITING 'a_0")
    before = pane.output[: pane.output.index(b"EDITING")]
    assert b"a=d,d=I" in before and before.index(b"a=d,d=I") < before.index(b"\x1b[?1049l")
    assert b"\x1b[?2004l" in before
    pane.send(b"write mine\n")
    pane.wait_for(b"DID write")
    pane.size(70, 14)
    pane.send(b"exit 0\n")
    pane.wait_for(b"cell 1 saved")
    pane.wait_for(b"\x1b[14;1H")
    pane.wait_for(b"a=p")
    after = pane.output[pane.output.index(b"EXITING") :]
    assert after.index(b"\x1b[?1049h") < after.index(b"a=t,f=100") < after.index(b"a=p")
    assert b"\x1b[?1000h" in after
    assert b"\x1b[?2004h" in after
    assert b"cell 1/3" in pane.output
    assert _sources(path)[0] == "mine"
    pane.send(b"j")
    pane.wait_for(b"cell 2/3")  # single keys again, without Enter
    pane.send(b"q")
    assert pane.wait_exit() == 0
    assert b"settings restored: True" in pane.output


def test_ctrl_c_and_ctrl_z_reach_only_the_editor(
    ten: Path, start: Callable[..., Pane], edit_setup: str
) -> None:
    pane = start(ten, edit_setup)
    pane.wait_for(b"cell 1/10")
    pane.send(b"e")
    pane.wait_for(b"EDITING")
    pane.send(b"\x03")
    pane.wait_for(b"GOT-INT")
    pane.send(b"\x1a")
    pane.wait_for(b"GOT-CONT")
    pane.send(b"write mine\n")
    pane.wait_for(b"DID write")
    pane.send(b"exit 1\n")
    pane.wait_for(b"your text: ")
    assert _sources(ten)[0] == "c0_0\nc0_1\nc0_2"
    pane.send(b"\x03")
    assert pane.wait_exit() == 130  # the keys are the pane's again


def test_an_editor_that_leaves_the_terminal_in_a_mess_does_not_break_the_keys(
    ten: Path, start: Callable[..., Pane], edit_setup: str
) -> None:
    pane = start(ten, edit_setup)
    pane.wait_for(b"cell 1/10")
    pane.send(b"e")
    pane.wait_for(b"EDITING")
    pane.send(b"raw\n")
    pane.wait_for(b"DID raw")
    pane.send(b"exit 1\n")
    pane.wait_for(b"the editor ended with")
    pane.send(b"\x03")
    assert pane.wait_exit() == 130


def test_the_pane_is_silent_while_the_editor_is_open_and_runs_go_on(
    ten: Path, start: Callable[..., Pane], edit_setup: str
) -> None:
    ended = ten.with_name("ended")
    run = f"""
import pathlib, time
from types import SimpleNamespace
from zoshyt import kernel, store
def execute(path, cell_id, stop):
    time.sleep(1)
    store.add_cell(path, "by the agent")
    pathlib.Path({str(ended)!r}).touch()
    return SimpleNamespace(outcome=kernel.Outcome.OK, outputs=[])
kernel.execute = execute
"""
    pane = start(ten, f"{edit_setup}\n{run}")
    pane.wait_for(b"cell 1/10")
    pane.send(b"r")
    pane.wait_for(b"running cell 1")
    pane.send(b"je")
    pane.wait_for(b"EDITING")
    pane.output = b""
    _wait_for(ended.exists)
    time.sleep(0.5)
    pane.send(b"size\n")  # an order that it only confirms
    log = len(pane.log)
    pane.wait_for(b"DID size")
    assert b"\x1b" not in pane.log[log:]
    pane.send(b"exit 0\n")
    pane.wait_for(b"cell 1 done")
    pane.wait_for(b"cell 2/11")


def test_an_editor_that_cannot_start_leaves_the_pane_working(
    ten: Path, start: Callable[..., Pane], monkeypatch: pytest.MonkeyPatch, edit_setup: str
) -> None:
    monkeypatch.setenv("VISUAL", "no-such-editor")
    pane = start(ten, edit_setup)
    pane.size(150, 11)
    pane.wait_for(b"cell 1/10")
    pane.send(b"e")
    pane.wait_for(b"cannot start no-such-editor")
    pane.send(b"j")
    pane.wait_for(b"cell 2/10")
    assert not list(ten.with_name("drafts").iterdir())


@pytest.mark.parametrize("written", [False, True])
@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGHUP])
def test_a_pane_that_is_ended_ends_the_editor_and_restores_the_terminal(
    ten: Path, start: Callable[..., Pane], edit_setup: str, number: int, written: bool
) -> None:
    pane = start(ten, edit_setup)
    pane.wait_for(b"cell 1/10")
    pane.send(b"e")
    pane.wait_for(b"EDITING")
    if written:
        pane.send(b"write mine\n")
        pane.wait_for(b"DID write")
    pane.process.send_signal(number)
    assert pane.wait_exit() == 128 + number
    assert b"settings restored: True" in pane.output
    assert b"Traceback" not in pane.log
    assert pane.log.rindex(b"\x1b[?1049l") > pane.log.rindex(b"\x1b[?1049h")
    assert pane.log.rindex(b"\x1b[?25h") > pane.log.rindex(b"\x1b[?25l")
    kept = [file.read_text() for file in ten.with_name("drafts").glob("*/*")]
    assert kept == (["mine\n"] if written else [])
    assert _sources(ten)[0] == "c0_0\nc0_1\nc0_2"


def _mark_skipped(path: Path) -> None:
    store.mark_skipped(path, store.load(path), 1)


@pytest.mark.parametrize("columns", [94, 46])
@pytest.mark.parametrize("kind", ["plot", "text"])
def test_an_opened_result_says_that_it_is_an_earlier_one(
    path: Path, kind: str, columns: int
) -> None:
    last = _plot("b", _png()) if kind == "plot" else _printed("b", _numbered(50))
    _save(path, _code("a"), last)
    view = _open(path, columns)
    _press(view, "G", "z")
    assert view.opened
    assert "Earlier output" not in _text(view)[-1]
    _mark_skipped(path)  # only metadata changes
    view.poll()
    assert view.opened and view.changed
    assert "Earlier output" in _text(view)[-1]
    view.resize(columns - 4, 11, CELL)
    assert "Earlier output" in _text(view)[-1]
    store.set_outputs(path, "b", last.outputs, 1, source=last.source)  # an identical new result
    view.poll()
    assert view.opened
    assert "Earlier output" not in _text(view)[-1]


def test_a_pinned_plot_is_not_called_earlier_output(path: Path) -> None:
    _save(path, _code("a"), _plot("b", _png()))
    _mark_skipped(path)
    view = _open(path, 94)
    _press(view, "G", "z", "p")
    assert "Earlier output" in _text(view)[-1]
    _press(view, " ")
    assert "Earlier output" not in _text(view)[-1]


def test_skip_notes_are_worked_out_once_per_reload(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each one takes a hash of all outputs of the cell, which can be large."""
    _save(path, _code("a"), _plot("b", _png()), _code("c", 30))
    _mark_skipped(path)
    asked: list[str] = []
    skip_note = store.skip_note

    def count(cell: NotebookNode) -> str | None:
        asked.append(cell.id)
        return skip_note(cell)

    monkeypatch.setattr(store, "skip_note", count)
    view = _open(path)
    assert sorted(asked) == ["a", "b", "c"]
    view.resize(50, 30, CELL)
    _press(view, "enter", "c", "c", "pagedown", "g")
    view._refresh()  # as when a formula is drawn
    view.poll()
    assert len(asked) == 3
    assert any("Earlier output" in line for line in _text(view))
    store.edit_cell(path, 1, "new")
    view.poll()
    assert sorted(asked) == ["a", "a", "b", "b", "c", "c"]


def test_a_mark_keeps_the_place_and_shows_after_reopening(path: Path) -> None:
    _save(path, _code("a"), _printed("b", "result"), _code("c", 30))
    view = _open(path)
    _press(view, "j")
    _mark_skipped(path)
    view.poll()
    assert view.selected == "b"
    for shown in (view, _open(path)):
        text = _text(shown)
        at = next(i for i, line in enumerate(text) if line.endswith("result"))
        assert text[at - 1].endswith("Earlier output · run stopped at cell 1")
