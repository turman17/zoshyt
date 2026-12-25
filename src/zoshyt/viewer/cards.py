"""Turn the cards of a feed into a page for `Pane`, and an opened document into a `Full`.

Files and notes are untrusted. Reading and formatting text happens on a thread of its own, and
pictures are drawn elsewhere, so a page may have gaps: `Cards.poll` tells when to make it again.
"""

import os
import re
import stat
import sys
import threading
from bisect import bisect_left, bisect_right
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple
from urllib.parse import unquote

from markdown_it.token import Token
from rich.cells import cell_len
from rich.segment import Segment
from rich.style import Style
from rich.text import Text

from zoshyt import feed, files
from zoshyt.feed import Card, Stamp
from zoshyt.formula import Formula, split
from zoshyt.pictures import Picture, PictureError, Pictures
from zoshyt.viewer.kitty import png_size
from zoshyt.viewer.layout import MAX_PLOT_HEIGHT, CellSize, ImageSize, Size, fit_image
from zoshyt.viewer.render import (
    DIM,
    Full,
    Output,
    Page,
    Plot,
    Row,
    clean,
    cut_row,
    markdown_rows,
    more_row,
    one_line,
    picture_at,
    wrap,
)

_DOCUMENTS = (".md", ".markdown")
_MAX_DOCUMENT = 2_000_000  # bytes
# Longer texts are shortened to this many rows, pictures and the last line included.
_DOCUMENT_ROWS = 30
_NOTE_ROWS = 60
# Pictures in a shortened text are lower than others, so that one cannot take all of its rows.
_PICTURE_ROWS = 15
# How much larger than its own size an image is shown. Plots for a sharp screen need some of it.
_ENLARGED = 1.5
# The size of the letters in a formula, as a part of the height of a row.
_FORMULA_FONT = 0.9
# An opened document has all its pictures at once; after this many bytes, the rest are left out.
_MAX_OPENED = 64_000_000
# How long a page may wait for new texts, so that short ones appear at once.
_WAIT_SECONDS = 0.1
_MAX_SIZES = 5000
# How the reason starts if it is about every picture.
NO_HELPER = "cannot start the helper"
# Below this text width, the number column costs more than it helps, as in a notebook.
_MIN_TEXT_WIDTH = 10

# Stands for a formula while the text around it is formatted. No text has these characters:
# Unicode reserves them for use inside a program, and they are removed from what is read.
_PLACE = re.compile("\ufdd0(\\d+)\ufdd1")
_RESERVED = re.compile("[\ufdd0\ufdd1]")
_ADDRESS = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:|//")
_SOURCE = Style(color="cyan")

# What `Pictures` is asked for: "image", path and stamp, or "formula" and its arguments.
type _Key = tuple[object, ...]


class _Image(NamedTuple):
    """An image in a text: its address there."""

    address: str


class _Place(NamedTuple):
    """Where a picture belongs in a text. The row there has only what is left of the picture."""

    row: int
    left: Row
    what: Formula | _Image


@dataclass(frozen=True, eq=False)
class _Text:
    """A formatted note or document, or the `problem` with it."""

    key: tuple[object, ...]  # what it was made from
    source: str = ""
    rows: tuple[Row, ...] = ()
    places: tuple[_Place, ...] = ()
    width: int = 0  # of the widest row
    letters: tuple[int, ...] = ()  # how many come before each row
    problem: str = ""


class Spot(NamedTuple):
    """A place in an opened text, which can be found again at another width."""

    letters: int  # before it
    picture: int | None  # its number, if this is a place in a picture
    offset: int  # rows from the picture's first row, or from the first row after the letters


_END = Spot(sys.maxsize, None, 0)  # below everything


def _spot(text: _Text, places: list[range], row: int) -> Spot | None:
    """What is on a row of a text with pictures that take up these `places`."""
    if not text.rows:
        return None
    number = bisect_right(places, row, key=lambda place: place.start) - 1
    if number >= 0:
        if row in places[number]:
            before = text.letters[text.places[number].row]
            return Spot(before, number, row - places[number].start)
        row = text.places[number].row + 1 + row - places[number].stop
    row = min(max(0, row), len(text.rows) - 1)
    letters = text.letters[row]
    return Spot(letters, None, row - bisect_left(text.letters, letters))


