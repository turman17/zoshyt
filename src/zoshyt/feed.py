"""The feed of a project: its cards, kept in `.zoshyt/`; the only module that touches that folder.

One JSON object per line, oldest first. Every change locks, re-reads and atomically replaces the
file, so a reader never sees a partial file and several panes and `zoshyt post` lose nothing.
The whole output of a run is a file of its own, which goes away with its card.
The folder may come with a cloned project, so its content is untrusted and links are not followed.
Which files outside the project may be shown is therefore kept elsewhere, where only the user
can write: in zoshyt's runtime folder.
"""

import errno
import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import stat
import struct
import sys
import time
import unicodedata
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path

MAX_CARDS = 200
MAX_NOTE = 100_000  # characters
MAX_COMMAND = 20_000  # characters
MAX_NAMES = 10  # of failed tests
MAX_EXCERPT = 20_000  # characters
MAX_EXCERPT_LINES = 60
MAX_OUTPUT = 2 * 1024 * 1024  # bytes of one run
_MAX_OUTPUTS = 50 * 1024 * 1024  # bytes of all runs together
_MAX_NAME = 1000  # characters; some tools put a test's parameters into its name
_MAX_NUMBER = 1 << 32
_MAX_BYTES = 32 * 1024 * 1024  # of the feed file
_MAX_LINE = 1024 * 1024  # bytes; the longest note takes less
_MAX_PATH = 4096  # characters
_MAX_STAMP = 8  # numbers
_MAX_LINES = 1000  # that are read, from the end
_MAX_POSTED = 1000  # files outside the project that are remembered
_FOLDER = ".zoshyt"
_FILE = "feed.jsonl"
_TEMP = "feed.jsonl.tmp"
_IGNORE = ".gitignore"
_GIT_SECONDS = 5  # until git is given up; it takes some milliseconds
_VERSION = 1
_RUN_VERSION = 2  # of lines with a run; the first version of zoshyt skips them
_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
_QUOTED_ID = re.compile(rf'"({_ID.pattern})"'.encode())
_OWN_ID = re.compile(r"[0-9a-f]{32}")  # as made here; a feed from elsewhere can have others
_OUTPUT = re.compile(rf"({_OWN_ID.pattern})-[0-9a-f]{{16}}\.out")
_SAME_COUNT = 5  # seconds in which several panes report the same change
_PC_CASE_SENSITIVE = 11  # of macOS; the os module has no name for it
_MAX_TIME = 253_000_000_000  # the year 9987: later ones are not dates any more

type Stamp = tuple[int, ...]  # changes whenever the file does


class FeedError(Exception):
    """A problem with the feed, with a short message meant for the user."""


@dataclass(frozen=True, slots=True)
class Run:
    """A command that was run, and what its card shows. The text is untrusted."""

    command: str  # as to be shown
    folder: str  # relative to the project if it is inside
    code: int
    seconds: float
    interrupted: bool
    passed: int | None
    failed: int | None
    names: tuple[str, ...]  # of failed tests
    more: int  # failed names left out
    excerpt: str  # with colour codes
    missing: int  # bytes left out of the saved output


@dataclass(frozen=True, slots=True)
class Card:
    """One card. Exactly one of `note`, `file`, `count` and `run` is set.

    `file` is relative to the project if it is inside, so `root / card.file` always works.
    `count` is for "N files changed". The text is untrusted: clean it before showing it.
    """

    id: str
    time: float
    note: str | None = None
    file: Path | None = None
    stamp: Stamp | None = None  # set together with `file`
    count: int | None = None
    run: Run | None = None


def project_root(start: Path) -> Path:
    """Return the nearest folder upwards with a feed, else the git root, else `start` itself.

    A feed above the git root does not count, and outside git neither does one in the home
    folder, unless `start` is the home folder.
    """
    start = on_disk(start.resolve())
    git = git_root(start)
    home = on_disk(Path.home().resolve())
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


