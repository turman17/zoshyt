"""The notebook pane, and the loop that keeps any pane up to date.

`View` holds all state of a notebook and never touches the terminal. `open_pane` reads keys and
signals, lets the pane look for changes, and writes a frame only when the pane changed. `Runner`
runs cells on threads of its own, which never touch the view: their outputs arrive through the file,
and how they ended through a queue. Explanations of code arrive through the file too: a `Request`
gets and saves some on its thread. While an editor is open for a cell, the loop stands still and the
threads go on.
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
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from functools import partial
from pathlib import Path
from queue import Empty, SimpleQueue
from types import FrameType
from typing import Any, NamedTuple

from nbformat import NotebookNode
from rich.segment import Segment
from rich.style import Style

from zoshyt import explain, store, updates
from zoshyt.pictures import Pictures
from zoshyt.selection import PlotMark, Publisher
from zoshyt.text import plain
from zoshyt.viewer import editor
from zoshyt.viewer.editor import Draft, EditorError
from zoshyt.viewer.kitty import Images, detect_background, detect_cell_size, detect_text_colour
from zoshyt.viewer.layout import CellSize
from zoshyt.viewer.pane import Pane, Sheet, Zoom
from zoshyt.viewer.render import Document, Full, Output, Page, Renderer, Row, join_streams, to_ansi
from zoshyt.viewer.texts import Formulas, Found, Key, Spot, ask

_POLL_SECONDS = 0.25
# How long the rest of an escape sequence may take to arrive.
_ESCAPE_SECONDS = 0.05
# How long and how large a late reply of the terminal may be. After that, input is keys again.
_STRING_SECONDS = 2.0
_STRING_BYTES = 4096
# Recover after an abandoned paste stops sending more than key-sized reads.
_PASTE_SECONDS = 2.0
_PASTE_START, _PASTE_END = b"\x1b[200~", b"\x1b[201~"
# How far the background of code is from the terminal's: 0 is the same, 1 is white or black.
_SHADE = 0.06
# How long the code of a cell must stay the same before it is explained: it may be half-written.
_SETTLE_SECONDS = 1.0
_ASK_AI = "Send code via Claude? y/n"
# How long quitting may wait for a kernel that is just being launched, and for `claude` to end.
_QUIT_SECONDS = 1.0

# Alternate screen, hidden cursor, no automatic wrap: a line that is too wide must not scroll.
# Then mouse buttons and wheel (1000), with coordinates as decimal numbers (1006).
_ENTER = b"\x1b[?1049h\x1b[?25l\x1b[?7l\x1b[?1000h\x1b[?1006h\x1b[?2004h"
_LEAVE = b"\x1b[?2004l\x1b[?1006l\x1b[?1000l\x1b[?2026l\x1b[0m\x1b[?7h\x1b[?25h\x1b[?1049l"
# Modes that an editor which did not end by itself may leave on: pasting as a block, mouse movement,
# and other codes for the arrow keys and the number pad.
_AFTER_EDITOR = b"\x1b[?2004l\x1b[?1002l\x1b[?1003l\x1b[?1l\x1b>"
# Beside the running cell; each part is shown for `_TICK_SECONDS`.
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
_TICK_SECONDS = 0.1
_QUIT_SIGNALS = {signal.SIGINT, signal.SIGTERM, signal.SIGHUP}


_WAITING, _RUNNING = Style(color="yellow"), Style(color="yellow", bold=True)
_DONE = "✓", Style(color="green", bold=True)
_FAILED = "✗", Style(color="red", bold=True)


class Click(NamedTuple):
    """A press of the left mouse button; row and column count from 0."""

    row: int
    column: int


class Report(NamedTuple):
    """News for the status line; `cell_id` is the cell whose run ended, if it is about one."""

    cell_id: str | None
    text: str
    mark: tuple[str, Style] | None = None  # to show beside the cell


class Edit(NamedTuple):
    """A cell that is open in the person's editor, and the text it had then.

    Or a new cell, which has none yet, to go below the one with this id.
    """

    cell_id: str
    source: str
    only_in: NotebookNode | None  # the notebook then, if the id alone could mean another cell now
    argv: list[str]
    draft: Draft
    is_new: bool = False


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
                    self._reports.put(Report(job.cell_id, *ended))

    def _stop(self, job: Job, started: bool) -> bool:
        """Note how far a run is, and return whether to stop it; see `kernel.execute`."""
        with self._lock:
            if job not in self._jobs:
                return True
            job.sent, job.started = True, started
            return job.stopped

    def _execute(self, job: Job) -> tuple[str, tuple[str, Style] | None]:
        """Run a cell and return how it ended, to be read after its number, and its mark."""
        cell_id = job.cell_id
        try:
            from zoshyt import kernel  # here, because it takes long to load

            result = kernel.execute(self._path, cell_id, partial(self._stop, job))
        except Exception as e:  # a traceback would end up in the middle of the pane
            return f": {_reason(e, self._path).replace(f'cell {cell_id}', 'the cell')}", _FAILED
        match result.outcome:
            case kernel.Outcome.OK:
                return " done", _DONE
            case kernel.Outcome.FAILED:
                errors = [o for o in result.outputs if o.output_type == "error"]
                if not errors:
                    return " failed", _FAILED
                value = _first_line(errors[-1].evalue)
                name = _first_line(errors[-1].ename)
                return f" failed: {name}" + (f": {value}" if value else ""), _FAILED
            case _:
                return " was interrupted", None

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


class View(Pane):
    """A pane with a notebook: folding, running and explaining cells, and the last good notebook.

    Without `ai`, hidden code is never sent to be explained.
    """

    _ITEM = "cell"
    _PASTE_HINT = "Paste ignored · e edit cell"
    _HINTS = "z open  c code  ↑↓ cell  q quit  r run  e edit  b add  ⏎ fold  i interrupt  g/G ends"
    _NOTHING = "no plot or shortened output in view"
    _NUMBERS_PLOTS = True
    needs_text_colour = True  # for formulas and diagrams, which can arrive later

    def __init__(self, path: Path, *, ai: bool = True) -> None:
        super().__init__(path.name)
        self.path = path
        self._hidden = False  # whether code cells are folded, except
        self._toggled: set[str] = set()  # these, by id, which are the other way round
        self._note = ""  # about the file; stays until the file is good again
        self._empty_hint = False  # the file is missing or has loaded successfully
        self._ended: Report | None = None  # the last run; the next key clears it
        self.edit: Edit | None = None  # for the loop, which starts the editor and waits for it
        self._kept = ""  # where a text is that was not saved; the next key clears it
        self._edited: str | None = None  # the cell just edited or added; the next key clears it
        self._runner = Runner(path)
        self._publisher: Publisher | None = None
        self._acted = 0  # when the user last selected, opened, closed, pinned or flipped
        self._step = 0  # of the mark beside the running cell
        self._runs: list[str] = []  # cells to run, by id; the first one is running
        self._consent: bool | None = None if ai else False
        self._confirm_ai = False
        # Code without an explanation, as (cell id, code), and since when it is like that.
        self._unexplained: dict[tuple[str, str], float] = {}
        self._asked: set[tuple[str, str]] = set()  # to explain, since code was hidden
        self._request: Request | None = None  # at most one at a time, for some of these
        self._problem = ""  # why no more is asked for; stays until code is shown or hidden
        self._stamp: tuple[int, int, int] | None = None
        self._nb: NotebookNode | None = None
        self._places: set[str] = set()  # ids that are not in the file
        self._skipped: dict[str, str | None] = {}  # the warning above its outputs, by cell id
        self._pictures = Pictures()  # which starts no helper until one is drawn
        self._formulas = Formulas(self._pictures)
        self._near: set[str] = set()  # the cells whose pictures are drawn
        self._renderer = Renderer(self._formulas)

    def close(self) -> None:
        """Abandon the runs and stop counting as open; the process must end after this."""
        if self.edit:
            self.edit.draft.close()
        if self._request:
            self._request.cancel()
        if self._publisher:
            self._publisher.close()  # before waiting: ending the rest can take a while
        self._formulas.close()
        if self._request:
            self._request.wait()
        self._runner.close()

    def publish(self) -> None:
        """Tell other processes which cell and plot are selected, once the notebook was loaded."""
        if self._nb is None:
            return
        if self._publisher is None:
            self._publisher = Publisher(self.path)
        zoom, plot = self._zoom, None
        if zoom and not zoom.old and not self._on_pin:
            plot = PlotMark.of(zoom.png, zoom.number + 1, zoom.count)
        self._publisher.set(self.selected, plot, acted=self._acted)

    # Events

    def poll(self) -> None:
        """Take in what the threads did and a changed file, and ask for explanations."""
        self._take_reports()
        if self._formulas.poll():
            self._refresh()  # before the file is read: what is new there may be followed
        self._show_external()
        self._end_request()  # before the file is read, which then has the new explanations
        self._reload()
        self._finish_old_zoom()
        self._load_near()
        self._explain()

    def _take_reports(self) -> None:
        for report in self._runner.reports():
            if report.cell_id is None:
                self._message = report.text
            else:
                self._runs.remove(report.cell_id)
                self._message, self._ended = "", report
            self.changed = True

    def resize(self, columns: int, lines: int, cell: CellSize | None) -> None:
        edited = self._edited if self.selected == self._edited else None
        super().resize(columns, lines, cell)
        # Herdr can resize the pane just after the editor. That must not push the cell out of view,
        # nor a part of it, unless it is too tall anyway.
        if edited and not self.opened:
            index = self._ids.index(edited)
            start, end = self._extent(index)
            if self.selected != edited or end - start <= self._pane_rows:
                self._select(index)
        self._load_near()

    def press(self, key: str) -> None:
        if self._confirm_ai and key in ("y", "n"):
            self._consent = key == "y"
            self._confirm(False)
            return
        if self._kept and not key.startswith("wheel"):  # which a trackpad also sends by accident
            self._kept, self.changed = "", True
        before = self.selected, self.opened, self._pin, self._on_pin
        pins = key == "p" and self._zoom is not None and not self._on_pin  # maybe the same again
        super().press(key)
        if pins or (self.selected, self.opened, self._pin, self._on_pin) != before:
            self._acted, self.changed = time.monotonic_ns(), True
        self._load_near()

    def click(self, row: int, column: int) -> None:
        if self.opened or self._item_at(row) is not None:
            # Also on the selected cell: another pane may have been used since.
            self._acted, self.changed = time.monotonic_ns(), True
        super().click(row, column)
        self._load_near()

    def _reload(self, *, stay: bool = False) -> None:
        """Take in a changed file; on an error keep the last good notebook.

        With `stay`, new content at the end is not followed.
        """
        try:
            info = self.path.stat()
            stamp = (info.st_mtime_ns, info.st_size, info.st_ino)
            if stamp == self._stamp:
                return
            nb, places = store.load_with_places(self.path)
        except (OSError, store.NotebookError) as e:
            self._stamp = None  # try again at the next poll, even if the file looks the same
            missing = isinstance(e, FileNotFoundError)
            if not missing:
                # Short: advice after a semicolon does not fit in the status line.
                note = str(e).removeprefix(f"{self.path}: ").partition(";")[0]
            elif self._nb is None:
                note = "waiting for the file"
            else:
                note = "file is missing"
            if (note, missing) != (self._note, self._empty_hint):
                self._note, self._empty_hint = note, missing
                if not self._ids:
                    self._show([], self._lay_out(), follow=False)
                self.changed = True
            return
        # A notebook that was there from the start opens at the top.
        first = self._nb is None and not self._note
        self._stamp, self._places, self._note = stamp, places, ""
        self._empty_hint = True
        now = time.monotonic()
        self._unexplained = {
            (cell.id, cell.source): self._unexplained.get((cell.id, cell.source), now)
            for cell in nb.cells
            if cell.cell_type == "code" and cell.source.strip() and store.about(cell) is None
        }
        self._skipped = {cell.id: store.skip_note(cell) for cell in nb.cells}
        follow = not first and not stay and self._at_bottom()
        if self._nb is not None and _content(nb) == _content(self._nb):
            # Only explanations or warnings about skipped results arrived.
            chosen = self._selected
            first_seen, last_seen = self._seen() if self._ids else (0, 0)
            self._take(nb, follow=self._stays_at_end())
            if not self.opened and self._selected != chosen:
                if first_seen <= chosen <= last_seen:
                    self._select(chosen)  # the texts above pushed it out of view
                else:
                    self._selected = chosen  # a formula had done that before
        else:
            self._take(nb, follow=follow)
        self.changed = True

    def _act(self, key: str) -> None:
        if key == "c":
            self._hide_code()  # also before there are cells
        elif not self._ids:
            return
        elif key == "enter":
            self._fold()
        elif key == "r":
            self._run()
        elif key == "e":
            self._edit()
        elif key == "b":
            self._insert()
        elif key == "i":
            self._message = "interrupting"
            self._runner.interrupt()
        else:
            super()._act(key)

    def _click_number(self) -> None:
        self._fold()

    def _draw(self, key: Key) -> Found | None:
        return ask(self._pictures, key)

    def _state(self) -> tuple[object, ...]:
        folding = self._hidden, len(self._toggled)
        return *super()._state(), self._ended, *folding, len(self._runs), self.edit

    # Layout

    def _lay_out(self) -> Page:
        if self._nb is None or not self._nb.cells:
            if not self._empty_hint:
                return Page([], [], [], [])
            name = self.path.name
            return self._empty_page(
                str(self.path.parent.resolve()),
                ("echo", "print(1)"),
                ("zoshyt", "add", "--", name) if name.isprintable() else None,
            )
        folded = {
            cell.id
            for cell in self._nb.cells
            if cell.cell_type == "code" and (cell.id in self._toggled) != self._hidden
        }
        self._note_top()
        return self._renderer.render(
            self._nb,
            self._columns,
            self._pane_rows,
            self.cell,
            folded,
            shade=self.shade,
            text_colour=self.text_colour,
            background=self.background,
            near=self._near,
            skipped=self._skipped,
        )

    def _refresh(self) -> None:
        """Lay out the same cells with other pictures, keeping the place and the selection."""
        if self._nb is None:
            return
        chosen = self._selected
        self._take(self._nb, follow=self._stays_at_end())
        self._selected = chosen  # also if it is out of view now
        self.changed = True

    def _load_near(self) -> None:
        """Get the pictures that came near the view, and let go of others."""
        with_pictures = self._formulas.cells
        near = self._in_reach() & with_pictures if with_pictures else set()
        if near != self._near:
            self._near = near
            self._refresh()

    def _spot_in(self, item_id: str, row: int) -> Spot | None:
        return self._formulas.spot_in(item_id, row)

    def _row_in(self, item_id: str, spot: Spot) -> int | None:
        return self._formulas.row_in(item_id, spot)

    def _take(self, nb: NotebookNode, *, follow: bool) -> None:
        self._nb = nb
        self._show([cell.id for cell in nb.cells], self._lay_out(), follow=follow)

    def _fold(self) -> None:
        if self._nb is None or self._nb.cells[self._selected].cell_type != "code":
            return
        self._toggled ^= {self._ids[self._selected]}
        self._page = self._lay_out()
        # The cell's start stays in place, or comes into view if it was above the pane.
        self._scroll_to(min(self.scroll, self._page.starts[self._selected]))

    def _hide_code(self) -> None:
        """Fold every code cell, or show all code again."""
        self._hidden = not self._hidden
        self._confirm(False)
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
        self._page = self._lay_out()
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
        if (
            self._consent is False
            or not self._hidden
            or self._request
            or self._problem
            or self._note
        ):
            self._confirm(False)
            return
        settled = time.monotonic() - _SETTLE_SECONDS
        cells = [
            cell
            for cell, since in self._unexplained.items()
            if since <= settled and cell not in self._asked and cell[0] not in self._toggled
        ]
        batch = next(explain.batches(cells), None)
        self._confirm(bool(batch) and self._consent is None)
        if batch and self._consent:
            self._asked.update(batch)
            self._request = Request(self.path, batch)

    def _confirm(self, ask: bool) -> None:
        if self._confirm_ai != ask:
            self._confirm_ai, self.changed = ask, True

    def _ai_question(self) -> str:
        # Leave room for the status line's leading space and truncation mark.
        if self._columns < len(_ASK_AI) + 2:
            return "Claude · send code y/n"
        return f"{_ASK_AI} · Anthropic or configured provider"

    def _explain_state(self) -> str:
        """How many explanations are still to come, or why there are none."""
        if self._confirm_ai:
            return self._ai_question()
        if not self._consent or not self._hidden or self._problem:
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

    def tick(self, now: float) -> tuple[int, str] | None:
        """The number of the running cell, with its mark one step further."""
        self._step = round(now / _TICK_SECONDS) % len(SPINNER)
        if self.opened or not self._runs or not self._number_width():
            return None
        row = self._first_row(self._runs[0])
        if row is None:
            return None
        return row, to_ansi(self._mark(self._page.rows[self.scroll :][: self._pane_rows])[row][:2])

    def _first_row(self, cell_id: str) -> int | None:
        """The row of the pane where a cell starts, if that is in view."""
        if cell_id not in self._ids:
            return None
        row = self._page.starts[self._ids.index(cell_id)] - self.scroll
        return row if 0 <= row < self._pane_rows else None

    def _mark(self, rows: list[Row]) -> list[Row]:
        """Also show in the number column which cell runs, which wait, and how the last ended."""
        rows = super()._mark(rows)
        if not self._number_width():
            return rows
        marks = {cell_id: ("*", _WAITING) for cell_id in self._runs}
        if self._runs:
            marks[self._runs[0]] = SPINNER[self._step], _RUNNING
        if self._ended and self._ended.cell_id not in marks and self._ended.mark:
            marks[self._ended.cell_id] = self._ended.mark
        for cell_id, (mark, style) in marks.items():
            row = self._first_row(cell_id)
            if row is None or row >= len(rows):
                continue
            label, *rest = rows[row]
            text = label.text
            # Beside the number, or in its place if it is too long for that.
            at = 0 if text.startswith(" ") else len(text) - 2
            rows[row] = [
                Segment(" " * at + mark, style),
                Segment(text[at + 1 :], label.style),
                *rest,
            ]
        return rows

    # Editing

    def _edit(self) -> None:
        """Get everything ready for the loop to open the selected cell in the editor."""
        if self._nb is None:
            return
        cell = self._nb.cells[self._selected]
        ending = {"code": "py", "markdown": "md"}.get(cell.cell_type)
        if ending is None:
            self._message = f"{self._name(cell.id)} is {cell.cell_type}; it cannot be edited here"
            return
        try:
            argv = editor.command()
            draft = Draft(cell.source, f"cell-{self._selected + 1}.{ending}")
        except EditorError as e:
            self._message = str(e)
            return
        # Without an id in the file, the text tells which cell it is, unless there are twins.
        twins = [c for c in self._nb.cells if c.source == cell.source]
        only_in = self._nb if cell.id in self._places and len(twins) > 1 else None
        self.edit = Edit(cell.id, cell.source, only_in, argv, draft)

    def _insert(self) -> None:
        """Get everything ready for the loop to open a new cell in the editor."""
        if self._nb is None:
            return
        try:
            argv = editor.command()
            draft = Draft("", "new-cell.py")
        except EditorError as e:
            self._message = str(e)
            return
        cell_id = self._ids[self._selected]
        only_in = self._nb if cell_id in self._places else None
        self.edit = Edit(cell_id, "", only_in, argv, draft, is_new=True)

    def finish_edit(self, problem: str) -> None:
        """Save what was written in the editor, or say where it is kept if that cannot be.

        With a `problem` of the editor, nothing is saved.
        """
        if self.edit is None:
            return
        (cell_id, source, only_in, _, draft, is_new), self.edit = self.edit, None
        self._take_reports()  # of runs that ended meanwhile, which would replace the message
        done = ""
        try:
            if not problem:
                text = draft.text()
                if is_new:
                    if not text.strip():
                        done = "nothing added"
                    elif new_id := store.insert_below(self.path, cell_id, text, only_in=only_in):
                        cell_id, done = new_id, "added"
                        self._acted = time.monotonic_ns()  # it will be selected
                elif text == source:
                    done = "not changed"
                elif store.replace_source(
                    self.path, cell_id, text, expected=source, only_in=only_in
                ):
                    done = "saved"
        except EditorError as e:
            problem = str(e)
        except (store.NotebookError, OSError, ValueError) as e:  # the last: text that is no Unicode
            problem = _reason(e, self.path)
        self._reload(stay=True)
        if cell_id in self._ids and cell_id != self.selected:
            self._select(self._ids.index(cell_id))
        self._edited = self.selected
        if done:
            draft.remove()
            self._message = done if done == "nothing added" else f"{self._name(cell_id)} {done}"
        else:
            is_there = cell_id in self._ids
            what = f"{self._name(cell_id)} changed" if is_there else "the cell was deleted"
            if is_new and only_in:
                what = "the notebook changed"
            self._message = problem or f"{what} meanwhile"
            if kept := draft.close():
                self._kept = f"your text: {kept}"
        self.changed = True

    # Opened outputs

    def _find_zoomed(self, zoom: Zoom) -> Zoom | None:
        """Keep the former plot until we know the rerun ended."""
        found = super()._find_zoomed(zoom)
        return found or (zoom._replace(old=True) if zoom.cell_id in self._ids else None)

    def _finish_old_zoom(self) -> None:
        if not self._zoom or not self._zoom.old:
            return
        cell_id = self._zoom.cell_id
        if cell_id in self._runs or cell_id == store.running_cell(self.path):
            return
        self._reload()  # the run may have saved its last output since the last read
        if self._zoom and self._zoom.old:
            self._close_opened()
            self.changed = True

    def _full(self, output: Output) -> Full:
        if isinstance(output.content, Document):
            return self._formulas.full(output.cell_id, self._columns)
        return super()._full(output)

    def _opened_spot(self, row: int) -> Spot | None:
        return self._formulas.spot(row)

    def _opened_row(self, spot: Spot) -> int:
        return self._formulas.row_of(spot)

    def _find_opened(self, sheet: Sheet) -> Sheet | None:
        if isinstance(sheet.output.content, Document):
            return self._find_text(sheet)
        return super()._find_opened(sheet)

    def _source(self, item_id: str) -> str:
        return self._nb.cells[self._ids.index(item_id)].source

    def _is_earlier(self, item_id: str) -> bool:
        return self._skipped.get(item_id) is not None

    def _may_return(self, sheet: Sheet) -> bool:
        """A run first clears the outputs of its cell, so one that is missing stays as it was."""
        cell = self._nb.cells[self._ids.index(sheet.output.cell_id)]
        replaced = sheet.output.number < len(join_streams(cell.get("outputs", [])))
        return not replaced and cell.source == sheet.source

    # The status line

    def _clear_news(self) -> None:
        super()._clear_news()
        self._ended = self._edited = None

    def _end_state(self) -> str:
        return self._name(self._ended.cell_id) + self._ended.text if self._ended else ""

    def _news(self) -> list[str]:
        ended, explaining = self._end_state(), self._explain_state()
        return [self._kept, self._run_state(), ended, *super()._news(), explaining, self._note]

    def _urgent(self) -> list[str]:
        """In a narrow pane, a text to rescue and how the run ended matter more than the place."""
        if self._kept:
            where = self._kept
            short = re.sub(r"/(cell-\d+|new-cell)\.\w+$", "", where.removeprefix("your text: "))
            if len(where) + 2 > self._columns > len(short):  # with a space before, `…` after
                where = short  # the folder is enough to find it
            return [where, self._message, self._end_state()]
        if self._confirm_ai:
            return [self._ai_question()]
        return [self._end_state(), self._run_state()] if self._ended else []


def _content(nb: NotebookNode) -> list[tuple[str, str, str, list[NotebookNode]]]:
    """Everything that the pane shows of a notebook, except what is in the metadata."""
    return [(c.id, c.cell_type, c.source, c.get("outputs", [])) for c in nb.cells]


def _first_line(text: str) -> str:
    """The first line with text in it, without terminal codes."""
    return next((line.strip() for line in plain(text).splitlines() if line.strip()), "")


def _reason(error: Exception, path: Path) -> str:
    """The first line of an error, without the folder that the pane is about anyway."""
    folder = os.path.realpath(path.parent)
    text = str(error).removeprefix(f"{path}: ").replace(f"{folder}/", "")
    return _first_line(text).removesuffix(":") or type(error).__name__


def draw(view: Pane, images: Images) -> bytes:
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
        b"\x03": "interrupt-terminal",
    }
    _TOKEN = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]|\x1bO.|[^\x1b]", re.DOTALL)
    _PARTIAL = re.compile(rb"\x1b(?:\[[0-?]*[ -/]*|[OP\]X^_])?")
    _STRING = re.compile(rb"\x1b[P\]X^_](?=.)", re.DOTALL)
    # A string ends with one of the first two. Another escape code breaks it off.
    _STRING_END = re.compile(rb"\x03|\x07|\x1b\\|\x1b")
    # After a pause, the start of a string looks like Esc or Alt with a key. These tell that it
    # was a string after all: what replies go on with, which no key does.
    _STRING_OPENING = re.compile(rb"\x1b[P\]X^_]")
    _LATE_STRING = re.compile(rb"\x1b(?:\][0-9]|P[0-9>!$|+]|_G)")

    _MOUSE_PRESS = re.compile(rb"\x1b\[<(\d{1,5});(\d{1,5});(\d{1,5})M")
    _MOUSE_BYTES = len(b"\x1b[<99999;99999;99999M")
    # Shift, Alt and Ctrl are added to the button number.
    _MODIFIERS = 4 | 8 | 16
    _WHEEL = {64: "wheelup", 65: "wheeldown", 66: "wheelleft", 67: "wheelright"}

    def __init__(self) -> None:
        self._buffer = b""
        self._given_up = b""  # by `flush`: Esc or the opening of a string
        self._in_string = False
        self._string_bytes = 0
        self._deadline = 0.0  # for the last two
        self._paste_tail: bytes | None = None
        self._paste_deadline = 0.0

    @property
    def pending(self) -> bool:
        """Whether an unfinished sequence is waiting for more input."""
        return bool(self._buffer)

    def feed(self, data: bytes) -> list[str | Click]:
        """Return the keys and clicks completed by `data`."""
        now = time.monotonic()
        if now >= self._paste_deadline:
            self._paste_tail = None
        elif self._paste_tail is None:
            return []  # the fixed interval after the closer
        if now > self._deadline:
            self._in_string, self._given_up = False, b""
        late, self._given_up = self._given_up + data, b""
        if late != data:
            if self._STRING_OPENING.fullmatch(late):
                self._given_up = late
                return []
            if (
                self._LATE_STRING.match(late)
                or late.startswith(_PASTE_START)
                or _PASTE_START.startswith(late)
            ):
                data = late
            elif late.startswith(b"\x1b\\"):
                data = late[2:]  # the end of a string
        data = self._buffer + data
        self._buffer = b""
        events: list[str | Click] = []
        at = 0
        while at < len(data):
            if self._paste_tail is not None:
                chunk = data[at:]
                paste = self._paste_tail + chunk
                if _PASTE_END in paste:
                    self._paste_tail = None
                    self._paste_deadline = now + _ESCAPE_SECONDS
                else:
                    # Keep enough bytes to recognise a split closer.
                    self._paste_tail = paste[-(len(_PASTE_END) - 1) :]
                    if len(chunk) > self._MOUSE_BYTES:
                        self._paste_deadline = now + _PASTE_SECONDS
                break
            if data.startswith(_PASTE_START, at):
                at += len(_PASTE_START)
                self._paste_tail = b""
                self._paste_deadline = now + _PASTE_SECONDS
                events.append("paste")
            elif self._in_string:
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
        return found.start() if found[0] == b"\x03" else end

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
        if held and (_PASTE_START.startswith(held) or self._STRING_OPENING.fullmatch(held)):
            self._given_up = held
            self._deadline = time.monotonic() + _STRING_SECONDS
        return ["esc"] if held == b"\x1b" and not in_string else []


def open(path: Path, ai: bool = True) -> int:
    """Show the notebook until the user quits. Return the exit code.

    Without `ai`, hidden code is never sent to be explained.
    """
    return open_pane(partial(View, path, ai=ai), "open")


def open_pane(make: Callable[[], Pane], command: str) -> int:
    """Show the pane that `make` returns until the user quits. Return the exit code.

    `command` is what the user typed after `zoshyt`, for the error without a terminal.
    """
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(f"zoshyt: {command} needs a terminal", file=sys.stderr)
        return 1
    in_fd, out_fd = sys.stdin.fileno(), sys.stdout.fileno()
    images = Images()
    # Signals outermost, so that a second one cannot interrupt restoring the terminal.
    with _signals() as (wake_fd, caught):
        view = make()
        try:
            with _terminal(in_fd, out_fd, images) as saved:
                return _loop(view, images, in_fd, out_fd, wake_fd, caught, saved)
        finally:
            view.close()


def _loop(
    view: Pane,
    images: Images,
    in_fd: int,
    out_fd: int,
    wake_fd: int,
    caught: set[int],
    saved: list[Any],
) -> int:
    keys, check = Keys(), updates.Check()
    cell, typed = detect_cell_size(in_fd, out_fd)
    background, more = detect_background(in_fd, out_fd)
    typed += more
    view.shade = _shade(background) if background else None
    if view.needs_text_colour and cell:  # without images, nothing is drawn in it
        colour, more = detect_text_colour(in_fd, out_fd)
        typed += more
        view.text_colour = _text_colour(colour, background)
        view.background = _background(background, view.text_colour)
    _fit_terminal(view, out_fd, cell)
    next_poll = 0.0
    while True:
        if stop := caught & _QUIT_SIGNALS:
            return 128 + min(stop)
        if signal.SIGWINCH in caught:
            caught.discard(signal.SIGWINCH)
            typed += _refit(view, in_fd, out_fd)
        if time.monotonic() >= next_poll:
            view.poll()
            if news := check.take():
                view.notify(news)
            next_poll = time.monotonic() + _POLL_SECONDS
        if view.changed:
            view.changed = False
            view.publish()
            _write(out_fd, draw(view, images))
        moving = view.tick(time.monotonic())
        if moving:
            _write(out_fd, f"\x1b[{moving[0] + 1};1H\x1b[0m{moving[1]}".encode())
        wait = _ESCAPE_SECONDS if keys.pending else max(0.0, next_poll - time.monotonic())
        if moving:
            wait = min(wait, _TICK_SECONDS)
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
            if event == "interrupt-terminal":
                return 128 + signal.SIGINT
            if event == "paste":
                view.paste_ignored()
                continue
            if event == "q" and not view.opened:
                return 0
            if isinstance(event, Click):
                view.click(*event)
            else:
                view.press(event)
            if isinstance(view, View) and view.edit:
                problem = _run_editor(view.edit, images, in_fd, out_fd, caught, saved)
                if not caught & _QUIT_SIGNALS:
                    # Only the editor was told about a new size.
                    typed = _refit(view, in_fd, out_fd)
                    view.finish_edit(problem)
                    next_poll = 0.0
                break  # keys typed after this one were for the editor


def _run_editor(
    edit: Edit, images: Images, in_fd: int, out_fd: int, caught: set[int], saved: list[Any]
) -> str:
    """Lend the terminal to the editor, as it was before the pane. Return what went wrong, if any.

    If the pane has to end meanwhile, so does the editor, and `_terminal` does the rest.
    """
    ours = termios.tcgetattr(in_fd)
    _write(out_fd, images.clear() + _LEAVE)  # so every image is sent again afterwards
    termios.tcsetattr(in_fd, termios.TCSADRAIN, saved)
    try:
        stopped = partial(caught.intersection, _QUIT_SIGNALS)
        code = editor.run(edit.argv, edit.draft.file, in_fd, stopped)
        problem = f"not saved: the editor ended with {code}" if code else ""
    except EditorError as e:
        problem = str(e)
    with suppress(OSError):  # the terminal may be gone
        _write(out_fd, _AFTER_EDITOR)
    if not caught & _QUIT_SIGNALS:
        termios.tcsetattr(in_fd, termios.TCSAFLUSH, ours)  # whatever the editor left behind
        _write(out_fd, _ENTER)
    return problem


def _shade(background: tuple[int, int, int]) -> str:
    """A colour a little lighter than a dark background, or a little darker than a light one."""
    towards = 255 if sum(background) < 3 * 128 else 0
    return "#" + "".join(f"{round(c + (towards - c) * _SHADE):02x}" for c in background)


def _text_colour(
    colour: tuple[int, int, int] | None, background: tuple[int, int, int] | None
) -> str:
    """The terminal's text colour, or one that can be read on its background."""
    if colour is None:
        is_light = background is not None and sum(background) >= 3 * 128
        return "#222222" if is_light else "#dddddd"
    return _hex(colour)


