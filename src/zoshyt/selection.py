"""Which cell is selected in a pane, for other zoshyt processes.

Each pane keeps one small file in the runtime directory and holds a lock on it while it lives.
The system frees the lock when a pane crashes, so a file without a lock means no pane.
"""

import fcntl
import os
import time
import uuid
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path

from zoshyt import store
from zoshyt.store import NotebookError

# After a dot: the clean-up after a kernel deletes every file named "<notebook key>-*".
_SUFFIX = ".selection"


class Publisher:
    """Tells other processes which cell is selected in this pane. Never raises OSError.

    If the file cannot be used, the pane works as usual but does not count as open.
    """

    def __init__(self, path: str | Path) -> None:
        self._fd: int | None = None
        self._file: Path | None = None
        self._published: str | None = None
        self._started = False  # whether a cell was published
        with suppress(OSError):
            _remove_crashed(path)
            self._open(path)

    def set(self, cell_id: str | None) -> None:
        """Publish the selected cell, or None for no cell; does nothing if it did not change.

        The first cell is where the pane starts, so it does not count as a move.
        """
        if self._fd is None or cell_id == self._published:
            return
        # One write, so a reader sees the old line or the new one; the rest of a longer old
        # line stays behind the newline. All processes share this clock, and nobody can set it.
        moved = time.monotonic_ns() if self._started else 0
        line = f"{moved} {cell_id or ''}\n"
        with suppress(OSError):
            os.pwrite(self._fd, line.encode(), 0)
            self._published = cell_id
            self._started = True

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
    """Return the id of the selected cell, from the open pane where the selection moved last.

    If it moved in none of them, any of them counts.
    Raises NotebookError if the notebook is not open in a pane or no cell is selected there.
    """
    panes = [_parse(line) for _, line in _files(path) if line is not None]
    if not panes:
        raise NotebookError(f"{path}: not open in a pane")
    _, cell_id = max(panes)
    if not cell_id:
        raise NotebookError(f"{path}: no cell is selected in the pane")
    return cell_id


def _parse(line: str) -> tuple[int, str]:
    """Return when the selection moved and the cell's id; a pane that just opened has no cell."""
    moved, _, cell_id = line.partition(" ")
    return int(moved or 0), cell_id


def _remove_crashed(path: str | Path) -> None:
    for file, line in _files(path):
        if line is None:
            file.unlink(missing_ok=True)


def _files(path: str | Path) -> Iterator[tuple[Path, str | None]]:
    """Yield each pane's file and its line, or None if that pane is gone."""
    everything = store.runtime_path(path, "")
    for file in everything.parent.glob(f"{everything.name}.*{_SUFFIX}"):
        with suppress(FileNotFoundError), file.open(encoding="utf-8") as f:
            try:
                # Shared, so that two processes that look at once do not take each other for a pane.
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                yield file, f.readline().rstrip("\n")
            else:
                yield file, None
