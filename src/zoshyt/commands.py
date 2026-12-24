"""The `run`, `show` and `stop` commands. Each returns an exit code.

The reader is usually a coding agent, so the output is compact plain text.
"""

import base64
import os
import re
import shlex
import stat
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

from nbformat import NotebookNode

from zoshyt import store
from zoshyt.store import NotebookError

INTERRUPTED = 130  # what shells report for a program ended by Ctrl+C

_TERMINAL_CODES = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # titles and links
    r"|\x1b[PX^_].*?\x1b\\"  # device strings, such as images
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"  # colours and cursor movement
    r"|\x1b[ -/]*[0-~]",
    re.DOTALL,
)
_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_PNG_START = b"\x89PNG\r\n\x1a\n"
_PNG_END = b"IEND\xaeB`\x82"


def run(path: Path, number: int | None) -> int:
    """Run one cell, or with None every cell on a fresh kernel up to the first failure."""
    try:
        return _run_all(path) if number is None else _run_one(path, number)
    except KeyboardInterrupt:
        return _fail("interrupted; the cell may still be running", INTERRUPTED)


def show(path: Path, number: int | None) -> int:
    """Print source and output of one cell, or with None of all; save plots as PNG files."""
    nb = store.load(path)
    if number is None:
        cells = list(enumerate(nb.cells, 1))
    else:
        cells = [(number, store.cell_at(path, nb, number))]
    plots = _PlotFolder(path)
    blocks = []
    for n, cell in cells:
        lines = [f"[{n}] {cell.cell_type}", plain(cell.source).rstrip("\n")]
        if cell.get("outputs"):
            lines += ["--- output", *_output_lines(cell, n, plots)]
        plots.remove_old(n)
        blocks.append("\n".join(lines))
    if number is None:
        plots.remove_old(None)
    print("\n\n".join(blocks) or "(no cells)")
    return 0


def stop(path: Path) -> int:
    """End the notebook's kernel."""
    from zoshyt import kernel

    print("kernel stopped" if kernel.stop(path) else "no kernel was running")
    return 0


def plain(text: str) -> str:
    """Return text without terminal codes, and progress lines as they ended up on screen."""
    text = _TERMINAL_CODES.sub("", text).replace("\r\n", "\n")
    lines = (line.rstrip("\r").rpartition("\r")[2] for line in text.split("\n"))
    return _CONTROLS.sub("", "\n".join(lines))


def _run_one(path: Path, number: int) -> int:
    from zoshyt import kernel

    cell = store.cell_at(path, store.load(path), number)
    if cell.cell_type != "code":
        print(f"cell {number} is {cell.cell_type}; nothing to run")
        return 0
    result = kernel.execute(path, cell.id)
    if result.outcome is kernel.Outcome.CANCELLED:
        return _fail(f"interrupted; cell {number} was not run", INTERRUPTED)
    print("\n".join(_run_lines(path, number, result.outputs)) or "(no output)", flush=True)
    return _exit_code(result.outcome.value, number)


def _run_all(path: Path) -> int:
    from zoshyt import kernel

    count = 0
    for number, result in kernel.execute_all(path):
        if result.outcome is kernel.Outcome.CANCELLED:
            return _fail(f"interrupted; cell {number} and later were not run", INTERRUPTED)
        if lines := _run_lines(path, number, result.outputs):
            print(f"[{number}]", *lines, sep="\n", flush=True)
        if code := _exit_code(result.outcome.value, number, "; later cells were not run"):
            return code
        count += 1
    print(f"ran {count} cells")
    return 0


def _exit_code(outcome: str, number: int, rest: str = "") -> int:
    if outcome == "ok":
        return 0
    if outcome == "interrupted":
        return _fail(f"cell {number} was interrupted{rest}", INTERRUPTED)
    return _fail(f"cell {number} failed{rest}", 1)


def _fail(message: str, code: int) -> int:
    print(f"zoshyt: {message}", file=sys.stderr)
    return code


def _run_lines(path: Path, number: int, outputs: list[NotebookNode]) -> list[str]:
    lines = [text for o in outputs if not _is_plot(o) and (text := _text(o))]
    if count := sum(map(_is_plot, outputs)):
        plots = "1 plot" if count == 1 else f"{count} plots"
        command = f"zoshyt show {shlex.quote(str(path))} {number}"
        lines.append(f"[{plots}; save as PNG: {command}]")
    return lines


def _output_lines(cell: NotebookNode, number: int, plots: "_PlotFolder") -> Iterator[str]:
    for output in cell.outputs:
        if _is_plot(output):
            saved = plots.save(number, output.data["image/png"])
            yield f"[plot: {saved or 'invalid PNG data, not saved'}]"
        elif text := _text(output):
            yield text


def _is_plot(output: NotebookNode) -> bool:
    return "image/png" in output.get("data", {})


def _text(output: NotebookNode) -> str:
    """Return an output's text without the final newline."""
    if output.output_type == "stream":
        text = output.text
    elif output.output_type == "error":
        text = "\n".join(output.traceback) or f"{output.ename}: {output.evalue}"
    elif "text/plain" in output.data:
        text = output.data["text/plain"]
    else:
        text = f"[output without text: {', '.join(output.data)}]" if output.data else ""
    return plain(text).rstrip("\n")


class _PlotFolder:
    """This notebook's PNG files, named by cell and position, in a user-only folder."""

    def __init__(self, path: Path) -> None:
        self.root = Path(tempfile.gettempdir()) / f"zoshyt-{os.getuid()}"
        self.folder = self.root / store.runtime_path(path, "").name
        self.saved: dict[Path, int] = {}

    def save(self, number: int, data: str) -> Path | None:
        """Write a plot of cell `number`; return its path, or None if it is not a PNG."""
        try:
            png = base64.b64decode(data)
        except ValueError:
            return None
        if not png.startswith(_PNG_START) or _PNG_END not in png:
            return None
        self._create()
        position = list(self.saved.values()).count(number) + 1
        target = self.folder / f"{number}-{position}.png"
        # Replace in one step: another program may be reading the previous version.
        temp = self.folder / f"{target.name}.{os.getpid()}.tmp"
        temp.write_bytes(png)
        temp.replace(target)
        self.saved[target] = number
        return target

    def remove_old(self, number: int | None) -> None:
        """Delete files of cell `number`, or with None of any cell, that were not just saved."""
        if not self._is_private():
            return
        for file in self.folder.glob("*.png" if number is None else f"{number}-*.png"):
            if file not in self.saved:
                file.unlink(missing_ok=True)

    def _create(self) -> None:
        self.root.mkdir(mode=0o700, exist_ok=True)
        if not self._is_private():
            raise NotebookError(f"{self.root}: not a private folder of yours; remove it first")
        self.folder.mkdir(mode=0o700, exist_ok=True)

    def _is_private(self) -> bool:
        """The shared temporary directory lets anyone create our folder's name first."""
        try:
            info = self.root.lstat()
        except FileNotFoundError:
            return False
        mine = stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
        return mine and not stat.S_IMODE(info.st_mode) & 0o077
