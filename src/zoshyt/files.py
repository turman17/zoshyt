"""Finds images and texts that are created or changed in a folder, and adds them to the feed.

A background thread looks about once a second. Git says which files there are, so ignored ones
are skipped; outside git the folder is walked. The repository is untrusted: git runs nothing
that its config names.
"""

import os
import stat
import subprocess
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import suppress
from pathlib import Path

from zoshyt import feed
from zoshyt.feed import FeedError, Stamp, stamp_of
from zoshyt.text import plain

PAUSE = 1.0  # seconds between two looks
_MANY = 10  # more files than this at once are one line
_GIT_SECONDS = 30  # until git is given up; the next look tries again
_PATIENCE = 5  # looks to wait for the rest of many files
_SUFFIXES = {
    *(".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"),
    *(".md", ".markdown", ".mmd", ".mermaid"),
}
_TOOL_FOLDERS = {"node_modules", "venv", "__pycache__"}  # hidden ones are skipped anyway

_GIT = [
    *("git", "--no-pager", "--no-optional-locks"),
    # Both name programs to run; the command line wins over the config of the repository.
    *("-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}"),
    *("ls-files", "-z", "--cached", "--others", "--exclude-standard"),
]
_GIT_ENV = {
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_TERMINAL_PROMPT": "0",
    # A partial clone fetches what it misses, with a program that its config can name.
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_ALLOW_PROTOCOL": "",
    "LC_ALL": "C",
}
# Set inside a git hook, for example; they would point git at another repository.
_GIT_PLACES = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_COMMON_DIR")


class _Problem(Exception):
    """A reason why a look failed, for the status line."""


def is_shown(path: Path) -> bool:
    """Return whether the feed can show this file, going by its name."""
    return _has_shown_suffix(path.name)


def stamp(path: Path) -> Stamp | None:
    """Return what changes whenever the file does; None if it is not a readable regular file."""
    info = _regular(path)
    return stamp_of(info) if info else None


def pause_after(seconds: float) -> float:
    """Return how long to wait after a look that took this long, so that slow looks stay rare."""
    return max(PAUSE, 3 * seconds)