def on_disk(path: Path) -> Path:
    """Return the path with its letters as on disk, where `PROJECT` and `project` are one folder.

    Elsewhere returns it unchanged. The path's folder must be a real path; the path itself may be
    a link, which is not followed. Never returns another file: only letters can differ.
    """
    if sys.platform != "darwin":
        return path
    with suppress(OSError, ValueError):
        found, ignores_case = _ask_disk(path)
        if ignores_case and _loosely(found) == _loosely(path):
            return found
    # The file is missing or cannot be opened, the disk gave another name of the same file, or it
    # tells names apart. A folder has only one name.
    with suppress(OSError, ValueError):
        folder, ignores_case = _ask_disk(path.parent)
        if _loosely(folder) == _loosely(path.parent):
            names = os.listdir(folder) if ignores_case and os.path.lexists(path) else []
            if path.name not in names:
                wanted = _loosely(path.name)
                names = [name for name in names if _loosely(name) == wanted]
                return folder / (names[0] if names else path.name)
            return folder / path.name
    return path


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
    if path.is_relative_to(folder):
        return path
    posted = _posted(_posted_path(folder))
    if str(path) in posted:
        return path
    # Asked only now, as it takes longer: the path may be typed with other capital letters.
    spelled = on_disk(path)
    if spelled.is_relative_to(on_disk(folder)) or str(spelled) in posted:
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
    root = on_disk(root.resolve())
    path = root / path
    # Only the folder is resolved: a file that is a link keeps the name it was given by.
    folder, real = real_path(path.parent), real or real_path(path)
    if folder is None or real is None:
        raise FeedError(f"{path}: the path cannot be followed")
    path = on_disk(folder / path.name)
    if path.is_relative_to(root):
        path = path.relative_to(root)
    card = _new_card(file=path, stamp=tuple(stamp))
    with _locked(root) as folder:
        if automatic and not _is_current(root / path, card.stamp):
            return None
        entries = _read(folder)
        same = [c for _, c in entries if c is not None and _is_file(root, c, path)]
        if same:
            card = replace(card, id=same[0].id)
        if len(same) == 1 and same[0] == replace(card, time=same[0].time) and not again:
            card = same[0]
        else:
            _save(folder, [e for e in entries if e[1] not in same], card)
        if not automatic:
            _allow(root, on_disk(real))  # only now, so that a post that fails allows nothing
        return card


def add_count(root: Path, n: int, changed: Mapping[Path, Stamp] | None = None) -> Card:
    """Add a card that says that `n` files changed.

    Adds none if the last card says so and is new: two panes may report the same change.
    Cards of the files in `changed`, given by absolute path as from `on_disk`, get the new stamp
    and stay in place.
    """
    root = on_disk(root.resolve())
    changed = changed or {}
    card = _new_card(count=n)
    with _locked(root) as folder:
        old = _read(folder)
        entries = []
        for line, entry in old:
            if entry is not None and entry.file is not None:
                path = root / entry.file
                stamp = changed.get(path) or (changed.get(on_disk(path)) if changed else None)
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


def add_run(root: Path, run: Run, output: bytes) -> Card:
    """Add a run with its whole output; it replaces that of the same command and folder.

    The card keeps its id, if that was made here, and moves to the end. The folder may be given in
    any way that leads there from the project. Nothing is saved if git could see it.
    """
    if len(output) > MAX_OUTPUT:
        raise FeedError(f"the output is larger than {MAX_OUTPUT >> 20} MB")
    root = on_disk(root.resolve())
    place = real_path(root / run.folder)
    if place is None:
        raise FeedError(f"{run.folder}: the path cannot be followed")
    place = on_disk(place)
    if place.is_relative_to(root):
        place = place.relative_to(root)
    names = tuple(n if len(n) <= _MAX_NAME else n[: _MAX_NAME - 1] + "…" for n in run.names)
    run = replace(run, folder=str(place), names=names)
    if not _is_valid(run):
        raise FeedError("the run cannot be saved: a value is missing or too large")
    _check_untracked(root)  # before the lock, as it can take long
    card = _new_card(run=run)
    with _locked(root) as folder:
        if not _is_ignored_by_git(folder):
            raise FeedError(
                f"{root / _FOLDER / _IGNORE}: must be a regular file with a line `*` and no line "
                "that starts with `!`, so that git ignores the outputs"
            )
        entries = _read(folder)
        same = [c for _, c in entries if c is not None and _is_run(c, run)]
        if same and _OWN_ID.fullmatch(same[-1].id):
            card = replace(card, id=same[-1].id)
        # The time is part of the output's name, so it has to be another one.
        while any(card.time == old.time for old in same):
            card = replace(card, time=math.nextafter(card.time, math.inf))
        name = _output_name(card)
        try:
            _write_new(folder, name, output)
            _save(folder, [e for e in entries if e[1] not in same], card)
        except OSError:
            with suppress(OSError):
                os.unlink(name, dir_fd=folder)
            raise
        return card


