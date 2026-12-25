"""The notebook pane: what is on screen, and the loop that keeps it up to date.

`View` holds all state and never touches the terminal. `open` reads keys, signals and the file,
and writes a frame only when the view changed. `Runner` runs cells on threads of its own, which
never touch the view: their outputs arrive through the file, and how they ended through a queue.
Explanations of code arrive through the file too: a `Request` gets and saves some on its thread.
"""

import fcntl
import math
import os
import re
import select
import signal
import sys
import termios
import threading
import time
import tty
from bisect import bisect_right
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from functools import partial
from pathlib import Path
from queue import Empty, SimpleQueue
from types import FrameType
from typing import NamedTuple

from nbformat import NotebookNode
from rich.cells import cell_len, split_text
from rich.segment import Segment
from rich.style import Style
from rich.text import Text

from zoshyt import explain, store
from zoshyt.selection import Publisher
from zoshyt.text import plain
from zoshyt.viewer.kitty import Images, detect_background, detect_cell_size, png_size
from zoshyt.viewer.layout import CellSize, Slice, fit_image, visible_slice
from zoshyt.viewer.render import (
    Full,
    Output,
    Page,
    Plot,
    Renderer,
    Row,
    Table,
    join_streams,
    open_full,
    to_ansi,
)

_POLL_SECONDS = 0.25
# How long the rest of an escape sequence may take to arrive.
_ESCAPE_SECONDS = 0.05
# How long and how large a late reply of the terminal may be. After that, input is keys again.
_STRING_SECONDS = 2.0
_STRING_BYTES = 4096
_WHEEL_ROWS = 3
# How far a key moves an opened table or text sideways.
_SIDE_COLUMNS = 8
# One movement of a trackpad sends many sideways wheel steps.
_WHEEL_COLUMNS = 3
# How far the background of code is from the terminal's: 0 is the same, 1 is white or black.
_SHADE = 0.06
# How long the code of a cell must stay the same before it is explained: it may be half-written.
_SETTLE_SECONDS = 1.0
# How long quitting may wait for a kernel that is just being launched, and for `claude` to end.
_QUIT_SECONDS = 1.0
# A narrow pane shows only the first ones.
_HINTS = "z open  c code  j/k cell  q quit  r run  ⏎ fold  i interrupt  ↑↓ scroll  g/G ends"
_SHEET_CLOSE = "z close"
_SHEET_HINTS = "↑↓←→ scroll  g/G ends"
_PLOT_CLOSE = "any key closes"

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


class Report(NamedTuple):
    """News for the status line; `cell_id` is the cell whose run ended, if it is about one."""

    cell_id: str | None
    text: str


class Zoom(NamedTuple):
    """The zoomed plot, and where it was among its cell's plots at the last look."""

    cell_id: str
    png: bytes
    number: int
    count: int