def _background(background: tuple[int, int, int] | None, text_colour: str) -> str:
    """The terminal's background, or one on which its text can be read."""
    if background is None:
        is_light = sum(bytes.fromhex(text_colour[1:])) >= 3 * 128
        return "#000000" if is_light else "#ffffff"
    return _hex(background)


def _hex(colour: tuple[int, int, int]) -> str:
    return "#" + "".join(f"{part:02x}" for part in colour)


def _refit(view: Pane, in_fd: int, out_fd: int) -> bytes:
    """Lay out for the terminal's size now. Return other input that arrived meanwhile."""
    cell, typed = view.cell, b""
    # The font size may have changed too. Without image support, asking takes 0.5 s.
    if cell:
        cell, typed = detect_cell_size(in_fd, out_fd)
    _fit_terminal(view, out_fd, cell or view.cell)
    return typed


def _fit_terminal(view: Pane, out_fd: int, cell: CellSize | None) -> None:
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
def _terminal(in_fd: int, out_fd: int, images: Images) -> Iterator[list[Any]]:
    """Use the alternate screen without line input, and put everything back at the end.

    Yields the settings that the terminal had before.
    """
    saved = termios.tcgetattr(in_fd)
    try:
        # Read Ctrl+C ourselves so a pasted control byte cannot signal or flush the tty.
        mode = termios.tcgetattr(in_fd)
        tty.cfmakecbreak(mode)
        mode[3] &= ~(termios.ISIG | termios.IEXTEN)
        mode[0] &= ~(termios.IXON | termios.IXOFF)
        termios.tcsetattr(in_fd, termios.TCSAFLUSH, mode)
        _write(out_fd, _ENTER)
        yield saved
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
