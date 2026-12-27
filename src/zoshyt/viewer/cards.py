"""Turn the cards of a feed into a page for `Pane`, and an opened document into a `Full`.

Files and notes are untrusted. Reading and formatting text happens on a thread of its own, and
pictures are drawn elsewhere, so a page may have gaps: `Cards.poll` tells when to make it again.
"""

import os
import re
import stat
import sys
import threading
from collections.abc import Collection, Iterable
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple
from urllib.parse import unquote

from rich.cells import cell_len, split_text
from rich.segment import Segment
from rich.style import Style
from rich.text import Text

from zoshyt import feed, files
from zoshyt.feed import Card, Run, Stamp
from zoshyt.pictures import PictureError, Pictures
from zoshyt.viewer import external
from zoshyt.viewer.kitty import png_size
from zoshyt.viewer.layout import CellSize, ImageSize
from zoshyt.viewer.render import (
    DIM,
    External,
    Full,
    Output,
    Page,
    Plot,
    Row,
    cut_row,
    external_row,
    one_line,
    open_full,
    terminal_text,
)
from zoshyt.viewer.texts import (
    MAX_OPENED,
    Diagram,
    Formatted,
    Found,
    Frame,
    Image,
    Key,
    Laid,
    Look,
    Place,
    Sizes,
    Spot,
    diagram_text,
    external_diagram,
    format_text,
    lay_out,
    note,
    picture,
    row_of,
    spot_on,
)

_DIAGRAMS = (".mmd", ".mermaid")
_DOCUMENTS = (".md", ".markdown", *_DIAGRAMS)
_MAX_DOCUMENT = 2_000_000  # bytes
# Longer texts are shortened to this many rows, pictures and the last line included.
_DOCUMENT_ROWS = 30
_NOTE_ROWS = 60
# How long a page may wait for new texts, so that short ones appear at once.
_WAIT_SECONDS = 0.1
# How the reason starts if it is about every picture.
NO_HELPER = "cannot start the helper"
# Below this text width, the number column costs more than it helps, as in a notebook.
_MIN_TEXT_WIDTH = 10

_PASSED, _FAILED, _INTERRUPTED = Style(color="green"), Style(color="red"), Style(color="yellow")

_END = Spot(sys.maxsize, None, 0)  # below everything


