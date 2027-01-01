"""The `run`, `show` and `stop` commands. Each returns an exit code.

The reader is usually a coding agent, so the output is compact plain text.
"""

import base64
import json
import os
import re
import shlex
import stat
import sys
import tempfile
import unicodedata
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path

from nbformat import NotebookNode

from zoshyt import feed, selection, store
from zoshyt.store import NotebookError
from zoshyt.text import plain

INTERRUPTED = 130  # what shells report for a program ended by Ctrl+C
_MAY_RUN = "interrupted; the cell may still be running"

# What Python prints for an object without a text form of its own, such as a styled table.
_REPR = re.compile(r"<.*>")
# How many rows a longer table keeps at its start, and as many at its end.
_TABLE_ENDS = 30
# Columns are aligned up to this width. One long cell must not pad every row.
_ALIGNED_COLUMN = 100

_PNG_START = b"\x89PNG\r\n\x1a\n"
_PNG_END = b"IEND\xaeB`\x82"


def run(path: Path, number: int | None, *, if_id: str | None = None) -> int:
    """Run one cell, or with None every cell on a fresh kernel up to the first failure.

    With `if_id`, runs nothing if the cell with this number does not have that id.
    """
    try:
        if number is None:
            return _run_all(path)
        return _run_one(path, number, store.find_cell(path, number, if_id))
    except KeyboardInterrupt:
        return _fail(_MAY_RUN, INTERRUPTED)


def run_added(path: Path, cell_id: str) -> int:
    """Run the cell that was just added, whatever its number is by now."""
    try:
        for number, cell in enumerate(store.load(path).cells, 1):
            if cell.id == cell_id:
                return _run_one(path, number, cell)
    except KeyboardInterrupt:
        return _fail(_MAY_RUN, INTERRUPTED)
    raise NotebookError(f"{path}: the new cell is no longer in the notebook")


def show(path: Path, number: int | None, *, with_id: bool = False) -> int:
    """Print source and output of one cell, or with None of all; save plots as PNG files."""
    if path.is_dir():
        raise NotebookError(f"{path}: a folder; only `show FOLDER --selected` works")
    nb, places = store.load_with_places(path)
    unsaved = places if with_id else None
    if number is None:
        return _show(path, list(enumerate(nb.cells, 1)), everything=True, unsaved=unsaved)
    return _show(path, [(number, store.cell_at(path, nb, number))], unsaved=unsaved)


def show_selected(path: Path, *, with_id: bool = False) -> int:
    """Do the same as `show` for the cell, or a folder's card, that is selected in the pane.

    The plot that is zoomed there is marked.
    """
    if path.is_dir():
        return _show_card(path)
    try:
        cell_id, plot = selection.read_with_plot(path)
    except NotebookError:
        store.load(path)  # a missing or broken notebook is the better thing to report
        raise
    nb, places = store.load_with_places(path)
    for number, cell in enumerate(nb.cells, 1):
        if cell.id == cell_id:
            zoomed = plot and _find_plot(cell, plot)
            return _show(path, [(number, cell)], zoomed=zoomed, unsaved=places if with_id else None)
    raise NotebookError(f"{path}: the selected cell is no longer in the notebook")


def _show_card(folder: Path) -> int:
    root = feed.project_root(folder)
    try:
        card_id = selection.read(feed.feed_path(root))
    except NotebookError as e:
        message = "no card is selected; is `zoshyt watch` open and not empty?"
        raise NotebookError(f"{folder}: {message}") from e
    card = next((card for card in feed.load(root) if card.id == card_id), None)
    if card is None:
        raise NotebookError(f"{folder}: the selected card is no longer in the feed")
    if card.note is not None:
        text = card.note.rstrip("\n")
    elif card.file is not None:
        if feed.allowed(root, card) is None:
            message = "the selected file is outside the project; `zoshyt post` it to allow it"
            if feed.real_path(root / card.file) is None:
                message = "the path of the selected file cannot be followed"
            raise NotebookError(f"{folder}: {message}")
        text = _path_text(root / card.file)
    elif card.run is not None:
        text = _run_text(root, card, card.run)
    else:
        text = f"{card.count} files changed"
    # A note, a file name or a command can hold what UTF-8 cannot.
    print(plain(text).encode(errors="backslashreplace").decode())
    return 0


