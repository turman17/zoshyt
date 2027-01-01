"""Read and change notebook files safely; the only module that touches the `.ipynb`.

Every change locks, re-reads, modifies and atomically replaces the file, so a reader never
sees a partial file and parallel zoshyt processes never lose each other's changes.
Cell numbers start at 1. Cell ids stay the same when cells move.
"""

import fcntl
import hashlib
import json
import os
import re
import unicodedata
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

import nbformat
from jupyter_core.paths import jupyter_runtime_dir
from nbformat import NotebookNode
from nbformat.v4 import new_code_cell, new_markdown_cell, new_notebook

from zoshyt.text import plain

RUN_LOCK = ".run.lock"

# How often a change is tried to be saved while another program changes the file.
_TRIES = 5
_DIRECTIONS = re.compile(r"[\u202a-\u202e\u2066-\u2069]")  # they reorder the text around them


class NotebookError(Exception):
    """A notebook problem with a message meant for the user."""


def load(path: str | Path) -> NotebookNode:
    """Return the validated notebook, in nbformat 4.5 or later, so every cell has an id.

    Never writes. Ids missing from the file are filled in, the same way on every load.
    Raises NotebookError if the file is missing, half-written or not a valid notebook.
    """
    return load_with_places(path)[0]


def load_with_places(path: str | Path) -> tuple[NotebookNode, set[str]]:
    """Like `load`; also return the ids that are not in the file, so only say where a cell is."""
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
        places = _fill_cell_ids(nb)
    except (AttributeError, KeyError, TypeError) as e:
        raise NotebookError(f"{path}: not a valid notebook") from e
    _validate(path, nb)
    return nb, places


def cell_at(path: str | Path, nb: NotebookNode, number: int) -> NotebookNode:
    """Return cell `number` (from 1) of a loaded notebook; `path` is for the error message."""
    if not 1 <= number <= len(nb.cells):
        raise NotebookError(f"{path}: no cell {number} (the notebook has {len(nb.cells)})")
    return nb.cells[number - 1]


def find_cell(path: str | Path, number: int, if_id: str | None = None) -> NotebookNode:
    """Return cell `number` (from 1) as it is in the file now.

    With `if_id`, raises NotebookError unless it is the cell with this id, which must be in the
    file: one that only says where a cell is would fit any cell there.
    """
    nb, places = load_with_places(path)
    return _checked_cell(path, nb, places, number, if_id)


def _checked_cell(
    path: str | Path, nb: NotebookNode, places: set[str], number: int, if_id: str | None
) -> NotebookNode:
    if if_id is None:
        return cell_at(path, nb, number)
    found = None if if_id in places else _number_of(nb, if_id)
    if found != number:
        where = f"cell {found} does" if found else "no cell does"
        raise NotebookError(f"{path}: cell {number} does not have the id {if_id}; {where}")
    return nb.cells[number - 1]


def _number_of(nb: NotebookNode, cell_id: str) -> int | None:
    return next((n for n, cell in enumerate(nb.cells, 1) if cell.id == cell_id), None)


def about(cell: NotebookNode) -> str | None:
    """Return the explanation saved with a cell, cleaned, unless it describes older code."""
    ours = cell.metadata.get("zoshyt")
    if not isinstance(ours, dict) or ours.get("source") != _fingerprint(cell.source):
        return None
    text = ours.get("about")
    return (clean_about(text) or None) if isinstance(text, str) else None


def clean_about(text: str) -> str:
    """Return an untrusted explanation as text that is safe to show and save, "" if none is left.

    Line breaks stay; whoever shows it joins the lines.
    """
    text = _DIRECTIONS.sub("", plain(text.replace("\r", "\n")))
    # JSON can hold half of a surrogate pair, which cannot be saved.
    return text.encode(errors="ignore").decode().strip()


def skip_note(cell: NotebookNode) -> str | None:
    """Return a warning if a batch stopped before it ran this cell again, which has older output.

    None if anything about the result is different by now, also in a copy of the cell.
    """
    ours = cell.metadata.get("zoshyt")
    mark = ours.get("skipped") if isinstance(ours, dict) else None
    if not isinstance(mark, dict) or not cell.get("outputs"):
        return None
    number = mark.get("stopped_at")
    if type(number) is not int or number < 1 or mark != _skip_mark(cell, number):
        return None
    return f"Earlier output · run stopped at cell {number}"


def add_cell(
    path: str | Path, source: str, *, markdown: bool = False, about: str | None = None
) -> tuple[int, str]:
    """Append a cell, creating the notebook if missing. Return its (number, id)."""
    cell = new_markdown_cell(source) if markdown else new_code_cell(source)
    if about is not None:
        _set_about(cell, about)
    with _locked(path):
        nb = load(path) if Path(path).exists() else _new_notebook()
        nb.cells.append(cell)
        _write(path, nb)
        return len(nb.cells), cell.id