class _Done(NamedTuple):
    """A cached card without its number, and what it was made from."""

    made_from: tuple[object, ...]
    text: Formatted | None
    laid: Laid | None  # what is below the title
    seen: dict[Key, object]  # each picture that was looked up, and what was there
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
        # By card, also outdated ones until the new one is there.
        self._texts: dict[str, Formatted] = {}
        self._cards: dict[str, Card] = {}
        self._done: dict[str, _Done] = {}
        self._settings = Frame(1, 0, 1, None, "", "")
        # Kept here because `Pictures` forgets: asking again for ever would never end.
        self._held: dict[Key, Found] = {}  # of the page
        self._opened: dict[Key, Found] = {}  # of the opened document
        self._places: tuple[Formatted, list[range]] | None = None  # of the opened document
        self.only_drawn = False  # whether the last `poll` found new pictures and nothing else
        self._wanted: list[_Job] = []  # the texts of the page, the most urgent first
        self._run: str | None = None  # the card whose output is opened,
        self._output: Formatted | None = None  # and that output, or the one before it
        self._sizes = Sizes(_measure)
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
        *,
        background: str = "#000000",
    ) -> Page:
        """Lay out cards for a pane `width` columns wide, the number column included.

        `cell` is None if the terminal cannot show images; `colour` is for formulas and
        diagrams, such as `#dddddd`, and `background` is the terminal's. Only the cards whose ids
        are in `near` get their pictures, or all without it.
        """
        cards = list(cards)
        width = max(1, width)
        gutter = max(3, len(str(len(cards)))) + 1
        if width < gutter + _MIN_TEXT_WIDTH:
            gutter = 0
        settings = Frame(width - gutter, gutter, pane_rows, cell, colour, background)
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
        """Lay out an opened document or note, as wide as on the last page and never shortened.

        The output of a run is laid out in the background; until then this is the one before it.
        """
        text, card = self._texts.get(output.cell_id), self._cards.get(output.cell_id)
        if card is not None and card.run is not None:
            return self._full_output(card)
        if text is None or card is None:
            return Full([], [], 0, 0, 0)
        held, self._opened = {**self._held, **self._opened}, {}
        look = Look(self._pictures, self._sizes, True, held, self._opened, MAX_OPENED)
        laid = self._lay(text, card, self._settings, look, None)
        self._stamps |= look.stamps
        self._places = text, laid.places
        return Full([], laid.rows, text.width, 0, len(laid.rows), laid.plots, laid.external)

    def _full_output(self, card: Card) -> Full:
        self._places = None
        if self._run != card.id:
            self._run, self._output = card.id, None
        self._fetch()
        text, width = self._output, self._settings.width + self._settings.gutter
        if text is None or text.problem:
            rows = note(f"[{text.problem}]" if text else "reading…", width)
            return Full([], rows, width, 0, len(rows))
        return Full([], list(text.rows), text.width, 0, len(text.rows))

    @property
    def is_reading(self) -> bool:
        """Whether an opened output is not there yet."""
        return self._run is not None and self._output is None

    def close_output(self) -> None:
        """Let go of the opened output, which can be large."""
        self._run = self._output = None

    def spot(self, row: int) -> Spot | None:
        """What is on this row of the document that `full` returned last."""
        return spot_on(*self._places, row) if self._places else None

    def row_of(self, spot: Spot) -> int:
        """Where that is in the document that `full` returned last."""
        return row_of(*self._places, spot) if self._places else 0

    def spot_in(self, card_id: str, row: int) -> Spot | None:
        """What is on this row of a card on the last page; None for a title or an image."""
        done = self._done.get(card_id)
        if done is None or done.text is None or done.laid is None or row < 1:
            return None
        if done.laid.shortened and row >= len(done.laid.rows):
            return _END
        return spot_on(done.text, done.laid.places, row - 1)

    def row_in(self, card_id: str, spot: Spot) -> int | None:
        """Where that is in the card on the last page; its last row if it is left out there."""
        done = self._done.get(card_id)
        if done is None or done.text is None or done.laid is None:
            return None
        return min(1 + row_of(done.text, done.laid.places, spot), len(done.laid.rows))

    def poll(self) -> bool:
        """Whether the page or the opened document may look different if made again."""
        drawn, read = self._pictures.poll(), self._reader.poll()
        changed = (
            read
            or (None in self._real.values() and feed.posted_stamp(self._root) != self._posted)
            or any(files.stamp(p) != old for p, old in self._stamps.items())
        )
        self.only_drawn = drawn and not changed
        return drawn or changed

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
                wanted[card.id] = _Job(key, width, path=path, diagram=_is_diagram(card.file))
        self._texts = {name: text for name, text in self._texts.items() if name in wanted}

        self._wanted = sorted(
            wanted.values(), key=lambda job: near is not None and job.key[0] not in near
        )
        self._fetch()

    def _fetch(self) -> None:
        """Take in what is ready, and ask for what is missing, an opened output first."""
        jobs = [job for job in self._wanted if not _is_current(self._texts.get(job.key[0]), job)]
        opened = self._cards.get(self._run) if self._run else None
        if opened is not None:
            job = _Job((opened.id, "output", opened.time), 0, run=(self._root, opened))
            if not _is_current(self._output, job):
                jobs.insert(0, job)
        for text in self._reader.read(jobs):
            if text.key[1] == "output":
                self._output = text
            else:
                self._texts[text.key[0]] = text

    # Cards

    def _card(self, card: Card, settings: Frame, near: bool, held: dict[Key, Found]) -> _Done:
        path = self._path(card)
        stamp = self._stamps[path] if path else None
        text = self._texts.get(card.id)
        title = _title(card, settings.width)
        real = self._real.get(card.id)
        made_from = (card, title, settings, near, text, stamp is None, real)
        look = Look(self._pictures, self._sizes, near, held, self._held)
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
                openable = laid.shortened or laid.has_image or card.run is not None
                openable |= isinstance(content, External)
                columns = range(gutter, right)
                outputs = [Output(card.id, 0, range(start, len(rows)), columns, content, openable)]
                for number, (part, shown) in enumerate(laid.external, 1):
                    place = range(start + part.start, start + part.stop)
                    outputs.append(Output(card.id, number, place, columns, shown, True))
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
        text: Formatted | None,
        settings: Frame,
        look: Look,
    ) -> tuple[Laid, bytes | str | External | None]:
        """What is below the title, and what it opens as."""
        if card.run is not None:
            # The output is not read before it is opened. What stands for it here only has to
            # be another text for every run of the card.
            rows = _run_rows(card.run, settings.width)
            return Laid(rows, [], False, False, []), repr(card.time)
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
            laid = self._lay(text, card, settings, look, limit)
            if laid.shortened and settings.cell is None and external.viewer():
                match text.places:
                    case [Place(what=Diagram(source))] if card.file and _is_diagram(card.file):
                        return laid, external_diagram(source)  # its code would not help
            return laid, text.source
        # The stamp of the card: one that is newer than that may be half-written.
        key = ("image", real, card.stamp)
        shown = picture(look, key, settings, settings.pane_rows, "", settings.width)
        if isinstance(shown, Plot):
            rows: list[Row] = [[] for _ in range(shown.size.rows)]
            return Laid(rows, [shown], False, True, []), shown.png
        if isinstance(shown, External):
            rows = external_row(shown, settings.width)
            return Laid(rows, [], False, False, []), shown if external.viewer() else None
        return Laid(shown, [], False, False, []), None

    def _lay(
        self, text: Formatted, card: Card, settings: Frame, look: Look, limit: int | None
    ) -> Laid:
        """Lay out a text for the page, or without a limit, for an opened document."""

        def image_in(image: Image, pane_rows: int, room: int) -> Plot | External | list[Row]:
            return self._image_in(image, card, settings, pane_rows, look, room)

        return lay_out(text, settings, look, image_in, limit, opened=limit is None)

    def _image_in(
        self,
        image: Image,
        card: Card,
        settings: Frame,
        pane_rows: int,
        look: Look,
        room: int,
    ) -> Plot | External | list[Row]:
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
                return note(f"[{name}: not in the project]", room)
            stamp = look.stamps[found] = files.stamp(found)
        except (OSError, ValueError, RecursionError):  # a zero byte, or very many links
            stamp = None
        if stamp is None:
            return note(f"[{name}: the file is missing]", room)
        key = ("image", found, stamp)
        return picture(look, key, settings, pane_rows, name, room)


