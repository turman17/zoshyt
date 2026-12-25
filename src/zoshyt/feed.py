"""The feed of a project: its cards, kept in `.zoshyt/`; the only module that touches that folder.

One JSON object per line, oldest first. Every change locks, re-reads and atomically replaces the
file, so a reader never sees a partial file and several panes and `zoshyt post` lose nothing.
The folder may come with a cloned project, so its content is untrusted and links are not followed.
"""

import errno
import fcntl
import json
import os
import re
import stat
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path

MAX_CARDS = 200
_FOLDER = ".zoshyt"
_FILE = "feed.jsonl"
_TEMP = "feed.jsonl.tmp"
_VERSION = 1
_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
_MAX_TIME = 253_000_000_000  # the year 9987: later ones are not dates any more

type Stamp = tuple[int, ...]  # changes whenever the file does


class FeedError(Exception):
    """A problem with the feed, with a short message meant for the user."""


@dataclass(frozen=True, slots=True)
class Card:
    """One card. Exactly one of `note`, `file` and `count` is set.

    `file` is relative to the project if it is inside, so `root / card.file` always works.
    `count` is for "N files changed". The text is untrusted: clean it before showing it.
    """

    id: str
    time: float
    note: str | None = None
    file: Path | None = None
    stamp: Stamp | None = None  # set together with `file`
    count: int | None = None


def project_root(start: Path) -> Path:
    """Return the nearest folder upwards with a feed, else the git root, else `start` itself."""
    start = start.resolve()
    for name in (_FOLDER, ".git"):
        for folder in (start, *start.parents):
            # A link counts too: using it is an error, not a reason to pick another folder.
            if os.path.lexists(folder / name):
                return folder
    return start


def feed_path(root: Path) -> Path:
    """Return the project's feed file, which may not exist yet."""
    return root / _FOLDER / _FILE


def load(root: Path) -> list[Card]:
    """Return the last cards, oldest first; none if there is no feed. Never writes.

    Skips lines that are damaged or from a newer version.
    """
    with _errors(root):
        try:
            folder = _open_folder(root)
        except FileNotFoundError:
            return []
        try:
            return [card for _, card in _read(folder) if card is not None][-MAX_CARDS:]
        finally:
            os.close(folder)


def add_note(root: Path, text: str) -> Card:
    """Add a note, given as Markdown."""
    if not text.strip():
        raise FeedError("the note is empty")
    return _add(root, _new_card(note=text))


def add_file(root: Path, path: Path, stamp: Stamp) -> Card:
    """Add a file's card, or move it to the end with the new stamp; it keeps its id.

    Changes nothing if the card has this stamp already: two panes may report the same file.
    A relative path starts at the project, not at the current folder.
    """
    root = root.resolve()
    path = root / path
    # Only the folder is resolved: a file that is a link keeps the name it was given by.
    path = path.parent.resolve() / path.name
    if path.is_relative_to(root):
        path = path.relative_to(root)
    return _add(root, _new_card(file=path, stamp=tuple(stamp)))


def add_count(root: Path, n: int) -> Card:
    """Add a card that says that `n` files changed."""
    return _add(root, _new_card(count=n))


def _new_card(
    *,
    note: str | None = None,
    file: Path | None = None,
    stamp: Stamp | None = None,
    count: int | None = None,
) -> Card:
    return Card(uuid.uuid4().hex, time.time(), note, file, stamp, count)


def _add(root: Path, card: Card) -> Card:
    with _errors(root):
        with suppress(FileExistsError):
            (root / _FOLDER).mkdir(mode=0o700)
        folder = _open_folder(root)
        try:
            fcntl.flock(folder, fcntl.LOCK_EX)  # until the folder is closed
            _ignore_in_git(folder)
            entries = _read(folder)
            if card.file is not None:
                old = next((c for _, c in entries if c is not None and c.file == card.file), None)
                if old is not None:
                    if old.stamp == card.stamp:
                        return old
                    card = replace(card, id=old.id)
                    entries = [e for e in entries if e[1] is None or e[1].file != card.file]
            lines = [line for line, _ in entries] + [_format(card)]
            _write(folder, b"".join(line + b"\n" for line in lines[-MAX_CARDS:]))
            return card
        finally:
            os.close(folder)


@contextmanager
def _errors(root: Path) -> Iterator[None]:
    try:
        yield
    except OSError as e:
        raise FeedError(f"{feed_path(root)}: cannot use the feed: {e.strerror}") from e


# Files are opened by name inside the open folder, so nobody can put a link in the way meanwhile.


def _open_folder(root: Path) -> int:
    path = root / _FOLDER
    try:
        return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as e:
        if e.errno in (errno.ENOTDIR, errno.ELOOP):
            raise FeedError(f"{path}: not a folder") from e
        raise


def _ignore_in_git(folder: int) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    with (
        suppress(FileExistsError),
        open(os.open(".gitignore", flags, 0o600, dir_fd=folder), "w") as f,
    ):
        f.write("*\n")


def _read(folder: int) -> list[tuple[bytes, Card | None]]:
    """Return the usable lines with their cards; a line of a newer version has None."""
    # Without O_NONBLOCK, opening a pipe would wait for a writer.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(_FILE, flags, dir_fd=folder)
    except FileNotFoundError:
        return []
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise FeedError(f"{_FOLDER}/{_FILE}: not a regular file") from e
        raise
    with open(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise FeedError(f"{_FOLDER}/{_FILE}: not a regular file")
        lines = f.read().split(b"\n")
    entries = []
    for line in lines:
        with suppress(ValueError, RecursionError):
            entries.append((line, _parse(line)))
    return entries


def _write(folder: int, data: bytes) -> None:
    """Atomically replace the feed. Call with the lock held."""
    with suppress(FileNotFoundError):
        os.unlink(_TEMP, dir_fd=folder)  # of a crashed process
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    with open(os.open(_TEMP, flags, 0o600, dir_fd=folder), "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(_TEMP, _FILE, src_dir_fd=folder, dst_dir_fd=folder)


def _format(card: Card) -> bytes:
    data: dict[str, object] = {"v": _VERSION, "id": card.id, "time": card.time}
    if card.note is not None:
        data["note"] = card.note
    elif card.file is not None:
        data |= {"file": str(card.file), "stamp": card.stamp}
    else:
        data["count"] = card.count
    # Only ASCII, which also keeps file names that are not UTF-8.
    return json.dumps(data).encode()


def _parse(line: bytes) -> Card | None:
    """Return the line's card, or None for a newer version. Raises ValueError if damaged."""
    data = json.loads(line)
    match data:
        case {"v": int(version)} if version > _VERSION:
            return None
        case {"v": 1, "id": str(card_id), "time": int(when) | float(when)}:
            pass
        case _:
            raise ValueError("not a card")
    if not _ID.fullmatch(card_id) or not 0 <= when < _MAX_TIME:
        raise ValueError("not a card")
    if len(data.keys() & {"note", "file", "count"}) != 1:
        raise ValueError("not one kind of card")
    match data:
        case {"note": str(note)}:
            return Card(card_id, when, note=note)
        case {"file": str(name), "stamp": [*stamp]} if all(type(n) is int for n in stamp):
            # Raises ValueError for half of a surrogate pair, which no file name can hold.
            if name and b"\0" not in os.fsencode(name):
                return Card(card_id, when, file=Path(name), stamp=tuple(stamp))
        case {"count": int(count)} if count > 0:
            return Card(card_id, when, count=count)
    raise ValueError("not a card")
