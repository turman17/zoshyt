"""Turn a notebook into rows of styled text and plot positions, with no terminal access.

Notebook content is untrusted. Every control code is removed before it reaches a row, except
colours and text styles (SGR). Rows and columns are terminal cells counted from 0.
"""

import base64
import io
import re
from collections.abc import Collection, Iterable, Sequence
from typing import NamedTuple

from nbformat import NotebookNode
from rich.ansi import AnsiDecoder
from rich.cells import cell_len, set_cell_size
from rich.color import ColorSystem
from rich.console import Console, ConsoleOptions, RenderResult
from rich.markdown import CodeBlock, Heading, Markdown
from rich.segment import Segment
from rich.style import Style
from rich.syntax import Syntax
from rich.text import Text
from rich.theme import Theme

from zoshyt.viewer.kitty import png_size
from zoshyt.viewer.layout import CellSize, Size, fit_image

Row = list[Segment]

# This theme uses the terminal's own colours and background.
_CODE_THEME = "ansi_dark"
_DIM = Style(dim=True)
_TAB = 8
# Below this text width, the number column costs more than it helps.
_MIN_TEXT_WIDTH = 10

_SGR = r"\x1b\[[0-9;]{0,64}m"
_CONTROLS = re.compile(
    # Strings (OSC, DCS, APC, ...) with their contents. One without an end stops at the line's end.
    r"(?:\x1b[\]PX^_]|[\x90\x98\x9d-\x9f])[^\x07\x1b\x9c\n]*(?:\x07|\x1b\\|\x9c)?"
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]?"
    r"|\x1b[ -/]*[0-~]?"
    # Single codes, then line separators and text direction overrides. Not tab and newline.
    r"|[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069]"
)
_CONTROLS_BUT_SGR = re.compile(rf"({_SGR})|{_CONTROLS.pattern}")
_SURROGATE = re.compile(r"[\ud800-\udfff]")
_ERASE_LINE = re.compile(r"^.*\x1b\[2K")
_ERASE_TO_END = re.compile(r"\x1b\[0?K")


class Plot(NamedTuple):
    """An image, and the page position of its first cell. Its rows on the page are blank."""

    png: bytes
    row: int
    column: int
    size: Size


class Page(NamedTuple):
    """The whole notebook: `starts` has the first row of each cell, in order."""

    rows: list[Row]
    plots: list[Plot]
    starts: list[int]


class _Settings(NamedTuple):
    """Everything except its content that changes how a cell looks."""

    gutter: int
    width: int
    pane_rows: int
    cell: CellSize | None
    folded: bool


class _Rendered(NamedTuple):
    """A cached cell. Plot rows are relative to the cell."""

    settings: _Settings
    content: tuple[str, str, list[NotebookNode]]
    rows: list[Row]
    plots: list[Plot]


class Renderer:
    """Renders notebooks, reusing the cells that did not change since the previous call."""

    def __init__(self) -> None:
        self._cells: dict[str, _Rendered] = {}

    def render(
        self,
        nb: NotebookNode,
        width: int,
        pane_rows: int,
        cell: CellSize | None,
        folded: Collection[str] = (),
    ) -> Page:
        """Lay out the notebook for a pane `width` columns wide, cell numbers included.

        `cell` is None if the terminal cannot show images. `folded` has the ids of the cells
        whose code is shown as one line.
        """
        width = max(1, width)
        gutter = max(3, len(str(len(nb.cells)))) + 1
        if width < gutter + _MIN_TEXT_WIDTH:
            gutter = 0
        page = Page([], [], [])
        cells = {}
        for number, node in enumerate(nb.cells, 1):
            settings = _Settings(gutter, width - gutter, pane_rows, cell, node.id in folded)
            content = (node.cell_type, node.source, node.get("outputs", []))
            done = self._cells.get(node.id)
            if done is None or done.settings != settings or done.content != content:
                done = _render_cell(content, settings)
            cells[node.id] = done
            if page.rows:
                page.rows.append([])
            start = len(page.rows)
            page.starts.append(start)
            page.rows.extend(done.rows)
            if gutter:
                label = Segment(f"{number:>{gutter - 1}} ", _DIM)
                page.rows[start] = [label, *done.rows[0][1:]]
            page.plots.extend(plot._replace(row=start + plot.row) for plot in done.plots)
        self._cells = cells
        return page