def _path_text(path: Path) -> str:
    text = str(path)
    return text if text.isprintable() else json.dumps(text)  # so that it can be recovered


def _run_text(root: Path, card: feed.Card, run: feed.Run) -> str:
    where = "" if run.folder == "." else f"  (in {_one_line(run.folder)})"
    lines = [plain(run.command) + where, feed.result_line(run)]
    if run.code != 0 and not run.interrupted:  # the same as on the card
        lines += [f"- {_one_line(name)}" for name in run.names]
        if run.more:
            lines.append(f"- … {run.more:,} more")
        if excerpt := plain(run.excerpt).strip("\n"):
            lines += ["--- output", excerpt]
    path = feed.output_path(root, card)
    if path is None:
        lines.append("[the whole output is no longer there]")
    else:
        left_out = f"; {run.missing:,} bytes in the middle were not kept" if run.missing else ""
        lines.append(f"[whole output: {_path_text(path)}{left_out}]")
    return "\n".join(lines)


def stop(path: Path) -> int:
    """End the notebook's kernel."""
    from zoshyt import kernel

    print("kernel stopped" if kernel.stop(path) else "no kernel was running")
    return 0


def _find_plot(cell: NotebookNode, plot: selection.PlotMark) -> int | None:
    """Return the index of the output with this plot, or None if it is not there any more.

    The pane and `show` each skip some broken PNGs. If not the same ones, their numbers differ.
    """
    from zoshyt.viewer.kitty import png_size

    found = []
    for index, output in enumerate(cell.get("outputs", [])):
        if not _is_plot(output):
            continue
        try:
            png = base64.b64decode(output.data["image/png"])
        except ValueError:
            continue
        try:
            png_size(png)
            in_pane = True
        except ValueError:
            in_pane = False
        if in_pane != _is_png(png):
            return None
        if in_pane:
            found.append((index, png))
    if len(found) != plot.count or not 1 <= plot.position <= plot.count:
        return None
    index, png = found[plot.position - 1]
    return index if selection.PlotMark.of(png, plot.position, plot.count) == plot else None


def _show(
    path: Path,
    cells: list[tuple[int, NotebookNode]],
    *,
    everything: bool = False,
    zoomed: int | None = None,
    unsaved: set[str] | None = None,
) -> int:
    """Print the cells; `zoomed` is the index of the output to mark, if there is just one cell.

    Their ids are printed too if `unsaved` says which of them are not in the file.
    """
    plots = _PlotFolder(path)
    blocks = []
    for n, cell in cells:
        lines = [f"[{n}] {cell.cell_type}"]
        if unsaved is not None:
            lines[0] += " · no saved id" if cell.id in unsaved else f" · id {cell.id}"
        if cell.cell_type == "code" and (about := store.about(cell)):
            lines.append(f"about: {_one_line(about)}")
        lines.append(plain(cell.source).rstrip("\n"))
        if cell.get("outputs"):
            lines.append("--- output")
            shown = list(_output_lines(cell, n, plots, zoomed))
            if shown and (note := store.skip_note(cell)):
                lines.append(note)
            lines += shown
        plots.remove_old(n)
        blocks.append("\n".join(lines))
    if everything:
        plots.remove_old(None)
    print("\n\n".join(blocks) or "(no cells)")
    return 0


def _run_one(path: Path, number: int, cell: NotebookNode) -> int:
    from zoshyt import kernel

    if cell.cell_type != "code":
        print(f"cell {number} is {cell.cell_type}; nothing to run")
        return 0
    result = kernel.execute(path, cell.id)
    number = _number_now(path, cell.id) or number
    if result.outcome is kernel.Outcome.CANCELLED:
        return _fail(f"interrupted; cell {number} was not run", INTERRUPTED)
    print("\n".join(_run_lines(path, number, result.outputs)) or "(no output)", flush=True)
    return _exit_code(result.outcome.value, number)


