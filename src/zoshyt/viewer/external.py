"""Open pictures in the computer's image viewer, for terminals that cannot show them."""

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

_folder: Path | None = None  # private; its files stay, as the viewer may still show them


def viewer() -> str | None:
    """What to call the image viewer, or None if there is none that the reader would see."""
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        return None  # it would open on the other computer
    if sys.platform == "darwin":
        return "Preview" if shutil.which("open") else None
    has_screen = os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    return "your image viewer" if has_screen and shutil.which("xdg-open") else None


def show(png: bytes) -> str:
    """Open a picture without waiting for the viewer. Return what to say about it.

    The same picture is the same file, so that a viewer need not open it twice.
    """
    global _folder
    name = viewer()
    if name is None:
        return "no image viewer here"
    command = ["open", "-b", "com.apple.Preview"] if sys.platform == "darwin" else ["xdg-open"]
    try:
        if _folder is None or not _folder.is_dir():  # the system empties it after some days
            _folder = Path(tempfile.mkdtemp(prefix="zoshyt-"))
        path = _folder / f"{hashlib.sha256(png).hexdigest()[:16]}.png"
        path.write_bytes(png)
        subprocess.Popen(
            [*command, str(path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,  # keep Ctrl+C in the pane away from it
        )
    except OSError:
        return f"cannot open {name}"
    return f"opening in {name}"