def run_output(root: Path, card: Card) -> bytes | None:
    """Return the whole output of the card's run, or None if it is not there any more.

    That is so if the card was replaced meanwhile, or if all outputs together took too much room.
    """
    if card.run is None or not _OWN_ID.fullmatch(card.id):
        return None
    with suppress(OSError, FeedError):
        folder = _open_folder(root)
        try:
            fd = os.open(_output_name(card), _READ_FLAGS, dir_fd=folder)
        finally:
            os.close(folder)
        with open(fd, "rb") as f:
            if stat.S_ISREG(os.fstat(fd).st_mode):
                data = f.read(MAX_OUTPUT + 1)
                return data if len(data) <= MAX_OUTPUT else None
    return None


def output_path(root: Path, card: Card) -> Path | None:
    """Return where the whole output of the card's run is, or None if it cannot be read there."""
    if run_output(root, card) is None:
        return None
    return feed_path(root).with_name(_output_name(card))


def result_line(run: Run) -> str:
    """Return how a run ended, such as `✗ failed · 2 of 14 tests · exit 101 · 45 s`."""
    if run.interrupted:
        parts = ["interrupted"]
    elif run.code == 0:
        parts = ["✓ passed", "" if run.passed is None else _tests(run.passed)]
    else:
        parts = ["✗ failed", _counts(run), f"exit {run.code}" if run.code != 1 else ""]
    return " · ".join(filter(None, [*parts, _duration(run.seconds)]))


def _counts(run: Run) -> str:
    """Return what is known about the tests of a failed run."""
    if run.failed is None:
        return "" if run.passed is None else f"{_tests(run.passed)} passed"
    if run.passed is None:
        return f"{_tests(run.failed)} failed"
    return f"{run.failed:,} of {_tests(run.passed + run.failed)}"


def _tests(count: int) -> str:
    return f"{count:,} test{'' if count == 1 else 's'}"


def _duration(seconds: float) -> str:
    if seconds < 9.95:
        return f"{max(0.1, seconds):.1f} s"
    minutes, rest = divmod(round(seconds), 60)
    if minutes < 60:
        return f"{minutes} min {rest} s" if minutes else f"{rest} s"
    return f"{minutes // 60:,} h {minutes % 60} min"


def _output_name(card: Card) -> str:
    """Return the name of the output's file. It is a new one for every run of a card.

    So whoever has an older card finds nothing, rather than the output of another run.
    """
    return f"{card.id}-{struct.pack('>d', card.time).hex()}.out"


def _is_run(card: Card, run: Run) -> bool:
    """Return whether the card is for the same command in the same folder."""
    old = card.run
    return old is not None and (old.command, old.folder) == (run.command, run.folder)


def _is_file(root: Path, card: Card, path: Path) -> bool:
    """Return whether the card is for this file, given as `add_file` would write it."""
    if card.file is None or card.file == path:
        return card.file is not None
    # The disk is asked only if it can be the same: a card of an older version, or renamed since.
    return _loosely(card.file.name) == _loosely(path.name) and on_disk(root / card.file) == (
        root / path
    )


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
    run: Run | None = None,
) -> Card:
    return Card(uuid.uuid4().hex, time.time(), note, file, stamp, count, run)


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
    """Write the last entries, and delete the outputs of all other runs."""
    entries = _last([*entries, (_format(new), new)] if new else entries)
    _write(folder, b"".join(line + b"\n" for line, _ in entries))
    with suppress(OSError):  # the feed is saved; the next change tries again
        _delete_outputs(folder, entries)


def _last(entries: list[tuple[bytes, Card | None]]) -> list[tuple[bytes, Card | None]]:
    """Return the entries without the oldest ones that are too many or too large to read."""
    entries = entries[-MAX_CARDS:]
    size = sum(len(line) + 1 for line, _ in entries)
    first = 0
    while size > _MAX_BYTES:
        size -= len(entries[first][0]) + 1
        first += 1
    return entries[first:]


