import fcntl
import os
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
from pathlib import Path

import nbformat
import pytest
from nbformat.v4 import new_markdown_cell, new_notebook

from zoshyt import feed, files, selection
from zoshyt.feed import Card, Run
from zoshyt.pictures import Picture, PictureError
from zoshyt.pictures import Pictures as RealPictures
from zoshyt.viewer import cards as card_layout
from zoshyt.viewer import watch
from zoshyt.viewer.layout import CellSize
from zoshyt.viewer.watch import FeedView

CELL = CellSize(10, 20)


def _png(width: int, height: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = struct.pack(">I", zlib.crc32(kind + data))
        return struct.pack(">I", len(data)) + kind + data + crc

    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    pixels = zlib.compress((b"\0" + b"\0" * width) * height)
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")
    )


class Pictures:
    """Has only the pictures that a test puts there, by file name or by formula."""

    def __init__(self) -> None:
        self.there: dict[str, Picture | PictureError] = {}
        self.asked: set[str] = set()
        self.backgrounds: set[str] = set()
        self.new = False

    def add(self, name: str, width: int = 400, height: int = 200) -> None:
        self.there[name] = Picture(_png(width, height), width, height)
        self.new = True

    def image(self, path: Path, stamp: object) -> Picture | PictureError | None:
        self.asked.add(path.name)
        return self.there.get(path.name)

    def formula(self, source: str, *_: object) -> Picture | PictureError | None:
        return self.there.get(source)

    def diagram(
        self, source: str, colour: str, background: str, height: int, solid: bool = False
    ) -> Picture | PictureError | None:
        self.backgrounds.add(background)
        return self.there.get(source)

    def poll(self) -> bool:
        new, self.new = self.new, False
        return new

    def close(self) -> None:
        pass


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("JUPYTER_RUNTIME_DIR", str(tmp_path / "runtime"))
    folder = tmp_path / "project"
    folder.mkdir()
    return folder


@pytest.fixture
def pictures(monkeypatch: pytest.MonkeyPatch) -> Pictures:
    fake = Pictures()
    monkeypatch.setattr(watch, "Pictures", lambda: fake)
    return fake


@pytest.fixture
def show(
    root: Path, pictures: Pictures, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[..., FeedView]]:
    """Opens a view that finds no files by itself, so that only the test changes the feed."""
    monkeypatch.setattr(watch.Watcher, "start", lambda self: None)
    views = []

    def show(columns: int = 60, lines: int = 11, cell: CellSize | None = CELL) -> FeedView:
        view = FeedView(root)
        views.append(view)
        view.resize(columns, lines, cell)
        _settle(view)
        return view

    yield show
    for view in views:
        view.close()


def _settle(view: FeedView) -> None:
    """Poll until every text is there."""
    deadline = time.monotonic() + 20
    view.poll()
    while any("reading…" in "".join(s.text for s in row) for row in view._page.rows):
        assert time.monotonic() < deadline
        time.sleep(0.005)
        view.poll()


def _text(view: FeedView) -> list[str]:
    return [
        "".join(p.partition("m")[2] if i else p for i, p in enumerate(line.split("\x1b["))).rstrip()
        for line in view.lines()
    ]


def _press(view: FeedView, *keys: str) -> None:
    """Press keys. "row" is none: it scrolls the page by one row, to test places exactly."""
    for key in keys:
        if key == "row":
            view._scroll_to(view.scroll + 1)
        else:
            view.press(key)


