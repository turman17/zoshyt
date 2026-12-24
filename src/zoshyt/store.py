"""Read and change notebook files safely; the only module that touches the `.ipynb`.

Every change locks, re-reads, modifies and atomically replaces the file, so a reader never
sees a partial file and parallel zoshyt processes never lose each other's changes.
Cell numbers start at 1. Cell ids stay the same when cells move.
"""

import fcntl
import hashlib
import os
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

import nbformat
from jupyter_core.paths import jupyter_runtime_dir
from nbformat import NotebookNode
from nbformat.v4 import new_code_cell, new_markdown_cell, new_notebook


class NotebookError(Exception):
    """A notebook problem with a message meant for the user."""


def load(path: str | Path) -> NotebookNode:
    """Return the validated notebook, in nbformat 4.5 or later, so every cell has an id.

    Never writes. Ids missing from the file are filled in, the same way on every load.
    Raises NotebookError if the file is missing, half-written or not a valid notebook.
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise NotebookError(f"{path}: not found") from None
    except OSError as e:
        raise NotebookError(f"{path}: cannot read: {e.strerror}") from e
    except UnicodeDecodeError as e:
        raise NotebookError(f"{path}: not a notebook (not UTF-8 text)") from e
    try:
        nb = nbformat.reader.reads(text)
    except nbformat.reader.NotJSONError as e:
        raise NotebookError(f"{path}: not valid JSON; the file may be half-written") from e
    except (nbformat.ValidationError, ValueError, AttributeError, KeyError, TypeError) as e:
        raise NotebookError(f"{path}: not a valid notebook") from e
    if nb.get("nbformat") != 4:
        raise NotebookError(f"{path}: not a version 4 notebook; convert it with Jupyter first")
    try:
        _fill_cell_ids(nb)
    except (AttributeError, KeyError, TypeError) as e:
        raise NotebookError(f"{path}: not a valid notebook") from e
    _validate(path, nb)
    return nb


def cell_at(path: str | Path, nb: NotebookNode, number: int) -> NotebookNode:
    """Return cell `number` (from 1) of a loaded notebook; `path` is for the error message."""
    if not 1 <= number <= len(nb.cells):
        raise NotebookError(f"{path}: no cell {number} (the notebook has {len(nb.cells)})")
    return nb.cells[number - 1]


def add_cell(path: str | Path, source: str, *, markdown: bool = False) -> tuple[int, str]:
    """Append a cell, creating the notebook if missing. Return its (number, id)."""
    cell = new_markdown_cell(source) if markdown else new_code_cell(source)
    with _locked(path):
        nb = load(path) if Path(path).exists() else _new_notebook()
        nb.cells.append(cell)
        _write(path, nb)
        return len(nb.cells), cell.id


def edit_cell(path: str | Path, number: int, source: str) -> str:
    """Replace a cell's source, clear its old output and return its id."""
    with _locked(path):
        nb = load(path)
        cell = cell_at(path, nb, number)
        cell.source = source
        if cell.cell_type == "code":
            cell.outputs = []
            cell.execution_count = None
        _write(path, nb)
        return cell.id


def set_outputs(
    path: str | Path,
    cell_id: str,
    outputs: Sequence[NotebookNode],
    execution_count: int | None,
    *,
    source: str,
) -> None:
    """Replace the outputs of the code cell with this id, wherever it is now.

    `source` is the code that was run. Raises NotebookError and writes nothing if the cell's
    source is now different, the cell was deleted or an output is invalid.
    """
    with _locked(path):
        nb = load(path)
        cell = next((c for c in nb.cells if c.id == cell_id), None)
        if cell is None:
            raise NotebookError(f"{path}: cell {cell_id} is no longer in the notebook")
        if cell.source != source:
            raise NotebookError(f"{path}: cell {cell_id} was edited while it ran; output not saved")
        cell.outputs = list(outputs)
        cell.execution_count = execution_count
        _write(path, nb)


def runtime_path(path: str | Path, suffix: str) -> Path:
    """Return this notebook's file in zoshyt's user-only runtime directory (created if needed).

    Keyed by the notebook's real path, so every process and symlink agrees on it.
    """
    folder = Path(jupyter_runtime_dir()) / "zoshyt"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = hashlib.sha256(os.fsencode(os.path.realpath(path))).hexdigest()[:32]
    return folder / f"{key}{suffix}"


def _new_notebook() -> NotebookNode:
    kernelspec = {"name": "python3", "display_name": "Python 3", "language": "python"}
    return new_notebook(metadata={"kernelspec": kernelspec, "language_info": {"name": "python"}})


def _fill_cell_ids(nb: NotebookNode) -> None:
    """Give cells with a missing or repeated id one derived from their position."""
    nb.nbformat_minor = max(nb.nbformat_minor, 5)
    taken = {cell.get("id") for cell in nb.cells}
    seen = set()
    for number, cell in enumerate(nb.cells, 1):
        if "id" not in cell or cell.id in seen:
            new_id = f"cell-{number}"
            while new_id in taken:
                new_id += "x"
            cell.id = new_id
            taken.add(new_id)
        seen.add(cell.id)


def _validate(path: str | Path, nb: NotebookNode) -> None:
    try:
        nbformat.validate(nb)
    except nbformat.ValidationError as e:
        reason = str(e).splitlines()[0]
        raise NotebookError(f"{path}: not a valid notebook: {reason}") from e


@contextmanager
def _locked(path: str | Path) -> Iterator[None]:
    # The lock is a separate file because replacing the notebook changes its inode.
    with runtime_path(path, ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _write(path: str | Path, nb: NotebookNode) -> None:
    """Validate, then atomically replace the file. Call with the lock held."""
    _validate(path, nb)
    data = (nbformat.writes(nb) + "\n").encode()
    target = Path(os.path.realpath(path))
    temp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        with temp.open("wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if target.exists():
            temp.chmod(target.stat().st_mode & 0o777)
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)
