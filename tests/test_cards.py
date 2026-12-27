import os
import struct
import threading
import time
import zlib
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from rich.cells import cell_len

from zoshyt import feed, files
from zoshyt.feed import Card, Run
from zoshyt.pictures import Picture, PictureError
from zoshyt.viewer import cards as module
from zoshyt.viewer.cards import Cards
from zoshyt.viewer.layout import CellSize, Size
from zoshyt.viewer.pane import Pane
from zoshyt.viewer.render import Full, Page, to_ansi
from zoshyt.viewer.texts import Formatted

CELL = CellSize(10, 20)
WIDTH = 64  # 60 without the number column
COLOUR = "#dddddd"


def _png(width: int, height: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = struct.pack(">I", zlib.crc32(kind + data))
        return struct.pack(">I", len(data)) + kind + data + crc

    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    pixels = zlib.compress((b"\0" + b"\0" * width) * height)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels)


class Pictures:
    """Has only the pictures that a test puts there, by file name or by source."""

    def __init__(self) -> None:
        self.there: dict[str, Picture | PictureError] = {}
        self.asked: list[str] = []
        self.formulas: list[tuple[object, ...]] = []
        self.diagrams: list[tuple[object, ...]] = []
        self.new = False

    def add(self, name: str, width: int = 400, height: int = 200) -> bytes:
        self.there[name] = Picture(_png(width, height), width, height)
        self.new = True
        return self.there[name].png

    def image(self, path: Path, stamp: object) -> Picture | PictureError | None:
        self.asked.append(Path(path).name)
        return self.there.get(Path(path).name)

    def formula(
        self, source: str, colour: str, height: int, cell: tuple[int, int] | None = None
    ) -> Picture | PictureError | None:
        self.formulas.append((source, colour, height, cell))
        return self.there.get(source)

    def draw(self, source: str, width: int, height: int, scale: float = 1.0) -> bytes:
        """Add a diagram of this own size."""
        pixels = round(width * scale), round(height * scale)
        self.there[source] = Picture(_png(*pixels), *pixels, scale)
        self.new = True
        return self.there[source].png

    def diagram(
        self, source: str, colour: str, background: str, height: int
    ) -> Picture | PictureError | None:
        self.diagrams.append((source, colour, background, height))
        return self.there.get(source)

    def poll(self) -> bool:
        new, self.new = self.new, False
        return new


@pytest.fixture
def pictures() -> Pictures:
    return Pictures()


@pytest.fixture
def cards(tmp_path: Path, pictures: Pictures) -> Iterator[Cards]:
    made = Cards(tmp_path, pictures)
    yield made
    made.close()


def _file(root: Path, name: str, content: str | bytes = b"x", card_id: str = "") -> Card:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    return Card(card_id or name, time.time(), file=Path(name), stamp=files.stamp(path))


def _note(text: str, card_id: str = "n") -> Card:
    return Card(card_id, time.time(), note=text)


def _page(
    cards: Cards,
    *shown: Card,
    width: int = WIDTH,
    rows: int = 50,
    cell: CellSize | None = CELL,
    near: set[str] | None = None,
) -> Page:
    """The page once all texts were read."""
    deadline = time.monotonic() + 20
    while True:
        page = cards.page(shown, width, rows, cell, COLOUR, near)
        if not any("reading…" in row for row in _text(page)):
            return page
        assert time.monotonic() < deadline
        time.sleep(0.005)


def _text(page: Page | Full) -> list[str]:
    rows = page.rows if isinstance(page, Page) else page.body
    return ["".join(s.text for s in row).rstrip() for row in rows]


def _body(page: Page) -> list[str]:
    """The rows below the first title, without the number column."""
    return [row[4:] for row in _text(page)][1:]


# Titles


def test_a_title_has_a_number_the_name_and_the_time(cards: Cards, tmp_path: Path) -> None:
    now = datetime.now()
    page = _page(cards, _file(tmp_path, "out/plan.md", "Hello"), _note("Hi"))
    assert _text(page) == [
        f"  1 out/plan.md · {now:%H:%M}",
        "    Hello",
        "",
        f"  2 note · {now:%H:%M}",
        "    Hi",
    ]
    assert page.starts == [0, 3]
    assert "\x1b[2m" in to_ansi(page.rows[0][1:])  # dim


def test_an_older_card_has_its_date(cards: Cards) -> None:
    when = datetime.now() - timedelta(days=2)
    page = _page(cards, Card("n", when.timestamp(), note="Hi"))
    assert _text(page)[0] == f"  1 note · {when:%Y-%m-%d %H:%M}"


def test_a_title_loses_its_folder_first_and_then_the_end_of_the_name(
    cards: Cards, tmp_path: Path
) -> None:
    card = _file(tmp_path, "some/folder/results.md", "x")
    assert _text(_page(cards, card, width=33))[0].startswith("  1 results.md · ")
    assert _text(_page(cards, card, width=20))[0].startswith("  1 results… · ")


def test_many_files_are_one_line(cards: Cards) -> None:
    page = _page(cards, Card("c", time.time(), count=1234))
    assert len(page.rows) == 1
    assert "1,234 files changed · " in _text(page)[0]
    assert page.outputs == []


def test_the_selected_card_gets_a_bar(cards: Cards) -> None:
    pane = Pane("feed")
    pane.resize(WIDTH, 10, CELL)
    pane._show(["n"], _page(cards, _note("Hi")), follow=True)
    assert ["▌" in line for line in pane.lines()[:3]] == [True, True, False]


def test_an_empty_feed_is_an_empty_page(cards: Cards) -> None:
    assert _page(cards) == ([], [], [], [])


def _run(card_id: str = "r", **values: object) -> Card:
    """A failed run of 45 s, except for the given values."""
    known = {"command": "pytest -q", "folder": ".", "code": 1, "seconds": 45.0}
    known |= {"interrupted": False, "passed": None, "failed": None, "names": (), "more": 0}
    return Card(card_id, time.time(), run=Run(**(known | {"excerpt": "", "missing": 0} | values)))