def to_ansi(row: Row) -> str:
    """Return the row as text with SGR codes; the style is reset at the end."""
    return "".join(
        s.style.render(s.text, color_system=ColorSystem.TRUECOLOR) if s.style else s.text
        for s in row
    )


def _render_cell(content: tuple[str, str, list[NotebookNode]], settings: _Settings) -> _Rendered:
    kind, source, outputs = content
    width = settings.width
    if kind == "markdown":
        rows = _markdown(source, width)
    elif kind == "code":
        rows = _code(source, width, settings.folded)
    else:
        rows = _wrap(Text(_clean(source)), width)
    rows = rows or [[]]
    plots = []
    rows.append([])
    code_rows = len(rows)
    for output in _join_streams(outputs):
        if output.output_type == "stream":
            rows += _terminal_text(output.text, width)
        elif output.output_type == "error":
            trace = "\n".join(output.traceback) or f"{output.ename}: {output.evalue}"
            rows += _terminal_text(trace, width)
        elif "image/png" in output.data:
            shown = _plot(output.data["image/png"], settings)
            if isinstance(shown, Text):
                rows += _cut(shown, width)
            else:
                plots.append(shown._replace(row=len(rows)))
                rows += [[] for _ in range(shown.size.rows)]
        else:
            rows += _data(output.data, width)
    if len(rows) == code_rows:
        rows.pop()
    if settings.gutter:
        blank = Segment(" " * settings.gutter)
        rows = [[blank, *row] for row in rows]
    return _Rendered(settings, content, rows, plots)


def _join_streams(outputs: Iterable[NotebookNode]) -> list[NotebookNode]:
    """Join neighbouring pieces of one stream: a progress bar may be split over several."""
    joined: list[NotebookNode] = []
    for output in outputs:
        last = joined[-1] if joined else None
        if last and output.output_type == last.output_type == "stream" and output.name == last.name:
            joined[-1] = NotebookNode(last, text=last.text + output.text)
        else:
            joined.append(output)
    return joined


def _plot(data: str, settings: _Settings) -> Plot | Text:
    """Return the plot with row 0, or the placeholder to show instead."""
    try:
        png = base64.b64decode(data)
        pixels = png_size(png)
    except ValueError:
        return Text.styled("[plot: not a valid PNG]", _DIM)
    if settings.cell is None:
        return Text.styled(f"[plot {pixels.width}×{pixels.height}]", _DIM)
    size = fit_image(pixels, settings.width, settings.pane_rows, settings.cell)
    return Plot(png, 0, settings.gutter, size)


def _data(data: NotebookNode, width: int) -> list[Row]:
    if "text/markdown" in data:
        return _markdown(data["text/markdown"], width)
    if "text/plain" in data:
        # Objects with an HTML form are mostly tables, which wrapping would make unreadable.
        return _terminal_text(data["text/plain"], width, cut="text/html" in data)
    if not data:
        return []
    return _cut(Text.styled(_clean(f"[output not shown: {', '.join(data)}]"), _DIM), width)


# Text


def _clean(text: str) -> str:
    """Remove every control code except newline and tab."""
    text = _CONTROLS.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    return _SURROGATE.sub("\ufffd", text)


def _terminal_text(text: str, width: int, *, cut: bool = False) -> list[Row]:
    """Show program output as a terminal would, with colours and carriage returns."""
    if not text:
        return []
    decoder = AnsiDecoder()
    rows: list[Row] = []
    for line in text.removesuffix("\n").split("\n"):
        # Most output is plain; this keeps very long logs fast.
        if not decoder.style and len(line) <= width and line.isascii() and line.isprintable():
            rows.append([Segment(line)] if line else [])
            continue
        shown = _overwrite(line, decoder)
        # Tracebacks start with a rule of dashes that is wider than most panes.
        rule = shown.plain and not shown.plain.strip("-")
        if rule:
            shown.truncate(width, overflow="crop")
        rows += _cut(shown, width) if cut else _wrap(shown, width)
    return rows


