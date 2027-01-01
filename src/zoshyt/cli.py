"""Command line entry point.

Modules that load Jupyter or the viewer are imported only by the command that needs them.
"""

import argparse
import importlib
import os
import shlex
import shutil
import sys
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from types import ModuleType
from typing import NoReturn

from zoshyt.text import plain


class _CliError(Exception):
    """A message to print before exiting with status 1."""


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        super().error(plain(message))


class _Version(argparse.Action):
    def __call__(self, parser: argparse.ArgumentParser, *_: object) -> NoReturn:
        # Imported here: only this option needs it, and it is slow.
        from importlib.metadata import version

        print(f"zoshyt {version('zoshyt')}")
        parser.exit()


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command and return its exit code."""
    try:
        parser = _parser()
        args = parser.parse_args(argv)
        if args.command == "add" and args.markdown and args.about is not None:
            parser.error("argument --about: not allowed with argument --markdown")
        if args.command == "run" and args.all and args.if_id is not None:
            parser.error("argument --if-id: not allowed with argument --all")
        if args.command == "test":
            command = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
            if not command:
                parser.error("test: a command is required, such as `zoshyt test pytest -q`")
            return _test(command)
        from zoshyt.feed import FeedError

        errors = (_CliError, FeedError, OSError)
        if args.command != "post":  # it does without Jupyter, which `store` loads
            from zoshyt.store import NotebookError

            errors += (NotebookError,)
        try:
            return _dispatch(args)
        except errors as e:
            print(f"zoshyt: {plain(str(e))}", file=sys.stderr)
            return 1
    except KeyboardInterrupt:
        print("zoshyt: interrupted", file=sys.stderr)
        return 130  # what shells report for a program ended by Ctrl+C


def _dispatch(args: argparse.Namespace) -> int:
    match args.command:
        case "add":
            return _add(args)
        case "edit":
            return _edit(args)
        case "run":
            # None means every cell, on a fresh kernel.
            return _module("zoshyt.commands").run(args.file, args.number, if_id=args.if_id)
        case "show" if args.selected:
            return _module("zoshyt.commands").show_selected(args.file, with_id=args.with_id)
        case "show":
            return _module("zoshyt.commands").show(args.file, args.number, with_id=args.with_id)
        case "stop":
            return _module("zoshyt.commands").stop(args.file)
        case "post":
            return _post(args.files)
        case "watch":
            return _watch(args.folder)
        case _:
            return _module("zoshyt.viewer.app").open(args.file, ai=not args.no_ai)


def _add(args: argparse.Namespace) -> int:
    from zoshyt import store

    # Import first: failing after the cell is saved would invite a retry that adds it twice.
    commands = _module("zoshyt.commands") if args.run else None
    source = _read_source()
    number, cell_id = store.add_cell(args.file, source, markdown=args.markdown, about=args.about)
    print(number, flush=True)
    # By id: another cell may have this number by now.
    return commands.run_added(args.file, cell_id) if commands else 0


def _edit(args: argparse.Namespace) -> int:
    from zoshyt import store

    source = _read_source()
    if args.about is not None:
        cell = store.find_cell(args.file, args.number, args.if_id)
        if cell.cell_type != "code":
            message = f"cell {args.number} is {cell.cell_type}; --about is for code"
            raise _CliError(f"{args.file}: {message}")
    store.edit_cell(args.file, args.number, source, about=args.about, if_id=args.if_id)
    return 0


def _post(paths: list[Path]) -> int:
    from zoshyt import feed, files

    root = feed.project_root(Path.cwd())
    if not paths:
        if sys.stdin.isatty():
            message = "nothing to post; use `zoshyt post FILE…`, or give a note on stdin"
            raise _CliError(message)
        feed.add_note(root, _read_source("the note"))
        return 0
    checked = []
    for path in paths:
        # Resolved once, so the file that is checked is the one that may be shown.
        real = feed.real_path(path)
        stamp = files.stamp(real) if real else None
        if stamp is None:
            raise _CliError(f"{path}: {'not a file' if os.path.exists(path) else 'not found'}")
        if not files.is_shown(path):
            raise _CliError(f"{path}: not an image, a diagram or a Markdown file")
        checked.append((path.absolute(), stamp, real))
    for path, stamp, real in checked:
        feed.add_file(root, path, stamp, again=True, real=real)
    return 0


def _test(command: list[str]) -> int:
    """Run the command as if it was started without zoshyt, then add a card with its result."""
    # Before the run, which can replace the installed zoshyt.
    from zoshyt import feed, results, runs

    for stream in (sys.stdout, sys.stderr):  # the command writes directly to the files below them
        if stream is not None:  # as it is if the shell closed it
            stream.flush()
    try:
        ran = runs.run(command)
    except FileNotFoundError:  # the codes are those of a shell
        found = shutil.which(command[0])
        problem = "cannot be started: its interpreter is missing" if found else "command not found"
        _warn(f"{command[0]}: {problem}")
        return 127
    except OSError as e:
        _warn(f"{command[0]}: cannot be started: {e.strerror}")
        return 126
    try:
        folder = Path.cwd()
        result = results.read(ran.output, ran.code)
        # The part that is cut can hide a whole run of tests, and nothing left would tell.
        is_whole = ran.missing == 0
        run = feed.Run(
            command=shlex.join(command),
            folder=str(folder),
            code=ran.code,
            seconds=ran.seconds,
            interrupted=ran.interrupted,
            passed=result.passed if is_whole else None,
            failed=result.failed if is_whole else None,
            names=tuple(result.names),
            more=result.more,
            excerpt=result.excerpt,
            missing=ran.missing,
        )
        feed.add_run(feed.project_root(folder), run, ran.output)
    except KeyboardInterrupt:
        pass
    except Exception as e:  # whatever it is, the result of the command counts
        _warn(f"no card for this run: {e or type(e).__name__}")
    return ran.code


def _warn(message: str) -> None:
    """Print one line. A closed stderr is no error, not even when Python flushes it at the end."""
    line = f"zoshyt: {' '.join(plain(message).split())}\n"
    with suppress(OSError):
        os.write(2, line.encode(errors="backslashreplace"))


def _watch(folder: Path) -> int:
    if not folder.is_dir():
        raise _CliError(f"{folder}: {'not a folder' if folder.exists() else 'not found'}")
    return _module("zoshyt.viewer.watch").open(folder)


def _module(name: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as e:
        if e.name is None or not e.name.startswith("zoshyt."):
            raise
        raise _CliError(f"this command is not available yet ({e.name} is missing)") from e


def _read_source(what: str = "the cell source") -> str:
    """Read a text from stdin, without the final newline that shells add."""
    try:
        return sys.stdin.buffer.read().decode("utf-8").removesuffix("\n")
    except UnicodeDecodeError as e:
        raise _CliError(f"{what} on stdin is not UTF-8 text") from e


def _cell_number(text: str) -> int:
    if not text.isdecimal() or int(text) < 1:
        raise argparse.ArgumentTypeError(f"{text!r} is not a cell number (they start at 1)")
    return int(text)


def _explanation(text: str) -> str:
    if not text.strip():
        raise argparse.ArgumentTypeError("the explanation is empty")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise argparse.ArgumentTypeError("the explanation is not UTF-8 text") from None
    return text


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="zoshyt", description="A terminal notebook that sits beside a coding agent."
    )
    parser.add_argument("--version", action=_Version, nargs=0, help="show the version and exit")
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")

    def bare(name: str, text: str) -> argparse.ArgumentParser:
        return commands.add_parser(name, help=text, description=text)

    def command(
        name: str, text: str, file: str = "notebook file (.ipynb)"
    ) -> argparse.ArgumentParser:
        sub = bare(name, text)
        sub.add_argument("file", type=Path, help=file)
        return sub

    view = command("open", "Show the notebook and follow its changes.")
    view.add_argument("--no-ai", action="store_true", help="never ask claude to explain code")

    add = command("add", "Append a cell with source from stdin and print its number.")
    kind = add.add_mutually_exclusive_group()
    kind.add_argument("--markdown", action="store_true", help="add Markdown text instead of code")
    kind.add_argument("--run", action="store_true", help="also run the new cell")

    # Not in the group above: an explained cell can also be run.
    about = {"type": _explanation, "metavar": "TEXT", "help": "explain the code in plain words"}
    add.add_argument("--about", **about)

    edit = command("edit", "Replace a cell's source from stdin and clear its output.")
    edit.add_argument("number", type=_cell_number, help="cell number, from 1")
    edit.add_argument("--about", **about)
    if_id = {"metavar": "ID", "help": "only if the cell has this id, from `show --with-id`"}
    edit.add_argument("--if-id", **if_id)

    run = command("run", "Run a cell, save its output and print the text.")
    which = run.add_mutually_exclusive_group(required=True)
    which.add_argument("number", type=_cell_number, nargs="?", help="cell number, from 1")
    which.add_argument("--all", action="store_true", help="run every cell on a fresh kernel")
    run.add_argument("--if-id", **if_id)

    show = command(
        "show",
        "Print source and output; save plots as temporary PNG files.",
        "notebook file (.ipynb), or a watched folder with --selected",
    )
    what = show.add_mutually_exclusive_group()
    what.add_argument("number", type=_cell_number, nargs="?", help="cell number (default: all)")
    what.add_argument("--selected", action="store_true", help="what is selected in the pane")
    show.add_argument("--with-id", action="store_true", help="also print the ids of cells")

    command("stop", "Stop the notebook's kernel.")

    watch = bare("watch", "Show new images, diagrams, documents and notes of a project.")
    watch.add_argument("folder", type=Path, nargs="?", default=Path(), help="default: this folder")

    post = bare(
        "post", "Show images, Mermaid diagrams and Markdown files, or a note from stdin, in watch."
    )
    post.add_argument("files", type=Path, nargs="*", metavar="file", help="default: read a note")

    test = bare("test", "Run a command, such as tests, and show its result in watch.")
    # With this, options of the command are not taken for ours.
    test.add_argument("argv", nargs=argparse.REMAINDER, metavar="command", help="and its options")
    return parser