def _style(page: Page, text: str) -> str:
    return next(str(s.style) for row in page.rows for s in row if text in s.text)


def test_a_title_of_a_file_outside_has_its_name_first(
    cards: Cards, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    now = f"{datetime.now():%H:%M}"
    card = Card("f", time.time(), file=tmp_path / "home/docs/plan.md", stamp=(1, 2, 3))
    assert _text(_page(cards, card))[0] == f"  1 plan.md · ~/docs · {now}"
    assert _text(_page(cards, card, width=24))[0] == f"  1 plan.md · {now}"
    card = Card("f", time.time(), file=Path("/srv/plan.md"), stamp=(1, 2, 3))
    assert _text(_page(cards, card))[0] == f"  1 plan.md · /srv · {now}"


# Runs


def test_a_passed_run_is_a_title_and_one_green_line(cards: Cards) -> None:
    page = _page(cards, _run(code=0, passed=1348))
    now = f"{datetime.now():%H:%M}"
    assert _text(page) == [f"  1 pytest -q · {now}", "    ✓ passed · 1,348 tests · 45 s"]
    assert _style(page, "pytest") == "dim"
    assert _style(page, "passed") == "green"
    (output,) = page.outputs
    assert output.openable
    assert output.rows == range(1, 2)


@pytest.mark.parametrize(
    ("values", "line", "colour"),
    [
        ({"code": 0}, "✓ passed · 45 s", "green"),
        ({"code": 0, "passed": 1}, "✓ passed · 1 test · 45 s", "green"),
        ({"passed": 1346, "failed": 2}, "✗ failed · 2 of 1,348 tests · 45 s", "red"),
        ({"passed": 0, "failed": 1}, "✗ failed · 1 of 1 test · 45 s", "red"),
        ({"failed": 2}, "✗ failed · 2 tests failed · 45 s", "red"),
        ({"failed": 1}, "✗ failed · 1 test failed · 45 s", "red"),
        ({"passed": 7}, "✗ failed · 7 tests passed · 45 s", "red"),
        ({}, "✗ failed · 45 s", "red"),
        ({"code": 101}, "✗ failed · exit 101 · 45 s", "red"),
        ({"code": 101, "failed": 2}, "✗ failed · 2 tests failed · exit 101 · 45 s", "red"),
        ({"code": 130, "interrupted": True, "seconds": 12.0}, "interrupted · 12 s", "yellow"),
        ({"code": 0, "interrupted": True}, "interrupted · 45 s", "yellow"),
    ],
)
def test_the_line_of_a_run_says_what_is_known(
    cards: Cards, values: dict[str, object], line: str, colour: str
) -> None:
    page = _page(cards, _run(**values))
    assert _body(page) == [line]
    assert _style(page, line) == colour


@pytest.mark.parametrize(
    ("seconds", "shown"),
    [
        (0.0, "0.1 s"),
        (0.44, "0.4 s"),
        (9.94, "9.9 s"),
        (9.96, "10 s"),
        (45.4, "45 s"),
        (59.6, "1 min 0 s"),
        (185, "3 min 5 s"),
        (3725, "1 h 2 min"),
    ],
)
def test_durations(cards: Cards, seconds: float, shown: str) -> None:
    assert _body(_page(cards, _run(code=0, seconds=seconds))) == [f"✓ passed · {shown}"]


def test_the_line_of_a_run_is_the_one_that_show_prints(
    cards: Cards, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(feed, "result_line", lambda run: f"code {run.code}")
    assert _body(_page(cards, _run(code=7))) == ["code 7"]


def test_a_failed_run_shows_names_and_the_excerpt(cards: Cards) -> None:
    names = tuple(f"tests/test_a.py::test_{i}" for i in range(10))
    excerpt = "\x1b[31mE   assert 1 == 2\x1b[0m\n" + "x" * 100 + "\n\x1b[2J\tend\n"
    page = _page(cards, _run(failed=15, names=names, more=5, excerpt=excerpt))
    body = _body(page)
    assert body[1:12] == [*names, "… 5 more"]
    assert body[12:] == ["", "E   assert 1 == 2", "x" * 59 + "…", "        end"]
    assert _style(page, "assert 1") == "color(1)"  # its own
    assert _body(_page(cards, _run(excerpt="only this")))[1:] == ["", "only this"]


def test_an_interrupted_or_passed_run_shows_no_failures(cards: Cards) -> None:
    for values in ({"code": 0}, {"interrupted": True}):
        assert len(_body(_page(cards, _run(names=("a",), excerpt="b", **values)))) == 1


def test_a_long_command_is_cut_in_the_middle(cards: Cards) -> None:
    command = "pytest " + "tests/test_x.py " * 20 + "--last"
    title = _text(_page(cards, _run(command=command)))[0]
    now = f"{datetime.now():%H:%M}"
    assert title.startswith("  1 pytest tests/")
    assert title.endswith(f"--last · {now}")
    assert "…" in title
    assert cell_len(title) == WIDTH
    wide = _text(_page(cards, _run(command="漢字" * 50), width=33))[0]
    assert cell_len(wide) <= 33
    two = _text(_page(cards, _run(command="make\n\x1b[2Jall")))[0]
    assert two == f"  1 make all · {now}"


def test_a_folder_is_in_the_title_unless_it_is_the_project(
    cards: Cards, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    now = f"{datetime.now():%H:%M}"
    for folder, shown in (("web/app", "web/app"), (str(tmp_path / "home/x"), "~/x")):
        page = _page(cards, _run(folder=folder))
        assert _text(page)[0] == f"  1 pytest -q · {shown} · {now}"
    title = _text(_page(cards, _run(command="pytest " + "a " * 99 + "end", folder="web/app")))[0]
    assert title.startswith("  1 pytest a")
    assert title.endswith(f"end · web/app · {now}")
    assert cell_len(title) == WIDTH


@pytest.mark.parametrize("width", [1, 2, 5, 13, 14, 20, 33, 80])
def test_no_row_of_a_run_is_wider_than_the_pane(cards: Cards, width: int) -> None:
    card = _run(
        command="pytest 漢字 " * 9,
        folder="some/long/folder" * 3,
        names=("漢字" * 40,),
        excerpt="\x1b[1m漢字 word\x1b[0m " * 30,
        failed=3,
    )
    page = _page(cards, card, width=width)
    assert all(sum(cell_len(s.text) for s in row) <= width for row in page.rows)


# Images


def test_an_image_is_drawn_below_its_title(
    cards: Cards, pictures: Pictures, tmp_path: Path
) -> None:
    png = pictures.add("a.png", 600, 400)
    page = _page(cards, _note("Hi"), _file(tmp_path, "a.png"))
    assert page.plots == [(png, 4, 4, Size(60, 20))]
    assert _text(page)[4:] == [""] * 20
    (output,) = page.outputs[1:]
    assert output == ("a.png", 0, range(4, 24), range(4, 64), png, True)


def test_a_small_image_is_enlarged_only_a_little(
    cards: Cards, pictures: Pictures, tmp_path: Path
) -> None:
    pictures.add("icon.png", 100, 100)  # 10 columns
    assert _page(cards, _file(tmp_path, "icon.png")).plots[0].size.columns == 15


def test_an_image_that_is_drawn_has_a_line_or_its_place(
    cards: Cards, pictures: Pictures, tmp_path: Path
) -> None:
    unknown = _file(tmp_path, "a.jpg", b"?")
    page = _page(cards, unknown)
    assert _body(page) == ["drawing…"]
    assert page.outputs == page.plots == []
    known = _file(tmp_path, "a.png", _png(600, 400))
    assert _body(_page(cards, known)) == ["drawing…"] + [""] * 19
    pictures.add("a.png", 600, 400)
    assert cards.poll()
    assert len(_page(cards, known).rows) == 21


def test_a_new_version_keeps_the_place_of_the_last_one(
    cards: Cards, pictures: Pictures, tmp_path: Path
) -> None:
    pictures.add("a.jpg", 600, 400)
    _page(cards, _file(tmp_path, "a.jpg", b"1"))
    pictures.there.clear()
    assert len(_page(cards, _file(tmp_path, "a.jpg", b"22")).rows) == 21


def test_what_cannot_be_drawn_is_one_line_that_says_why(
    cards: Cards, pictures: Pictures, tmp_path: Path
) -> None:
    card = _file(tmp_path, "a.png")
    pictures.there["a.png"] = PictureError("the image is damaged")
    assert _body(_page(cards, card)) == ["[the image is damaged]"]
    assert _body(_page(cards, card, cell=None)) == [
        "[image · to see it here, use kitty or Ghostty]"
    ]
    (tmp_path / "a.png").unlink()
    assert cards.poll()
    page = _page(cards, card)
    assert _body(page) == ["[the file is missing]"]
    assert page.outputs == []


def test_only_cards_that_are_near_get_their_pictures(
    cards: Cards, pictures: Pictures, tmp_path: Path
) -> None:
    pictures.add("a.png", 600, 400)
    pictures.add("b.png", 600, 400)
    shown = [_file(tmp_path, "a.png", _png(600, 400)), _file(tmp_path, "b.png")]
    page = _page(cards, *shown, near={"b.png"})
    assert pictures.asked == ["b.png"]
    assert [plot.png for plot in page.plots] == [pictures.there["b.png"].png]
    # A card keeps its height when it comes near and when it goes away again.
    assert _page(cards, *shown, near={"a.png"}).starts == page.starts


def test_a_picture_that_was_forgotten_is_not_asked_for_again(
    cards: Cards, pictures: Pictures, tmp_path: Path
) -> None:
    card = _file(tmp_path, "a.png")
    pictures.add("a.png")
    _page(cards, card)
    pictures.there.clear()
    pictures.asked.clear()
    assert _page(cards, card, width=50).plots  # also at another size
    assert pictures.asked == []


# Documents


def test_images_are_below_their_paragraph(cards: Cards, pictures: Pictures, tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/my plot.png").write_bytes(b"x")
    png = pictures.add("my plot.png", 200, 100)  # 20 columns, shown as 30: 8 rows
    page = _page(
        cards, _file(tmp_path, "docs/a.md", "See ![the *plot*](my%20plot.png?raw=1) here.\n\nEnd")
    )
    assert _body(page) == ["See the plot here.", "", *[""] * 8, "", "End"]
    assert page.plots == [(png, 3, 4, Size(30, 8))]
    assert [o.openable for o in page.outputs] == [True]


def test_an_image_in_a_list_a_quote_and_a_table(
    cards: Cards, pictures: Pictures, tmp_path: Path
) -> None:
    (tmp_path / "a.png").write_bytes(b"x")
    pictures.add("a.png", 100, 40)  # 15 columns and 3 rows
    listed = _page(cards, _note("- one ![x](a.png)\n- two"))
    assert _body(listed) == [" • one x", "", "", "", " • two"]
    assert [(p.row, p.column) for p in listed.plots] == [(2, 7)]
    quoted = _page(cards, _note("> one ![x](a.png)\n>\n> two", "q"))
    assert _body(quoted) == ["▌ one x", "▌", "▌", "▌", "▌ two"]
    assert [(p.row, p.column) for p in quoted.plots] == [(2, 6)]
    table = _page(cards, _note("| a |\n|---|\n| ![x](a.png) |\n\nEnd", "t"))
    assert "x" in _body(table)[2]
    assert _body(table)[-1] == "End"
    assert len(table.plots) == 1


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("![Logo](https://x.org/a.png)", "Logo (https://x.org/a.png)"),
        ("![](https://x.org/a.png)", "https://x.org/a.png"),
        ("![Logo](//x.org/a.png)", "Logo (//x.org/a.png)"),
        ("![Dot](data:image/png;base64,AAAA)", "Dot (inside the document, not shown)"),
    ],
)
def test_images_from_elsewhere_stay_text(
    cards: Cards, pictures: Pictures, text: str, shown: str
) -> None:
    assert _body(_page(cards, _note(text))) == [shown]
    assert pictures.asked == []


def test_only_images_inside_the_project_are_loaded(tmp_path: Path, pictures: Pictures) -> None:
    root = tmp_path / "project"
    (root / "docs").mkdir(parents=True)
    (tmp_path / "secret.png").write_bytes(b"x")
    (root / "link.png").symlink_to(tmp_path / "secret.png")
    (root / "in.png").write_bytes(b"x")
    pictures.add("in.png")
    pictures.add("secret.png")
    cards = Cards(root, pictures)
    for address in ("../../secret.png", "../link.png", "%2e%2e/%2e%2e/secret.png"):
        page = _page(cards, _file(root, "docs/a.md", f"![x]({address})", address))
        name = os.path.basename(address)
        assert _body(page) == ["x", "", f"[{name}: not in the project]"]
    assert pictures.asked == []
    for address in ("../in.png", "/in.png", str(root / "in.png")):
        assert _page(cards, _file(root, "docs/a.md", f"![x]({address})", address)).plots
    missing = _page(cards, _file(root, "docs/a.md", "![x](no.png) ![y](%00.png)", "m"))
    assert _body(missing)[2] == "[no.png: the file is missing]"
    cards.close()


def test_a_changed_image_in_a_document_is_drawn_again(
    cards: Cards, pictures: Pictures, tmp_path: Path
) -> None:
    (tmp_path / "a.png").write_bytes(b"1")
    pictures.add("a.png")
    card = _note("![x](a.png)")
    _page(cards, card)
    pictures.poll()
    assert not cards.poll()
    (tmp_path / "a.png").write_bytes(b"22")
    assert cards.poll()
    png = pictures.add("a.png", 100, 300)
    assert [plot.png for plot in _page(cards, card).plots] == [png]
    pictures.poll()
    assert not cards.poll()


def test_a_long_document_is_shortened(cards: Cards, tmp_path: Path) -> None:
    lines = "\n".join(f"- line {i}" for i in range(31))
    page = _page(cards, _file(tmp_path, "a.md", lines))
    assert len(_body(page)) == 30
    assert _body(page)[-2:] == [" • line 28", "… 2 more lines · z opens"]
    assert page.outputs[0].openable
    full = cards.full(page.outputs[0])
    assert _text(full)[-1] == " • line 30"
    assert (full.count, full.head, full.above) == (31, [], 0)
    whole = _page(cards, _file(tmp_path, "b.md", lines.rpartition("\n")[0]))
    assert len(_body(whole)) == 30
    assert not whole.outputs[0].openable


def test_a_note_is_shortened_only_above_60_rows(cards: Cards) -> None:
    lines = [f"- line {i}" for i in range(61)]
    assert _body(_page(cards, _note("\n".join(lines[:60]))))[-1] == " • line 59"
    assert "2 more lines" in _body(_page(cards, _note("\n".join(lines), "m")))[-1]


def test_pictures_count_as_rows_and_are_never_cut(
    cards: Cards, pictures: Pictures, tmp_path: Path
) -> None:
    for name in ("a.png", "b.png", "c.png"):
        (tmp_path / name).write_bytes(b"x")
        pictures.add(name, 600, 600)  # 15 rows at most in a shortened document
    source = "![](a.png)\n\n![](b.png)\n\n![](c.png)\n"
    page = _page(cards, _file(tmp_path, "a.md", source))
    assert [plot.size.rows for plot in page.plots] == [15]
    assert "more lines · z opens" in _body(page)[-1]
    assert len(_body(page)) <= 30
    assert "c.png" not in pictures.asked  # it is not in view
    full = cards.full(page.outputs[0])
    assert [plot.size.rows for plot in full.images] == [30, 30, 30]
    for plot in full.images:
        assert _text(full)[plot.row : plot.row + 30] == [""] * 30


def test_an_opened_document_gets_its_pictures_later(
    cards: Cards, pictures: Pictures, tmp_path: Path
) -> None:
    (tmp_path / "a.jpg").write_bytes(b"x")
    page = _page(cards, _file(tmp_path, "a.md", "![x](a.jpg)\n" + "\n\nmore" * 40))
    assert _text(cards.full(page.outputs[0]))[2] == "drawing…"
    pictures.add("a.jpg")
    assert cards.poll()
    assert cards.full(page.outputs[0]).images


def test_an_opened_document_has_a_limit_for_images(
    cards: Cards, pictures: Pictures, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("a.png", "b.png"):
        (tmp_path / name).write_bytes(b"x")
        pictures.add(name)
    size = len(pictures.there["a.png"].png)
    monkeypatch.setattr(module, "MAX_OPENED", size + 10)
    text = "x\n\n" * 40 + "![](a.png)\n\n![](b.png)"
    full = cards.full(_page(cards, _file(tmp_path, "a.md", text)).outputs[0])
    assert len(full.images) == 1
    assert _text(full)[-1] == "[b.png: too many images in one document]"


@pytest.mark.parametrize(
    ("content", "shown"), [(b"a" * 2_000_001, "[larger than 2 MB]"), (b" \n", "[empty]")]
)
def test_a_document_that_is_not_shown_says_why(
    cards: Cards, tmp_path: Path, content: bytes, shown: str
) -> None:
    page = _page(cards, _file(tmp_path, "a.md", content))
    assert _body(page) == [shown]
    assert page.outputs == []


def test_a_document_that_became_a_pipe_does_not_hold_up_anything(
    cards: Cards, tmp_path: Path
) -> None:
    card = _file(tmp_path, "a.md", "x")
    (tmp_path / "a.md").unlink()
    os.mkfifo(tmp_path / "a.md")
    assert _body(_page(cards, card)) == ["[the file is missing]"]
    with pytest.raises(OSError):
        module._read_file(tmp_path / "a.md", 10)


def test_a_slow_document_does_not_hold_up_the_page(
    cards: Cards, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    card = _file(tmp_path, "a.md", "old")
    _page(cards, card)
    real = module._format

    def slow(job: object) -> object:
        time.sleep(0.5)
        return real(job)

    monkeypatch.setattr(module, "_format", slow)
    started = time.monotonic()
    fresh = cards.page([card, _note("new")], WIDTH, 50, CELL, COLOUR)
    changed = _file(tmp_path, "a.md", "newer")
    stale = cards.page([changed], WIDTH, 50, CELL, COLOUR)
    assert time.monotonic() - started < 0.45
    assert _body(fresh) == ["old", "", _text(fresh)[3][4:], "reading…"]
    assert _body(stale) == ["old"]  # until the new version is ready
    deadline = time.monotonic() + 10
    while _body(cards.page([changed], WIDTH, 50, CELL, COLOUR)) != ["newer"]:
        assert time.monotonic() < deadline
        time.sleep(0.02)


# Formulas


def test_a_formula_has_its_own_size_in_the_text_colour(cards: Cards, pictures: Pictures) -> None:
    png = pictures.add("x^2", 125, 45)
    page = _page(cards, _note("Before\n\n$$x^2$$\n\nafter"))
    assert _body(page) == ["Before", "", "", "", "", "after"]
    assert page.plots == [(png, 3, 4, Size(11, 2))]
    assert pictures.formulas[0] == ("x^2", COLOUR, 18, (10, 20))
    assert not page.outputs[0].openable  # nothing more to see


def test_a_formula_that_is_too_wide_is_made_smaller(cards: Cards, pictures: Pictures) -> None:
    pictures.add("x", 1200, 100)
    assert _page(cards, _note("$$x$$")).plots[0].size == Size(60, 2)


def test_a_formula_that_cannot_be_drawn_shows_its_source(cards: Cards, pictures: Pictures) -> None:
    card = _note("Before\n\n$$\\foo\x1b[2J$$\n\nafter")
    assert _body(_page(cards, card)) == ["Before", "", "drawing…", "", "after"]
    assert _body(_page(cards, card, cell=None)) == ["Before", "", "\\foo", "", "after"]
    pictures.there["\\foo"] = PictureError("unknown command")
    assert _body(_page(cards, card)) == ["Before", "", "\\foo", "", "after"]


def test_a_reference_works_across_a_formula(cards: Cards, pictures: Pictures) -> None:
    pictures.add("x", 100, 20)
    page = _page(cards, _note("[site][s]\n\n$$x$$\n\n[s]: https://x.org"))
    assert _body(page)[0] == "site (https://x.org)"


def test_a_formula_in_a_list_does_not_end_the_list(cards: Cards) -> None:
    page = _page(cards, _note("1. one\n\n   $$x$$\n\n2. two"))
    assert [row.strip() for row in _body(page)] == ["1 one", "x", "2 two"]
    assert not page.plots


def test_a_formula_padded_to_whole_cells_is_shown_at_exactly_those(
    cards: Cards, pictures: Pictures
) -> None:
    pictures.add("x", 70, 60)
    assert _page(cards, _note("$$x$$")).plots[0].size == Size(7, 3)


# Diagrams

FLOW = "graph LR\n  a --> b\n"
FENCE = f"```mermaid\n{FLOW}```"


def _looks(page: Page) -> list[str]:
    return [to_ansi(row[1:]) for row in page.rows[1:]]


def _as_code(cards: Cards, source: str, **settings: object) -> list[str]:
    """How the text looks if its diagrams are code in some other language."""
    other = source.replace("mermaid", "mermaids")
    return _looks(_page(cards, _note(other, "other"), **settings))


def test_a_diagram_is_drawn_in_its_place_at_its_own_size(cards: Cards, pictures: Pictures) -> None:
    png = pictures.draw(FLOW, 200, 60, scale=2)
    page = _page(cards, _note(f"Before\n\n{FENCE}\n\nafter"))
    assert _body(page) == ["Before", "", "", "", "", "", "after"]
    assert page.plots == [(png, 3, 4, Size(20, 3))]
    assert pictures.diagrams[0] == (FLOW, COLOUR, "#000000", 18)
    assert page.outputs[0].openable
    assert "mermaid" in page.outputs[0].content


def test_a_diagram_is_never_larger_than_its_room(cards: Cards, pictures: Pictures) -> None:
    pictures.draw(FLOW, 1200, 200, scale=2)
    assert _page(cards, _note(FENCE)).plots[0].size == Size(60, 5)
    long = "graph TD\n"
    pictures.draw(long, 200, 2000)
    fence = f"```mermaid\n{long}```"
    assert _page(cards, _note(fence, "b"), rows=20).plots[0].size.rows == 12  # 60 %


def test_a_diagram_in_a_shortened_text_takes_the_rows_that_are_left(
    cards: Cards, pictures: Pictures, tmp_path: Path
) -> None:
    long = "graph TD\n"
    pictures.draw(long, 200, 4000)

    def rows(before: int, pane_rows: int, name: str) -> tuple[int, int]:
        """The rows of the diagram after so many others, and of the whole text."""
        lines = "".join(f"- line {i}\n" for i in range(before - 1))
        text = f"{lines}\n```mermaid\n{long}```\n\nafter"
        page = _page(cards, _file(tmp_path, name, text), rows=pane_rows)
        return sum(plot.size.rows for plot in page.plots), len(_body(page))

    assert rows(5, 90, "a.md") == (24, 30)  # up to the line that says that there is more
    assert rows(5, 30, "b.md") == (18, 25)  # 60 % of the pane
    assert rows(14, 90, "c.md") == (15, 30)
    assert rows(16, 90, "d.md") == (0, 17)  # less than 15 rows are left
    assert _page(cards, _note(f"```mermaid\n{long}```"), rows=200).plots[0].size.rows == 59


@pytest.mark.parametrize("info", ["mermaid", "Mermaid", " MERMAID title=x"])
def test_the_first_word_after_the_backticks_makes_a_diagram(
    cards: Cards, pictures: Pictures, info: str
) -> None:
    pictures.draw(FLOW, 200, 60)
    assert _page(cards, _note(f"```{info}\n{FLOW}```")).plots


@pytest.mark.parametrize(
    "source",
    [
        f"```\n{FLOW}```",
        f"```python\n{FLOW}```",
        f"```text mermaid\n{FLOW}```",
        f"```mermaids\n{FLOW}```",
        f"````\n{FENCE}\n````",
        "    graph LR",
        "`mermaid`",
        "```mermaid\n\n```",
    ],
)
def test_other_code_stays_code(cards: Cards, pictures: Pictures, source: str) -> None:
    pictures.draw(FLOW, 200, 60)
    page = _page(cards, _note(f"a\n\n{source}\n\nb"))
    assert pictures.diagrams == page.plots == []
    assert not page.outputs[0].openable


def test_a_diagram_in_a_list_and_a_quote(cards: Cards, pictures: Pictures) -> None:
    pictures.draw(FLOW, 100, 40)
    listed = _page(cards, _note("- one\n\n  ```mermaid\n  graph LR\n    a --> b\n  ```\n- two"))
    assert [row.strip() for row in _body(listed) if row.strip()] == ["• one", "• two"]
    assert [plot.column for plot in listed.plots] == [7]
    quoted = _page(cards, _note("> one\n>\n> " + FENCE.replace("\n", "\n> "), "q"))
    assert _body(quoted)[-2:] == ["▌", "▌"]
    assert [plot.column for plot in quoted.plots] == [6]


TEXTS = [
    FENCE,
    f"\n\n{FENCE}\n\n{FENCE}\n",
    f"# A\n\n{FENCE}\nafter",
    "- ```mermaid\n  graph LR\n    a --> b\n  ```\n- two",
    "1. one\n   ```mermaid\n   graph LR\n\n   a --> b\n   ```",
    "> one\n> ```mermaid\n> graph LR\n> a --> b\n> ```\n>\n> two",
    "- > ```mermaid\n  > graph LR\n  > a --> b\n  > ```",
    "```mermaid\n\n\n" + "a long line " * 20 + "\n\n\n```",
    "```mermaid\n$$x$$\n```",
    "```mermaid\nnever closed",
    f"$$x$$\n\n{FENCE}",
]


@pytest.mark.parametrize("source", TEXTS)
@pytest.mark.parametrize("width", [WIDTH, 24])
def test_without_images_a_diagram_is_code_as_before(
    cards: Cards, pictures: Pictures, source: str, width: int
) -> None:
    page = _page(cards, _note(source), cell=None, width=width)
    assert _looks(page) == _as_code(cards, source, cell=None, width=width)
    assert pictures.diagrams == []


@pytest.mark.parametrize("source", TEXTS)
def test_a_diagram_that_takes_too_long_is_only_code(
    cards: Cards, pictures: Pictures, source: str
) -> None:
    card = _note(source)
    _page(cards, card)
    for asked, *_ in list(pictures.diagrams):
        pictures.there[asked] = PictureError("it takes too long to draw")
    assert _looks(_page(cards, card)) == _as_code(cards, source)


@pytest.mark.parametrize(
    "reason", ["the diagram is too long", "the diagram is too large", "cannot start the helper: x"]
)
def test_a_limit_is_no_fault_of_the_diagram(cards: Cards, pictures: Pictures, reason: str) -> None:
    pictures.there[FLOW] = PictureError(reason)
    assert _looks(_page(cards, _note(FENCE))) == _as_code(cards, FENCE)


def test_a_broken_diagram_is_code_with_a_dim_line_that_says_why(
    cards: Cards, pictures: Pictures
) -> None:
    pictures.there[FLOW] = PictureError("line 2: this is too odd")
    page = _page(cards, _note(f"{FENCE}\n\nafter"))
    assert _looks(page)[:2] == _as_code(cards, FENCE)
    assert _body(page)[2:] == ["[line 2: this is too odd]", "", "after"]
    assert _style(page, "line 2") == "dim"
    assert not page.outputs[0].openable
    quoted = _page(cards, _note("> " + FENCE.replace("\n", "\n> "), "q"))
    assert _body(quoted)[-1] == "▌ [line 2: this is too odd]"
    listed = _page(cards, _note("- ```mermaid\n  graph LR\n    a --> b\n  ```", "l"))
    assert _body(listed)[-1] == "   [line 2: this is too odd]"


def test_a_diagram_holds_its_place_when_its_size_is_known(cards: Cards, pictures: Pictures) -> None:
    assert _body(_page(cards, _note(FENCE))) == ["drawing…"]
    pictures.draw(FLOW, 200, 60, scale=2)
    assert cards.poll()
    near = _page(cards, _note(FENCE))
    far = _page(cards, _note(FENCE), near=set())
    assert _body(far) == ["drawing…", "", ""]
    assert len(near.rows) == len(far.rows)


def test_a_diagram_far_away_is_not_asked_for(cards: Cards, pictures: Pictures) -> None:
    _page(cards, _note(FENCE), near=set())
    assert pictures.diagrams == []


def test_an_opened_diagram_fills_the_pane_or_scrolls(cards: Cards, pictures: Pictures) -> None:
    def opened(width: int, height: int) -> Size:
        source = f"graph LR\n  a --> b{width}x{height}\n"
        pictures.draw(source, width, height, scale=2)
        page = _page(cards, _note(f"```mermaid\n{source}```", source))
        (plot,) = cards.full(page.outputs[0]).images
        assert plot.column == 0
        return plot.size

    assert opened(100, 50) == Size(64, 16)  # as wide as the pane, with the number column
    assert opened(100, 200) == Size(50, 50)  # as high as the pane
    assert opened(300, 3000) == Size(30, 150)  # its own size
    assert opened(1280, 6000) == Size(64, 150)  # as wide as the pane, not less


def test_code_left_out_of_a_shortened_text_counts(cards: Cards, tmp_path: Path) -> None:
    lines = "\n".join(f"- line {i}" for i in range(40))
    source = f"{lines}\n\n{FENCE}\n\n{FENCE}"
    page = _page(cards, _file(tmp_path, "a.md", source), cell=None)
    # 40 lines, and twice a blank row and two of code; 29 rows are shown.
    assert _body(page)[-1] == "… 17 more lines · z opens"


@pytest.mark.parametrize("name", ["a.mmd", "a.mermaid", "A.MMD"])
def test_a_diagram_file_is_one_diagram(
    cards: Cards, pictures: Pictures, tmp_path: Path, name: str
) -> None:
    source = f"%% ```` \n\n{FLOW}"
    png = pictures.draw(source, 200, 60)
    card = _file(tmp_path, name, source)
    page = _page(cards, card)
    assert page.plots == [(png, 1, 4, Size(20, 3))]
    assert page.outputs[0].openable
    assert _body(_page(cards, card, cell=None)) == ["  %% ````", "", "  graph LR", "    a --> b"]
    changed = _file(tmp_path, name, FLOW)
    png = pictures.draw(FLOW, 100, 60)
    assert [plot.png for plot in _page(cards, changed).plots] == [png]


def test_an_empty_diagram_file_says_so(cards: Cards, tmp_path: Path) -> None:
    assert _body(_page(cards, _file(tmp_path, "a.mmd", " \n"))) == ["[empty]"]


# The place in an opened document


def test_a_place_in_a_document_is_found_again_at_another_width(
    cards: Cards, pictures: Pictures, tmp_path: Path
) -> None:
    (tmp_path / "a.jpg").write_bytes(b"x")
    words = " ".join(f"word{i}" for i in range(300))
    card = _file(tmp_path, "a.md", f"# Title\n\n![x](a.jpg)\n\n{words}\n\nEnd")
    full = cards.full(_page(cards, card).outputs[0])
    row = next(i for i, line in enumerate(_text(full)) if "word150 " in line)
    word = _text(full)[row].split()[0]
    spot = cards.spot(row)
    pictures.add("a.jpg")  # 12 rows more above it
    for width in (WIDTH, 30, 100):
        page = _page(cards, card, width=width)
        full = cards.full(page.outputs[0])
        assert word in _text(full)[cards.row_of(spot)]


def test_every_row_of_a_document_is_found_again(
    cards: Cards, pictures: Pictures, tmp_path: Path
) -> None:
    (tmp_path / "a.png").write_bytes(b"x")
    pictures.add("a.png")
    text = "One\n\n![x](a.png)\n\n- two\n- ---\n\n$$x$$\n\n$$y$$\n\nthree\n\n![](a.png)"
    text += f"\n\n{FENCE}\n\nfour\n\n```mermaid\nbroken\nhere\n```\n\nfive"
    pictures.draw(FLOW, 200, 60)
    pictures.there["broken\nhere\n"] = PictureError("line 1: no")
    full = cards.full(_page(cards, _file(tmp_path, "a.md", text)).outputs[0])
    for row in range(len(full.body)):
        assert cards.row_of(cards.spot(row)) == row


# Safety and speed


@pytest.mark.parametrize(
    "evil", ["\x1b]0;title\x07", "\x1b[2J", "\x9b2J", "\r", "\u202e", "\x07", "&#x9b;2J"]
)
def test_control_codes_are_removed(
    cards: Cards, pictures: Pictures, tmp_path: Path, evil: str
) -> None:
    text = (
        f"a{evil}b\n\n![alt{evil}](no{evil}.png)\n\n![{evil}](https://x{evil}.org)\n\n    c{evil}"
    )
    page = _page(cards, _note(text), _file(tmp_path, f"a{evil}b.md", text, "f"))
    full = cards.full(page.outputs[0])
    for row in [*page.rows, *full.body]:
        shown = "".join(segment.text for segment in row)
        assert shown.isprintable()
        to_ansi(row).encode()


def test_a_name_that_is_not_utf_8_is_shown(cards: Cards) -> None:
    page = _page(cards, Card("f", time.time(), file=Path("a\udcff\n.png"), stamp=(1,)))
    assert _text(page)[0].startswith("  1 a\ufffd .png · ")


@pytest.mark.parametrize("width", [1, 2, 3, 8, 13, 14, 20, 200])
def test_no_row_is_wider_than_the_pane(
    cards: Cards, pictures: Pictures, tmp_path: Path, width: int
) -> None:
    pictures.add("a.png", 100, 100)
    text = (
        "# 标题 long title\n\n- a ![x](a.png)\n\n> b ![y](missing.png)\n\n$$x$$\n\n" + "long " * 99
    )
    shown = [_file(tmp_path, "a.png"), _file(tmp_path, "b.md", text), _note(text)]
    page = _page(cards, *shown, width=width)
    for row in page.rows:
        assert cell_len("".join(segment.text for segment in row)) <= width
    for plot in page.plots:
        assert plot.column + plot.size.columns <= width
        assert _text(page)[plot.row].strip(" •▌") in ("", "1", "2", "3")
    assert len(page.starts) == 3


def test_html_that_the_formatter_cannot_read_shows_the_source(cards: Cards) -> None:
    assert _body(_page(cards, _note("a </kbd>\n\n$$x$$"))) == ["a </kbd>", "", "$$x$$"]


def test_cards_that_did_not_change_are_reused(
    cards: Cards, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = _note("one"), _file(tmp_path, "b.md", "two")
    _page(cards, first, second)
    calls: list[str] = []
    real = module._title
    monkeypatch.setattr(module, "_title", lambda c, w: calls.append(c.id) or real(c, w))
    monkeypatch.setattr(module, "_format", lambda job: pytest.fail("read again"))
    monkeypatch.setattr(Cards, "_content", lambda *_: pytest.fail("laid out again"))
    page = _page(cards, second, first)
    assert [row.strip() for row in _text(page)][1::3] == ["two", "one"]
    assert _text(page)[0].startswith("  1 b.md")


# What may be read


@pytest.mark.parametrize("name", ["secret.md", "secret.png"])
def test_a_file_that_is_not_allowed_is_never_read(
    cards: Cards,
    pictures: Pictures,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    pictures.add("secret.png")
    card = _file(tmp_path, name, "secret")
    monkeypatch.setattr(feed, "allowed", lambda root, card: None)
    monkeypatch.setattr(module, "_read_file", lambda *_: pytest.fail("read"))
    page = _page(cards, card)
    assert _body(page) == ["[outside the project · zoshyt post shows it]"]
    assert page.outputs == page.plots == pictures.asked == []


@pytest.mark.parametrize("name", ["link.md", "link.png"])
def test_the_path_that_was_allowed_is_the_one_that_is_read(
    cards: Cards,
    pictures: Pictures,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    real = tmp_path / f"real{Path(name).suffix}"
    real.write_text("the text")
    (tmp_path / name).symlink_to(real)
    pictures.add("real.png")
    seen = []
    read = module._read_file
    monkeypatch.setattr(module, "_read_file", lambda p, n: seen.append(p) or read(p, n))
    card = Card("f", time.time(), file=Path(name), stamp=files.stamp(real))
    page = _page(cards, card)
    assert "the text" in _body(page)[0] if name == "link.md" else page.plots
    assert {path.name for path in seen} | set(pictures.asked) == {real.name}


def test_a_card_is_checked_again_when_its_link_changes(
    cards: Cards, pictures: Pictures, tmp_path: Path
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    cards = Cards(root, pictures)
    (root / "a.md").write_text("inside")
    (tmp_path / "b.md").write_text("outside!")
    (root / "link.md").symlink_to(root / "a.md")
    card = Card("f", time.time(), file=Path("link.md"), stamp=files.stamp(root / "a.md"))
    assert _body(_page(cards, card)) == ["inside"]
    (root / "link.md").unlink()
    (root / "link.md").symlink_to(tmp_path / "b.md")
    assert cards.poll()
    assert _body(_page(cards, card)) == ["[outside the project · zoshyt post shows it]"]
    cards.close()


def test_a_link_or_a_device_is_not_read(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text("x")
    (tmp_path / "link.md").symlink_to(tmp_path / "a.md")
    for path in (tmp_path / "link.md", Path("/dev/zero")):
        with pytest.raises(OSError):
            module._read_file(path, 10)


# Results that come late, and limits


@pytest.mark.parametrize("others", [0, 1])
def test_a_text_that_nobody_waits_for_is_dropped(
    cards: Cards, monkeypatch: pytest.MonkeyPatch, others: int
) -> None:
    rest = [_note("here", "h")] * others
    _page(cards, *rest)
    release = threading.Event()
    ended = threading.Event()
    real = module._format

    def slow(job: object) -> object:
        release.wait(10)
        try:
            return real(job)
        finally:
            ended.set()

    monkeypatch.setattr(module, "_format", slow)
    cards.page([*rest, _note("gone", "g")], WIDTH, 50, CELL, COLOUR)
    cards.page(rest, WIDTH, 50, CELL, COLOUR)
    release.set()
    assert ended.wait(10)
    time.sleep(0.05)
    assert not cards.poll()


def test_a_text_that_became_ready_too_late_is_dropped(cards: Cards) -> None:
    card = _note("gone", "g")
    cards.page([], WIDTH, 50, CELL, COLOUR)
    cards._reader._ready.append(Formatted(("g", None, 60)))
    assert cards.poll()
    cards.page([], WIDTH, 50, CELL, COLOUR)
    assert not cards.poll()
    assert _body(_page(cards, card)) == ["gone"]


def test_images_that_are_there_already_count_for_the_limit(
    cards: Cards, pictures: Pictures, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("a.png", "b.png"):
        (tmp_path / name).write_bytes(b"x")
        pictures.add(name)
    page = _page(cards, _note("![](a.png)\n\n![](b.png)\n\n![](a.png)"))
    assert len(cards.full(page.outputs[0]).images) == 3
    monkeypatch.setattr(module, "MAX_OPENED", 10)
    assert cards.full(page.outputs[0]).images == []
    monkeypatch.setattr(module, "MAX_OPENED", len(pictures.there["a.png"].png))
    assert len(cards.full(page.outputs[0]).images) == 2  # the same one twice


def test_a_path_that_cannot_be_followed_is_an_unreadable_file(cards: Cards, tmp_path: Path) -> None:
    (tmp_path / "1500.png").write_bytes(b"x")
    for number in reversed(range(1500)):
        (tmp_path / f"{number}.png").symlink_to(f"{number + 1}.png")
    card = Card("f", time.time(), file=Path("0.png"), stamp=(1, 2, 3))
    assert _body(_page(cards, card)) == ["[the file is missing]"]
    assert _body(_page(cards, _note("![](0.png)")))[-1] == "[0.png: the file is missing]"


def test_a_card_is_shown_once_its_file_is_allowed(
    pictures: Pictures, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pane can see the card of a post before the file is allowed."""
    monkeypatch.setenv("JUPYTER_RUNTIME_DIR", str(tmp_path / "runtime"))
    root, outside = tmp_path / "project", tmp_path / "plan.md"
    root.mkdir()
    outside.write_text("the text")
    cards = Cards(root, pictures)
    with monkeypatch.context() as patch:
        patch.setattr(feed, "_allow", lambda *_: None)
        card = feed.add_file(root, outside, files.stamp(outside))
    assert _body(_page(cards, card)) == ["[outside the project · zoshyt post shows it]"]
    assert not cards.poll()
    feed.add_file(root, outside, files.stamp(outside))
    assert cards.poll()
    assert _body(_page(cards, card)) == ["the text"]
    assert not cards.poll()
    cards.close()