class Sheet(NamedTuple):
    """An opened table or text, and the first row and column of it in view.

    The position is where the reader went, which can be past the end after the content got
    shorter: a new run starts with a few lines, and the place is right again when it has more.
    `within` gives the position to show.
    """

    output: Output
    source: str  # of the cell, when the output was last there
    full: Full
    row: int = 0
    column: int = 0
    old: bool = False  # the notebook does not have the output now

    def size(self, rows: int) -> tuple[int, int]:
        """How many rows of the head and of the body a pane shows. The body gets half or more.

        While text above the table is in view, less of the head may be, and more of the body.
        """
        body = len(self.full.body)
        head = min(len(self.full.head), rows - min(body, max(1, rows // 2)))
        return head, min(body, rows - head)

    def within(self, columns: int, rows: int) -> "Sheet":
        last_row = len(self.full.body) - self.size(rows)[1]
        last_column = max(0, self.full.width - columns)
        return self._replace(
            row=min(max(0, self.row), last_row), column=min(max(0, self.column), last_column)
        )

    def scrolled(self, key: str, columns: int, rows: int) -> "Sheet":
        """The sheet after a key; the same one if the key does not scroll.

        Only the way it moves is brought within the content; the other place may be past the end.
        """
        shown = self.within(columns, rows)
        row, column = shown.row, shown.column
        page = max(1, self.size(rows)[1] - 1)
        match key:
            case "up" | "k":
                row -= 1
            case "down" | "j":
                row += 1
            case "wheelup":
                row -= _WHEEL_ROWS
            case "wheeldown":
                row += _WHEEL_ROWS
            case "pageup":
                row -= page
            case "pagedown":
                row += page
            case "g":
                row = 0
            case "G":
                row = len(self.full.body)
            case "left" | "h":
                column -= _SIDE_COLUMNS
            case "wheelleft":
                column -= _WHEEL_COLUMNS
            case "wheelright":
                column += _WHEEL_COLUMNS
            case "right" | "l":
                column += _SIDE_COLUMNS
            case _:
                return self
        moved = self._replace(row=row, column=column).within(columns, rows)
        if key in ("left", "right", "h", "l", "wheelleft", "wheelright"):
            return self._replace(column=moved.column)
        return self._replace(row=moved.row)

    def lines(self, columns: int, rows: int) -> list[Row]:
        """The rows in view. A head that is too tall loses its rule, then rows from the top.

        The head comes after the text above the table, and stays once that is scrolled away.
        """
        shown = self.within(columns, rows)
        head, body = self.size(rows)
        top = self.full.head
        if head < len(top):
            content = self.output.content
            if isinstance(content, Table) and content.head:
                top = top[:-1]  # the rule below the column names
            top = top[len(top) - head :]
        start, above, everything = shown.row, self.full.above, self.full.body
        after = max(start, above)
        view = [*everything[start:above], *top, *everything[after : after + body]]
        return [_part(row, shown.column, columns) for row in view[:rows]]

    def place(self, columns: int, rows: int) -> list[str]:
        """What is in view, for the status line."""
        shown = self.within(columns, rows)
        total, width = self.full.count, self.full.width
        name = "rows" if isinstance(self.output.content, Table) else "lines"
        # Only rows of the table count, not the text above and below it.
        first = shown.row - self.full.above
        end = min(max(0, first + rows - self.size(rows)[0]), total)
        parts = [f"{name} {min(max(0, first) + 1, end)}–{end}/{total}"]
        if width > columns:
            parts.append(f"columns {shown.column + 1}–{shown.column + columns}/{width}")
        return ["old output", *parts] if self.old else parts


class Job:
    """One run of a cell, which can be stopped at any stage."""

    def __init__(self, cell_id: str) -> None:
        self.cell_id = cell_id
        self.sent = self.started = self.stopped = False


class Runner:
    """Runs and interrupts cells on daemon threads, so that neither can hold up the viewer.

    Quitting abandons them. The kernel finishes its current cell, but output after the last save
    (at most about a second old) is not saved, and waiting cells are not run.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._queue: SimpleQueue[Job] = SimpleQueue()
        self._jobs: list[Job] = []  # neither ended nor cancelled, in order
        self._lock = threading.Lock()  # for the list and the state of its jobs
        self._reports: SimpleQueue[Report] = SimpleQueue()
        self._worker: threading.Thread | None = None

    def run(self, cell_id: str) -> None:
        """Run this cell after those already asked for."""
        job = Job(cell_id)
        with self._lock:
            self._jobs.append(job)
        self._queue.put(job)
        if self._worker is None:
            self._worker = threading.Thread(target=self._work, daemon=True)
            self._worker.start()

    def interrupt(self) -> None:
        """Cancel the first run asked for here if its cell was not sent to the kernel yet.

        Otherwise interrupt whatever cell the kernel runs, also one that another process started.
        """
        with self._lock:
            job = self._jobs[0] if self._jobs else None
            if job and not job.sent:
                self._jobs.remove(job)
                self._reports.put(Report(job.cell_id, " was cancelled"))
                return
            if job and not job.started and not job.stopped:
                # The kernel has yet to begin with it, and would ignore a signal until then.
                job.stopped = True
                self._reports.put(Report(None, "interrupt sent"))
                return
        threading.Thread(target=self._interrupt, daemon=True).start()

    def close(self) -> None:
        """Make it safe to end the process. Call last: no kernel can start here afterwards."""
        if self._worker is None:
            return
        from zoshyt import kernel

        # A kernel is launched and recorded under this lock. Ending in between would leave one
        # that nobody can find, so take the lock and let the end of the process free it.
        lock = os.open(store.runtime_path(self._path, kernel.KERNEL_LOCK), os.O_RDWR | os.O_CREAT)
        deadline = time.monotonic() + _QUIT_SECONDS
        while time.monotonic() < deadline:
            with suppress(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            time.sleep(0.01)

    def reports(self) -> Iterator[Report]:
        """Take the reports that arrived since the previous call."""
        with suppress(Empty):
            while True:
                yield self._reports.get_nowait()

    def _work(self) -> None:
        while True:
            job = self._queue.get()
            if job not in self._jobs:
                continue  # cancelled
            ended = self._execute(job)
            with self._lock:
                if job in self._jobs:
                    self._jobs.remove(job)
                    self._reports.put(Report(job.cell_id, ended))

    def _stop(self, job: Job, started: bool) -> bool:
        """Note how far a run is, and return whether to stop it; see `kernel.execute`."""
        with self._lock:
            if job not in self._jobs:
                return True
            job.sent, job.started = True, started
            return job.stopped

    def _execute(self, job: Job) -> str:
        """Run a cell and return how it ended, to be read after its number."""
        cell_id = job.cell_id
        try:
            from zoshyt import kernel  # here, because it takes long to load

            result = kernel.execute(self._path, cell_id, partial(self._stop, job))
        except Exception as e:  # a traceback would end up in the middle of the pane
            return f": {_reason(e, self._path).replace(f'cell {cell_id}', 'the cell')}"
        match result.outcome:
            case kernel.Outcome.OK:
                return " done"
            case kernel.Outcome.FAILED:
                errors = [o for o in result.outputs if o.output_type == "error"]
                if not errors:
                    return " failed"
                value = _first_line(errors[-1].evalue)
                return f" failed: {_first_line(errors[-1].ename)}" + (f": {value}" if value else "")
            case _:
                return " was interrupted"

    def _interrupt(self) -> None:
        try:
            from zoshyt import kernel

            text = "interrupt sent" if kernel.interrupt(self._path) else "no kernel is running"
        except Exception as e:
            text = _reason(e, self._path)
        self._reports.put(Report(None, text))


class Request:
    """Explains one batch of (cell id, code) pairs and saves the texts, on a daemon thread."""

    def __init__(self, path: Path, cells: list[tuple[str, str]]) -> None:
        self.cells = frozenset(cells)
        # To be read once it is done: why it failed, and the pairs that the notebook did not have
        # when the texts were saved.
        self.problem = ""
        self.skipped: set[tuple[str, str]] = set()
        self._path = path
        self._cancelled = threading.Event()
        self._thread = threading.Thread(target=self._work, args=[cells], daemon=True)
        self._thread.start()

    @property
    def done(self) -> bool:
        return not self._thread.is_alive()

    @property
    def cancelled(self) -> bool:
        return self._cancelled.is_set()

    def cancel(self) -> None:
        self._cancelled.set()

    def wait(self) -> None:
        """Give a cancelled request time to end `claude`, which would outlive this process."""
        self._thread.join(_QUIT_SECONDS)

    def _work(self, cells: list[tuple[str, str]]) -> None:
        try:
            texts = explain.explain(cells, self._cancelled)
            found = {name: (code, texts[name]) for name, code in cells if name in texts}
            if found:
                current = store.set_abouts(self._path, found)
                self.skipped = {(n, code) for n, (code, _) in found.items() if n not in current}
        except Exception as e:  # a traceback would end up in the middle of the pane
            self.problem = _reason(e, self._path)


class View:
    """The state of the pane: position, selection, folding, opened output, last good notebook.

    `changed` is set when the pane must be drawn again; whoever draws it clears it.
    Without `ai`, hidden code is never sent to be explained.
    """

    def __init__(self, path: Path, *, ai: bool = True) -> None:
        self.path = path
        self.changed = True
        self.scroll = 0
        self._selected = 0
        self._hidden = False  # whether code cells are folded, except
        self._toggled: set[str] = set()  # these, by id, which are the other way round
        self._zoom: Zoom | None = None  # the opened output is a plot,
        self._sheet: Sheet | None = None  # or a table or text; never both
        self._note = ""  # about the file; stays until the file is good again
        self._message = ""  # about the last key; the next key clears it
        self._ended: Report | None = None  # the last run; the next key clears it
        self._runner = Runner(path)
        self._publisher: Publisher | None = None
        self._runs: list[str] = []  # cells to run, by id; the first one is running
        self._ai = ai
        # Code without an explanation, as (cell id, code), and since when it is like that.
        self._unexplained: dict[tuple[str, str], float] = {}
        self._asked: set[tuple[str, str]] = set()  # to explain, since code was hidden
        self._request: Request | None = None  # at most one at a time, for some of these
        self._went_to_end = False  # with G, and not up again since
        self._problem = ""  # why no more is asked for; stays until code is shown or hidden
        self._stamp: tuple[int, int, int] | None = None
        self._nb: NotebookNode | None = None
        self._ids: list[str] = []
        self._page = Page([], [], [], [])
        self._renderer = Renderer()
        self._columns, self._lines, self.cell = 80, 24, None
        self.shade: str | None = None  # the background of code; set before the first resize

    @property
    def _pane_rows(self) -> int:
        return max(1, self._lines - 1)

    @property
    def opened(self) -> bool:
        """Whether an output fills the pane."""
        return self._zoom is not None or self._sheet is not None

    def close(self) -> None:
        """Abandon the runs and stop counting as open; the process must end after this."""
        if self._request:
            self._request.cancel()
        if self._publisher:
            self._publisher.close()  # before waiting: ending the rest can take a while
        if self._request:
            self._request.wait()
        self._runner.close()

    def publish(self) -> None:
        """Tell other processes which cell is selected, once the notebook was loaded."""
        if self._nb is None:
            return
        if self._publisher is None:
            self._publisher = Publisher(self.path)
        self._publisher.set(self._ids[self._selected] if self._ids else None)

    # Events

    def resize(self, columns: int, lines: int, cell: CellSize | None) -> None:
        """Lay out for this terminal size; the last line is the status line."""
        follow = self._at_bottom()
        self._columns, self._lines, self.cell = columns, lines, cell
        if self._nb is not None:
            self._show(self._nb, follow=follow)
        self.changed = True

    def poll(self) -> None:
        """Take in what the threads did and a changed file, and ask for explanations."""
        for report in self._runner.reports():
            if report.cell_id is None:
                self._message = report.text
            else:
                self._runs.remove(report.cell_id)
                self._message, self._ended = "", report
            self.changed = True
        self._end_request()  # before the file is read, which then has the new explanations
        self._reload()
        self._explain()

    def _reload(self) -> None:
        """Take in a changed file; on an error keep the last good notebook."""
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
        now = time.monotonic()
        self._unexplained = {
            (cell.id, cell.source): self._unexplained.get((cell.id, cell.source), now)
            for cell in nb.cells
            if cell.cell_type == "code" and cell.source.strip() and store.about(cell) is None
        }
        follow = not first and self._at_bottom()
        if self._nb is not None and _content(nb) == _content(self._nb):
            # Only explanations arrived. A notebook that fits is at its bottom too, but must not
            # jump there when it grows, unless the user went there.
            chosen = self._selected
            follow = follow and (self._max_scroll() > 0 or self._went_to_end)
            self._show(nb, follow=follow and chosen == len(self._ids) - 1)
            if not self.opened and self._selected != chosen:
                self._select(chosen)  # the texts above pushed it out of view
        else:
            self._show(nb, follow=follow)
        self.changed = True

    def press(self, key: str) -> None:
        """Handle one key or wheel step, as named by `Keys`; unknown keys do nothing."""
        if self._zoom and key.startswith("wheel"):
            return
        if not self._sheet and key in ("wheelleft", "wheelright"):
            return
        before = self._state()
        self._message, self._ended = "", None
        if self._zoom:
            self._close_opened()  # any key closes the zoomed plot
        elif self._sheet:
            if key in ("z", "esc", "q"):
                self._close_opened()
            else:
                self._sheet = self._sheet.scrolled(key, self._columns, self._pane_rows)
        elif key == "c":
            self._hide_code()  # also before there are cells
        elif self._ids:
            self._act(key)
        self.changed |= self._state() != before

    def click(self, row: int, column: int) -> None:
        """Handle a left click on this terminal line and column."""
        before = self._state()
        if self.opened:
            self._close_opened()
        elif (index := self._cell_at(row)) is not None:
            self._message, self._ended = "", None
            self._selected = index  # it is in view already, so the view does not move
            for output in self._page.outputs:
                if self.scroll + row in output.rows and column in output.columns:
                    self._open(output)
            if column < self._number_width():
                self._fold()
        self.changed |= self._state() != before

    def _state(self) -> tuple[object, ...]:
        return (
            self.scroll,
            self._selected,
            self._zoom,
            self._sheet,
            self._message,
            self._ended,
            self._hidden,
            len(self._toggled),
            len(self._runs),
        )

    def _act(self, key: str) -> None:
        page = max(1, self._pane_rows - 1)
        if key in ("G", "g", "k", "up", "wheelup", "pageup"):
            self._went_to_end = key == "G"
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
                self._open_first()
            case "r":
                self._run()
            case "i":
                self._message = "interrupting"
                self._runner.interrupt()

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
        folded = {
            cell.id
            for cell in nb.cells
            if cell.cell_type == "code" and (cell.id in self._toggled) != self._hidden
        }
        return self._renderer.render(
            nb, self._columns, self._pane_rows, self.cell, folded, shade=self.shade
        )

    def _show(self, nb: NotebookNode, *, follow: bool) -> None:
        """Lay out `nb`, then go to the bottom or keep the same content in place.

        While an output is open, its cell stays selected, and the page behind it does not follow
        and may be scrolled past its end: closing puts that right.
        """
        opened = self.opened
        follow = follow and not opened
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
        place = self._max_scroll() if follow else self._same_place(old, old_ids)
        if not opened:
            self._scroll_to(place)
            return
        self.scroll = max(0, place)
        self._zoom = self._zoom and self._find_zoomed(self._zoom)
        self._sheet = self._sheet and self._find_opened(self._sheet)
        if not self.opened:
            self._close_opened()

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
        # Or the rows below it, such as a long output, if only what is above the view changed.
        if start is not None:
            old_last = top == len(old_ids) - 1
            old_end = len(old.rows) if old_last else old.starts[top + 1] - 1
            end = self._extent(self._ids.index(old_ids[top]))[1]
            below = old.rows[self.scroll : old_end]
            if (
                below
                and len(below) < end - start
                and self._page.rows[end - len(below) : end] == below
            ):
                return end - len(below)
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
        self._toggled ^= {self._ids[self._selected]}
        self._page = self._render(self._nb)
        # The cell's start stays in place, or comes into view if it was above the pane.
        self._scroll_to(min(self.scroll, self._page.starts[self._selected]))

    def _hide_code(self) -> None:
        """Fold every code cell, or show all code again."""
        self._hidden = not self._hidden
        self._toggled.clear()
        self._problem = ""
        if self._request:
            self._request.cancel()
        self._asked.clear()
        # What is there already has settled.
        self._unexplained = dict.fromkeys(self._unexplained, -math.inf)
        if self._nb is None or not self._ids:
            return
        line = self._page.starts[self._selected] - self.scroll
        self._page = self._render(self._nb)
        # The selected cell's start stays on its line, or comes into view if it was above.
        self._scroll_to(self._page.starts[self._selected] - max(0, line))

    # Explaining

    def _end_request(self) -> None:
        if self._request is None or not self._request.done:
            return
        if not self._request.cancelled:
            self._problem = self._request.problem
            self._asked -= self._request.skipped
            self.changed = True
        self._request = None

    def _explain(self) -> None:
        """Ask for the next explanations of hidden code, if none are on their way."""
        if not self._ai or not self._hidden or self._request or self._problem or self._note:
            return
        settled = time.monotonic() - _SETTLE_SECONDS
        cells = [
            cell
            for cell, since in self._unexplained.items()
            if since <= settled and cell not in self._asked and cell[0] not in self._toggled
        ]
        if batch := next(explain.batches(cells), None):
            self._asked.update(batch)
            self._request = Request(self.path, batch)

    def _explain_state(self) -> str:
        """How many explanations are still to come, or why there are none."""
        if not self._ai or not self._hidden or self._problem:
            return self._problem
        if self._note and self._request is None:
            return ""  # nothing is asked for until the file is good again
        running = self._request.cells if self._request else frozenset()
        hidden = [cell for cell in self._unexplained if cell[0] not in self._toggled]
        count = sum(cell in running or cell not in self._asked for cell in hidden)
        return f"explaining {count} cell{'s' if count > 1 else ''}" if count else ""

    # Running

    def _run(self) -> None:
        if self._nb is None:
            return
        cell = self._nb.cells[self._selected]
        name = self._name(cell.id)
        if cell.cell_type != "code":
            self._message = f"{name} is {cell.cell_type}; nothing to run"
        elif cell.id in self._runs:
            state = "running" if cell.id == self._runs[0] else "waiting"
            self._message = f"{name} is already {state}"
        else:
            self._runs.append(cell.id)
            self._runner.run(cell.id)

    def _name(self, cell_id: str | None) -> str:
        """What to call a cell now: its number changes when cells above come or go."""
        return f"cell {self._ids.index(cell_id) + 1}" if cell_id in self._ids else "a deleted cell"

    def _run_state(self) -> str:
        if not self._runs:
            return ""
        waiting = f", {len(self._runs) - 1} waiting" if len(self._runs) > 1 else ""
        return f"running {self._name(self._runs[0])}{waiting}"

    # Plots and opened outputs

    def _cell_plots(self, index: int) -> list[Plot]:
        start, end = self._extent(index)
        return [plot for plot in self._page.plots if start <= plot.row < end]

    def _slice(self, plot: Plot) -> Slice | None:
        top = plot.row - self.scroll
        return visible_slice(png_size(plot.png), plot.size, top, self._pane_rows)

    def _open_first(self) -> None:
        """Open the selected cell's first output in view, or the first one in view of any cell.

        Without either, open the selected cell's first output, wherever it is.
        """
        end = self.scroll + self._pane_rows
        outputs = [output for output in self._page.outputs if output.openable]
        seen = [o for o in outputs if o.rows.start < end and o.rows.stop > self.scroll]
        chosen = self._ids[self._selected]
        own_seen, own = ([o for o in found if o.cell_id == chosen] for found in (seen, outputs))
        if found := own_seen or seen or own:
            self._open(found[0])
            return
        self._message = "no plot or shortened output in view"
        if self.cell is None:
            self._message = "nothing to open, no images here"

    def _close_opened(self) -> None:
        """Go back to the page, with the same cell selected and in view."""
        self._zoom = self._sheet = None
        index = self._selected
        self._scroll_to(self.scroll)
        if index != self._selected:
            self._select(index)

    def _open(self, output: Output) -> None:
        """Fill the pane with this output, if it can be opened, and select its cell."""
        if self._nb is None or not output.openable:
            return
        self._selected = self._ids.index(output.cell_id)
        if isinstance(output.content, bytes):
            plots = self._cell_plots(self._selected)
            number = [plot.row for plot in plots].index(output.rows.start)
            self._zoom = Zoom(output.cell_id, output.content, number, len(plots))
        else:
            source = self._nb.cells[self._selected].source
            self._sheet = Sheet(output, source, open_full(output.content))

    def _find_zoomed(self, zoom: Zoom) -> Zoom | None:
        """Find the zoomed plot after a change, or the one that took its place."""
        if zoom.cell_id not in self._ids:
            return None
        pngs = [plot.png for plot in self._cell_plots(self._ids.index(zoom.cell_id))]
        same = [number for number, png in enumerate(pngs) if png == zoom.png]
        if same:
            number = min(same, key=lambda n: abs(n - zoom.number))
        elif len(pngs) == zoom.count:
            number = zoom.number
        else:
            return None  # any choice would be a guess
        return Zoom(zoom.cell_id, pngs[number], number, len(pngs))

    def _find_opened(self, sheet: Sheet) -> Sheet | None:
        """Find the opened table or text after a change, or the one that took its place.

        A run first clears the outputs of its cell, so one that is missing stays open as it was.
        """
        old = sheet.output
        if self._nb is None or old.cell_id not in self._ids:
            return None
        cell = self._nb.cells[self._ids.index(old.cell_id)]
        outputs = [output for output in self._page.outputs if output.cell_id == old.cell_id]
        if same := [output for output in outputs if output.content == old.content]:
            output = min(same, key=lambda o: abs(o.number - old.number))
            return sheet._replace(output=output, source=cell.source, old=False)
        for output in outputs:
            if output.number == old.number and not isinstance(output.content, bytes):
                if type(output.content) is not type(old.content):
                    return None
                full = open_full(output.content)
                return sheet._replace(output=output, source=cell.source, full=full, old=False)
        replaced = old.number < len(join_streams(cell.get("outputs", [])))
        return None if replaced or cell.source != sheet.source else sheet._replace(old=True)

    # What to draw

    def lines(self) -> list[str]:
        """The text of every terminal line, the status line last. Lines are not padded."""
        rows: list[Row] = []
        if self._sheet:
            rows = self._sheet.lines(self._columns, self._pane_rows)
        elif not self._zoom:
            rows = self._page.rows[self.scroll : self.scroll + self._pane_rows]
            if self._ids:
                rows = self._mark(rows)
        rows = rows[: self._lines - 1]
        rows += [[] for _ in range(self._lines - 1 - len(rows))]
        return [to_ansi(row) for row in [*rows, self._status()]]

    def plots(self) -> list[tuple[bytes, int, Slice]]:
        """The plots in view, as `Images.frame` takes them."""
        if self._lines < 2:
            return []  # the status line has the only row
        if self._sheet:
            return []
        if self._zoom and self.cell is not None:
            png = self._zoom.png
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
        ended = self._name(self._ended.cell_id) + self._ended.text if self._ended else ""
        news = [self._run_state(), ended, self._message, self._explain_state(), self._note]
        place, hints = [name.plain, f"cell {number}/{len(self._ids)}"], _HINTS
        if self._sheet:
            # How to leave comes first, and no file name: a pane beside an agent is narrow.
            place = [_SHEET_CLOSE, place[1], *self._sheet.place(self._columns, self._pane_rows)]
            hints = _SHEET_HINTS
        elif self._zoom:
            place, hints = [_PLOT_CLOSE, *place], ""
        parts = [*place, *news]
        text = Text(" " + " · ".join(_printable(part) for part in parts if part))
        if ended and text.cell_len > self._columns:
            # In a narrow pane, how the run ended matters more than where we are.
            close = place[:1] if self.opened else []
            parts = [*close, ended, *news[:1]]
            text = Text(" " + " · ".join(_printable(part) for part in parts if part))
        if hints:
            text.append(f" · {hints}")
        text.truncate(self._columns, overflow="ellipsis", pad=True)
        return [Segment(text.plain, _REVERSE)]


def _content(nb: NotebookNode) -> list[tuple[str, str, str, list[NotebookNode]]]:
    """Everything that the pane shows of a notebook, except explanations."""
    return [(c.id, c.cell_type, c.source, c.get("outputs", [])) for c in nb.cells]


def _same_rows(old: Page, old_start: int, new: Page, start: int, offset: int) -> bool:
    """Whether a cell looks the same from its first row down to row `offset`."""
    if offset == 0:
        return True
    before = old.rows[old_start : old_start + offset + 1]
    after = new.rows[start : start + offset + 1]
    # The first row holds the cell number, which changes when the cell moves.
    return before[1:] == after[1:] and before[0][1:] == after[0][1:]


def _part(row: Row, column: int, columns: int) -> Row:
    """What a row shows from `column` on. Half of a wide character at an edge becomes a space."""
    shown = []
    at = 0  # the column of the row where the segment starts
    for text, style, _ in row:
        start, at = at - column, at + cell_len(text)
        if at <= column or start >= columns:
            continue
        # `Segment.split_cells` would also cut joined emoji apart, which changes their width.
        if start < 0:
            _, text = split_text(text, -start)
        room = columns - max(0, start)
        if cell_len(text) > room:
            text, _ = split_text(text, room)
        shown.append(Segment(text, style))
    return shown


def _printable(text: str) -> str:
    """Replace control codes, line breaks and text direction overrides."""
    return "".join(c if c.isprintable() else "\ufffd" for c in text)


def _first_line(text: str) -> str:
    """The first line with text in it, without terminal codes."""
    return next((line.strip() for line in plain(text).splitlines() if line.strip()), "")


def _reason(error: Exception, path: Path) -> str:
    """The first line of an error, without the folder that the pane is about anyway."""
    folder = os.path.realpath(path.parent)
    text = str(error).removeprefix(f"{path}: ").replace(f"{folder}/", "")
    return _first_line(text).removesuffix(":") or type(error).__name__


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

    Wheel steps are the keys "wheelup", "wheeldown", "wheelleft" and "wheelright".

    A string is a late reply from the terminal, such as a colour. It is dropped up to its end,
    however long the pauses in it: read as keys, the "r" of "rgb:" would run a cell.
    """

    _NAMES = {
        b"\x1b[A": "up",
        b"\x1b[B": "down",
        b"\x1bOA": "up",
        b"\x1bOB": "down",
        b"\x1b[C": "right",
        b"\x1b[D": "left",
        b"\x1bOC": "right",
        b"\x1bOD": "left",
        b"\x1b[5~": "pageup",
        b"\x1b[6~": "pagedown",
        b"\r": "enter",
        b"\n": "enter",
    }
    _TOKEN = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]|\x1bO.|[^\x1b]", re.DOTALL)
    _PARTIAL = re.compile(rb"\x1b(?:\[[0-?]*[ -/]*|[OP\]X^_])?")
    _STRING = re.compile(rb"\x1b[P\]X^_](?=.)", re.DOTALL)
    # A string ends with one of the first two. Another escape code breaks it off.
    _STRING_END = re.compile(rb"\x07|\x1b\\|\x1b")
    # After a pause, the start of a string looks like Esc or Alt with a key. These tell that it
    # was a string after all: what replies go on with, which no key does.
    _STRING_OPENING = re.compile(rb"\x1b[P\]X^_]")
    _LATE_STRING = re.compile(rb"\x1b(?:\][0-9]|P[0-9>!$|+]|_G)")

    _MOUSE_PRESS = re.compile(rb"\x1b\[<(\d{1,5});(\d{1,5});(\d{1,5})M")
    # Shift, Alt and Ctrl are added to the button number.
    _MODIFIERS = 4 | 8 | 16
    _WHEEL = {64: "wheelup", 65: "wheeldown", 66: "wheelleft", 67: "wheelright"}

    def __init__(self) -> None:
        self._buffer = b""
        self._given_up = b""  # by `flush`: Esc or the opening of a string
        self._in_string = False
        self._string_bytes = 0
        self._deadline = 0.0  # for the last two

    @property
    def pending(self) -> bool:
        """Whether an unfinished sequence is waiting for more input."""
        return bool(self._buffer)

    def feed(self, data: bytes) -> list[str | Click]:
        """Return the keys and clicks completed by `data`."""
        if time.monotonic() > self._deadline:
            self._in_string, self._given_up = False, b""
        late, self._given_up = self._given_up + data, b""
        if late != data:
            if self._STRING_OPENING.fullmatch(late):
                self._given_up = late
                return []
            if self._LATE_STRING.match(late):
                data = late
            elif late.startswith(b"\x1b\\"):
                data = late[2:]  # the end of a string
        data = self._buffer + data
        self._buffer = b""
        events: list[str | Click] = []
        at = 0
        while at < len(data):
            if self._in_string:
                at = self._skip(data, at)
            elif found := self._STRING.match(data, at):
                at = found.end()
                self._in_string, self._string_bytes = True, 0
                self._deadline = time.monotonic() + _STRING_SECONDS
            elif found := self._TOKEN.match(data, at):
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

    def _skip(self, data: bytes, at: int) -> int:
        """Drop what `data` has of a string from `at` on, and return where to go on."""
        found = self._STRING_END.search(data, at)
        end = found.end() if found else len(data)
        self._string_bytes += end - at
        if self._string_bytes > _STRING_BYTES:
            self._in_string = False
            return len(data)
        if not found:
            return end
        if found[0] == b"\x1b":
            if end == len(data):
                self._buffer = found[0]  # the end may be split too
                return end
            end = found.start()
        self._in_string = False
        return end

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
        held, self._buffer = self._buffer, b""
        in_string = self._in_string
        if held:
            self._in_string = False  # by Esc, or by the first half of its end
        if held == b"\x1b" or self._STRING_OPENING.fullmatch(held):
            self._given_up = held
            self._deadline = time.monotonic() + _STRING_SECONDS
        return ["esc"] if held == b"\x1b" and not in_string else []


def open(path: Path, ai: bool = True) -> int:
    """Show the notebook until the user quits. Return the exit code.

    Without `ai`, hidden code is never sent to be explained.
    """
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("zoshyt: open needs a terminal", file=sys.stderr)
        return 1
    in_fd, out_fd = sys.stdin.fileno(), sys.stdout.fileno()
    images = Images()
    # Signals outermost, so that a second one cannot interrupt restoring the terminal.
    with _signals() as (wake_fd, caught):
        view = View(path, ai=ai)
        try:
            with _terminal(in_fd, out_fd, images):
                return _loop(view, images, in_fd, out_fd, wake_fd, caught)
        finally:
            view.close()


def _loop(
    view: View, images: Images, in_fd: int, out_fd: int, wake_fd: int, caught: set[int]
) -> int:
    keys = Keys()
    cell, typed = detect_cell_size(in_fd, out_fd)
    background, more = detect_background(in_fd, out_fd)
    typed += more
    view.shade = _shade(background) if background else None
    _fit_terminal(view, out_fd, cell)
    next_poll = 0.0
    while True:
        if stop := caught & _QUIT_SIGNALS:
            return 128 + min(stop)
        if signal.SIGWINCH in caught:
            caught.discard(signal.SIGWINCH)
            # The font size may have changed too. Without image support, asking takes 0.5 s.
            if view.cell:
                cell, more = detect_cell_size(in_fd, out_fd)
                typed += more
            _fit_terminal(view, out_fd, cell or view.cell)
        if time.monotonic() >= next_poll:
            view.poll()
            next_poll = time.monotonic() + _POLL_SECONDS
        if view.changed:
            view.changed = False
            view.publish()
            _write(out_fd, draw(view, images))
        wait = _ESCAPE_SECONDS if keys.pending else max(0.0, next_poll - time.monotonic())
        ready = select.select([in_fd, wake_fd], [], [], 0 if typed else wait)[0]
        events: list[str | Click] = []
        if wake_fd in ready:
            os.read(wake_fd, 1024)
        if in_fd in ready:
            data = _read(in_fd)
            if not data:
                return 128 + signal.SIGHUP
            typed += data
        if typed:
            events, typed = keys.feed(typed), b""
        elif not ready and keys.pending:
            events = keys.flush()
        # All events of one read share the next frame, so fast scrolling does not lag.
        for event in events:
            if event == "q" and not view.opened:
                return 0
            if isinstance(event, Click):
                view.click(*event)
            else:
                view.press(event)


def _shade(background: tuple[int, int, int]) -> str:
    """A colour a little lighter than a dark background, or a little darker than a light one."""
    towards = 255 if sum(background) < 3 * 128 else 0
    return "#" + "".join(f"{round(c + (towards - c) * _SHADE):02x}" for c in background)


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
