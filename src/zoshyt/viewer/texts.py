"""Lay out texts with images, formulas and diagrams in them: notes, documents and Markdown cells.

Texts are untrusted. Pictures are drawn elsewhere: until one is there, its place is held.
"""

import os
import re
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple
from urllib.parse import unquote

from markdown_it.token import Token
from rich.cells import cell_len
from rich.segment import Segment
from rich.style import Style
from rich.text import Text

from zoshyt.feed import Stamp
from zoshyt.formula import Formula, split
from zoshyt.pictures import Picture, PictureError, Pictures
from zoshyt.viewer import external
from zoshyt.viewer.layout import MAX_PLOT_HEIGHT, CellSize, ImageSize, Size, fit_image
from zoshyt.viewer.render import (
    DIM,
    External,
    Full,
    Plot,
    Row,
    clean,
    cut_row,
    external_row,
    markdown_rows,
    more_row,
    one_line,
    picture_at,
    wrap,
)

# Pictures in a shortened text are lower than others, so that one cannot take all of its rows. Only
# a diagram may take all that are left: a long one cannot be read at this height.
_PICTURE_ROWS = 15
# How much larger than its own size an image is shown. Plots for a sharp screen need some of it.
_ENLARGED = 1.5
# The size of the letters in a formula, as a part of the height of a row.
_FORMULA_FONT = 0.9
# A diagram for the image viewer: its colours, whatever those of the terminal are, and the size
# of its letters in pixels.
_EXTERNAL_DIAGRAM = "#222222", "#ffffff", 16
_MAX_SIZES = 5000
# An opened text and a cell have all their pictures at once; after this many bytes, the rest are
# left out.
MAX_OPENED = 64_000_000
# How the reasons begin that are not about a mistake in the diagram.
_LIMITS = ("the diagram is too ", "it takes too long", "too many images", "cannot start the helper")

# Stands for a formula while the text around it is formatted. No text has these characters:
# Unicode reserves them for use inside a program, and they are removed from what is read.
_PLACE = re.compile("\ufdd0(\\d+)\ufdd1")
_RESERVED = re.compile("[\ufdd0\ufdd1]")
_ADDRESS = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:|//")
_SOURCE = Style(color="cyan")

# What `Pictures` is asked for: the name of the method, "image", "formula" or "diagram", and its
# arguments. The first of them, a path or a source, also stands for the picture's size.
type Key = tuple[object, ...]
type Found = Picture | PictureError


class Image(NamedTuple):
    """An image in a text: its address there."""

    address: str


class Diagram(NamedTuple):
    """A Mermaid diagram in a text."""

    source: str


class Place(NamedTuple):
    """Where a picture belongs in a text. The row there has only what is left of the picture."""

    row: int
    left: Row
    what: Formula | Image | Diagram
    code: list[Row]  # whole rows to show for a diagram that is not drawn; else empty


@dataclass(frozen=True, eq=False)
class Formatted:
    """A formatted note or document, or the `problem` with it."""

    key: tuple[object, ...]  # what it was made from
    source: str = ""
    rows: tuple[Row, ...] = ()
    places: tuple[Place, ...] = ()
    width: int = 0  # of the widest row
    letters: tuple[int, ...] = ()  # how many come before each row
    problem: str = ""


class Spot(NamedTuple):
    """A place in an opened text, which can be found again at another width."""

    letters: int  # before it
    picture: int | None  # its number, if this is a place in a picture
    offset: int  # rows from the picture's first row, or from the first row after the letters


def spot_on(text: Formatted, places: list[range], row: int) -> Spot | None:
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


def row_of(text: Formatted, places: list[range], spot: Spot) -> int:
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


class Frame(NamedTuple):
    """What a text is laid out for. The colours are the terminal's, such as `#dddddd`."""

    width: int  # without the number column
    gutter: int  # the width of that column
    pane_rows: int
    cell: CellSize | None
    colour: str  # of its text
    background: str


class Laid(NamedTuple):
    """Rows with pictures in place, counted from the first of these rows and column 0."""

    rows: list[Row]
    plots: list[Plot]
    shortened: bool
    has_image: bool
    places: list[range]  # the rows of each picture, or of what is shown instead
    has_diagram: bool = False  # also one that is not drawn
    external: tuple[tuple[range, External], ...] = ()  # the rows of pictures to open elsewhere


