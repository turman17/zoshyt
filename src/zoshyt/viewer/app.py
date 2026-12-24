"""The notebook pane: what is on screen, and the loop that keeps it up to date.

`View` holds all state and never touches the terminal. `open` reads keys, signals and the file,
and writes a frame only when the view changed.
"""

import os
import re
import select
import signal
import sys
import termios
import time
import tty
from bisect import bisect_right
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from types import FrameType
from typing import NamedTuple

from nbformat import NotebookNode
from rich.segment import Segment
from rich.style import Style
from rich.text import Text

from zoshyt import store
from zoshyt.viewer.kitty import Images, detect_cell_size, png_size
from zoshyt.viewer.layout import CellSize, Slice, fit_image, visible_slice
from zoshyt.viewer.render import Page, Plot, Renderer, Row, to_ansi

_POLL_SECONDS = 0.25
# How long the rest of an escape sequence may take to arrive.
_ESCAPE_SECONDS = 0.05
_WHEEL_ROWS = 3
_HINTS = "q quit  j/k cell  ⏎ fold  z zoom  ↑↓ scroll  g/G ends"

_SELECTED = Style(color="cyan", bold=True)
_REVERSE = Style(reverse=True)

# Alternate screen, hidden cursor, no automatic wrap: a line that is too wide must not scroll.
# Then mouse buttons and wheel (1000), with coordinates as decimal numbers (1006).
_ENTER = b"\x1b[?1049h\x1b[?25l\x1b[?7l\x1b[?1000h\x1b[?1006h"
_LEAVE = b"\x1b[?1006l\x1b[?1000l\x1b[?2026l\x1b[0m\x1b[?7h\x1b[?25h\x1b[?1049l"
_QUIT_SIGNALS = {signal.SIGINT, signal.SIGTERM, signal.SIGHUP}


class Click(NamedTuple):
    """A press of the left mouse button; row and column count from 0."""

    row: int
    column: int