def _notes(root: Path, *names: str, lines: int = 2) -> None:
    """Notes that take a title, some lines and a blank row."""
    for name in names:
        feed.add_note(root, "\n\n".join(f"{name}{i}" for i in range((lines + 1) // 2)))


def _add(root: Path, name: str, content: str | bytes) -> None:
    path = root / name
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    feed.add_file(root, path, files.stamp(path), again=True)


# The feed


def test_an_empty_feed_says_what_will_appear(root: Path, show: Callable[..., FeedView]) -> None:
    view = show(columns=200)
    text = " ".join(_text(view))
    assert "Images, diagrams and Markdown files appear" in text
    assert " | zoshyt post" in text
    assert "another terminal" in text
    assert str(root) in text
    assert "project · card 0/0 · z open" in _text(view)[-1]
    assert "q quit" in _text(show(columns=16))[-1]
    _press(view, "j", "G", "z", "up", "x")
    _notes(root, "a")
    _settle(view)
    assert "note · " in _text(view)[0]
    assert "card 1/1" in _text(view)[-1]


def test_it_opens_at_the_newest_card_and_follows(root: Path, show: Callable[..., FeedView]) -> None:
    _notes(root, *"abcdefgh")
    view = show()
    assert _text(view)[-2].strip(" ▌") == "h0"
    assert "card 8/8" in _text(view)[-1]
    _notes(root, "new")
    _settle(view)
    assert _text(view)[-2].strip(" ▌") == "new0"
    assert "card 9/9" in _text(view)[-1]


@pytest.mark.parametrize("key", ["up", "k", "g"])
def test_it_does_not_follow_a_reader_who_went_up(
    root: Path, show: Callable[..., FeedView], key: str
) -> None:
    _notes(root, *"abcdefgh")
    view = show()
    _press(view, key)
    before, selected = _text(view)[:-1], view.selected
    _notes(root, "new")
    _settle(view)
    assert _text(view)[:-1] == before
    assert view.selected == selected
    _press(view, "G")
    assert "new0" in _text(view)[-2]


def test_an_older_card_stays_selected_when_all_cards_fit(
    root: Path, show: Callable[..., FeedView]
) -> None:
    _notes(root, "a", "b")
    view = show(lines=30)
    _press(view, "k")
    _notes(root, "c")
    _settle(view)
    assert "card 1/3" in _text(view)[-1]


def test_a_card_that_moves_to_the_end_stays_selected_and_the_view_stays(
    root: Path, show: Callable[..., FeedView]
) -> None:
    _notes(root, "a", "b")
    _add(root, "plan.md", "old")
    _notes(root, *"cdefgh")
    view = show()
    _press(view, "g", "j", "j")
    chosen = view.selected
    at = next(i for i, row in enumerate(_text(view)) if "b0" in row)
    _add(root, "plan.md", "new")
    _settle(view)
    assert view.selected == chosen
    assert "card 9/9" in _text(view)[-1]
    assert "b0" in _text(view)[at]
    assert "c0" in _text(view)[at + 3]
    _notes(root, "later")  # the reader did not go to the end, so nothing is followed
    _settle(view)
    assert "b0" in _text(view)[at]
    assert view.selected == chosen


def test_the_view_does_not_go_along_with_a_card_at_its_top(
    root: Path, show: Callable[..., FeedView]
) -> None:
    _add(root, "plan.md", "old\n\nold")
    _notes(root, *"abcdefgh")
    view = show()
    _press(view, "g", "row")
    row = next(i for i, line in enumerate(_text(view)) if "a0" in line)
    _add(root, "plan.md", "new\n\nnew")
    _settle(view)
    assert "a0" in _text(view)[min(row, 1)] or "a0" in _text(view)[row]
    assert not any("new" in line for line in _text(view))


def test_the_view_goes_along_with_a_card_that_fills_it(
    root: Path, show: Callable[..., FeedView]
) -> None:
    lines = "\n".join(f"- line {i}" for i in range(28))
    _add(root, "plan.md", lines)
    _notes(root, *"abcd")
    view = show()
    _press(view, "g", *["row"] * 5)
    before = _text(view)[:-1]
    _add(root, "plan.md", lines + "\n- one more")
    _settle(view)
    assert _text(view)[:-1] == before


def test_a_card_that_was_dropped_from_the_feed_is_no_problem(
    root: Path, show: Callable[..., FeedView]
) -> None:
    _notes(root, *"abc")
    view = show()
    path = feed.feed_path(root)
    path.write_bytes(path.read_bytes().split(b"\n", 1)[1])
    _press(view, "g")
    _settle(view)
    assert "card 1/2" in _text(view)[-1]
    path.unlink()
    _settle(view)
    assert "Nothing here yet." in _text(view)[0]


# Pictures


def test_pictures_that_arrive_keep_the_place(
    root: Path, pictures: Pictures, show: Callable[..., FeedView]
) -> None:
    _notes(root, "a")
    _add(root, "a.jpg", b"x")
    _notes(root, *"bcdefgh")
    view = show()
    _press(view, "g", "row", "row", "row", "row")  # the place of the picture is at the top
    row = next(i for i, line in enumerate(_text(view)) if "b0" in line)
    _press(view, "row")
    pictures.add("a.jpg", 600, 400)
    _settle(view)
    assert "b0" in _text(view)[row - 1]


def test_it_follows_while_the_newest_picture_arrives(
    root: Path, pictures: Pictures, show: Callable[..., FeedView]
) -> None:
    _notes(root, *"abcdef")
    _add(root, "a.jpg", b"x")
    view = show()
    pictures.add("a.jpg")
    _settle(view)
    (plot,) = view.plots()
    assert plot[2].row + plot[2].rows == 10
    _add(root, "a.jpg", b"xx")
    pictures.add("a.jpg", 200, 200)
    _settle(view)
    assert view.plots()[0][0] == pictures.there["a.jpg"].png


def test_only_pictures_near_the_view_are_loaded(
    root: Path, pictures: Pictures, show: Callable[..., FeedView]
) -> None:
    for i in range(30):
        _add(root, f"{i}.png", _png(400, 200))
        pictures.add(f"{i}.png")
    view = show()
    assert "29.png" in pictures.asked
    assert len(pictures.asked) < 10
    assert len(view.pngs()) < 10
    _press(view, "g")
    assert "0.png" in pictures.asked
    assert view.plots()  # at once, not at the next poll
    assert len(pictures.asked) < 20


# Opened cards


def test_an_opened_document_keeps_its_place(
    root: Path, pictures: Pictures, show: Callable[..., FeedView]
) -> None:
    (root / "a.jpg").write_bytes(b"x")
    words = " ".join(f"word{i}" for i in range(400))
    _add(root, "plan.md", f"![x](a.jpg)\n\n{words}")
    view = show()
    _press(view, "z", *["down"] * 25)
    assert view.opened
    word = _text(view)[0].split()[0]
    pictures.add("a.jpg")
    view.poll()
    assert _text(view)[0].split()[0] == word
    _press(view, "g")
    assert view.plots()
    _press(view, *["down"] * 45)
    word = _text(view)[0].split()[0]
    for columns in (40, 100, 30):
        view.resize(columns, 11, CELL)
        _settle(view)
        assert word in _text(view)[0].split()
        assert all(len(line) <= columns for line in _text(view)[:-1])
    _notes(root, "new")
    _settle(view)
    assert word in _text(view)[0].split()


def test_an_opened_document_shows_its_new_version_and_stays_when_it_is_deleted(
    root: Path, show: Callable[..., FeedView]
) -> None:
    lines = [f"- line {i}" for i in range(50)]
    _add(root, "plan.md", "\n".join(lines))
    view = show()
    _press(view, "z", *["down"] * 20)
    assert "line 20" in _text(view)[0]
    _add(root, "plan.md", "\n".join([*lines, "- the last"]))
    _settle(view)
    assert "line 20" in _text(view)[0]
    _press(view, "G")
    assert "the last" in _text(view)[-2]
    (root / "plan.md").unlink()
    view.poll()
    assert "the last" in _text(view)[-2]
    assert "old output" in _text(view)[-1]
    _press(view, "esc")
    assert "[the file is missing]" in " ".join(_text(view))


def test_an_opened_image_stays_until_its_new_version_is_drawn(
    root: Path, pictures: Pictures, show: Callable[..., FeedView]
) -> None:
    pictures.add("a.png")
    _add(root, "a.png", _png(400, 200))
    view = show()
    _press(view, "z")
    old = pictures.there.pop("a.png")
    _add(root, "a.png", b"half")
    _settle(view)
    assert view.opened
    assert [plot[0] for plot in view.plots()] == [old.png]
    assert old.png in view.pngs()
    pictures.add("a.png", 300, 300)
    view.poll()
    assert [plot[0] for plot in view.plots()] == [pictures.there["a.png"].png]


# Comparing with a pinned picture


def _shown(view: FeedView) -> list[bytes]:
    return [png for png, _, _ in view.plots()]


def test_a_pinned_image_is_compared_with_the_one_that_replaces_it(
    root: Path, pictures: Pictures, show: Callable[..., FeedView]
) -> None:
    pictures.add("a.png", 400, 200)
    _add(root, "a.png", b"old")
    view = show()
    _press(view, "z")
    assert not _text(view)[-1].startswith((" current", " pinned"))
    view.changed = False
    _press(view, "p")
    assert view.opened and view.changed
    assert _text(view)[-1].startswith(" current · plot pinned")
    old = pictures.there["a.png"].png
    pictures.add("a.png", 200, 400)
    _add(root, "a.png", b"new")
    _settle(view)
    new = pictures.there["a.png"].png
    assert _shown(view) == [new]
    for png, side in ((old, " pinned"), (new, " current"), (old, " pinned")):
        view.changed = False
        _press(view, " ")
        assert view.changed
        assert _shown(view) == [png]
        assert _text(view)[-1].startswith(side)
        assert "plot pinned" not in _text(view)[-1]
        assert {old, new} <= set(view.pngs())


def test_both_sides_fit_the_pane_after_every_resize(
    root: Path, pictures: Pictures, show: Callable[..., FeedView]
) -> None:
    pictures.add("wide.png", 400, 200)
    pictures.add("tall.png", 200, 400)
    _add(root, "wide.png", b"x")
    view = show()
    _press(view, "z", "p", "z")
    _add(root, "tall.png", b"x")
    _settle(view)
    _press(view, "G", "z")
    for columns, lines in ((60, 11), (30, 41), (100, 21)):
        view.resize(columns, lines, CELL)
        for name in ("tall.png", "wide.png"):
            [(png, column, part)] = view.plots()
            assert png == pictures.there[name].png
            assert part.columns == columns or part.rows == lines - 1
            assert (part.y, part.height) == (0, pictures.there[name].height)
            assert column == (columns - part.columns) // 2
            _press(view, " ")


def test_the_pin_stays_when_its_card_is_removed(
    root: Path, pictures: Pictures, show: Callable[..., FeedView], monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, width in (("a.png", 400), ("b.png", 300)):
        pictures.add(name, width, 200)
        _add(root, name, b"x")
    view = show(lines=61)
    _press(view, "g", "z", "p", " ")
    pinned = pictures.there["a.png"].png
    assert _shown(view) == [pinned]
    view._feed = view._feed[1:]
    view._update(is_new=True)
    assert not view.opened  # the pin does not stand in for the missing picture
    assert _shown(view) == [pictures.there["b.png"].png]
    _press(view, "z")
    assert _text(view)[-1].startswith(" current")
    assert _shown(view) == [pictures.there["b.png"].png]
    _press(view, " ")
    assert _shown(view) == [pinned]


def test_only_a_live_picture_replaces_the_pin(
    root: Path, pictures: Pictures, show: Callable[..., FeedView]
) -> None:
    for name, width in (("a.png", 400), ("b.png", 300)):
        pictures.add(name, width, 200)
        _add(root, name, b"x")
    first, second = (pictures.there[name].png for name in ("a.png", "b.png"))
    view = show(lines=61)
    _press(view, "g", "z", "p", "z", "G", "z", " ", "p")
    assert _shown(view) == [first]
    assert _text(view)[-1].startswith(" pinned")
    _press(view, " ", "p", "z", "g", "z", " ")
    assert _shown(view) == [second]


@pytest.mark.parametrize("key", ["esc", "z", "q", "j", "click"])
@pytest.mark.parametrize("side", [[], [" "]])
def test_other_keys_and_clicks_close_either_side_and_keep_the_pin(
    root: Path, pictures: Pictures, show: Callable[..., FeedView], key: str, side: list[str]
) -> None:
    pictures.add("a.png")
    _add(root, "a.png", b"x")
    view = show()
    _press(view, "z", "p", *side)
    if key == "click":
        view.click(3, 3)
    else:
        _press(view, key)
    assert not view.opened
    assert not _text(view)[-1].startswith((" pinned", " current"))
    _press(view, "z")
    assert _text(view)[-1].startswith(" current")
    assert "plot pinned" not in _text(view)[-1]


def test_space_without_a_pin_closes_and_a_text_cannot_be_pinned(
    root: Path, pictures: Pictures, show: Callable[..., FeedView]
) -> None:
    pictures.add("a.png")
    _add(root, "a.png", b"x")
    view = show()
    _press(view, "z", " ")
    assert not view.opened
    _add(root, "plan.md", "\n".join(f"- line {i}" for i in range(50)))
    _settle(view)
    _press(view, "G", "z")
    before = _text(view)
    _press(view, "p", " ")
    assert view.opened
    assert _text(view) == before
    _press(view, "z", "g", "z", " ")
    assert not view.opened


def test_the_side_stays_first_in_the_status_line(
    root: Path, pictures: Pictures, show: Callable[..., FeedView]
) -> None:
    pictures.add("a.png")
    _add(root, "a.png", b"x")
    view = show(columns=46)
    _press(view, "z", "p", " ")
    view.paste_ignored()
    assert _text(view)[-1].startswith(" pinned · Paste ignored")
    _press(view, " ")
    view._watcher.problem = "a problem that is too long for a pane beside an agent"
    view.poll()
    assert _text(view)[-1].startswith(" current · a problem")
    view.paste_ignored()
    assert _text(view)[-1].startswith(" current · a problem")


# Diagrams


def test_a_diagram_that_arrives_keeps_the_place_and_opens(
    root: Path, pictures: Pictures, show: Callable[..., FeedView]
) -> None:
    source = "graph LR\n  a --> b\n"
    _add(root, "plan.md", f"start\n\n```mermaid\n{source}```\n\nbetween\n\nend")
    _notes(root, *"abcdef")
    view = show()
    _press(view, "g", *["row"] * 5)
    assert "between" in _text(view)[0]
    pictures.there[source] = Picture(_png(400, 240), 400, 240, 2.0)  # 20 columns and 6 rows
    pictures.new = True
    _settle(view)
    assert "between" in _text(view)[0]
    _press(view, "g")
    assert [part.columns for _, _, part in view.plots()] == [20]
    _press(view, "z")
    assert view.opened
    assert view.plots()[0][2].columns > 20
    assert pictures.backgrounds == {view.background}


def test_a_changed_diagram_file_stays_open(
    root: Path, pictures: Pictures, show: Callable[..., FeedView]
) -> None:
    for source, width in (("graph LR\n", 200), ("graph TD\n", 300)):
        pictures.there[source] = Picture(_png(width, 100), width, 100)
    _add(root, "a.mmd", "graph LR\n")
    view = show()
    _press(view, "z")
    assert view.plots()[0][0] == pictures.there["graph LR\n"].png
    _add(root, "a.mmd", "graph TD\n")
    _settle(view)
    assert view.opened
    assert view.plots()[0][0] == pictures.there["graph TD\n"].png


@pytest.mark.parametrize("name", ["a.mmd", "plan.md"])
def test_an_opened_picture_whose_file_is_gone_fits_the_pane(
    root: Path, pictures: Pictures, show: Callable[..., FeedView], name: str
) -> None:
    source = "graph LR\n"
    pictures.there[source] = Picture(_png(400, 200), 400, 200)
    pictures.add("b.png", 1200, 400)
    (root / "b.png").write_bytes(_png(1200, 400))
    _add(root, name, source if name == "a.mmd" else "> ![](b.png)")
    view = show(columns=90, lines=31)
    _press(view, "z")
    ((_, column, wide),) = view.plots()
    (root / name).unlink()
    view.poll()
    view.resize(30, 31, CELL)
    assert "old out" in _text(view)[-1]
    ((_, column, part),) = view.plots()
    assert column + part.columns == 30
    assert part.rows == round(wide.rows * part.columns / wide.columns)
    view.resize(90, 31, CELL)
    assert view.plots()[0][2] == wide


def _growing(root: Path, pictures: Pictures) -> Callable[[], None]:
    """A note that fits until its diagram is there, which the returned function does."""
    source = "graph LR\n"
    items = "\n".join(f"- item {i}" for i in range(6))
    feed.add_note(root, f"# Top\n\n```mermaid\n{source}```\n\n{items}")

    def arrive() -> None:
        pictures.there[source] = Picture(_png(400, 140), 400, 140)
        pictures.new = True

    return arrive


def test_a_picture_in_a_feed_that_fitted_does_not_move_the_reader(
    root: Path,
    pictures: Pictures,
    show: Callable[..., FeedView],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    arrive = _growing(root, pictures)
    view = show(lines=13)
    top = _text(view)[:2]
    arrive()
    _settle(view)
    assert view.plots()
    assert _text(view)[:2] == top
    monkeypatch.setattr(card_layout, "_WAIT_SECONDS", 0)  # the text comes after the resize
    view.resize(61, 13, CELL)
    _until(view, lambda: view._cards._texts[view.selected].key[2] == 57)
    assert view.scroll == 0
    # The reader did not leave the end, so what is new is still followed.
    _notes(root, "new")
    _settle(view)
    assert "new0" in _text(view)[-2]


@pytest.mark.parametrize(
    ("below", "scroll"),
    [("end", 2), ("- a\n- b\n- c\n- d", 3)],
    ids=["to the end", "to the title"],
)
def test_a_feed_that_fitted_scrolls_to_a_new_picture_but_not_past_its_title(
    root: Path, pictures: Pictures, show: Callable[..., FeedView], below: str, scroll: int
) -> None:
    source = "graph LR\n"
    _notes(root, "a", lines=1)  # with the blank row, 3 rows
    feed.add_note(root, f"```mermaid\n{source}```\n\n{below}")
    view = show()
    assert view.scroll == view._max_scroll() == 0
    pictures.there[source] = Picture(_png(400, 1000), 400, 1000)
    pictures.new = True
    _settle(view)
    assert view.scroll == scroll
    assert view.selected == view._ids[-1]
    _notes(root, "new")
    _settle(view)
    assert "new0" in _text(view)[-2]


def test_two_pictures_that_arrive_one_by_one_do_not_hide_the_title(
    root: Path, pictures: Pictures, show: Callable[..., FeedView]
) -> None:
    sources = ["graph LR\n", "graph TD\n"]
    _notes(root, "a", lines=1)
    feed.add_note(root, "\n\n".join(f"```mermaid\n{source}```" for source in sources))
    view = show()
    for source in sources:
        pictures.there[source] = Picture(_png(200, 1000), 200, 1000)
        pictures.new = True
        _settle(view)
    assert view._max_scroll() > 3
    assert view.scroll == view._page.starts[-1] == 3


def test_a_reader_at_an_older_card_is_not_moved_by_a_picture(
    root: Path, pictures: Pictures, show: Callable[..., FeedView]
) -> None:
    _notes(root, "a", lines=1)
    _add(root, "a.jpg", b"x")
    view = show(lines=8)
    _press(view, "k")
    pictures.add("a.jpg", 600, 400)
    _settle(view)
    assert view._max_scroll() > 0
    assert view.scroll == 0
    assert view.selected == view._ids[0]


def test_after_such_a_picture_a_reader_who_moves_is_not_followed(
    root: Path, pictures: Pictures, show: Callable[..., FeedView]
) -> None:
    arrive = _growing(root, pictures)
    view = show(lines=13)
    arrive()
    _settle(view)
    _press(view, "wheeldown")
    _notes(root, "new")
    _settle(view)
    assert view.scroll == 3


def test_a_picture_in_a_feed_that_fitted_is_followed_after_g(
    root: Path, pictures: Pictures, show: Callable[..., FeedView]
) -> None:
    arrive = _growing(root, pictures)
    view = show(lines=13)
    _press(view, "G")
    arrive()
    _settle(view)
    assert "item 5" in _text(view)[-2]


def test_a_real_diagram_in_the_feed(
    root: Path, show: Callable[..., FeedView], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(watch, "Pictures", RealPictures)
    _add(root, "a.mmd", "graph LR\n  a --> b\n")
    feed.add_note(root, "```mermaid\ngraph LR\n  a --> \n```")
    view = show(lines=30)
    _until(view, lambda: bool(view.plots()) and "[line " in " ".join(_text(view)))
    small = view.plots()[0][2]
    _press(view, "k", "z")
    assert view.plots()[0][2].columns > small.columns


_WITHOUT = """
import sys, time
from pathlib import Path
from zoshyt.viewer.app import View
from zoshyt.viewer.layout import CellSize
from zoshyt.viewer.watch import FeedView
for view in (FeedView(Path(sys.argv[1])), View(Path(sys.argv[2]))):
    view.resize(60, 30, CellSize(10, 20))
    deadline = time.monotonic() + 20
    while not any("the end" in line for line in view.lines()):
        assert time.monotonic() < deadline
        time.sleep(0.01)
        view.poll()
    pictures = view._pictures if isinstance(view, FeedView) else view._formulas._pictures
    assert pictures.helper_pid is None and pictures._thread is None
    view.close()
assert not {"merman", "zoshyt.diagram", "PIL"} & set(sys.modules)
"""


def test_without_diagrams_no_helper_starts_and_nothing_new_is_loaded(root: Path) -> None:
    text = "# About mermaid\n\n```python\nmermaid\n```\n\nthe end"
    feed.add_note(root, text)
    book = root / "a.ipynb"
    nbformat.write(new_notebook(cells=[new_markdown_cell(text)]), book)
    done = subprocess.run(
        [sys.executable, "-c", _WITHOUT, str(root), str(book)], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr


# Runs


def _run(root: Path, output: str, command: str = "pytest", code: int = 1) -> Card:
    run = Run(command, ".", code, 1.0, False, None, None, (), 0, "", 0)
    return feed.add_run(root, run, output.encode())


def _lines(count: int, name: str = "line") -> str:
    return "".join(f"{name} {i}\n" for i in range(count))


def test_a_run_that_replaces_another_turns_green_at_the_end(
    root: Path, show: Callable[..., FeedView]
) -> None:
    _run(root, "x")
    _notes(root, *"abcd")
    view = show()
    _run(root, "x", code=0)
    _settle(view)
    text = _text(view)
    assert "✓ passed" in text[-2]
    assert "card 5/5" in text[-1]
    assert not any("failed" in line for line in text)


def test_a_run_that_moves_keeps_the_place_and_the_selection(
    root: Path, show: Callable[..., FeedView]
) -> None:
    _notes(root, "a", "b")
    _run(root, "x")
    _notes(root, *"cdefgh")
    view = show()
    _press(view, "g", "j", "j")
    chosen = view.selected
    at = next(i for i, row in enumerate(_text(view)) if "b0" in row)
    _run(root, "x", code=0)
    _settle(view)
    assert view.selected == chosen
    assert "b0" in _text(view)[at]


@pytest.mark.parametrize(("code", "first"), [(0, "line 0"), (1, "line 40")])
def test_z_opens_the_whole_output_at_the_end_only_if_it_failed(
    root: Path, show: Callable[..., FeedView], code: int, first: str
) -> None:
    long = "\x1b[31m" + "x" * 100 + "\x1b[0m\n"
    _run(root, _lines(49) + long, code=code)
    view = show()
    _press(view, "z")
    _until(view, lambda: _text(view)[0] == first)
    assert "/50" in _text(view)[-1]
    _press(view, "G")
    assert _text(view)[-2] == "x" * 60
    assert "\x1b[31m" in view.lines()[-2]
    _press(view, "right")
    assert view._sheet.column == 8
    _press(view, "esc")
    assert not view.opened
    assert view._cards._output is None  # it can be large


def _until(view: FeedView, done: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 20
    while not done():
        assert time.monotonic() < deadline, _text(view)
        time.sleep(0.005)
        view.poll()


def test_an_opened_output_gives_way_to_that_of_the_next_run(
    root: Path, show: Callable[..., FeedView]
) -> None:
    _run(root, _lines(50))
    _notes(root, "a")
    view = show()
    _press(view, "k", "z")
    _until(view, lambda: _text(view)[0] == "line 40")
    _press(view, "up", "up")
    _run(root, _lines(80, "new"), code=0)
    _until(view, lambda: _text(view)[0] == "new 38")
    assert "/80" in _text(view)[-1]
    view.resize(40, 11, CELL)
    assert _text(view)[0] == "new 38"
    _press(view, "z")
    assert view.selected == feed.load(root)[-1].id


def test_an_opened_output_stays_until_the_next_one_is_read(
    root: Path, show: Callable[..., FeedView], monkeypatch: pytest.MonkeyPatch
) -> None:
    _run(root, _lines(50))
    view = show()
    ready = threading.Event()
    real = card_layout._format
    monkeypatch.setattr(card_layout, "_format", lambda job: ready.wait(10) and real(job))
    _press(view, "z")
    assert _text(view)[0] == "reading…"
    ready.set()
    _until(view, lambda: _text(view)[0] == "line 40")
    ready.clear()
    _run(root, _lines(60, "new"))
    view.poll()
    assert _text(view)[0] == "line 40"
    ready.set()
    _until(view, lambda: _text(view)[0] == "new 40")


def test_a_key_while_an_output_is_read_counts(
    root: Path, show: Callable[..., FeedView], monkeypatch: pytest.MonkeyPatch
) -> None:
    _run(root, _lines(50))
    view = show()
    ready = threading.Event()
    real = card_layout._format
    monkeypatch.setattr(card_layout, "_format", lambda job: ready.wait(10) and real(job))
    _press(view, "z", "g")
    ready.set()
    _until(view, lambda: _text(view)[0] == "line 0")


def test_an_output_that_is_gone_or_empty_says_so(root: Path, show: Callable[..., FeedView]) -> None:
    _run(root, "x")
    view = show()
    (output,) = feed.feed_path(root).parent.glob("*.out")
    output.unlink()
    _press(view, "z")
    _until(view, lambda: _text(view)[0] == "[the output is no longer kept]")
    _run(root, "")
    _until(view, lambda: _text(view)[0] == "[empty]")
    _run(root, "again")
    _until(view, lambda: _text(view)[0] == "again")


# The status line and the selection


def test_problems_are_in_the_status_line(
    root: Path, pictures: Pictures, show: Callable[..., FeedView]
) -> None:
    pictures.there["a.png"] = PictureError("cannot start the helper: Too many open files")
    _notes(root, "a")
    _add(root, "a.png", b"x")
    view = show(columns=200)
    assert "cannot start the helper" in _text(view)[-1]
    pictures.there.clear()
    path = feed.feed_path(root)
    good = path.read_bytes()
    path.unlink()
    path.symlink_to(root / "elsewhere")
    view.changed = False
    view.poll()
    assert view.changed
    assert "not a regular file" in _text(view)[-1]
    assert str(root) not in _text(view)[-1]
    assert "a0" in " ".join(_text(view))  # the last good feed
    path.unlink()
    path.write_bytes(good)
    view._watcher.problem = "git is not installed"
    view.poll()
    assert "not a regular file" not in _text(view)[-1]
    assert "git is not installed" in _text(view)[-1]
    view.resize(30, 11, CELL)
    assert _text(view)[-1].startswith(" git is not installed")


def test_nothing_is_drawn_when_nothing_changed(root: Path, show: Callable[..., FeedView]) -> None:
    _notes(root, "a", "b")
    view = show()
    view.changed = False
    view.poll()
    view.press("x")
    assert not view.changed


def test_the_selected_card_is_published(root: Path, show: Callable[..., FeedView]) -> None:
    _notes(root, "a", "b")
    view = show()
    view.publish()
    ids = [card.id for card in feed.load(root)]
    assert selection.read(feed.feed_path(root)) == ids[1]
    _press(view, "k")
    view.publish()
    assert selection.read(feed.feed_path(root)) == ids[0]


# The real program in a pseudo-terminal


class Terminal:
    """Runs `watch` in a terminal that shows images."""

    def __init__(self, folder: Path, setup: str = "") -> None:
        self.master, slave = os.openpty()
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("4H", 30, 80, 0, 0))
        code = f"{setup}\nimport sys\nfrom pathlib import Path\nfrom zoshyt.viewer import watch\n"
        code += "sys.exit(watch.open(Path(sys.argv[1])))"
        self.process = subprocess.Popen(
            [sys.executable, "-c", code, str(folder)],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=True,
        )
        os.close(slave)
        self.output = b""

    def read(self, done: Callable[[], bool], what: str) -> None:
        deadline = time.monotonic() + 20
        while not done():
            assert time.monotonic() < deadline, f"no {what} in {self.output[-2000:]!r}"
            if select.select([self.master], [], [], 0.02)[0]:
                try:
                    data = os.read(self.master, 65536)
                except OSError:
                    data = b""
                self.output += data
                if b"\x1b[16t" in data:
                    os.write(self.master, b"\x1b_Gi=31;OK\x1b\\\x1b[6;20;10t")
                if b"\x1b]11;?" in data:
                    os.write(self.master, b"\x1b]11;rgb:1c1c/1c1c/1c1c\x1b\\\x1b[?62c")
                if b"\x1b]10;?" in data:
                    os.write(self.master, b"\x1b]10;rgb:e0e0/e0e0/e0e0\x1b\\\x1b[?62c")

    def wait_for(self, text: bytes) -> None:
        self.read(lambda: text in self.output, repr(text))

    def children(self) -> list[int]:
        found = subprocess.run(
            ["pgrep", "-P", str(self.process.pid)], capture_output=True, text=True
        )
        return [int(pid) for pid in found.stdout.split()]


@pytest.fixture
def start(root: Path) -> Iterator[Callable[..., Terminal]]:
    terminals: list[Terminal] = []

    def start(setup: str = "") -> Terminal:
        terminals.append(Terminal(root, setup))
        return terminals[-1]

    yield start
    for terminal in terminals:
        terminal.process.kill()
        os.close(terminal.master)
        terminal.process.wait(10)


def _is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_a_new_image_is_shown_and_quitting_leaves_nothing_behind(
    root: Path, start: Callable[..., Terminal]
) -> None:
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    _notes(root, "hello")
    pane = start()
    pane.wait_for(b"hello0")
    (root / "plot.png").write_bytes(_png(400, 200))
    pane.wait_for(b"plot.png")
    pane.wait_for(b"a=p")
    children = pane.children()
    assert children  # the helper that draws pictures
    os.write(pane.master, b"q")
    pane.read(lambda: pane.process.poll() is not None, "exit")
    assert pane.process.returncode == 0
    assert b"\x1b[?1049l" in pane.output
    deadline = time.monotonic() + 5
    while any(map(_is_running, children)):
        assert time.monotonic() < deadline
        time.sleep(0.02)
    folder = Path(os.environ["JUPYTER_RUNTIME_DIR"]) / "zoshyt"
    assert [file for file in folder.iterdir() if file.name.endswith(".selection")] == []


def test_quitting_is_prompt_while_git_runs_and_a_picture_is_drawn(
    root: Path, tmp_path: Path, start: Callable[..., Terminal], monkeypatch: pytest.MonkeyPatch
) -> None:
    (root / ".git").mkdir()
    _add(root, "a.png", _png(10, 10))
    programs = tmp_path / "bin"
    programs.mkdir()
    pid_file = tmp_path / "git-pid"
    (programs / "git").write_text(f"#!/bin/sh\necho $$ > '{pid_file}'\nexec sleep 60\n")
    (programs / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{programs}:{os.environ['PATH']}")
    # A helper that never answers stands for a picture that takes long.
    (programs / "helper").write_text("#!/bin/sh\nexec sleep 60\n")
    (programs / "helper").chmod(0o755)
    slow = "import types, zoshyt.pictures as p\n"
    slow += f"p.sys = types.SimpleNamespace(executable={str(programs / 'helper')!r})"
    pane = start(slow)
    pane.wait_for("drawing…".encode())
    deadline = time.monotonic() + 10
    while not (pid_file.exists() and pid_file.read_text().strip()) or len(pane.children()) < 2:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    children = pane.children()
    started = time.monotonic()
    os.write(pane.master, b"q")
    pane.read(lambda: pane.process.poll() is not None, "exit")
    assert time.monotonic() - started < 3
    assert not _is_running(int(pid_file.read_text()))
    time.sleep(0.1)
    assert not any(map(_is_running, children))


def test_a_signal_ends_it(root: Path, start: Callable[..., Terminal]) -> None:
    pane = start()
    pane.wait_for(b"zoshyt post")
    pane.process.send_signal(signal.SIGTERM)
    pane.read(lambda: pane.process.poll() is not None, "exit")
    assert pane.process.returncode == 128 + signal.SIGTERM


# The place in a preview


def test_pictures_above_and_below_the_top_row_keep_it(
    root: Path, pictures: Pictures, show: Callable[..., FeedView]
) -> None:
    for name in ("a.jpg", "b.jpg"):
        (root / name).write_bytes(b"x")
    text = "start\n\n![](a.jpg)\n\nbetween 0\n\nbetween 1\n\nbetween 2\n\n![](b.jpg)\n\nend"
    _add(root, "plan.md", text)
    _notes(root, *"abcdef")
    view = show()
    _press(view, "g", *["row"] * 9)
    assert "between 1" in _text(view)[0]
    pictures.add("a.jpg", 200, 100)
    pictures.add("b.jpg", 200, 100)
    _settle(view)
    assert "between 1" in _text(view)[0]
    for columns in (30, 90, 25, 60):
        view.resize(columns, 11, CELL)
        _settle(view)
        assert "between 1" in _text(view)[0]


def test_a_row_that_is_left_out_now_becomes_the_last_line(
    root: Path, pictures: Pictures, show: Callable[..., FeedView]
) -> None:
    for name in ("a.jpg", "b.jpg"):
        (root / name).write_bytes(b"x")
    lines = "\n".join(f"- line {i}" for i in range(24))
    _add(root, "plan.md", f"![](a.jpg)\n\n{lines}\n\n![](b.jpg)\n\nend")
    _notes(root, *"abcdef")
    view = show()
    _press(view, "g", *["row"] * 28)
    assert "line 23" in _text(view)[0]
    pictures.add("a.jpg", 600, 600)
    pictures.add("b.jpg", 600, 600)
    _settle(view)
    assert "more lines · z opens" in _text(view)[0]


# Repeated ids, and an empty feed


def test_an_output_of_another_card_with_the_same_id_opens_nothing(
    root: Path, pictures: Pictures, show: Callable[..., FeedView], monkeypatch: pytest.MonkeyPatch
) -> None:
    cards = []
    for name in ("a.png", "b.png"):
        pictures.add(name, 100, 40)
        (root / name).write_bytes(b"x")
        cards.append(Card("same", time.time(), file=Path(name), stamp=files.stamp(root / name)))
    monkeypatch.setattr(feed, "load", lambda root: cards)
    view = show(lines=30)
    second = view._page.outputs[1]
    view.click(second.rows.start, second.columns.start)
    assert not view.opened
    view._open(second._replace(cell_id="unknown"))
    assert not view.opened
    _press(view, "z", "z", "j", "z")


def test_an_emptied_feed_lets_go_of_its_texts(
    root: Path, show: Callable[..., FeedView], monkeypatch: pytest.MonkeyPatch
) -> None:
    view = show()
    ready = threading.Event()
    real = card_layout._format
    monkeypatch.setattr(card_layout, "_format", lambda job: ready.wait(10) and real(job))
    _notes(root, "a")
    view.poll()
    feed.feed_path(root).unlink()
    view.poll()
    ready.set()
    time.sleep(0.1)
    view.changed = False
    view.poll()
    assert not view.changed