class Sizes:
    """The sizes of pictures that are not there now, as far as they are known."""

    def __init__(self, measure: Callable[[object], ImageSize | None] = lambda _: None) -> None:
        """`measure` may find the size of an image that was never there, by its path."""
        self._measure = measure
        self._sizes: dict[object, ImageSize | None] = {}  # by path or formula

    def get(self, key: Key) -> ImageSize | None:
        """A new version of a plot mostly has the size of the last one."""
        name = key[1]
        if name not in self._sizes:
            if len(self._sizes) >= _MAX_SIZES:
                self._sizes.clear()
            self._sizes[name] = self._measure(name)
        return self._sizes[name]

    def set(self, key: Key, size: ImageSize) -> None:
        self._sizes[key[1]] = size


def ask(pictures: Pictures, key: Key) -> Found | None:
    kind, *arguments = key
    return getattr(pictures, kind)(*arguments)


class Look:
    """Looks up pictures for one text or card, and notes what was there."""

    def __init__(
        self,
        pictures: Pictures,
        sizes: Sizes,
        near: bool,
        held: dict[Key, Found],
        used: dict[Key, Found],
        max_bytes: int | None = None,
    ) -> None:
        self.seen: dict[Key, object] = {}
        self.stamps: dict[Path, Stamp | None] = {}  # of the images in the text
        self._pictures = pictures
        self._sizes = sizes
        self._near = near
        self._held = held
        self._used = used
        self._left = max_bytes

    def at(self, key: Key) -> Found | None:
        """The picture; None while it is drawn, and for a card that is far away."""
        found = self._used.get(key) or self._held.get(key)
        if found is None and self._near:
            if self._left is not None and self._left <= 0:
                return PictureError("too many images in one document")
            found = ask(self._pictures, key)
        if isinstance(found, Picture) and self._left is not None and key not in self._used:
            if len(found.png) > self._left:
                self._left = 0  # the rest are left out too
                return PictureError("too many images in one document")
            self._left -= len(found.png)
        if isinstance(found, Picture):
            self._sizes.set(key, _own_size(key, found))
            if not self._near:
                found = None
        if found is not None:
            self._used[key] = found
        self.seen[key] = found
        return found

    def size(self, key: Key) -> ImageSize | None:
        return self._sizes.get(key)


def lay_out(
    text: Formatted,
    frame: Frame,
    look: Look,
    image_in: Callable[[Image, int, int], Plot | External | list[Row]] | None = None,
    limit: int | None = None,
    *,
    opened: bool = False,
    by_click: bool = False,
) -> Laid:
    """Put the pictures of a text in place. With a limit, leave out the rows after it.

    In an `opened` text, a small diagram fills the pane, and a long one has its own size.
    `by_click` says that `z` opens or closes the text itself, and not a picture in it.

    `image_in` returns an image of the text at row and column 0, or the rows to show instead, for
    a pane of so many rows and a room of so many columns. A text without images needs none.
    """
    rows: list[Row] = []
    plots: list[Plot] = []
    places: list[range] = []
    outside: list[tuple[range, External]] = []
    images = at = 0
    has_diagram = any(isinstance(place.what, Diagram) for place in text.places)
    pane_rows = frame.pane_rows
    if limit is not None:
        pane_rows = min(pane_rows, int(_PICTURE_ROWS / MAX_PLOT_HEIGHT))
    for row, left, what, code in text.places:
        rows += text.rows[at:row]
        at = row
        if limit is not None and len(rows) > limit:
            break
        column = sum(cell_len(segment.text) for segment in left)
        room = max(1, frame.width - column)
        if isinstance(what, Formula):
            shown = _formula(look, what, frame, pane_rows, room)
        elif isinstance(what, Diagram):
            if opened:
                room += frame.gutter  # which an opened text does not have
            max_rows = max(1, int(pane_rows * MAX_PLOT_HEIGHT))
            if limit is not None:  # the rows that are left, without the last line
                own = int(frame.pane_rows * MAX_PLOT_HEIGHT)
                max_rows = max(max_rows, min(own, limit - 1 - len(rows)))
            shown = _diagram(look, what, frame, max_rows, room, opened)
        else:
            shown = image_in(what, pane_rows, room)
        start = len(rows)
        if isinstance(shown, PictureError):
            rows += code
            if shown.reason:
                why = note(f"[{shown.reason}]", max(1, frame.width - column))
                rows += _beside(left, column, [[], *why])[-len(why) :]
        elif isinstance(shown, External):
            rows += code
            line = external_row(shown, room, first=not (outside or opened or by_click))
            rows += _beside(left, column, [[], *line])[1:] if code else [[*left, *line[0]]]
            if external.viewer():
                outside.append((range(start, len(rows)), shown))
        else:
            if isinstance(shown, Plot):
                images += not isinstance(what, Formula)
                plots.append(shown._replace(row=start, column=column))
                shown = [[] for _ in range(shown.size.rows)]
            rows += _beside(left, column, shown)
        places.append(range(start, len(rows)))
        at = row + 1
    rows += text.rows[at:]
    if limit is None or len(rows) <= limit:
        return Laid(rows, plots, False, images > 0, places, has_diagram, tuple(outside))
    if outside and not by_click:
        return lay_out(text, frame, look, image_in, limit, by_click=True)
    cut = limit - 1
    for plot in plots:
        if plot.row < cut < plot.row + plot.size.rows:
            cut = plot.row
    kept = [plot for plot in plots if plot.row < cut]
    code_rows = sum(max(0, len(place.code) - 1) for place in text.places[len(places) :])
    more = more_row(len(rows) - cut + code_rows, "line", frame.width)
    whole = tuple(found for found in outside if found[0].stop <= cut)
    return Laid(rows[:cut] + more, kept, True, images > 0, places, has_diagram, whole)