def _row_of(text: _Text, places: list[range], spot: Spot) -> int:
    """The row where that is now. A shortened text has no places for the pictures left out."""
    if not text.rows:
        return 0
    if spot.picture is not None and spot.picture < len(places):
        place = places[spot.picture]
        return place.start + min(spot.offset, len(place) - 1)
    # The row with the letter that came next, or a blank row before it.
    last = max(0, bisect_right(text.letters, spot.letters) - 1)
    row = min(bisect_left(text.letters, spot.letters) + spot.offset, last)
    number = bisect_right(text.places, row, key=lambda place: place.row) - 1
    number = min(number, len(places) - 1)
    if number < 0:
        return row
    if text.places[number].row == row:
        return places[number].start
    return places[number].stop + row - text.places[number].row - 1


class _Settings(NamedTuple):
    width: int  # without the number column
    gutter: int
    pane_rows: int
    cell: CellSize | None
    colour: str


class _Laid(NamedTuple):
    """Rows with pictures in place, counted from the first of these rows and column 0."""

    rows: list[Row]
    plots: list[Plot]
    shortened: bool
    has_image: bool
    places: list[range]  # the rows of each picture, or of what is shown instead


class _Done(NamedTuple):
    """A cached card without its number, and what it was made from."""

    made_from: tuple[object, ...]
    text: _Text | None
    laid: _Laid | None  # what is below the title
    seen: dict[_Key, object]  # each picture that was looked up, and what was there
    stamps: dict[Path, Stamp | None]  # of the images in its text
    rows: list[Row]
    plots: list[Plot]
    outputs: list[Output]


