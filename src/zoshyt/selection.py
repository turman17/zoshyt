"""Which cell is selected in a pane, and which of its plots is zoomed, for other processes.

Each pane keeps one small file in the runtime directory and holds a lock on it while it lives.
The system frees the lock when a pane crashes, so a file without a lock means no pane.
"""

import fcntl
import hashlib
import os
import re
import time
import uuid
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path
from typing import NamedTuple, Self

from zoshyt import store
from zoshyt.store import NotebookError

# After a dot: the clean-up after a kernel deletes every file named "<notebook key>-*".
_SUFFIX = ".selection"
_PLOT = re.compile(r"(\d+) (\d+) ([0-9a-f]{64})")


class PlotMark(NamedTuple):
    """Which plot of a cell is zoomed: its place among the plots, from 1, and what it is."""

    position: int
    count: int
    digest: str

    @classmethod
    def of(cls, png: bytes, position: int, count: int) -> Self:
        return cls(position, count, hashlib.sha256(png).hexdigest())


class Publisher:
    """Tells other processes which cell is selected in this pane. Never raises OSError.

    If the file cannot be used, the pane works as usual but does not count as open.
    """

    def __init__(self, path: str | Path) -> None:
        self._fd: int | None = None
        self._file: Path | None = None
        self._published = ""  # the record in the file
        self._cell_id: str | None = None  # in that record,
        self._acted = 0  # and its time
        self._started = False  # whether a cell was published
        with suppress(OSError):
            _remove_crashed(path)
            self._open(path)

    def set(
        self, cell_id: str | None, plot: PlotMark | None = None, *, acted: int | None = None
    ) -> None:
        """Publish the selected cell, or None for no cell, and its zoomed plot.

        `acted` is when the user last chose something in this pane, by `time.monotonic_ns`, or 0.
        Without it, every other cell counts as chosen now, except the first: the pane starts there.
        """
        if self._fd is None:
            return
        if acted is None:
            acted = self._acted
            if self._started and cell_id != self._cell_id:
                acted = time.monotonic_ns()
        # The plot has a line of its own, as older versions take all of the first for the cell.
        place = " ".join(map(str, plot)) if plot else ""
        record = f"{acted} {cell_id or ''}\n{place}\n"
        if record == self._published:
            return
        # One write, so a reader sees the old record or the new one; the rest of a longer old
        # record stays behind the last newline. All processes share this clock, and nobody can
        # set it.
        with suppress(OSError):
            os.pwrite(self._fd, record.encode(), 0)
            self._published, self._cell_id, self._acted = record, cell_id, acted
            self._started |= cell_id is not None

    def close(self) -> None:
        """Stop counting as an open pane."""
        if self._fd is None:
            return
        with suppress(OSError):
            self._file.unlink(missing_ok=True)
        with suppress(OSError):
            os.close(self._fd)
        self._fd = None

    def _open(self, path: str | Path) -> None:
        name = f".{uuid.uuid4().hex}"
        file = store.runtime_path(path, f"{name}{_SUFFIX}")
        # Locked before it gets its real name, so nobody can take it for that of a crashed pane.
        new = store.runtime_path(path, f"{name}.new")
        fd = os.open(new, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.rename(new, file)
        except OSError:
            os.close(fd)
            new.unlink(missing_ok=True)
            raise
        self._fd, self._file = fd, file


def read(path: str | Path) -> str:
    """Return the id of the selected cell; see `read_with_plot`."""
    return read_with_plot(path)[0]


def read_with_plot(path: str | Path) -> tuple[str, PlotMark | None]:
    """Return the selected cell's id and its zoomed plot, from the pane where the user acted last.

    If that was in none of them, any of them counts.
    Raises NotebookError if the notebook is not open in a pane or no cell is selected there.
    """
    panes = [_parse(record) for _, record in _files(path) if record is not None]
    if not panes:
        raise NotebookError(f"{path}: not open in a pane")
    _, cell_id, plot = max(panes, key=lambda pane: pane[:2])
    if not cell_id:
        raise NotebookError(f"{path}: no cell is selected in the pane")
    return cell_id, plot


def _parse(record: str) -> tuple[int, str, PlotMark | None]:
    """Return when the user acted, the cell's id and the plot; a new pane has no cell."""
    line, _, place = record.partition("\n")
    acted, _, cell_id = line.partition(" ")
    # Behind the line of an older version can be the end of a longer one.
    found = _PLOT.fullmatch(place.rstrip("\n"))
    plot = PlotMark(int(found[1]), int(found[2]), found[3]) if found else None
    return int(acted or 0), cell_id, plot


def _remove_crashed(path: str | Path) -> None:
    for file, record in _files(path):
        if record is None:
            file.unlink(missing_ok=True)


def _files(path: str | Path) -> Iterator[tuple[Path, str | None]]:
    """Yield each pane's file and its record, or None if that pane is gone."""
    everything = store.runtime_path(path, "")
    for file in everything.parent.glob(f"{everything.name}.*{_SUFFIX}"):
        with suppress(FileNotFoundError), file.open(encoding="utf-8") as f:
            try:
                # Shared, so that two processes that look at once do not take each other for a pane.
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                yield file, f.readline() + f.readline()
            else:
                yield file, None