# Pictures


def picture(
    look: Look, key: Key, frame: Frame, pane_rows: int, name: str, room: int
) -> Plot | External | list[Row]:
    """The image at row and column 0, or what to show instead."""
    before = f"{name}: " if name else ""
    if frame.cell is None:
        return External(name or "image", key)
    found = look.at(key)
    if isinstance(found, PictureError):
        return note(f"[{before}{found.reason}]", room)
    pixels = ImageSize(found.width, found.height) if found else look.size(key)
    if pixels is None:
        return note("drawing…", room)
    own = int(pixels.width / frame.cell.width * _ENLARGED)
    size = fit_image(pixels, room, pane_rows, frame.cell, enlarge_to=own)
    return Plot(found.png, 0, 0, size) if found else _held_place(size, room)


def _formula(
    look: Look, formula: Formula, frame: Frame, pane_rows: int, room: int
) -> Plot | list[Row]:
    source = wrap(Text(clean(formula.source).strip(), _SOURCE), room)
    if frame.cell is None:
        return source
    height = max(1, round(frame.cell.height * _FORMULA_FONT))
    key = ("formula", formula.source, frame.colour, height, tuple(frame.cell))
    found = look.at(key)
    if isinstance(found, PictureError):
        return source
    pixels = ImageSize(found.width, found.height) if found else look.size(key)
    if pixels is None:
        return note("drawing…", room)
    size = _formula_size(pixels, room, max(1, int(pane_rows * MAX_PLOT_HEIGHT)), frame.cell)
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


def _diagram(
    look: Look, diagram: Diagram, frame: Frame, max_rows: int, room: int, opened: bool
) -> Plot | External | list[Row] | PictureError:
    """The diagram, or an error if its code is to be shown, with the reason if it is broken."""
    if frame.cell is None:
        return external_diagram(diagram.source) if external.viewer() else PictureError("")
    height = max(1, round(frame.cell.height * _FORMULA_FONT))
    key = ("diagram", diagram.source, frame.colour, frame.background, height)
    found = look.at(key)
    if isinstance(found, PictureError):
        return PictureError("") if found.reason.startswith(_LIMITS) else found
    own = _own_size(key, found) if found else look.size(key)
    if own is None:
        return note("drawing…", room)
    size = fit_image(own, room, max_rows, frame.cell, max_height=1.0, enlarge_to=0)
    if opened:
        whole = fit_image(own, room, frame.pane_rows, frame.cell, max_height=1.0)
        long = fit_image(own, room, frame.pane_rows, frame.cell, max_height=None, enlarge_to=0)
        size = max(whole, long)
    return Plot(found.png, 0, 0, size) if found else _held_place(size, room)


def external_diagram(source: str) -> External:
    return External("diagram", ("diagram", source, *_EXTERNAL_DIAGRAM, True))


def _own_size(key: Key, found: Picture) -> ImageSize:
    """The size to lay a picture out for: a diagram has more pixels than that, to be sharp."""
    scale = found.scale if key[0] == "diagram" else 1
    return ImageSize(max(1, round(found.width / scale)), max(1, round(found.height / scale)))