class Cards:
    """Lays out cards, reusing those that did not change since the previous page."""

    def __init__(self, root: Path, pictures: Pictures) -> None:
        self._root = Path(os.path.realpath(root))
        self._pictures = pictures
        self._reader = _Reader()
        self._texts: dict[str, _Text] = {}  # by card, also outdated ones until the new one is there
        self._cards: dict[str, Card] = {}
        self._done: dict[str, _Done] = {}
        self._settings = _Settings(1, 0, 1, None, "")
        # Kept here because `Pictures` forgets: asking again for ever would never end.
        self._held: dict[_Key, Picture | PictureError] = {}  # of the page
        self._opened: dict[_Key, Picture | PictureError] = {}  # of the opened document
        self._places: tuple[_Text, list[range]] | None = None  # of the opened document
        self._sizes: dict[object, ImageSize | None] = {}  # of images that are not there now
        self._stamps: dict[Path, Stamp | None] = {}  # of the files looked at for the page
        self._posted: Stamp | None = None  # the list of files that the user allowed
        self._real: dict[str, Path | None] = {}  # what may be read for each card with a file

    def page(
        self,
        cards: Iterable[Card],
        width: int,
        pane_rows: int,
        cell: CellSize | None,
        colour: str,
        near: Collection[str] | None = None,
    ) -> Page:
        """Lay out cards for a pane `width` columns wide, the number column included.

        `cell` is None if the terminal cannot show images; `colour` is for formulas, such as
        `#dddddd`. Only the cards whose ids are in `near` get their pictures, or all without it.
        """
        cards = list(cards)
        width = max(1, width)
        gutter = max(3, len(str(len(cards)))) + 1
        if width < gutter + _MIN_TEXT_WIDTH:
            gutter = 0
        settings = _Settings(width - gutter, gutter, pane_rows, cell, colour)
        self._settings = settings
        self._cards = {card.id: card for card in cards}
        self._stamps = {
            path: files.stamp(path) for card in cards if (path := self._path(card)) is not None
        }
        # Looked at first: a file can be allowed right after its card was seen.
        self._posted = feed.posted_stamp(self._root)
        self._real = {
            card.id: feed.allowed(self._root, card) for card in cards if card.file is not None
        }
        self._read(cards, settings.width, near)
        held, self._held = self._held, {}
        page = Page([], [], [], [])
        done = {}
        for number, card in enumerate(cards, 1):
            is_near = near is None or card.id in near
            laid = done[card.id] = self._card(card, settings, is_near, held)
            if page.rows:
                page.rows.append([])
            start = len(page.rows)
            page.starts.append(start)
            page.rows.extend(laid.rows)
            if gutter:
                label = Segment(f"{number:>{gutter - 1}} ", DIM)
                page.rows[start] = [label, *laid.rows[0][1:]]
            page.plots.extend(plot._replace(row=start + plot.row) for plot in laid.plots)
            page.outputs.extend(
                output._replace(rows=range(start + output.rows.start, start + output.rows.stop))
                for output in laid.outputs
            )
        self._done = done
        return page

    def full(self, output: Output) -> Full:
        """Lay out an opened document or note, as wide as on the last page and never shortened."""
        text, card = self._texts.get(output.cell_id), self._cards.get(output.cell_id)
        if text is None or card is None:
            return Full([], [], 0, 0, 0)
        held, self._opened = {**self._held, **self._opened}, {}
        look = _Look(self, True, held, self._opened, _MAX_OPENED)
        laid = self._lay(text, card, self._settings, look, None)
        self._stamps |= look.stamps
        self._places = text, laid.places
        return Full([], laid.rows, text.width, 0, len(laid.rows), laid.plots)

    def spot(self, row: int) -> Spot | None:
        """What is on this row of the document that `full` returned last."""
        return _spot(*self._places, row) if self._places else None

    def row_of(self, spot: Spot) -> int:
        """Where that is in the document that `full` returned last."""
        return _row_of(*self._places, spot) if self._places else 0

    def spot_in(self, card_id: str, row: int) -> Spot | None:
        """What is on this row of a card on the last page; None for a title or an image."""
        done = self._done.get(card_id)
        if done is None or done.text is None or done.laid is None or row < 1:
            return None
        if done.laid.shortened and row >= len(done.laid.rows):
            return _END
        return _spot(done.text, done.laid.places, row - 1)

    def row_in(self, card_id: str, spot: Spot) -> int | None:
        """Where that is in the card on the last page; its last row if it is left out there."""
        done = self._done.get(card_id)
        if done is None or done.text is None or done.laid is None:
            return None
        return min(1 + _row_of(done.text, done.laid.places, spot), len(done.laid.rows))

    def poll(self) -> bool:
        """Whether the page or the opened document may look different if made again."""
        drawn, read = self._pictures.poll(), self._reader.poll()
        if None in self._real.values() and feed.posted_stamp(self._root) != self._posted:
            return True
        return drawn or read or any(files.stamp(p) != old for p, old in self._stamps.items())

    @property
    def problem(self) -> str:
        """Why no pictures can be drawn at all; empty if they can."""
        errors = (e.reason for e in self._held.values() if isinstance(e, PictureError))
        return next((reason for reason in errors if reason.startswith(NO_HELPER)), "")

    def close(self) -> None:
        """Read no more texts. The pictures are for the caller to close."""
        self._reader.close()

    # Texts

    def _path(self, card: Card) -> Path | None:
        return None if card.file is None else self._root / card.file

    def _read(self, cards: list[Card], width: int, near: Collection[str] | None) -> None:
        """Take in the texts that are ready, and ask for those that are missing, newest first."""
        wanted = {}
        for card in reversed(cards):
            path = self._real.get(card.id)
            if card.note is not None:
                wanted[card.id] = _Job((card.id, None, width), width, note=card.note)
            elif path and self._stamps[self._path(card)] and _is_document(card.file):
                key = (card.id, card.stamp, width, path)
                wanted[card.id] = _Job(key, width, path=path)
        self._texts = {name: text for name, text in self._texts.items() if name in wanted}

        def missing() -> list[_Job]:
            jobs = [j for name, j in wanted.items() if not _is_current(self._texts.get(name), j)]
            return sorted(jobs, key=lambda job: near is not None and job.key[0] not in near)

        for text in self._reader.read(missing()):
            self._texts[text.key[0]] = text

    # Cards

    def _card(
        self, card: Card, settings: _Settings, near: bool, held: dict[_Key, Picture | PictureError]
    ) -> _Done:
        path = self._path(card)
        stamp = self._stamps[path] if path else None
        text = self._texts.get(card.id)
        title = _title(card, settings.width)
        real = self._real.get(card.id)
        made_from = (card, title, settings, near, text, stamp is None, real)
        look = _Look(self, near, held, self._held)
        done = self._done.get(card.id)
        if done and done.made_from == made_from:
            same_files = all(files.stamp(path) == old for path, old in done.stamps.items())
            if same_files and all(look.at(key) is found for key, found in done.seen.items()):
                self._stamps |= done.stamps
                return done
            look.seen.clear()
        rows, plots, outputs, laid = [title], [], [], None
        if card.count is None:
            laid, content = self._content(card, real, stamp, text, settings, look)
            start, gutter = len(rows), settings.gutter
            rows += laid.rows
            plots = [p._replace(row=start + p.row, column=gutter + p.column) for p in laid.plots]
            if content is not None:
                right = gutter + settings.width
                if isinstance(content, bytes):
                    right = gutter + plots[0].size.columns
                openable = laid.shortened or laid.has_image
                place = range(start, len(rows)), range(gutter, right)
                outputs = [Output(card.id, 0, *place, content, openable)]
        if text and text.width > settings.width:  # from before a resize
            rows = [Segment.adjust_line_length(row, settings.width, pad=False) for row in rows]
        if settings.gutter:
            blank = Segment(" " * settings.gutter)
            rows = [[blank, *row] for row in rows]
        self._stamps |= look.stamps
        return _Done(made_from, text, laid, look.seen, look.stamps, rows, plots, outputs)

    def _content(
        self,
        card: Card,
        real: Path | None,
        stamp: Stamp | None,
        text: _Text | None,
        settings: _Settings,
        look: "_Look",
    ) -> tuple[_Laid, bytes | str | None]:
        """What is below the title, and what it opens as."""
        if card.file is not None and stamp is None:
            return _said("the file is missing", settings.width), None
        if card.file is not None and real is None:
            return _said("outside the project · zoshyt post shows it", settings.width), None
        if card.file is None or _is_document(card.file):
            if text is None:
                return _said("reading…", settings.width, plain=True), None
            if text.problem:
                return _said(text.problem, settings.width), None
            limit = _NOTE_ROWS if card.file is None else _DOCUMENT_ROWS
            return self._lay(text, card, settings, look, limit), text.source
        # The stamp of the card: one that is newer than that may be half-written.
        key = ("image", real, card.stamp)
        shown = _image(look, key, settings, settings.pane_rows, "", settings.width)
        if isinstance(shown, Plot):
            rows: list[Row] = [[] for _ in range(shown.size.rows)]
            return _Laid(rows, [shown], False, True, []), shown.png
        return _Laid(shown, [], False, False, []), None

    def _lay(
        self, text: _Text, card: Card, settings: _Settings, look: "_Look", limit: int | None
    ) -> _Laid:
        """Put the pictures of a text in place. With a limit, leave out the rows after it."""
        rows: list[Row] = []
        plots: list[Plot] = []
        places: list[range] = []
        images = at = 0
        pane_rows = settings.pane_rows
        if limit is not None:
            pane_rows = min(pane_rows, int(_PICTURE_ROWS / MAX_PLOT_HEIGHT))
        for row, left, what in text.places:
            rows += text.rows[at:row]
            at = row
            if limit is not None and len(rows) > limit:
                break
            column = sum(cell_len(segment.text) for segment in left)
            room = max(1, settings.width - column)
            if isinstance(what, Formula):
                shown = _formula(look, what, settings, pane_rows, room)
            else:
                shown = self._image_in(what, card, settings, pane_rows, look, room)
            if isinstance(shown, Plot):
                images += isinstance(what, _Image)
                plots.append(shown._replace(row=len(rows), column=column))
                shown = [[] for _ in range(shown.size.rows)]
            places.append(range(len(rows), len(rows) + len(shown)))
            rows += _beside(left, column, shown)
            at = row + 1
        rows += text.rows[at:]
        if limit is None or len(rows) <= limit:
            return _Laid(rows, plots, False, images > 0, places)
        cut = limit - 1
        for plot in plots:
            if plot.row < cut < plot.row + plot.size.rows:
                cut = plot.row
        kept = [plot for plot in plots if plot.row < cut]
        more = more_row(len(rows) - cut, "line", settings.width)
        return _Laid(rows[:cut] + more, kept, True, images > 0, places)

    def _image_in(
        self,
        image: _Image,
        card: Card,
        settings: _Settings,
        pane_rows: int,
        look: "_Look",
        room: int,
    ) -> Plot | list[Row]:
        """An image in a text, drawn only if its file is really inside the project."""
        address = unquote(re.split(r"[?#]", image.address, maxsplit=1)[0])
        name = one_line(os.path.basename(address)) or "image"
        path = self._path(card)
        folder = path.parent if path else self._root
        try:
            # An absolute address starts at the project, as it does on GitHub.
            found = Path(os.path.realpath(folder / address))
            if address.startswith("/") and not found.is_relative_to(self._root):
                found = Path(os.path.realpath(self._root / address.lstrip("/")))
            if not found.is_relative_to(self._root):
                return _note(f"[{name}: not in the project]", room)
            stamp = look.stamps[found] = files.stamp(found)
        except (OSError, ValueError, RecursionError):  # a zero byte, or very many links
            stamp = None
        if stamp is None:
            return _note(f"[{name}: the file is missing]", room)
        key = ("image", found, stamp)
        return _image(look, key, settings, pane_rows, name, room)

    def _size(self, key: _Key) -> ImageSize | None:
        """The size of an image that is not there now, if it is known.

        A new version of a plot mostly has the size of the last one. A PNG says it at its start.
        """
        path = key[1]
        if path not in self._sizes:
            if len(self._sizes) >= _MAX_SIZES:
                self._sizes.clear()
            self._sizes[path] = _png_size(path) if isinstance(path, Path) else None
        return self._sizes[path]