def edit_cell(
    path: str | Path,
    number: int,
    source: str,
    *,
    about: str | None = None,
    if_id: str | None = None,
) -> str:
    """Replace a cell's source, clear its old output and return its id.

    With `if_id`, checks the cell like `find_cell` and writes nothing if it is another one.
    """
    with _locked(path):
        nb, places = load_with_places(path)
        cell = _checked_cell(path, nb, places, number, if_id)
        _set_source(cell, source)
        if about is not None:
            _set_about(cell, about)
        _write(path, nb)
        return cell.id


def replace_source(
    path: str | Path,
    cell_id: str,
    source: str,
    *,
    expected: str,
    only_in: NotebookNode | None = None,
) -> bool:
    """Replace the source of the cell with this id, wherever it is now, and clear its old output.

    Returns False and writes nothing if the cell is gone or no longer has the `expected` source.
    With `only_in`, the cells must also be the same as in that notebook. This is for an id that only
    says where the cell was.
    The caller had that for a while, so like `set_abouts` this never undoes a write by a program
    that does not use our lock.
    """
    with _locked(path):
        for _ in range(_TRIES):
            stamp = _stamp(path)
            nb = load(path)
            cell = next((c for c in nb.cells if c.id == cell_id), None)
            if cell is None or cell.source not in (expected, source):
                return False
            if only_in is not None and nb.cells != only_in.cells:
                return False
            if cell.source == source:
                return True  # somebody made the same change, and may have run it
            _set_source(cell, source)
            if _write(path, nb, stamp):
                return True
    raise NotebookError(f"{path}: keeps changing; the cell is not saved")


def insert_below(
    path: str | Path, cell_id: str, source: str, *, only_in: NotebookNode | None = None
) -> str | None:
    """Insert a code cell below the one with this id, wherever it is now. Return the new id.

    Returns None and writes nothing if that cell is gone. An id that is not in the file only says
    where the cell was: it needs `only_in`, and the cells must be the same as in that notebook.
    Like `replace_source`, this never undoes a write by a program that does not use our lock.
    """
    new = new_code_cell(source)
    with _locked(path):
        for _ in range(_TRIES):
            stamp = _stamp(path)
            nb, places = load_with_places(path)
            number = _number_of(nb, cell_id)
            if number is None or (only_in is None and cell_id in places):
                return None
            if only_in is not None and nb.cells != only_in.cells:
                return None
            nb.cells.insert(number, new)
            if _write(path, nb, stamp):
                return new.id
    raise NotebookError(f"{path}: keeps changing; the cell is not inserted")


def set_abouts(path: str | Path, abouts: Mapping[str, tuple[str, str]]) -> set[str]:
    """Save generated explanations, given as {cell id: (the code it describes, text)}.

    Skips cells that are gone or have other code by now, and returns the ids of the others.
    An explanation that is there by now stays. Nobody asked for this write, so it must not undo
    one by a program that does not use our lock: if the file changes meanwhile, starts again.
    """
    with _locked(path):
        for _ in range(_TRIES):
            stamp = _stamp(path)
            nb = load(path)
            current = [c for c in nb.cells if c.id in abouts and c.source == abouts[c.id][0]]
            missing = [cell for cell in current if about(cell) is None]
            for cell in missing:
                _set_about(cell, abouts[cell.id][1])
            if not missing or _write(path, nb, stamp):
                return {cell.id for cell in current}
    raise NotebookError(f"{path}: keeps changing; explanations not saved")


def mark_skipped(path: str | Path, before: NotebookNode, stopped_at: int) -> None:
    """Mark the results that a batch left as they were when it stopped at this cell.

    `before` is the notebook as the batch found it. Only code cells after that one in it are
    marked, and only if they still have the same source and output. Like `set_abouts`, this never
    undoes a write by a program that does not use our lock.
    """
    skipped = {c.id: _result(c) for c in before.cells[stopped_at:] if c.get("outputs")}
    with _locked(path):
        for _ in range(_TRIES):
            stamp = _stamp(path)
            nb = load(path)
            cells = [c for c in nb.cells if c.id in skipped and _result(c) == skipped[c.id]]
            for cell in cells:
                _set_ours(cell, skipped=_skip_mark(cell, stopped_at))
            if not cells or _write(path, nb, stamp):
                return
    raise NotebookError(f"{path}: keeps changing; skipped results not marked")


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
        _clear_skipped(cell)
        _write(path, nb)


def _set_source(cell: NotebookNode, source: str) -> None:
    cell.source = source
    if cell.cell_type == "code":
        cell.outputs = []
        cell.execution_count = None
        _clear_skipped(cell)


def _set_about(cell: NotebookNode, text: str) -> None:
    _set_ours(cell, about=text, source=_fingerprint(cell.source))


