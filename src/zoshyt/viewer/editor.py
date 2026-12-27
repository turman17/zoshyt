"""Lets the person change a text in their own terminal editor, as `git commit` does it.

`command` says which editor, a `Draft` is the file it gets, and `run` waits for it. Leaving the
pane's screen before that, and coming back to it, is up to the caller.
"""

import os
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

# Not the system's own folder for such files: on macOS its path is too long for the status line,
# which has to say where a text was kept.
_FOLDER = "/tmp"
# How often to look whether the editor has ended.
_LOOK_SECONDS = 0.03
# How long an editor may take to end once the pane has to.
_END_SECONDS = 2.0


class EditorError(Exception):
    """A problem with the editor or its file, with a message for the status line."""


def command() -> list[str]:
    """Return the person's editor with its arguments. Raises EditorError if there is none."""
    for name in ("VISUAL", "EDITOR"):
        try:
            words = shlex.split(os.environ.get(name, ""))
        except ValueError as e:
            raise EditorError(f"cannot read ${name}: {str(e).lower()}") from e
        if words:
            return words
    for name in ("nano", "vi"):
        if shutil.which(name):
            return [name]
    raise EditorError("no editor found; set $EDITOR")


class Draft:
    """A text in a file that only this user can read, in a folder of its own.

    Editors save more files beside it, such as what was not saved when they were ended.
    """

    def __init__(self, source: str, name: str) -> None:
        # With a line end after the last line, as editors write it.
        self._written = f"{source}\n".encode("utf-8", "surrogatepass")
        try:
            self.file = Path(tempfile.mkdtemp(prefix="zoshyt-", dir=_FOLDER)) / name
            self.file.write_bytes(self._written)
        except OSError as e:
            raise EditorError(f"cannot write a file for the editor: {e.strerror}") from e

    def text(self) -> str:
        """The text as it is now, without the line end after the last line."""
        try:
            return self.file.read_bytes().decode().removesuffix("\n")
        except OSError as e:
            raise EditorError(f"cannot read the edited file: {e.strerror}") from e
        except UnicodeDecodeError as e:
            raise EditorError("the edited file is not UTF-8 text") from e

    def close(self) -> Path | None:
        """Remove the folder if nothing was written there, or return where that was kept."""
        folder = self.file.parent
        with suppress(OSError):
            names = os.listdir(folder)
            is_same = not self.file.exists() or self.file.read_bytes() == self._written
            if set(names) <= {self.file.name} and is_same:
                self.remove()
                return None
            if is_same:
                return folder
        return self.file

    def remove(self) -> None:
        shutil.rmtree(self.file.parent, ignore_errors=True)


def run(argv: list[str], file: Path, terminal: int, stopped: Callable[[], bool]) -> int:
    """Edit the file and return the editor's exit code, negative if a signal ended it.

    The editor gets the terminal for itself: Ctrl+C there does not reach the pane, or whatever
    started that. Once `stopped` says so, the editor is ended. Raises EditorError if it cannot
    start. Call on the main thread.
    """
    # The pane ignores Ctrl+Z, and a child would inherit that, but not a handler. Changing it in the
    # child instead (`preexec_fn`) is not safe while other threads run cells.
    old = signal.signal(signal.SIGTSTP, lambda *_: None)
    try:
        process = subprocess.Popen([*argv, str(file)], process_group=0)
    except OSError as e:
        raise EditorError(f"cannot start {argv[0]}: {e.strerror}") from e
    finally:
        signal.signal(signal.SIGTSTP, old)
    try:
        _give(terminal, process.pid)
        process.returncode = _wait(process.pid, stopped)
    finally:
        _give(terminal, os.getpgrp())
    return process.returncode


def _give(terminal: int, group: int) -> None:
    """Let this process group read the terminal and get the signals of its keys."""
    # Whoever does not have the terminal would be stopped for this.
    old = signal.signal(signal.SIGTTOU, signal.SIG_IGN)
    try:
        with suppress(OSError):  # it is gone, or the editor has ended already
            os.tcsetpgrp(terminal, group)
    finally:
        signal.signal(signal.SIGTTOU, old)


def _wait(pid: int, stopped: Callable[[], bool]) -> int:
    deadline = None
    while True:
        found, status = os.waitpid(pid, os.WNOHANG | os.WUNTRACED)
        if found and not os.WIFSTOPPED(status):
            if deadline is not None or stopped():
                _end_rest(pid, deadline)
            return os.waitstatus_to_exitcode(status)
        if found:
            # Ctrl+Z, or it wanted to read before it had the terminal. No shell is there to
            # bring it back, so it goes on at once.
            _signal(pid, signal.SIGCONT)
        if deadline is None and stopped():
            deadline = time.monotonic() + _END_SECONDS
            _signal(pid, signal.SIGTERM)
        elif deadline is not None and time.monotonic() > deadline:
            _signal(pid, signal.SIGKILL)
        time.sleep(_LOOK_SECONDS)


def _end_rest(group: int, deadline: float | None) -> None:
    """Wait for what the editor started: that may be the real editor, which still saves a text."""
    if deadline is None:  # the editor ended by itself, such as when its terminal was closed
        deadline = time.monotonic() + _END_SECONDS
        _signal(group, signal.SIGTERM)
    while _signal(group, 0):
        if time.monotonic() > deadline:
            _signal(group, signal.SIGKILL)
            return
        time.sleep(_LOOK_SECONDS)


def _signal(group: int, number: int) -> bool:
    """Send a signal, or with 0 none. Return False if everything in the group has ended."""
    try:
        os.killpg(group, number)
    except (ProcessLookupError, PermissionError):
        return False
    return True