def _number_now(path: Path, cell_id: str) -> int | None:
    """Return the number of a cell, which others can change during a run, or None if it is gone."""
    with suppress(NotebookError):  # the result of the run matters more than a broken file
        cells = store.load(path).cells
        return next((n for n, cell in enumerate(cells, 1) if cell.id == cell_id), None)
    return None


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
    print(f"zoshyt: {plain(message)}", file=sys.stderr)
    return code


def _run_lines(path: Path, number: int, outputs: list[NotebookNode]) -> list[str]:
    lines = [text for o in outputs if not _is_plot(o) and (text := _text(o))]
    if count := sum(map(_is_plot, outputs)):
        plots = "1 plot" if count == 1 else f"{count} plots"
        command = f"zoshyt show {shlex.quote(str(path))} {number}"
        lines.append(f"[{plots}; save as PNG: {plain(command)}]")
    return lines


def _output_lines(
    cell: NotebookNode, number: int, plots: "_PlotFolder", zoomed: int | None
) -> Iterator[str]:
    for index, output in enumerate(cell.outputs):
        if _is_plot(output):
            saved = plots.save(number, output.data["image/png"])
            name = "selected plot" if index == zoomed else "plot"
            yield f"[{name}: {saved or 'invalid PNG data, not saved'}]"
        elif text := _text(output):
            yield text


def _is_png(data: bytes) -> bool:
    return data.startswith(_PNG_START) and _PNG_END in data


def _is_plot(output: NotebookNode) -> bool:
    return "image/png" in output.get("data", {})


def _text(output: NotebookNode) -> str:
    """Return an output's text without the final newline."""
    if output.output_type == "stream":
        text = output.text
    elif output.output_type == "error":
        text = "\n".join(output.traceback) or f"{output.ename}: {output.evalue}"
    elif table := _table(output.data):
        return table
    elif "text/plain" in output.data:
        text = output.data["text/plain"]
    else:
        text = f"[output without text: {', '.join(output.data)}]" if output.data else ""
    return plain(text).rstrip("\n")


def _table(data: NotebookNode) -> str | None:
    """Return a table that exists only as HTML as aligned text, or None if it is not one.

    A long table is shortened: all of it could flood the agent.
    """
    text = data.get("text/plain", "").strip()
    if "text/html" not in data or (text and not _REPR.fullmatch(text)):
        return None
    from zoshyt.table import parse_table

    table = parse_table(data["text/html"])
    if table is None:
        return None
    body, left_out = table.body, len(table.body) - 2 * _TABLE_ENDS
    if left_out > 0:
        body = body[:_TABLE_ENDS] + body[-_TABLE_ENDS:]
    rows = [[_one_line(text) for text in row] for row in [*table.head, *body]]
    widths = [min(_ALIGNED_COLUMN, max(map(_width, column))) for column in zip(*rows, strict=True)]
    lines = []
    for row in rows:
        cells = (c + " " * (size - _width(c)) for c, size in zip(row, widths, strict=True))
        lines.append("  ".join(cells).rstrip())
    if left_out > 0:
        more = f"… {left_out} more row{'s' if left_out > 1 else ''}"
        lines.insert(len(table.head) + _TABLE_ENDS, more)
    above = [_one_line(text) for text in [*table.above, table.caption] if text.strip()]
    return "\n".join([*above, *lines, *map(_one_line, table.below)])


def _one_line(text: str) -> str:
    return plain(" ".join(text.split()))


def _width(text: str) -> int:
    """How many terminal columns a text takes; rich knows better, but takes long to load."""
    if text.isascii():
        return len(text)
    return sum(
        0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in "WF" else 1
        for c in text
    )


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
        if not _is_png(png):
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