def _held_place(size: Size, room: int) -> list[Row]:
    return [*note("drawing…", room), *([] for _ in range(size.rows - 1))]


def note(text: str, width: int) -> list[Row]:
    return cut_row(Text.styled(one_line(text), DIM), width)


def _beside(left: Row, column: int, rows: list[Row]) -> list[Row]:
    """Put what is left of a picture, such as the bar of a quote or a bullet, beside its rows."""
    if not left:
        return rows
    is_quote = any("▌" in segment.text for segment in left)
    rest = left if is_quote else [Segment(" " * column)]
    return [[*(rest if i else left), *row] for i, row in enumerate(rows)]


# Formatting


def diagram_text(source: str) -> str:
    """Return a Markdown text that has only this diagram."""
    source = clean(source)
    if not source.strip():
        return ""
    longest = max(map(len, re.findall("`+", source)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}mermaid\n{source.removesuffix('\n')}\n{fence}"


def format_text(
    key: tuple[object, ...], source: str, width: int, *, images: bool = True
) -> Formatted:
    """Format Markdown, and find its formulas, images and diagrams. The key is for the caller.

    Without `images`, those are only named, as in any other Markdown of a notebook.
    """
    source = _RESERVED.sub("", clean(source))
    if not source.strip():
        return Formatted(key, problem="empty")
    pieces, found = [], []
    for piece in split(source):
        if isinstance(piece, Formula):
            pieces.append(f"\n\n\ufdd0{len(found)}\ufdd1\n\n")
            found.append(piece)
        else:
            pieces.append(piece)
    marks = _Marks(found, images)
    rows, places, letters = [], [], []
    codes: dict[int, list[Row]] = {}  # of diagrams, by their number
    count = 0
    for row in markdown_rows("".join(pieces), width, marks.set, source):
        if not rows and not "".join(segment.text for segment in row).strip():
            continue  # rich begins a list with a blank row
        if (at := picture_at(row)) is not None:
            index, number = at
            if number in codes:
                codes[number].append(row)
                continue
            what = marks.found[number]
            code = codes[number] = [row] if isinstance(what, Diagram) else []
            row = row[:index]
            places.append(Place(len(rows), row, what, code))
        rows.append(row)
        letters.append(count)
        count += sum(map(str.isalnum, "".join(segment.text for segment in row)))
    shown = [*rows, *(row for code in codes.values() for row in code)]
    width = max(map(Segment.get_line_length, shown), default=0)
    return Formatted(key, source, tuple(rows), tuple(places), width, tuple(letters))


class _Marks:
    """Puts a "picture" token where a formula or diagram was, and below paragraphs with images."""

    def __init__(self, formulas: list[Formula], images: bool) -> None:
        self._images = images
        self.found: list[Formula | Image | Diagram] = list(formulas)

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
            if _is_diagram(token):
                code = token
                token = self._mark(len(self.found))
                token.content, token.info = code.content, code.info
                self.found.append(Diagram(code.content))
            marked.append(token)
            if waiting and token.type.endswith("_close") and not in_table:
                marked += waiting
                waiting.clear()
        return marked

    def _inline(self, token: Token, waiting: list[Token]) -> Token:
        if token.type != "image" or not self._images:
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
            self.found.append(Image(address))
        return Token("text", "", 0, content=text)

    def _mark(self, number: int) -> Token:
        return Token("picture", "", 0, meta={"picture": number})

    def _restore(self, text: str) -> str:
        """Put back formulas that turned out to be inside something else, such as code."""
        return _PLACE.sub(lambda place: self.found[int(place[1])].source, text)


def _is_diagram(token: Token) -> bool:
    """Whether this is a code block that says `mermaid` first, and is not empty."""
    if token.type != "fence" or not token.content.strip():
        return False
    return token.info.lower().split()[:1] == ["mermaid"]


# Notebooks


class _Cell(NamedTuple):
    """A cached Markdown cell, and what it was made from."""

    made_from: tuple[object, ...]
    text: Formatted | None  # None if it has no formulas and no diagrams
    laid: Laid | None
    seen: dict[Key, object]  # each picture that was looked up, and what was there


class Formulas:
    """Lays out Markdown cells with formulas or diagrams, reusing those that did not change."""

    def __init__(self, pictures: Pictures) -> None:
        self._pictures = pictures
        self._sizes = Sizes()
        self._cells: dict[str, _Cell] = {}
        # Kept here because `Pictures` forgets: asking again for ever would never end.
        self._held: dict[Key, Found] = {}
        self._opened: dict[Key, Found] = {}  # of the opened cell
        self._places: tuple[Formatted, list[range]] | None = None  # of the opened cell

    def lay_out(
        self,
        cells: Mapping[str, str],
        width: int,
        pane_rows: int,
        cell: CellSize | None,
        colour: str,
        near: Collection[str] | None = None,
        background: str = "#000000",
    ) -> dict[str, Laid]:
        """Lay out those of a notebook's Markdown cells, given as id and source, that need it.

        A cell that did not change gives the same object again. Only the pictures of cells whose
        ids are in `near` are drawn, or all without it. `cell` and the colours are as in `Frame`.
        """
        frame = Frame(width, 0, pane_rows, cell, colour, background)
        held, self._held = self._held, {}
        self._cells = {
            name: self._cell(
                self._cells.get(name), source, frame, near is None or name in near, held
            )
            for name, source in cells.items()
        }
        return {name: done.laid for name, done in self._cells.items() if done.laid}

    def full(self, cell_id: str, columns: int) -> Full:
        """Lay out an opened cell for a pane of so many columns, as it was given last."""
        done = self._cells.get(cell_id)
        if done is None or done.text is None:
            return Full([], [], 0, 0, 0)
        frame = done.made_from[1]
        frame = frame._replace(gutter=columns - frame.width)
        held, self._opened = {**self._held, **self._opened}, {}
        look = Look(self._pictures, self._sizes, True, held, self._opened, MAX_OPENED)
        laid = lay_out(done.text, frame, look, opened=True)
        self._places = done.text, laid.places
        size = done.text.width, 0, len(laid.rows)
        return Full([], laid.rows, *size, laid.plots, laid.external)

    def spot(self, row: int) -> Spot | None:
        """What is on this row of the cell that `full` returned last."""
        return spot_on(*self._places, row) if self._places else None

    def row_of(self, spot: Spot) -> int:
        """Where that is in the cell that `full` returned last."""
        return row_of(*self._places, spot) if self._places else 0

    @property
    def cells(self) -> set[str]:
        """The cells with a picture, not only formulas that are written as text."""
        return {name for name, done in self._cells.items() if done.text and done.text.places}

    def spot_in(self, cell_id: str, row: int) -> Spot | None:
        """What was on this row of a cell at the last call of `lay_out`, if it was laid out."""
        done = self._cells.get(cell_id)
        return spot_on(done.text, done.laid.places, row) if done and done.laid else None

    def row_in(self, cell_id: str, spot: Spot) -> int | None:
        """The row of the cell where that is now."""
        done = self._cells.get(cell_id)
        return row_of(done.text, done.laid.places, spot) if done and done.laid else None

    def poll(self) -> bool:
        """Whether a picture was drawn since the last call."""
        return self._pictures.poll()

    def close(self) -> None:
        self._pictures.close()

    def _cell(
        self, done: _Cell | None, source: str, frame: Frame, near: bool, held: dict[Key, Found]
    ) -> _Cell:
        look = Look(self._pictures, self._sizes, near, held, self._held, MAX_OPENED)
        made_from = source, frame, near
        if done and done.made_from == made_from:
            if all(look.at(key) is found for key, found in done.seen.items()):
                return done
            look.seen.clear()
        key = source, frame.width
        if done and done.made_from[0] == source and done.made_from[1].width == frame.width:
            text = done.text
        else:
            text = _formatted(key, source)
        laid = lay_out(text, frame, look) if text else None
        return _Cell(made_from, text, laid, look.seen)


def _formatted(key: tuple[str, int], source: str) -> Formatted | None:
    """Format a cell, or return None if it has no formulas and no diagrams."""
    has_formulas = _changes(source)
    if not has_formulas and "mermaid" not in source.lower():
        return None
    text = format_text(key, source, key[1], images=False)
    has_diagram = any(isinstance(place.what, Diagram) for place in text.places)
    return text if has_formulas or has_diagram else None


def _changes(source: str) -> bool:
    """Whether a text has formulas: `split` leaves any other as it is, without empty lines."""
    if "$" not in source and "\\" not in source:
        return False  # most cells, and this is much faster
    source = clean(source)
    return bool(source.strip()) and split(source) != [source.strip("\n")]