class _Look:
    """Looks up pictures for one text or card, and notes what was there."""

    def __init__(
        self,
        cards: Cards,
        near: bool,
        held: dict[_Key, Picture | PictureError],
        used: dict[_Key, Picture | PictureError],
        max_bytes: int | None = None,
    ) -> None:
        self.seen: dict[_Key, object] = {}
        self.stamps: dict[Path, Stamp | None] = {}  # of the images in the text
        self._cards = cards
        self._near = near
        self._held = held
        self._used = used
        self._left = max_bytes

    def at(self, key: _Key) -> Picture | PictureError | None:
        """The picture; None while it is drawn, and for a card that is far away."""
        found = self._used.get(key) or self._held.get(key)
        if found is None and self._near:
            if self._left is not None and self._left <= 0:
                return PictureError("too many images in one document")
            kind, *arguments = key
            pictures = self._cards._pictures
            found = (pictures.image if kind == "image" else pictures.formula)(*arguments)
        if isinstance(found, Picture) and self._left is not None and key not in self._used:
            if len(found.png) > self._left:
                self._left = 0  # the rest are left out too
                return PictureError("too many images in one document")
            self._left -= len(found.png)
        if isinstance(found, Picture):
            self._cards._sizes[key[1]] = ImageSize(found.width, found.height)
            if not self._near:
                found = None
        if found is not None:
            self._used[key] = found
        self.seen[key] = found
        return found

    def size(self, key: _Key) -> ImageSize | None:
        return self._cards._size(key)


