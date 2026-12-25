"""The feed of a project: its cards, kept in `.zoshyt/`; the only module that touches that folder.

One JSON object per line, oldest first. Every change locks, re-reads and atomically replaces the
file, so a reader never sees a partial file and several panes and `zoshyt post` lose nothing.
The folder may come with a cloned project, so its content is untrusted and links are not followed.
Which files outside the project may be shown is therefore kept elsewhere, where only the user
can write: in zoshyt's runtime folder.
"""

import errno
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path

MAX_CARDS = 200
MAX_NOTE = 100_000  # characters
_MAX_BYTES = 32 * 1024 * 1024  # of the feed file
_MAX_LINE = 1024 * 1024  # bytes; the longest note takes less
_MAX_PATH = 4096  # characters
_MAX_STAMP = 8  # numbers
_MAX_LINES = 1000  # that are read, from the end
_MAX_POSTED = 1000  # files outside the project that are remembered
_FOLDER = ".zoshyt"
_FILE = "feed.jsonl"
_TEMP = "feed.jsonl.tmp"
_VERSION = 1
_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
_SAME_COUNT = 5  # seconds in which several panes report the same change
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
    """Return the nearest folder upwards with a feed, else the git root, else `start` itself.

    A feed above the git root does not count, and outside git neither does one in the home
    folder, unless `start` is the home folder.
    """
    start = start.resolve()
    git = git_root(start)
    home = Path.home().resolve()
    for folder in (start, *start.parents):
        # A link counts too: using it is an error, not a reason to pick another folder.
        if os.path.lexists(folder / _FOLDER) and (git or folder == start or folder != home):
            return folder
        if folder == git:
            return git
    return start


def git_root(start: Path) -> Path | None:
    """Return the nearest folder upwards with `.git`, which is a file in a worktree."""
    start = start.resolve()
    return next((f for f in (start, *start.parents) if os.path.lexists(f / ".git")), None)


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
            return [card for _, card in _read(folder) if card is not None]
        finally:
            os.close(folder)


def add_note(root: Path, text: str) -> Card:
    """Add a note, given as Markdown."""
    if not text.strip():
        raise FeedError("the note is empty")
    if len(text) > MAX_NOTE:
        raise FeedError(f"the note is longer than {MAX_NOTE:,} characters")
    card = _new_card(note=text)
    with _locked(root) as folder:
        _save(folder, _read(folder), card)
    return card


def stamp_of(info: os.stat_result) -> Stamp:
    """Return what changes whenever the file does."""
    return info.st_mtime_ns, info.st_size, info.st_ino


def real_path(path: Path) -> Path | None:
    """Return where the path leads, or None if that cannot be found out."""
    try:
        return Path(os.path.realpath(path))
    except (OSError, ValueError, RecursionError):  # the last one for very many links
        return None


def allowed(root: Path, card: Card) -> Path | None:
    """Return the real path of the card's file if it can be found and may be read, else None.

    It may if it is inside the project, or if this user posted it here: the feed itself may
    come with a cloned project. Open the path without following a link, as it may have changed.
    """
    if card.file is None:
        return None
    path, folder = real_path(root / card.file), real_path(root)
    if path is None or folder is None:
        return None
    if path.is_relative_to(folder) or str(path) in _posted(_posted_path(folder)):
        return path
    return None


def posted_stamp(root: Path) -> Stamp | None:
    """Return what changes whenever another file outside the project may be read."""
    try:
        return stamp_of(_posted_path(root).lstat())
    except OSError:
        return None


def add_file(
    root: Path,
    path: Path,
    stamp: Stamp,
    again: bool = False,
    *,
    real: Path | None = None,
    automatic: bool = False,
) -> Card | None:
    """Add a file's card, or move it to the end with the new stamp; it keeps its id.

    Changes nothing if the card has this stamp already: two panes may report the same file.
    With `again` it moves to the end anyway, for a file that was posted on purpose.
    A relative path starts at the project, not at the current folder.

    With `automatic`, nobody named this file: returns None and changes nothing if the stamp is
    not that of the file any more. Otherwise a file outside the project may be read from now on:
    `real`, the real path that the caller has checked, or else where the path leads now.
    """
    root = root.resolve()
    path = root / path
    # Only the folder is resolved: a file that is a link keeps the name it was given by.
    folder, real = real_path(path.parent), real or real_path(path)
    if folder is None or real is None:
        raise FeedError(f"{path}: the path cannot be followed")
    path = folder / path.name
    if path.is_relative_to(root):
        path = path.relative_to(root)
    card = _new_card(file=path, stamp=tuple(stamp))
    with _locked(root) as folder:
        if automatic and not _is_current(root / path, card.stamp):
            return None
        entries = _read(folder)
        old = next((c for _, c in entries if c is not None and c.file == path), None)
        if old is not None:
            card = replace(card, id=old.id)
        if old is not None and old.stamp == card.stamp and not again:
            card = old
        else:
            entries = [e for e in entries if e[1] is None or e[1].file != path]
            _save(folder, entries, card)
        if not automatic:
            _allow(root, real)  # only now, so that a post that fails allows nothing
        return card


def add_count(root: Path, n: int, changed: Mapping[Path, Stamp] | None = None) -> Card:
    """Add a card that says that `n` files changed.

    Adds none if the last card says so and is new: two panes may report the same change.
    Cards of the files in `changed`, given by absolute path, get the new stamp and stay in place.
    """
    root = root.resolve()
    changed = changed or {}
    card = _new_card(count=n)
    with _locked(root) as folder:
        old = _read(folder)
        entries = []
        for line, entry in old:
            if entry is not None and entry.file is not None:
                path = root / entry.file
                stamp = changed.get(path)
                if stamp is not None and stamp != entry.stamp and _is_current(path, stamp):
                    entry = replace(entry, stamp=stamp)
                    line = _format(entry)
            entries.append((line, entry))
        last = entries[-1][1] if entries else None
        # The other pane may have started later and got the lock first.
        if last and last.count == n and abs(card.time - last.time) < _SAME_COUNT:
            if entries != old:
                _save(folder, entries)
            return last
        _save(folder, entries, card)
        return card