def _overwrite(line: str, decoder: AnsiDecoder) -> Text:
    """Decode one line; text after a carriage return replaces what was there."""
    shown = Text()
    for part in _ERASE_LINE.sub("", line).split("\r"):
        erased = _ERASE_TO_END.search(part)
        part = _CONTROLS_BUT_SGR.sub(lambda found: found[1] or "", part)
        new = decoder.decode_line(_SURROGATE.sub("\ufffd", part))
        new.expand_tabs(_TAB)
        if not erased:
            covered = len(set_cell_size(shown.plain, cell_len(new.plain)))
            new.append_text(shown[covered:])
        shown = new
    return shown


def _wrap(text: Text, width: int) -> list[Row]:
    lines = text.wrap(_CONSOLE, width, overflow="fold", tab_size=_TAB)
    return [_fit(line.render(_CONSOLE), width) for line in lines]


def _cut(text: Text, width: int) -> list[Row]:
    """Show a one-line text on one row."""
    text.truncate(width, overflow="ellipsis")
    return [_fit(text.render(_CONSOLE), width)]


def _fit(segments: Iterable[Segment], width: int) -> Row:
    """Crop what cannot be wrapped, such as a wide character in a one-column pane."""
    return Segment.adjust_line_length(list(segments), width, pad=False)


# Code


def _code(source: str, width: int, folded: bool) -> list[Row]:
    source = _clean(source).rstrip("\n")
    lines = source.split("\n")
    rows = _wrap(_highlight(source), width)
    if folded and len(rows) > 1:
        first = next((line for line in lines if line.strip()), "")
        label = Text(f" … {len(lines)} line{'s' if len(lines) > 1 else ''}", _DIM)
        text = _highlight(first)
        text.truncate(max(0, width - label.cell_len), overflow="ellipsis")
        return _cut(text.append_text(label), width)
    return rows


def _highlight(source: str) -> Text:
    text = Syntax("", "python", theme=_CODE_THEME).highlight(source)
    text.remove_suffix("\n")
    text.no_wrap = False
    return text


# Markdown


class _Heading(Heading):
    """A heading on one line at the left; rich centres the first level."""

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        text = Text(" ").join(self.text.split("\n"))
        text.truncate(options.max_width, overflow="ellipsis")
        yield text


class _CodeBlock(CodeBlock):
    """A code block without rich's blank rows around it."""

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        code = self.text.plain.rstrip()
        yield Syntax(code, self.lexer_name, theme=self.theme, word_wrap=True, padding=(0, 2))


class _Markdown(Markdown):
    elements = Markdown.elements | {
        "heading_open": _Heading,
        "fence": _CodeBlock,
        "code_block": _CodeBlock,
    }


def _markdown(source: str, width: int) -> list[Row]:
    source = _clean(source)
    # Without `hyperlinks=False`, addresses would be hidden in terminal link codes.
    try:
        renderable = _Markdown(source, code_theme=_CODE_THEME, hyperlinks=False)
        lines = _CONSOLE.render_lines(renderable, _CONSOLE.options.update(width=width), pad=False)
    except Exception:
        # rich fails on some input, such as an unmatched </kbd>. Show the source instead.
        return _wrap(Text(source), width)
    # Character references such as &#x9b; can bring control codes back.
    rows = [_fit([Segment(_clean(s.text), s.style) for s in line], width) for line in lines]
    while rows and _is_blank(rows[-1]):
        rows.pop()
    return rows


def _is_blank(row: Sequence[Segment]) -> bool:
    return not any(s.text.strip() for s in row)


# Only used for its styles and options; nothing is printed.
_CONSOLE = Console(
    file=io.StringIO(),
    force_terminal=True,
    color_system="truecolor",
    legacy_windows=False,
    theme=Theme({"markdown.code": "cyan"}),
)