# Pictures


def _image(
    look: _Look, key: _Key, settings: _Settings, pane_rows: int, name: str, room: int
) -> Plot | list[Row]:
    """The image at row and column 0, or the rows to show instead."""
    before = f"{name}: " if name else ""
    if settings.cell is None:
        return _note(f"[{before}this terminal cannot show images]", room)
    found = look.at(key)
    if isinstance(found, PictureError):
        return _note(f"[{before}{found.reason}]", room)
    pixels = ImageSize(found.width, found.height) if found else look.size(key)
    if pixels is None:
        return _note("drawing…", room)
    own = int(pixels.width / settings.cell.width * _ENLARGED)
    size = fit_image(pixels, room, pane_rows, settings.cell, enlarge_to=own)
    return Plot(found.png, 0, 0, size) if found else _held_place(size, room)


def _formula(
    look: _Look, formula: Formula, settings: _Settings, pane_rows: int, room: int
) -> Plot | list[Row]:
    source = wrap(Text(clean(formula.source).strip(), _SOURCE), room)
    if settings.cell is None:
        return source
    height = max(1, round(settings.cell.height * _FORMULA_FONT))
    key = ("formula", formula.source, settings.colour, height, tuple(settings.cell))
    found = look.at(key)
    if isinstance(found, PictureError):
        return source
    pixels = ImageSize(found.width, found.height) if found else look.size(key)
    if pixels is None:
        return _note("drawing…", room)
    size = _formula_size(pixels, room, max(1, int(pane_rows * MAX_PLOT_HEIGHT)), settings.cell)
    return Plot(found.png, 0, 0, size) if found else _held_place(size, room)