def _is_current(path: Path, stamp: Stamp) -> bool:
    try:
        return stamp_of(path.stat()) == stamp
    except OSError:
        return False


def _new_card(
    *,
    note: str | None = None,
    file: Path | None = None,
    stamp: Stamp | None = None,
    count: int | None = None,
) -> Card:
    return Card(uuid.uuid4().hex, time.time(), note, file, stamp, count)


@contextmanager
def _locked(root: Path) -> Iterator[int]:
    """Open the project's folder, made if needed, while no other process can change the feed."""
    with _errors(root):
        with suppress(FileExistsError):
            (root / _FOLDER).mkdir(mode=0o700)
        folder = _open_folder(root)
        try:
            fcntl.flock(folder, fcntl.LOCK_EX)  # until the folder is closed
            _ignore_in_git(folder)
            yield folder
        finally:
            os.close(folder)


def _save(folder: int, entries: list[tuple[bytes, Card | None]], new: Card | None = None) -> None:
    lines = [line for line, _ in entries] + ([_format(new)] if new else [])
    _write(folder, _join(lines[-MAX_CARDS:]))


def _join(lines: list[bytes]) -> bytes:
    """Return the file's content, without the oldest lines if it would be too large to read."""
    size = sum(len(line) + 1 for line in lines)
    first = 0
    while size > _MAX_BYTES:
        size -= len(lines[first]) + 1
        first += 1
    return b"".join(line + b"\n" for line in lines[first:])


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
    """Return the last usable lines with their cards; a line of a newer version has None.

    The work is limited, however large and damaged the file is.
    """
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
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise FeedError(f"{_FOLDER}/{_FILE}: not a regular file")
        # It may grow meanwhile, so what is read has the same limit.
        data = f.read(_MAX_BYTES + 1) if info.st_size <= _MAX_BYTES else None
    if data is None or len(data) > _MAX_BYTES:
        raise FeedError(f"{_FOLDER}/{_FILE}: larger than {_MAX_BYTES >> 20} MB; delete it")
    entries: list[tuple[bytes, Card | None]] = []
    ids: set[str] = set()
    for line in reversed(data.rstrip().rsplit(b"\n", _MAX_LINES)[-_MAX_LINES:]):
        if len(line) > _MAX_LINE or not line.strip():
            continue
        with suppress(ValueError, RecursionError):
            card = _parse(line)
            if card is None:
                entries.append((line, None))
            elif card.id not in ids:  # the later card wins
                ids.add(card.id)
                entries.append((line, card))
        if len(ids) == MAX_CARDS:
            break
    entries.reverse()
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
    # What UTF-8 cannot hold, as in some file names, is escaped the way JSON does it.
    return json.dumps(data, ensure_ascii=False).encode(errors="backslashreplace")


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
        case {"note": str(note)} if len(note) <= MAX_NOTE:
            return Card(card_id, when, note=note)
        case {"file": str(name), "stamp": list(stamp)} if (
            len(name) <= _MAX_PATH
            and len(stamp) <= _MAX_STAMP
            and all(type(n) is int for n in stamp)
        ):
            # Raises ValueError for half of a surrogate pair, which no file name can hold.
            if name and b"\0" not in os.fsencode(name):
                return Card(card_id, when, file=Path(name), stamp=tuple(stamp))
        case {"count": int(count)} if count > 0:
            return Card(card_id, when, count=count)
    raise ValueError("not a card")


# Files outside the project that this user posted, by project: a JSON list of real paths.

_lists: dict[Path, tuple[Stamp, dict[str, None]]] = {}  # as last read, by file


def _posted_path(root: Path) -> Path:
    from jupyter_core.paths import jupyter_runtime_dir  # rarely needed, so not for every post

    # Named like the files of a notebook in store.py, which would load nbformat.
    key = hashlib.sha256(os.fsencode(_spelled_as_on_disk(root))).hexdigest()[:32]
    return Path(jupyter_runtime_dir()) / "zoshyt" / f"{key}.posted"


def _spelled_as_on_disk(folder: Path) -> str:
    """Return the real path, the same for `project` and `PROJECT` where these are one folder."""
    if sys.platform == "darwin":
        with suppress(OSError):
            fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
            try:
                return os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).rstrip(b"\0"))
            finally:
                os.close(fd)
    return os.path.realpath(folder)


def _posted(file: Path) -> dict[str, None]:
    """Return the paths in the list, the last posted one last; none if it cannot be used."""
    try:
        info = file.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            return {}
        known = _lists.get(file)
        if known is None or known[0] != stamp_of(info):
            paths = json.loads(file.read_bytes())
            if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
                return {}
            known = _lists[file] = stamp_of(info), dict.fromkeys(paths)
        return known[1]
    except (OSError, ValueError, RecursionError):
        return {}


def _allow(root: Path, path: Path) -> None:
    """Remember that the user posted this real path. Call with the lock held."""
    if path.is_relative_to(root):
        return
    file = _posted_path(root)
    paths = [known for known in _posted(file) if known != str(path)] + [str(path)]
    temp = file.with_suffix(".tmp")
    try:
        file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temp.unlink(missing_ok=True)  # of a crashed process
        with open(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            json.dump(paths[-_MAX_POSTED:], f)
        temp.replace(file)
    except OSError as e:
        raise FeedError(f"{file}: cannot remember the posted file: {e.strerror}") from e