def _delete_outputs(folder: int, entries: list[tuple[bytes, Card | None]]) -> None:
    """Delete outputs without a card, and the oldest if all together are too large.

    Call with the lock held: another process writes its output and its card under one lock.
    """
    unused = {name: match[1] for name in os.listdir(folder) if (match := _OUTPUT.fullmatch(name))}
    left = _MAX_OUTPUTS
    for line, card in reversed(entries) if unused else ():
        if card is None:  # of a newer version, which may have an output too
            ids = {word.decode() for word in _QUOTED_ID.findall(line)}
            unused = {name: key for name, key in unused.items() if key not in ids}
        elif card.run is not None and (name := _output_name(card)) in unused:
            info = os.lstat(name, dir_fd=folder)
            if stat.S_ISREG(info.st_mode) and info.st_size <= MAX_OUTPUT:
                left -= info.st_size
                if left >= 0:
                    del unused[name]
    for name in unused:
        with suppress(OSError):
            os.unlink(name, dir_fd=folder)


@contextmanager
def _errors(root: Path) -> Iterator[None]:
    try:
        yield
    except OSError as e:
        raise FeedError(f"{feed_path(root)}: cannot use the feed: {e.strerror}") from e


# Files are opened by name inside the open folder, so nobody can put a link in the way meanwhile.
# Without O_NONBLOCK, opening a pipe would wait for a writer.
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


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
        open(os.open(_IGNORE, flags, 0o600, dir_fd=folder), "w") as f,
    ):
        f.write("*\n")


def _check_untracked(root: Path) -> None:
    """Raise FeedError if git tracks the feed, as then it does not ignore it, or if git fails."""
    top = git_root(root)
    if top is None:
        return
    import subprocess  # not needed for a note or a file

    from zoshyt import files  # which imports this module

    path = root / _FOLDER / _FILE
    # From the top and for all folders: git ignores the case of only this pattern, not of the
    # folder that it is called in.
    options = files._GIT[: files._GIT.index("ls-files")]
    command = [*options, "ls-files", "-z", "--", f":(icase,glob)**/{_FOLDER}/{_FILE}"]
    env = {k: v for k, v in os.environ.items() if k not in files._GIT_PLACES} | files._GIT_ENV
    env["GIT_LITERAL_PATHSPECS"] = "0"  # else it would take the pattern for a name
    try:
        done = subprocess.run(
            command,
            cwd=top,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_GIT_SECONDS,
            start_new_session=True,  # no terminal to ask in
        )
    except FileNotFoundError:  # no git
        return
    except (OSError, subprocess.TimeoutExpired) as e:
        raise FeedError(f"{path}: cannot find out whether git tracks it: {e}") from e
    if done.returncode != 0:
        if done.stderr.startswith(b"fatal: not a git repository"):  # such as an empty `.git`
            return
        problem = done.stderr.decode(errors="replace").strip() or f"exit {done.returncode}"
        raise FeedError(f"{path}: cannot find out whether git tracks it: {problem}")
    wanted = _loosely(path.relative_to(top))
    names = {name for name in os.fsdecode(done.stdout).split("\0") if _loosely(name) == wanted}
    if names:
        remove = shlex.join(["git", "-C", str(top), "rm", "--cached", "--", *sorted(names)])
        raise FeedError(f"{path}: git tracks it, and would commit the outputs; run `{remove}`")


def _is_ignored_by_git(folder: int) -> bool:
    """Return whether `.gitignore`, which may be the user's own, leaves out the whole folder."""

    def opener(name: str, _: int) -> int:
        return os.open(name, _READ_FLAGS, dir_fd=folder)

    try:
        with open(_IGNORE, "rb", opener=opener) as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return False
            data = f.read(_MAX_LINE + 1)
    except OSError:  # git cannot read it either, and does not follow a link
        return False
    # Split as git does: a single \r does not end a line, and a byte order mark is skipped.
    lines = [line.removesuffix(b"\r") for line in data.removeprefix(b"\xef\xbb\xbf").split(b"\n")]
    return len(data) <= _MAX_LINE and b"*" in lines and not any(x.startswith(b"!") for x in lines)