def _formula_size(pixels: ImageSize, room: int, max_rows: int, cell: CellSize) -> Size:
    """The formula's own size, to the nearest whole row; smaller if there is no room.

    A picture fills whole cells, so the columns follow from the rows to keep its shape.
    """
    rows = min(max_rows, max(1, round(pixels.height / cell.height)))
    columns = max(1, round(rows * cell.height * pixels.width / pixels.height / cell.width))
    if columns > room:
        rows = max(1, round(room * cell.width * pixels.height / pixels.width / cell.height))
    return Size(min(columns, room), min(rows, max_rows))


def _held_place(size: Size, room: int) -> list[Row]:
    return [*_note("drawing…", room), *([] for _ in range(size.rows - 1))]


def _png_size(path: Path) -> ImageSize | None:
    try:
        return png_size(_read_file(path, 24))
    except (OSError, ValueError):
        return None


# Rows


def _note(text: str, width: int) -> list[Row]:
    return cut_row(Text.styled(one_line(text), DIM), width)


def _said(text: str, width: int, *, plain: bool = False) -> _Laid:
    return _Laid(_note(text if plain else f"[{text}]", width), [], False, False, [])


def _beside(left: Row, column: int, rows: list[Row]) -> list[Row]:
    """Put what is left of a picture, such as the bar of a quote or a bullet, beside its rows."""
    if not left:
        return rows
    is_quote = any("▌" in segment.text for segment in left)
    rest = left if is_quote else [Segment(" " * column)]
    return [[*(rest if i else left), *row] for i, row in enumerate(rows)]


def _title(card: Card, width: int) -> Row:
    """The file's name, with its folder if there is room, and the time."""
    when = datetime.fromtimestamp(card.time)
    is_today = when.date() == datetime.now().date()
    shown = when.strftime("%H:%M" if is_today else "%Y-%m-%d %H:%M")
    if card.file is not None:
        names = str(card.file), card.file.name
    elif card.count is not None:
        names = (f"{card.count:,} file{'s' if card.count > 1 else ''} changed",)
    else:
        names = ("note",)
    return _title_row(names, shown, width)


@lru_cache(maxsize=1024)
def _title_row(names: tuple[str, ...], when: str, width: int) -> Row:
    room = width - cell_len(f" · {when}")
    fitting = [name for name in map(one_line, names) if cell_len(name) <= room]
    name = Text.styled(fitting[0] if fitting else one_line(names[-1]), DIM)
    if room > 0:
        name.truncate(room, overflow="ellipsis")
        name.append(f" · {when}", DIM)
    return cut_row(name, width)[0]


# Reading


class _Job(NamedTuple):
    key: tuple[object, ...]  # the card's id, its stamp and the width
    width: int
    note: str | None = None
    path: Path | None = None


def _is_current(text: _Text | None, job: _Job) -> bool:
    return text is not None and text.key == job.key


class _Reader:
    """Reads and formats texts one at a time on a daemon thread, which quitting abandons."""

    def __init__(self) -> None:
        self._changed = threading.Condition()  # guards everything below
        self._jobs: list[_Job] = []  # the next one first
        self._asked: set[tuple[object, ...]] = set()  # by the last call of `read`
        self._ready: list[_Text] = []
        self._current: tuple[object, ...] | None = None
        self._closed = False
        self._thread: threading.Thread | None = None

    def read(self, jobs: list[_Job]) -> list[_Text]:
        """Take the texts that are ready. Only these jobs are done, and kept, from now on.

        New ones get a moment, but a page is never held up twice for the same text.
        """
        with self._changed:
            keys = {job.key for job in jobs}
            self._ready = [text for text in self._ready if text.key in keys]
            ready = {text.key for text in self._ready}
            self._jobs = [j for j in jobs if j.key not in ready and j.key != self._current]
            is_new = not keys <= self._asked
            self._asked = keys
            if jobs and self._thread is None:
                self._thread = threading.Thread(target=self._work, name="cards", daemon=True)
                self._thread.start()
            self._changed.notify_all()
            if is_new:
                self._changed.wait_for(lambda: self._is_idle or self._closed, _WAIT_SECONDS)
            texts, self._ready = self._ready, []
            return texts

    @property
    def _is_idle(self) -> bool:
        return not self._jobs and self._current is None

    def poll(self) -> bool:
        """Whether there are texts to take."""
        with self._changed:
            return bool(self._ready)

    def close(self) -> None:
        with self._changed:
            self._closed = True
            self._jobs = []
            self._changed.notify_all()

    def _work(self) -> None:
        while True:
            with self._changed:
                self._changed.wait_for(lambda: self._jobs or self._closed)
                if self._closed:
                    return
                job = self._jobs.pop(0)
                self._current = job.key
            try:
                text = _format(job)
            except Exception:  # whatever a library raises on bad input
                text = _Text(job.key, problem="the text cannot be shown")
            with self._changed:
                self._current = None
                if job.key in self._asked:
                    self._ready.append(text)
                self._changed.notify_all()