def _measure(path: object) -> ImageSize | None:
    """The size of an image that was not drawn yet: a PNG says it at its start."""
    if not isinstance(path, Path):
        return None
    try:
        return png_size(_read_file(path, 24))
    except (OSError, ValueError):
        return None


# Rows


def _said(text: str, width: int, *, plain: bool = False) -> Laid:
    return Laid(note(text if plain else f"[{text}]", width), [], False, False, [])


def _title(card: Card, width: int) -> Row:
    """The file's name or the command, with the folder, and the time."""
    when = datetime.fromtimestamp(card.time)
    is_today = when.date() == datetime.now().date()
    shown = when.strftime("%H:%M" if is_today else "%Y-%m-%d %H:%M")
    if card.run is not None:
        folder = "" if card.run.folder == "." else _short(Path(card.run.folder))
        return _run_title(card.run.command, folder, shown, width)
    if card.file is not None and card.file.is_absolute():  # outside the project
        names = f"{card.file.name} · {_short(card.file.parent)}", card.file.name
    elif card.file is not None:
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


@lru_cache(maxsize=1024)
def _run_title(command: str, folder: str, when: str, width: int) -> Row:
    """The command and its folder, cut in the middle to make room for the time."""
    command, folder = one_line(command), one_line(folder)
    end = f" · {when}"
    room = width - cell_len(end)
    if folder and room > cell_len(folder) + 3 + cell_len(command):
        end = f" · {folder}{end}"
    elif folder and (part := _cut_middle(folder, room // 3)):
        end = f" · {part}{end}"
    room = width - cell_len(end)
    text = _cut_middle(command, room) + end if room > 0 else command
    return cut_row(Text.styled(text, DIM), width)[0]


def _cut_middle(text: str, width: int) -> str:
    """Leave out the middle of a text that is too wide; nothing is left below 3 columns."""
    if cell_len(text) <= width:
        return text
    if width < 3:
        return ""
    end = (width - 1) // 2
    first, _ = split_text(text, width - 1 - end)
    _, last = split_text(text, cell_len(text) - end)
    return f"{first}…{last}"


def _short(folder: Path) -> str:
    """The folder as text, with `~` for the home folder."""
    for home in _homes(os.path.expanduser("~")):
        if folder.is_relative_to(home):
            return str("~" / folder.relative_to(home))
    return str(folder)


@lru_cache(maxsize=1)
def _homes(home: str) -> tuple[Path, ...]:
    return Path(home), Path(os.path.realpath(home))


def has_failed(run: Run) -> bool:
    return run.code != 0 and not run.interrupted


def _run_rows(run: Run, width: int) -> list[Row]:
    """How the run ended and, if it failed, which tests and the output about the first one."""
    style = _INTERRUPTED if run.interrupted else _FAILED if has_failed(run) else _PASSED
    rows = cut_row(Text.styled(feed.result_line(run), style), width)
    if not has_failed(run):
        return rows
    for name in run.names:
        rows += cut_row(Text(one_line(name)), width)
    if run.more:
        rows += note(f"… {run.more:,} more", width)
    excerpt, _ = terminal_text(run.excerpt, width, cut=True)
    return [*rows, [], *excerpt] if excerpt else rows


# Reading


class _Job(NamedTuple):
    """A text to read and format: a note, a document, or the output of a run."""

    key: tuple[object, ...]  # the card's id, its stamp and the width; or id, "output" and time
    width: int
    note: str | None = None
    path: Path | None = None
    diagram: bool = False  # whether the whole file is one
    run: tuple[Path, Card] | None = None  # the project and the card


def _is_current(text: Formatted | None, job: _Job) -> bool:
    return text is not None and text.key == job.key


class _Reader:
    """Reads and formats texts one at a time on a daemon thread, which quitting abandons."""

    def __init__(self) -> None:
        self._changed = threading.Condition()  # guards everything below
        self._jobs: list[_Job] = []  # the next one first
        self._asked: set[tuple[object, ...]] = set()  # by the last call of `read`
        self._ready: list[Formatted] = []
        self._current: tuple[object, ...] | None = None
        self._closed = False
        self._thread: threading.Thread | None = None

    def read(self, jobs: list[_Job]) -> list[Formatted]:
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
                text = Formatted(job.key, problem="the text cannot be shown")
            with self._changed:
                self._current = None
                if job.key in self._asked:
                    self._ready.append(text)
                self._changed.notify_all()


def _format(job: _Job) -> Formatted:
    if job.run is not None:
        return _format_output(job.key, feed.run_output(*job.run))
    source = job.note
    if source is None:
        try:
            data = _read_file(job.path, _MAX_DOCUMENT + 1)
        except OSError as e:
            return Formatted(job.key, problem=(e.strerror or "the file cannot be read").lower())
        if len(data) > _MAX_DOCUMENT:
            return Formatted(job.key, problem=f"larger than {_MAX_DOCUMENT // 1_000_000} MB")
        source = data.decode("utf-8-sig", errors="replace")
        if job.diagram:
            source = diagram_text(source)
    return format_text(job.key, source, job.width)


def _format_output(key: tuple[object, ...], output: bytes | None) -> Formatted:
    if output is None:
        return Formatted(key, problem="the output is no longer kept")
    full = open_full(output.decode(errors="replace"))
    if not full.body:
        return Formatted(key, problem="empty")
    return Formatted(key, rows=tuple(full.body), width=full.width)


def _is_diagram(path: Path) -> bool:
    return path.suffix.lower() in _DIAGRAMS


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