def _read(folder: int) -> list[tuple[bytes, Card | None]]:
    """Return the last usable lines with their cards; a line of a newer version has None.

    The work is limited, however large and damaged the file is.
    """
    try:
        fd = os.open(_FILE, _READ_FLAGS, dir_fd=folder)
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
    _write_new(folder, _TEMP, data)
    os.replace(_TEMP, _FILE, src_dir_fd=folder, dst_dir_fd=folder)


def _write_new(folder: int, name: str, data: bytes) -> None:
    with suppress(FileNotFoundError):
        os.unlink(name, dir_fd=folder)  # of a crashed process
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    with open(os.open(name, flags, 0o600, dir_fd=folder), "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def _format(card: Card) -> bytes:
    version = _VERSION if card.run is None else _RUN_VERSION
    data: dict[str, object] = {"v": version, "id": card.id, "time": card.time}
    if card.note is not None:
        data["note"] = card.note
    elif card.file is not None:
        data |= {"file": str(card.file), "stamp": card.stamp}
    elif card.run is not None:
        data["run"] = asdict(card.run)
    else:
        data["count"] = card.count
    # What UTF-8 cannot hold, as in some file names, is escaped the way JSON does it.
    return json.dumps(data, ensure_ascii=False).encode(errors="backslashreplace")


def _parse(line: bytes) -> Card | None:
    """Return the line's card, or None for a newer version. Raises ValueError if damaged."""
    data = json.loads(line)
    match data:
        case {"v": int(version)} if version > _RUN_VERSION:
            return None
        case {"v": 2} if "run" not in data:
            return None  # not one that this version writes
        case {"v": 1 | 2, "id": str(card_id), "time": int(when) | float(when)}:
            pass
        case _:
            raise ValueError("not a card")
    if not _ID.fullmatch(card_id) or not 0 <= when < _MAX_TIME:
        raise ValueError("not a card")
    if len(data.keys() & {"note", "file", "count", "run"}) != 1:
        raise ValueError("not one kind of card")
    match data:
        case {"v": 2, "run": dict(values)}:
            return Card(card_id, when, run=_parse_run(values))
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


def _parse_run(values: dict[str, object]) -> Run:
    if isinstance(values.get("names"), list):
        values = {**values, "names": tuple(values["names"])}
    known = {field.name: values.get(field.name) for field in fields(Run)}
    run = Run(**known)
    if not _is_valid(run):
        raise ValueError("not a run")
    return run


def _is_valid(run: Run) -> bool:
    """Return whether every value has its type and is not too large. True is not a number."""

    def is_text(value: object, longest: int) -> bool:
        return isinstance(value, str) and len(value) <= longest

    def is_count(value: object) -> bool:
        return type(value) is int and 0 <= value < _MAX_NUMBER

    return (
        is_text(run.command, MAX_COMMAND)
        and run.command != ""
        and is_text(run.folder, _MAX_PATH)
        and run.folder != ""
        # Raises ValueError for half of a surrogate pair, which no folder name can hold.
        and b"\0" not in os.fsencode(run.folder)
        and type(run.code) is int
        and abs(run.code) < _MAX_NUMBER
        and type(run.seconds) in (int, float)
        and 0 <= run.seconds < _MAX_TIME
        and type(run.interrupted) is bool
        and all(n is None or is_count(n) for n in (run.passed, run.failed))
        and is_count(run.more)
        and is_count(run.missing)
        and isinstance(run.names, tuple)
        and len(run.names) <= MAX_NAMES
        and all(is_text(name, _MAX_NAME) for name in run.names)
        and is_text(run.excerpt, MAX_EXCERPT)
        and run.excerpt.removesuffix("\n").count("\n") < MAX_EXCERPT_LINES
    )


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
            return str(_ask_disk(Path(os.path.realpath(folder)))[0])
    return os.path.realpath(folder)


def _ask_disk(path: Path) -> tuple[Path, bool]:
    """Return the path as macOS knows it, and whether capital letters make no difference there."""
    # Opens a link itself, and only to ask about it.
    fd = os.open(path, os.O_EVTONLY | os.O_SYMLINK | os.O_NONBLOCK)
    try:
        name = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).rstrip(b"\0")
        return Path(os.fsdecode(name)), os.fpathconf(fd, _PC_CASE_SENSITIVE) == 0
    finally:
        os.close(fd)


def _loosely(name: str | Path) -> str:
    """Return the same text for names that a disk can take for one."""
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", str(name)).casefold())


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