class View:
    """The state of the pane: position, selection, folding, zoom and the last good notebook.

    `changed` is set when the pane must be drawn again; whoever draws it clears it.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.changed = True
        self.scroll = 0
        self._selected = 0
        self._folded: set[str] = set()
        # The zoomed plot, as a cell id and the plot's position in that cell.
        self._zoom: tuple[str, int] | None = None
        self._note = ""  # about the file; stays until the file is good again
        self._message = ""  # about the last key; the next key clears it
        self._stamp: tuple[int, int, int] | None = None
        self._nb: NotebookNode | None = None
        self._ids: list[str] = []
        self._page = Page([], [], [])
        self._renderer = Renderer()
        self._columns, self._lines, self.cell = 80, 24, None

    @property
    def _pane_rows(self) -> int:
        return max(1, self._lines - 1)

    # Events

    def resize(self, columns: int, lines: int, cell: CellSize | None) -> None:
        """Lay out for this terminal size; the last line is the status line."""
        follow = self._at_bottom()
        self._columns, self._lines, self.cell = columns, lines, cell
        if self._nb is not None:
            self._show(self._nb, follow=follow)
        self.changed = True

    def poll(self) -> None:
        """Reload the file if it changed; on an error keep the last good notebook."""
        try:
            info = self.path.stat()
            stamp = (info.st_mtime_ns, info.st_size, info.st_ino)
            if stamp == self._stamp:
                return
            nb = store.load(self.path)
        except (OSError, store.NotebookError) as e:
            self._stamp = None  # try again at the next poll, even if the file looks the same
            if not isinstance(e, FileNotFoundError):
                # Short: advice after a semicolon does not fit in the status line.
                note = str(e).removeprefix(f"{self.path}: ").partition(";")[0]
            elif self._nb is None:
                note = "waiting for the file"
            else:
                note = "file is missing"
            self.changed |= note != self._note
            self._note = note
            return
        # A notebook that was there from the start opens at the top.
        first = self._nb is None and not self._note
        self._stamp, self._note = stamp, ""
        self._show(nb, follow=not first and self._at_bottom())
        self.changed = True

    def press(self, key: str) -> None:
        """Handle one key or wheel step, as named by `Keys`; unknown keys do nothing."""
        if self._zoom and key in ("wheelup", "wheeldown"):
            return
        before = self._state()
        self._message = ""
        if self._zoom:
            self._zoom = None  # any key closes the zoomed plot
        elif self._ids:
            self._act(key)
        self.changed |= self._state() != before

    def click(self, row: int, column: int) -> None:
        """Handle a left click on this terminal line and column."""
        before = self._state()
        if self._zoom:
            self._zoom = None
        elif (index := self._cell_at(row)) is not None:
            self._message = ""
            self._selected = index  # it is in view already, so the view does not move
            page_row = self.scroll + row
            for number, plot in enumerate(self._cell_plots(index)):
                rows = range(plot.row, plot.row + plot.size.rows)
                columns = range(plot.column, plot.column + plot.size.columns)
                if page_row in rows and column in columns:
                    self._zoom = self._ids[index], number
            if column < self._number_width():
                self._fold()
        self.changed |= self._state() != before

    def _state(self) -> tuple[object, ...]:
        return self.scroll, self._selected, self._zoom, self._message, len(self._folded)

    def _act(self, key: str) -> None:
        page = max(1, self._pane_rows - 1)
        match key:
            case "j":
                self._select(self._selected + 1)
            case "k":
                self._select(self._selected - 1)
            case "up":
                self._scroll_to(self.scroll - 1)
            case "down":
                self._scroll_to(self.scroll + 1)
            case "wheelup":
                self._scroll_to(self.scroll - _WHEEL_ROWS)
            case "wheeldown":
                self._scroll_to(self.scroll + _WHEEL_ROWS)
            case "pageup":
                self._scroll_to(self.scroll - page)
            case "pagedown":
                self._scroll_to(self.scroll + page)
            case "g":
                self._selected = 0
                self._scroll_to(0)
            case "G":
                self._selected = len(self._ids) - 1
                self._scroll_to(self._max_scroll())
            case "enter":
                self._fold()
            case "z":
                self._zoom_in()

    # Position

    def _max_scroll(self) -> int:
        return max(0, len(self._page.rows) - self._pane_rows)

    def _at_bottom(self) -> bool:
        return self.scroll >= self._max_scroll()

    def _extent(self, index: int) -> tuple[int, int]:
        """The first row of a cell and the row after its last, without the blank row between."""
        starts = self._page.starts
        last = index == len(starts) - 1
        return starts[index], len(self._page.rows) if last else starts[index + 1] - 1

    def _cell_at(self, line: int) -> int | None:
        """The cell on this terminal line; None on a blank row between cells or the status line."""
        row = self.scroll + line
        if not self._ids or line >= self._lines - 1:
            return None
        index = bisect_right(self._page.starts, row) - 1
        return index if row < self._extent(index)[1] else None

    def _number_width(self) -> int:
        """The width of the cell number column; 0 if the pane is too narrow to have one."""
        # With the column, the page's first row begins with a label such as "  1 ".
        first = self._page.rows[0] if self._page.rows else []
        label = first[0].text if first else ""
        return len(label) if len(label) > 3 and label.strip() == "1" else 0

    def _scroll_to(self, row: int) -> None:
        """Scroll, and move the selection to the nearest cell in view."""
        self.scroll = min(max(0, row), self._max_scroll())
        if not self._ids:
            return
        starts = self._page.starts
        first = bisect_right(starts, self.scroll) - 1
        last = bisect_right(starts, self.scroll + self._pane_rows - 1) - 1
        if first < last and self._extent(first)[1] <= self.scroll:
            first += 1  # only the blank row after it is in view
        self._selected = min(max(self._selected, first), last)

    def _select(self, index: int) -> None:
        if not 0 <= index < len(self._ids):
            return
        self._selected = index
        start, end = self._extent(index)
        if start < self.scroll or end - start > self._pane_rows:
            self._scroll_to(start)
        else:
            self._scroll_to(max(self.scroll, end - self._pane_rows))

    # Layout

    def _render(self, nb: NotebookNode) -> Page:
        return self._renderer.render(nb, self._columns, self._pane_rows, self.cell, self._folded)

    def _show(self, nb: NotebookNode, *, follow: bool) -> None:
        """Lay out `nb`, then go to the bottom or keep the same content in place."""
        old, old_ids = self._page, self._ids
        chosen = old_ids[self._selected] if old_ids else None
        on_last = self._selected >= len(old_ids) - 1
        self._nb, self._ids, self._page = nb, [c.id for c in nb.cells], self._render(nb)
        if follow and on_last:
            self._selected = max(0, len(self._ids) - 1)
        elif chosen in self._ids:
            self._selected = self._ids.index(chosen)
        else:
            self._selected = min(self._selected, max(0, len(self._ids) - 1))
        self._scroll_to(self._max_scroll() if follow else self._same_place(old, old_ids))
        if self._zoom and self._zoomed() is None:
            self._zoom = None

    def _same_place(self, old: Page, old_ids: list[str]) -> int:
        """Return the scroll position that keeps the content of page `old` where it was."""
        if not old_ids:
            return 0
        new_starts = dict(zip(self._ids, self._page.starts, strict=True))
        top = bisect_right(old.starts, self.scroll) - 1
        offset = self.scroll - old.starts[top]
        start = new_starts.get(old_ids[top])
        # The first row in view stays if its cell is the same down to that row.
        if start is not None and _same_rows(old, old.starts[top], self._page, start, offset):
            return start + offset
        # Otherwise keep the first cell that starts in view.
        for cell_id, row in zip(old_ids[top + 1 :], old.starts[top + 1 :], strict=True):
            if row >= self.scroll + self._pane_rows:
                break
            if cell_id in new_starts:
                return new_starts[cell_id] - (row - self.scroll)
        if start is None:
            return self.scroll
        return min(start + offset, self._extent(self._ids.index(old_ids[top]))[1] - 1)

    def _fold(self) -> None:
        if self._nb is None or self._nb.cells[self._selected].cell_type != "code":
            return
        self._folded ^= {self._ids[self._selected]}
        self._page = self._render(self._nb)
        # The cell's start stays in place, or comes into view if it was above the pane.
        self._scroll_to(min(self.scroll, self._page.starts[self._selected]))

    # Plots

    def _cell_plots(self, index: int) -> list[Plot]:
        start, end = self._extent(index)
        return [plot for plot in self._page.plots if start <= plot.row < end]

    def _slice(self, plot: Plot) -> Slice | None:
        top = plot.row - self.scroll
        return visible_slice(png_size(plot.png), plot.size, top, self._pane_rows)

    def _zoom_in(self) -> None:
        """Zoom the selected cell's first plot in view, or its first plot."""
        plots = self._cell_plots(self._selected)
        if self.cell is None:
            self._message = "this terminal cannot show images"
        elif not plots:
            self._message = "no plot in this cell"
        else:
            number = next((i for i, plot in enumerate(plots) if self._slice(plot)), 0)
            self._zoom = self._ids[self._selected], number

    def _zoomed(self) -> bytes | None:
        if self._zoom is None or self._zoom[0] not in self._ids:
            return None
        plots = self._cell_plots(self._ids.index(self._zoom[0]))
        return plots[self._zoom[1]].png if self._zoom[1] < len(plots) else None

    # What to draw

    def lines(self) -> list[str]:
        """The text of every terminal line, the status line last. Lines are not padded."""
        rows: list[Row] = []
        if not self._zoom:
            rows = self._page.rows[self.scroll : self.scroll + self._pane_rows]
            if self._ids:
                rows = self._mark(rows)
        rows = rows[: self._lines - 1]
        rows += [[] for _ in range(self._lines - 1 - len(rows))]
        return [to_ansi(row) for row in [*rows, self._status()]]

    def plots(self) -> list[tuple[bytes, int, Slice]]:
        """The plots in view, as `Images.frame` takes them."""
        png = self._zoomed()
        if png is not None and self.cell is not None:
            pixels, rows = png_size(png), self._pane_rows
            size = fit_image(pixels, self._columns, rows, self.cell, max_height=1.0)
            part = visible_slice(pixels, size, 0, rows)
            return [(png, (self._columns - size.columns) // 2, part)] if part else []
        shown = ((plot, self._slice(plot)) for plot in self._page.plots)
        return [(plot.png, plot.column, part) for plot, part in shown if part]

    def pngs(self) -> list[bytes]:
        """Every plot in the notebook, in view or not."""
        return [plot.png for plot in self._page.plots]

    def _mark(self, rows: list[Row]) -> list[Row]:
        """Draw a bar beside the selected cell; `rows` are the ones in view."""
        start, end = self._extent(self._selected)
        numbered = self._number_width() > 0
        marked = list(rows)
        for i in range(max(0, start - self.scroll), min(len(rows), end - self.scroll)):
            row = rows[i]
            if numbered:
                marked[i] = [Segment(row[0].text[:-1] + "▌", _SELECTED), *row[1:]]
            elif i == start - self.scroll:
                marked[i] = [Segment(s.text, (s.style or Style()) + _REVERSE) for s in row]
        return marked

    def _status(self) -> Row:
        name = Text(_printable(self.path.name))
        name.truncate(max(1, self._columns // 2), overflow="ellipsis")
        number = self._selected + 1 if self._ids else 0
        parts = [
            name.plain,
            f"cell {number}/{len(self._ids)}",
            _printable(self._note),
            self._message,
            _HINTS,
        ]
        text = Text(" " + " · ".join(part for part in parts if part))
        text.truncate(self._columns, overflow="ellipsis", pad=True)
        return [Segment(text.plain, _REVERSE)]


def _same_rows(old: Page, old_start: int, new: Page, start: int, offset: int) -> bool:
    """Whether a cell looks the same from its first row down to row `offset`."""
    if offset == 0:
        return True
    before = old.rows[old_start : old_start + offset + 1]
    after = new.rows[start : start + offset + 1]
    # The first row holds the cell number, which changes when the cell moves.
    return before[1:] == after[1:] and before[0][1:] == after[0][1:]


def _printable(text: str) -> str:
    """Replace control codes, line breaks and text direction overrides."""
    return "".join(c if c.isprintable() else "\ufffd" for c in text)


def draw(view: View, images: Images) -> bytes:
    """Return the bytes that show the view, to be written in one go."""
    # Clear each line before its text: after a full line, that would erase the last column.
    text = "".join(f"\x1b[{n};1H\x1b[0m\x1b[K{line}" for n, line in enumerate(view.lines(), 1))
    return b"".join(
        [
            b"\x1b[?2026h",
            images.keep_only(view.pngs()),
            text.encode(),
            images.frame(view.plots()),
            b"\x1b[?2026l",
        ]
    )


class Keys:
    """Turns terminal input into key names and clicks, joining sequences split over reads.

    Wheel steps are the keys "wheelup" and "wheeldown".
    """

    _NAMES = {
        b"\x1b[A": "up",
        b"\x1b[B": "down",
        b"\x1bOA": "up",
        b"\x1bOB": "down",
        b"\x1b[5~": "pageup",
        b"\x1b[6~": "pagedown",
        b"\r": "enter",
        b"\n": "enter",
    }
    # Strings are late replies from the terminal; without this they would be read as keys.
    _TOKEN = re.compile(
        rb"\x1b\[[0-?]*[ -/]*[@-~]|\x1bO.|\x1b[P\]X^_][^\x07\x1b]*(?:\x07|\x1b\\)|[^\x1b]",
        re.DOTALL,
    )
    _PARTIAL = re.compile(rb"\x1b(?:\[[0-?]*[ -/]*|O|[P\]X^_][^\x07\x1b]*\x1b?)?")

    _MOUSE_PRESS = re.compile(rb"\x1b\[<(\d{1,5});(\d{1,5});(\d{1,5})M")
    # Shift, Alt and Ctrl are added to the button number.
    _MODIFIERS = 4 | 8 | 16
    _WHEEL = {64: "wheelup", 65: "wheeldown"}

    def __init__(self) -> None:
        self._buffer = b""

    @property
    def pending(self) -> bool:
        """Whether an unfinished sequence is waiting for more input."""
        return bool(self._buffer)

    def feed(self, data: bytes) -> list[str | Click]:
        """Return the keys and clicks completed by `data`."""
        data = self._buffer + data
        self._buffer = b""
        events: list[str | Click] = []
        at = 0
        while at < len(data):
            found = self._TOKEN.match(data, at)
            if found:
                at = found.end()
                event = self._event(found[0])
                if event:
                    events.append(event)
            elif self._PARTIAL.fullmatch(data, at):
                self._buffer = data[at:]
                break
            else:
                at += 1
                events.append("esc")
        return events

    def _event(self, token: bytes) -> str | Click | None:
        if token in self._NAMES:
            return self._NAMES[token]
        if mouse := self._MOUSE_PRESS.fullmatch(token):
            button, column, row = (int(number) for number in mouse.groups())
            if button == 0:
                return Click(row - 1, column - 1)
            return self._WHEEL.get(button & ~self._MODIFIERS)
        key = token.decode("ascii", "ignore")
        return key if key.isprintable() else None

    def flush(self) -> list[str | Click]:
        """Give up on an unfinished sequence; a single escape code is the Esc key."""
        escape = self._buffer == b"\x1b"
        self._buffer = b""
        return ["esc"] if escape else []


def open(path: Path) -> int:
    """Show the notebook until the user quits. Return the exit code."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("zoshyt: open needs a terminal", file=sys.stderr)
        return 1
    in_fd, out_fd = sys.stdin.fileno(), sys.stdout.fileno()
    images = Images()
    # Signals outermost, so that a second one cannot interrupt restoring the terminal.
    with _signals() as (wake_fd, caught), _terminal(in_fd, out_fd, images):
        return _loop(View(path), images, in_fd, out_fd, wake_fd, caught)


def _loop(
    view: View, images: Images, in_fd: int, out_fd: int, wake_fd: int, caught: set[int]
) -> int:
    keys = Keys()
    _fit_terminal(view, out_fd, detect_cell_size(in_fd, out_fd))
    next_poll = 0.0
    while True:
        if stop := caught & _QUIT_SIGNALS:
            return 128 + min(stop)
        if signal.SIGWINCH in caught:
            caught.discard(signal.SIGWINCH)
            # The font size may have changed too. Without image support, asking takes 0.5 s.
            cell = view.cell and (detect_cell_size(in_fd, out_fd) or view.cell)
            _fit_terminal(view, out_fd, cell)
        if time.monotonic() >= next_poll:
            view.poll()
            next_poll = time.monotonic() + _POLL_SECONDS
        if view.changed:
            view.changed = False
            _write(out_fd, draw(view, images))
        wait = _ESCAPE_SECONDS if keys.pending else max(0.0, next_poll - time.monotonic())
        ready = select.select([in_fd, wake_fd], [], [], wait)[0]
        events: list[str | Click] = []
        if wake_fd in ready:
            os.read(wake_fd, 1024)
        if in_fd in ready:
            data = _read(in_fd)
            if not data:
                return 128 + signal.SIGHUP
            events = keys.feed(data)
        elif not ready and keys.pending:
            events = keys.flush()
        # All events of one read share the next frame, so fast scrolling does not lag.
        for event in events:
            if event == "q":
                return 0
            if isinstance(event, Click):
                view.click(*event)
            else:
                view.press(event)


def _fit_terminal(view: View, out_fd: int, cell: CellSize | None) -> None:
    size = os.get_terminal_size(out_fd)
    view.resize(size.columns or 80, size.lines or 24, cell)


def _read(fd: int) -> bytes:
    """Read input; nothing means that the terminal is gone."""
    try:
        return os.read(fd, 1024)
    except OSError:
        return b""


def _write(fd: int, data: bytes) -> None:
    left = memoryview(data)
    while left:
        left = left[os.write(fd, left) :]


@contextmanager
def _terminal(in_fd: int, out_fd: int, images: Images) -> Iterator[None]:
    """Use the alternate screen without line input, and put everything back at the end."""
    saved = termios.tcgetattr(in_fd)
    try:
        tty.setcbreak(in_fd)
        _write(out_fd, _ENTER)
        yield
    finally:
        # The terminal may be gone already.
        with suppress(OSError):
            _write(out_fd, images.clear() + _LEAVE)
        with suppress(termios.error):
            termios.tcsetattr(in_fd, termios.TCSAFLUSH, saved)


@contextmanager
def _signals() -> Iterator[tuple[int, set[int]]]:
    """Collect signals in a set; the yielded descriptor becomes readable when one arrives."""
    caught: set[int] = set()

    def catch(number: int, _: FrameType | None) -> None:
        caught.add(number)

    reader, writer = os.pipe()
    os.set_blocking(reader, False)
    os.set_blocking(writer, False)
    old = {number: signal.signal(number, catch) for number in (*_QUIT_SIGNALS, signal.SIGWINCH)}
    # Ctrl+Z would leave the shell in the alternate screen.
    old[signal.SIGTSTP] = signal.signal(signal.SIGTSTP, signal.SIG_IGN)
    old_fd = signal.set_wakeup_fd(writer, warn_on_full_buffer=False)
    try:
        yield reader, caught
    finally:
        signal.set_wakeup_fd(old_fd)
        for number, handler in old.items():
            signal.signal(number, handler)
        os.close(reader)
        os.close(writer)