class Watcher:
    """Adds files to the feed of the project once they stop changing.

    What was in the folder when the watcher was made makes no cards. `problem` says why files
    are not found or added at the moment, and is empty if all is well.
    """

    def __init__(self, folder: Path) -> None:
        self.problem = ""
        self._folder = feed.on_disk(folder.resolve())
        self._root = feed.project_root(self._folder)
        self._made = time.time_ns()
        self._known: dict[str, Stamp] | None = None  # None until the first look succeeds
        self._changing: dict[str, Stamp] = {}  # as seen in the last look
        self._waited = 0
        self._closed = threading.Event()
        self._lock = threading.Lock()  # so that no git starts after closing
        self._git: subprocess.Popen[bytes] | None = None
        self._thread = threading.Thread(target=self._run, name="files", daemon=True)

    def start(self) -> None:
        """Look for files in the background until closed."""
        self._thread.start()

    def close(self) -> None:
        """Stop looking, without waiting for a slow look to end."""
        with self._lock:
            self._closed.set()
            if self._git is not None:
                self._git.kill()
        if self._thread.is_alive():
            self._thread.join(timeout=1)  # it can hang in a network folder

    def look(self) -> None:
        """Look once, and add the files that did not change since the last look."""
        try:
            self._compare(self._find())
        except (_Problem, FeedError) as e:
            self.problem = str(e)
        except OSError as e:
            self.problem = f"cannot look for files: {e.strerror}"
        else:
            self.problem = ""

    def _run(self) -> None:
        pause = 0.0
        while not self._closed.wait(pause):
            started = time.monotonic()
            self.look()
            pause = pause_after(time.monotonic() - started)

    def _compare(self, found: dict[str, os.stat_result]) -> None:
        if self._closed.is_set():
            return  # the look was cut short
        if self._known is None:
            # The first look can be slow. A change during it shows in the ctime, which, unlike
            # the mtime, is also new for a file that was moved here.
            self._known = {n: stamp_of(i) for n, i in found.items() if i.st_ctime_ns < self._made}
        current = {name: stamp_of(info) for name, info in found.items()}
        changed = {
            name: new
            for name, new in current.items()
            if self._known.get(name) != new and self._is_inside(name)
        }
        ready = [name for name, new in changed.items() if self._changing.get(name) == new]
        self._changing = changed
        if len(changed) > _MANY and len(ready) < len(changed) and self._waited < _PATIENCE:
            self._waited += 1  # a branch switch may still be going on, and should be one line
            return
        self._waited = 0
        # Git can name a file twice, after a change of capital letters on a disk that ignores them.
        by_path = {feed.on_disk(self._folder / name): changed[name] for name in ready}
        if len(by_path) > _MANY:
            feed.add_count(self._root, len(by_path), by_path)
            self._known.update((name, changed[name]) for name in ready)
            return
        for name in sorted(ready, key=lambda name: found[name].st_mtime_ns):
            path, new = self._folder / name, changed[name]
            # None if it has changed meanwhile, which the next look will see.
            if feed.add_file(self._root, path, new, automatic=True) is not None:
                self._known[name] = new

    def _is_inside(self, name: str) -> bool:
        """Return whether the file is really in the folder, not behind a link that leads out."""
        path = Path(os.path.realpath(self._folder / name))
        return path.is_relative_to(self._folder) or (
            feed.on_disk(path).is_relative_to(self._folder)  # a link typed with other letters
        )

    def _find(self) -> dict[str, os.stat_result]:
        """Return the files to show, named relative to the folder."""
        if not self._folder.is_dir():
            raise _Problem(f"{self._folder}: not a folder")
        names = self._ask_git() if feed.git_root(self._folder) else self._walk()
        found = {}
        for name in names:
            if self._closed.is_set():
                break
            if _has_shown_suffix(name) and not _is_hidden(name):
                info = _regular(self._folder / name)
                if info is not None:
                    found[name] = info
        return found

    def _ask_git(self) -> Iterable[str]:
        env = {k: v for k, v in os.environ.items() if k not in _GIT_PLACES} | _GIT_ENV
        with self._lock:
            if self._closed.is_set():
                return []
            try:
                self._git = subprocess.Popen(
                    _GIT,
                    cwd=self._folder,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,  # no terminal to ask in, and no Ctrl+C from it
                )
            except FileNotFoundError:
                raise _Problem("git is not installed") from None
        try:
            output, errors = self._git.communicate(timeout=_GIT_SECONDS)
        except subprocess.TimeoutExpired:
            self._git.kill()
            # Not for long: it can hang in a network folder, or have left a program behind.
            with suppress(subprocess.TimeoutExpired):
                self._git.communicate(timeout=1)
            self._git.poll()  # so that it does not stay as a dead process
            self._git.stdout.close()
            self._git.stderr.close()
            message = f"git took longer than {_GIT_SECONDS} seconds; trying again later"
            raise _Problem(message) from None
        if self._git.returncode != 0:
            lines = plain(errors.decode(errors="replace")).strip().splitlines()
            raise _Problem(lines[0] if lines else f"git failed ({self._git.returncode})")
        return os.fsdecode(output).split("\0")

    def _walk(self) -> Iterator[str]:
        for folder, folders, names in os.walk(self._folder):
            if self._closed.is_set():
                return
            if ".git" in folders or ".git" in names:  # another repository, or a worktree
                folders.clear()
                continue
            folders[:] = [f for f in folders if f not in _TOOL_FOLDERS and not f.startswith(".")]
            for name in names:
                yield os.path.relpath(os.path.join(folder, name), self._folder)


def _has_shown_suffix(name: str) -> bool:
    return os.path.splitext(name)[1].lower() in _SUFFIXES


def _is_hidden(name: str) -> bool:
    return name.startswith(".") or "/." in name


def _regular(path: Path) -> os.stat_result | None:
    try:
        info = path.stat()
    except OSError:  # deleted, or a broken link
        return None
    return info if stat.S_ISREG(info.st_mode) else None
