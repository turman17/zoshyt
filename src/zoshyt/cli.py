"""Command line entry point.

Modules that load Jupyter or the viewer are imported only by the command that needs them.
"""

import argparse
import importlib
import sys
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType
from typing import NoReturn

from zoshyt.text import plain


class _CliError(Exception):
    """A message to print before exiting with status 1."""


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        super().error(plain(message))


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command and return its exit code."""
    try:
        parser = _parser()
        args = parser.parse_args(argv)
        if args.command == "add" and args.markdown and args.about is not None:
            parser.error("argument --about: not allowed with argument --markdown")
        from zoshyt.store import NotebookError

        try:
            return _dispatch(args)
        except (_CliError, NotebookError, OSError) as e:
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
            return _module("zoshyt.commands").run(args.file, args.number)
        case "show" if args.selected:
            return _module("zoshyt.commands").show_selected(args.file)
        case "show":
            return _module("zoshyt.commands").show(args.file, args.number)
        case "stop":
            return _module("zoshyt.commands").stop(args.file)
        case _:
            return _module("zoshyt.viewer.app").open(args.file, ai=not args.no_ai)


def _add(args: argparse.Namespace) -> int:
    from zoshyt import store

    # Import first: failing after the cell is saved would invite a retry that adds it twice.
    commands = _module("zoshyt.commands") if args.run else None
    number, _ = store.add_cell(args.file, _read_source(), markdown=args.markdown, about=args.about)
    print(number, flush=True)
    return commands.run(args.file, number) if commands else 0


def _edit(args: argparse.Namespace) -> int:
    from zoshyt import store

    source = _read_source()
    if args.about is not None:
        cell = store.cell_at(args.file, store.load(args.file), args.number)
        if cell.cell_type != "code":
            message = f"cell {args.number} is {cell.cell_type}; --about is for code"
            raise _CliError(f"{args.file}: {message}")
    store.edit_cell(args.file, args.number, source, about=args.about)
    return 0


def _module(name: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as e:
        if e.name is None or not e.name.startswith("zoshyt."):
            raise
        raise _CliError(f"this command is not available yet ({e.name} is missing)") from e


def _read_source() -> str:
    """Read a cell's source from stdin, without the final newline that shells add."""
    try:
        return sys.stdin.buffer.read().decode("utf-8").removesuffix("\n")
    except UnicodeDecodeError as e:
        raise _CliError("the cell source on stdin is not UTF-8 text") from e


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
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")

    def command(name: str, text: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=text, description=text)
        sub.add_argument("file", type=Path, help="notebook file (.ipynb)")
        return sub

    view = command("open", "Show the notebook and follow its changes.")
    view.add_argument("--no-ai", action="store_true", help="never ask claude to explain code")

    add = command("add", "Append a cell with source from stdin and print its number.")
    kind = add.add_mutually_exclusive_group()
    kind.add_argument("--markdown", action="store_true", help="add text instead of code")
    kind.add_argument("--run", action="store_true", help="also run the new cell")

    # Not in the group above: an explained cell can also be run.
    about = {"type": _explanation, "metavar": "TEXT", "help": "explain the code in plain words"}
    add.add_argument("--about", **about)

    edit = command("edit", "Replace a cell's source from stdin and clear its output.")
    edit.add_argument("number", type=_cell_number, help="cell number, from 1")
    edit.add_argument("--about", **about)

    run = command("run", "Run a cell, save its output and print the text.")
    which = run.add_mutually_exclusive_group(required=True)
    which.add_argument("number", type=_cell_number, nargs="?", help="cell number, from 1")
    which.add_argument("--all", action="store_true", help="run every cell on a fresh kernel")

    show = command("show", "Print source and output; save plots as temporary PNG files.")
    what = show.add_mutually_exclusive_group()
    what.add_argument("number", type=_cell_number, nargs="?", help="cell number (default: all)")
    what.add_argument("--selected", action="store_true", help="the cell selected in the pane")

    command("stop", "Stop the notebook's kernel.")
    return parser