def _set_ours(cell: NotebookNode, **values: object) -> None:
    """Save values in our part of the cell's metadata, beside what is there."""
    ours = cell.metadata.get("zoshyt")
    kept = ours if isinstance(ours, dict) else {}
    cell.metadata["zoshyt"] = {**kept, **values}


def _clear_skipped(cell: NotebookNode) -> None:
    ours = cell.metadata.get("zoshyt")
    if isinstance(ours, dict) and "skipped" in ours:
        del ours["skipped"]
        if not ours:
            del cell.metadata["zoshyt"]


def _skip_mark(cell: NotebookNode, stopped_at: int) -> dict[str, object]:
    result = _fingerprint(json.dumps(_result(cell), sort_keys=True))
    return {"stopped_at": stopped_at, "id": cell.id, "result": result}


def _result(cell: NotebookNode) -> list[object]:
    return [cell.source, cell.execution_count, cell.outputs]


def _fingerprint(text: str) -> str:
    # JSON can hold half of a surrogate pair, which plain UTF-8 refuses.
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def runtime_path(path: str | Path, suffix: str) -> Path:
    """Return this notebook's file in zoshyt's user-only runtime directory (created if needed).

    Keyed by the notebook's real path as stored on disk, so every process, symlink and spelling
    of the name agrees on it, and two different files never do.
    """
    return _runtime_file(_stored_path(path), suffix)


def running_cell(path: str | Path) -> str | None:
    """Read the cell id only while a process holds the notebook's run lock."""
    try:
        with runtime_path(path, RUN_LOCK).open(encoding="ascii") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return lock.read(65) or None  # nbformat ids have at most 64 characters
    except OSError:
        pass
    return None


def _runtime_file(name: str, suffix: str) -> Path:
    folder = Path(jupyter_runtime_dir()) / "zoshyt"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = hashlib.sha256(os.fsencode(name)).hexdigest()[:32]
    return folder / f"{key}{suffix}"


def _stored_path(path: str | Path) -> str:
    """Return the real path, spelled as on disk where the file system accepts other spellings."""
    stored = os.path.sep
    for name in Path(os.path.realpath(path)).parts[1:]:
        stored = os.path.join(stored, _stored_name(stored, name))
    return stored


def _stored_name(folder: str, name: str) -> str:
    # More than once: a listing can miss a file that is being replaced.
    for _ in range(3):
        try:
            names = os.listdir(folder)
            if name in names:
                break
            wanted = os.path.join(folder, name)
            for other in names:
                if _folded(other) == _folded(name) and os.path.samefile(
                    os.path.join(folder, other), wanted
                ):
                    return other
            os.lstat(wanted)
        except OSError:  # not there yet, or a folder that we may not list
            break
    return name


def _folded(name: str) -> str:
    """Return the same text for every spelling that a file system may treat as one name."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFD", name).casefold())


def _new_notebook() -> NotebookNode:
    kernelspec = {"name": "python3", "display_name": "Python 3", "language": "python"}
    return new_notebook(metadata={"kernelspec": kernelspec, "language_info": {"name": "python"}})


def _fill_cell_ids(nb: NotebookNode) -> set[str]:
    """Give cells with a missing or repeated id one derived from their position. Return those."""
    derived = set()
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
            derived.add(new_id)
        seen.add(cell.id)
    return derived


def _validate(path: str | Path, nb: NotebookNode) -> None:
    try:
        nbformat.validate(nb)
    except nbformat.ValidationError as e:
        reason = str(e).splitlines()[0]
        raise NotebookError(f"{path}: not a valid notebook: {reason}") from e


@contextmanager
def _locked(path: str | Path) -> Iterator[None]:
    # The lock is a separate file because replacing the notebook changes its inode.
    # Its name ignores spelling even where that matters: sharing a lock is harmless, and the
    # notebook may not exist yet, so there may be no stored name to go by.
    with _runtime_file(_folded(os.path.realpath(path)), ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _stamp(path: str | Path) -> tuple[int, int, int] | None:
    """Return what changes whenever the file does; None if it is missing or cannot be read."""
    try:
        info = Path(path).stat()
    except OSError:
        return None
    return info.st_mtime_ns, info.st_size, info.st_ino


def _write(path: str | Path, nb: NotebookNode, stamp: tuple[int, int, int] | None = None) -> bool:
    """Validate, then atomically replace the file. Call with the lock held.

    With a `stamp`, returns False and leaves the file alone if it has another one by now.
    """
    _validate(path, nb)
    data = (nbformat.writes(nb) + "\n").encode()
    target = Path(_stored_path(path))
    temp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        with temp.open("wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if target.exists():
            temp.chmod(target.stat().st_mode & 0o777)
        if stamp is not None and _stamp(path) != stamp:
            return False
        temp.replace(target)
        return True
    finally:
        temp.unlink(missing_ok=True)