def _format(job: _Job) -> _Text:
    source = job.note
    if source is None:
        try:
            data = _read_file(job.path, _MAX_DOCUMENT + 1)
        except OSError as e:
            return _Text(job.key, problem=(e.strerror or "the file cannot be read").lower())
        if len(data) > _MAX_DOCUMENT:
            return _Text(job.key, problem=f"larger than {_MAX_DOCUMENT // 1_000_000} MB")
        source = data.decode("utf-8-sig", errors="replace")
    source = _RESERVED.sub("", clean(source))
    if not source.strip():
        return _Text(job.key, problem="empty")
    pieces, found = [], []
    for piece in split(source):
        if isinstance(piece, Formula):
            pieces.append(f"\n\n\ufdd0{len(found)}\ufdd1\n\n")
            found.append(piece)
        else:
            pieces.append(piece)
    marks = _Marks(found)
    rows, places, letters = [], [], []
    count = 0
    for row in markdown_rows("".join(pieces), job.width, marks.set, source):
        if (at := picture_at(row)) is not None:
            left = row[: at[0]]
            places.append(_Place(len(rows), left, marks.found[at[1]]))
            row = left
        elif not rows and not "".join(segment.text for segment in row).strip():
            continue  # rich begins a list with a blank row
        rows.append(row)
        letters.append(count)
        count += sum(map(str.isalnum, "".join(segment.text for segment in row)))
    width = max(map(Segment.get_line_length, rows), default=0)
    return _Text(job.key, source, tuple(rows), tuple(places), width, tuple(letters))


class _Marks:
    """Puts a "picture" token where a formula was, and below each paragraph with images."""

    def __init__(self, formulas: list[Formula]) -> None:
        self.found: list[Formula | _Image] = list(formulas)

    def set(self, tokens: list[Token]) -> list[Token]:
        marked: list[Token] = []
        waiting: list[Token] = []
        in_table = False
        for i, token in enumerate(tokens):
            if token.type in ("table_open", "table_close"):
                in_table = token.type == "table_open"
            if token.type == "inline":
                if tokens[i - 1].type == "paragraph_open" and (
                    place := _PLACE.fullmatch(token.content.strip())
                ):
                    marked.pop()
                    marked.append(self._mark(int(place[1])))
                    continue
                token.children = [self._inline(t, waiting) for t in token.children or []]
            elif token.type == "paragraph_close" and marked and marked[-1].type == "picture":
                continue  # of the formula
            token.content = self._restore(token.content)
            marked.append(token)
            if waiting and token.type.endswith("_close") and not in_table:
                marked += waiting
                waiting.clear()
        return marked

    def _inline(self, token: Token, waiting: list[Token]) -> Token:
        if token.type != "image":
            token.content = self._restore(token.content)
            return token
        address = str(token.attrs.get("src", ""))
        alt = self._restore("".join(child.content for child in token.children or []))
        if address.lower().startswith("data:"):
            text = f"{alt or 'image'} (inside the document, not shown)"
        elif _ADDRESS.match(address):
            text = f"{alt} ({address})" if alt else address
        else:
            text = alt or os.path.basename(unquote(address)) or "image"
            waiting.append(self._mark(len(self.found)))
            self.found.append(_Image(address))
        return Token("text", "", 0, content=text)

    def _mark(self, number: int) -> Token:
        return Token("picture", "", 0, meta={"picture": number})

    def _restore(self, text: str) -> str:
        """Put back formulas that turned out to be inside something else, such as code."""
        return _PLACE.sub(lambda place: self.found[int(place[1])].source, text)


def _is_document(path: Path) -> bool:
    return path.suffix.lower() in _DOCUMENTS


def _read_file(path: Path, size: int) -> bytes:
    """Read the start of a regular file. A named pipe must not hold up anything.

    A link is not followed: the path was checked, and must not lead to another file since.
    """
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with open(fd, "rb") as file:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(0, "not a regular file")
        return file.read(size)
