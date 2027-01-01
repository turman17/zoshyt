"""Turn a notebook into rows of styled text and plot positions, with no terminal access.

Notebook content is untrusted. Every control code is removed before it reaches a row, except
colours and text styles (SGR). Rows and columns are terminal cells counted from 0.
"""

import base64
import io
import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from functools import lru_cache
from typing import TYPE_CHECKING, NamedTuple

from markdown_it.token import Token
from nbformat import NotebookNode
from rich.ansi import AnsiDecoder
from rich.cells import cell_len, set_cell_size, split_graphemes
from rich.color import ColorSystem
from rich.console import Console, ConsoleOptions, RenderResult
from rich.markdown import CodeBlock, Heading, Markdown, MarkdownContext, MarkdownElement
from rich.segment import Segment
from rich.style import Style
from rich.syntax import Syntax
from rich.text import Text, TextType
from rich.theme import Theme

from zoshyt import store
from zoshyt.table import Table, parse_table
from zoshyt.viewer import external
from zoshyt.viewer.kitty import png_size
from zoshyt.viewer.layout import CellSize, Size, fit_image

if TYPE_CHECKING:
    from zoshyt.viewer.texts import Formulas, Laid  # which needs this module

Row = list[Segment]

# This theme uses the terminal's own colours and background.
_CODE_THEME = "ansi_dark"
DIM = Style(dim=True)
# Explanations stand for code: unlike notes and output, and in no colour that code has.
_ABOUT = Style(color="green", italic=True)
_WARNING = Style(color="yellow")
_TAB = 8
# Below this text width, the number column costs more than it helps.
_MIN_TEXT_WIDTH = 10
# The rest of a wrapped code line starts this much further right than the line itself.
_CONTINUATION = 4
_TABLE_GAP = "  "
# Text columns of a table that is too wide are not made narrower than this.
_MIN_TABLE_COLUMN = 8
# One long cell must not pad every row of a full table: above this many characters, columns are
# aligned only up to a width, and longer texts push the rest of their row.
_MAX_ALIGNED = 10_000_000
_ALIGNED_COLUMN = 100
# Longer outputs are shortened on the page.
_TABLE_ROWS = 20
_TEXT_LINES = 30
# How many lines a shortened text keeps at its start, and as many at its end.
_TEXT_ENDS = 10

_SGR = r"\x1b\[[0-9;]{0,64}m"
_CONTROLS = re.compile(
    # Strings (OSC, DCS, APC, ...) with their contents. One without an end stops at the line's end.
    r"(?:\x1b[\]PX^_]|[\x90\x98\x9d-\x9f])[^\x07\x1b\x9c\n]*(?:\x07|\x1b\\|\x9c)?"
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]?"
    r"|\x1b[ -/]*[0-~]?"
    # Single codes, then line separators and text direction overrides. Not tab and newline.
    r"|[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069]"
)
_SGR_CODES = re.compile(f"({_SGR})")
_CONTROLS_BUT_SGR = re.compile(rf"({_SGR})|{_CONTROLS.pattern}")
# Also money, percentages, thousands separators and missing values.
_NUMBER = re.compile(
    r"[-+−(]?[$€£₴]?[-+−]?\d[\d,_ ]*(?:\.\d*)?(?:[eE][-+]?\d+)?[%)]?|[Nn]a[Nn]|NaT|None|<NA>|[-–—]"
)
_SURROGATE = re.compile(r"[\ud800-\udfff]")
_JOINER = "\u200d"
_ERASE_LINE = re.compile(r"^.*\x1b\[2K", re.MULTILINE)
_ERASE_TO_END = re.compile(r"\x1b\[0?K")


class Plot(NamedTuple):
    """An image, and the page position of its first cell. Its rows on the page are blank."""

    png: bytes
    row: int
    column: int
    size: Size


class Document(str):
    """The source of a Markdown cell with a diagram, which opens like the output of other cells."""


class External(NamedTuple):
    """A picture for the image viewer, as the terminal cannot show it."""

    name: str  # what the page calls it
    what: bytes | tuple[object, ...]  # the PNG, or what `Pictures` is asked for


class Output(NamedTuple):
    """A plot, table or text on the page. `open_full` lays out the last two in full.

    A `Document` is laid out by `Formulas.full`.

    Those that the page shows whole are listed too, but not `openable`: an opened output can be
    found again while a new run has written only its first lines, or after the pane got wider.
    """

    cell_id: str
    number: int  # its place among all outputs of the cell, where pieces of a stream are one
    rows: range  # on the page
    columns: range
    # The PNG, the table, the text with its control codes, or a picture to open elsewhere.
    content: bytes | Table | str | External
    openable: bool


class Page(NamedTuple):
    """The whole notebook: `starts` has the first row of each cell, in order."""

    rows: list[Row]
    plots: list[Plot]
    starts: list[int]
    outputs: list[Output]


class Full(NamedTuple):
    """A table, text or document with nothing shortened.

    `head` is the column names and their rule. It belongs after the first `above` rows of the
    body, which are text beside the table, and is to stay in view below them.

    A document can have `images`, whose rows count from the start of the body, where they are
    blank. It has no head. Images do not move sideways, so they should fit the pane.
    `external` has the rows of those that the terminal cannot show.
    """

    head: list[Row]
    body: list[Row]
    width: int  # of the widest row
    above: int
    count: int  # rows of the table, or lines of the text
    images: Sequence[Plot] = ()
    external: Sequence[tuple[range, External]] = ()


class _Settings(NamedTuple):
    """Everything except its content that changes how a cell looks."""

    gutter: int
    width: int
    pane_rows: int
    cell: CellSize | None
    folded: bool
    shade: str | None


class _Content(NamedTuple):
    """Everything in a cell that its rows show."""

    kind: str
    source: str
    outputs: list[NotebookNode]
    about: str | None  # the explanation, if it is shown in place of the code
    laid: "Laid | None"  # the source with its formulas and diagrams, if it is Markdown with any
    skipped: str | None  # the warning above outputs that a stopped batch left there


class _Rendered(NamedTuple):
    """A cached cell. The rows of plots and outputs are relative to the cell."""

    settings: _Settings
    content: _Content
    rows: list[Row]
    plots: list[Plot]
    outputs: list[Output]


class Renderer:
    """Renders notebooks, reusing the cells that did not change since the previous call."""

    def __init__(self, formulas: "Formulas | None" = None) -> None:
        """Without `formulas`, those in Markdown cells, and diagrams, are shown as written."""
        self._formulas = formulas
        self._cells: dict[str, _Rendered] = {}

    def render(
        self,
        nb: NotebookNode,
        width: int,
        pane_rows: int,
        cell: CellSize | None,
        folded: Collection[str] = (),
        *,
        shade: str | None = None,
        text_colour: str = "#dddddd",
        background: str = "#000000",
        near: Collection[str] | None = None,
        skipped: Mapping[str, str | None] | None = None,
    ) -> Page:
        """Lay out the notebook for a pane `width` columns wide, cell numbers included.

        `cell` is None if the terminal cannot show images. `folded` has the ids of the cells
        whose code is shown as its explanation, or as one line if it has none. `shade` is the
        background colour of code, if any. Formulas and diagrams have the `text_colour`,
        on the terminal's `background`, and only those in the cells whose ids are in `near` are
        drawn, or all without it. `skipped` has the result of `store.skip_note` by cell id, which
        takes long for large outputs; without it, this is worked out here.
        """
        if skipped is None:
            skipped = {node.id: store.skip_note(node) for node in nb.cells}
        width = max(1, width)
        gutter = max(3, len(str(len(nb.cells)))) + 1
        if width < gutter + _MIN_TEXT_WIDTH:
            gutter = 0
        laid = {}
        if self._formulas:
            texts = {node.id: node.source for node in nb.cells if node.cell_type == "markdown"}
            laid = self._formulas.lay_out(
                texts, width - gutter, pane_rows, cell, text_colour, near, background
            )
        page = Page([], [], [], [])
        cells = {}
        for number, node in enumerate(nb.cells, 1):
            settings = _Settings(gutter, width - gutter, pane_rows, cell, node.id in folded, shade)
            hidden = settings.folded and node.cell_type == "code"
            about = store.about(node) if hidden else None
            outputs = node.get("outputs", [])
            content = _Content(
                node.cell_type,
                node.source,
                outputs,
                about,
                laid.get(node.id),
                skipped.get(node.id),
            )
            done = self._cells.get(node.id)
            if done is None or done.settings != settings or done.content != content:
                done = _render_cell(node.id, content, settings)
            cells[node.id] = done
            if page.rows:
                page.rows.append([])
            start = len(page.rows)
            page.starts.append(start)
            page.rows.extend(done.rows)
            if gutter:
                label = Segment(f"{number:>{gutter - 1}} ", DIM)
                page.rows[start] = [label, *done.rows[0][1:]]
            page.plots.extend(plot._replace(row=start + plot.row) for plot in done.plots)
            page.outputs.extend(
                output._replace(rows=range(start + output.rows.start, start + output.rows.stop))
                for output in done.outputs
            )
        self._cells = cells
        return page


def open_full(content: Table | str) -> Full:
    """Lay out the content of an output that is not a plot, however wide and long it is."""
    if isinstance(content, Table):
        above, head, body, _ = _table(content, None)
        body, count = above + body, len(content.body)
    else:
        above, head, (body, _) = [], [], terminal_text(content, None)
        count = len(body)
    width = max(map(Segment.get_line_length, [*head, *body]), default=0)
    return Full(head, body, width, len(above), count)


def to_ansi(row: Row) -> str:
    """Return the row as text with SGR codes; the style is reset at the end."""
    return "".join(
        s.style.render(s.text, color_system=ColorSystem.TRUECOLOR) if s.style else s.text
        for s in row
    )


def _render_cell(cell_id: str, content: _Content, settings: _Settings) -> _Rendered:
    kind, source, outputs, about, laid, skipped = content
    width = settings.width
    plots = []
    if laid:
        rows = list(laid.rows)
        plots += [plot._replace(column=settings.gutter + plot.column) for plot in laid.plots]
    elif kind == "markdown":
        rows = markdown_rows(source, width)
    elif kind == "code":
        rows = _about(about or "", width) or _code(source, width, settings.folded)
        if settings.shade:
            rows = [_shaded(row, width, Style(bgcolor=settings.shade)) for row in rows]
    else:
        rows = wrap(Text(clean(source)), width)
    rows = rows or [[]]
    shown = []
    rows.append([])
    code_rows = len(rows)
    warning = wrap(Text.styled(skipped, _WARNING), width) if skipped else []
    rows += warning
    if laid and laid.has_diagram:
        place = range(code_rows - 1), range(settings.gutter, settings.gutter + width)
        shown.append(Output(cell_id, 0, *place, Document(source), laid.has_image))
    if laid:
        for number, (place, picture) in enumerate(laid.external, 1):
            columns = range(settings.gutter, settings.gutter + width)
            shown.append(Output(cell_id, number, place, columns, picture, True))
    for number, output in enumerate(join_streams(outputs)):
        start, right = len(rows), settings.gutter + width
        full: bytes | Table | str | External | None = None
        openable = False
        if output.output_type == "stream":
            full = output.text
            new, openable = _short_text(full, width)
        elif output.output_type == "error":
            trace = "\n".join(output.traceback) or f"{output.ename}: {output.evalue}"
            new, _ = terminal_text(trace, width)
        elif "image/png" in output.data:
            plot = _plot(output.data["image/png"], settings)
            if isinstance(plot, Text):
                new = cut_row(plot, width)
            elif isinstance(plot, External):
                new = external_row(plot, width, first=not any(o.openable for o in shown))
                if external.viewer():
                    full, openable = plot, True
            else:
                plots.append(plot._replace(row=start))
                new = [[] for _ in range(plot.size.rows)]
                full, openable = plot.png, True
                right = plot.column + plot.size.columns
        else:
            new, full, openable = _data(output.data, width)
        rows += new
        if full is not None:
            place = range(start, len(rows)), range(settings.gutter, right)
            shown.append(Output(cell_id, number, *place, full, openable))
    if len(rows) == code_rows + len(warning):  # the outputs have nothing to show
        del rows[code_rows - 1 :]
    if settings.gutter:
        blank = Segment(" " * settings.gutter)
        rows = [[blank, *row] for row in rows]
    return _Rendered(settings, content, rows, plots, shown)


def join_streams(outputs: Iterable[NotebookNode]) -> list[NotebookNode]:
    """Join neighbouring pieces of one stream: a progress bar may be split over several."""
    joined: list[NotebookNode] = []
    for output in outputs:
        last = joined[-1] if joined else None
        if last and output.output_type == last.output_type == "stream" and output.name == last.name:
            joined[-1] = NotebookNode(last, text=last.text + output.text)
        else:
            joined.append(output)
    return joined


def _plot(data: str, settings: _Settings) -> Plot | External | Text:
    """Return the plot with row 0, or what to show instead."""
    try:
        png = base64.b64decode(data)
        pixels = png_size(png)
    except ValueError:
        return Text.styled("[plot: not a valid PNG]", DIM)
    if settings.cell is None:
        return External(f"plot {pixels.width}×{pixels.height}", png)
    size = fit_image(pixels, settings.width, settings.pane_rows, settings.cell)
    return Plot(png, 0, settings.gutter, size)


def _data(data: NotebookNode, width: int) -> tuple[list[Row], Table | str | None, bool]:
    """Return the rows, the table or text they show if any, and whether it is shortened."""
    if "text/markdown" in data:
        return markdown_rows(data["text/markdown"], width), None, False
    if table := _parsed(data.get("text/html", "")):
        above, head, body, shortened = _table(table, width)
        return above + head + body, table, shortened
    if "text/plain" in data:
        # Other objects with an HTML form are mostly tables, which wrapping would make unreadable.
        text = data["text/plain"]
        rows, shortened = _short_text(text, width, cut="text/html" in data)
        return rows, text, shortened
    if not data:
        return [], None, False
    note = Text.styled(clean(f"[output not shown: {', '.join(data)}]"), DIM)
    return cut_row(note, width), None, False


def more_row(count: int, what: str, width: int) -> list[Row]:
    """The line that stands for what is left out."""
    note = f"… {count} more {what}{'s' if count > 1 else ''} · z opens"
    return cut_row(Text.styled(note, DIM), width)


def external_row(picture: External, width: int, *, first: bool = True) -> list[Row]:
    """The line that stands for a picture. `z` opens the `first` one of an item, a click any."""
    viewer = external.viewer()
    key = "z" if first else "a click"
    how = f" · {key} opens it in {viewer}" if viewer else ""
    if viewer and width < cell_len(how) + 10:  # too narrow for a sentence
        short = f"[{'z' if first else 'click'}: {viewer} · {one_line(picture.name)}]"
        return cut_row(Text.styled(short, DIM), width)
    name = Text(one_line(picture.name))  # a long one must not push out how to open it
    name.truncate(max(8, width - cell_len(how) - 2), overflow="ellipsis")
    text = f"[{name.plain}{how} · to see it here, use kitty or Ghostty]"
    return cut_row(Text.styled(text, DIM), width)


# Text


def clean(text: str) -> str:
    """Remove every control code except newline and tab."""
    text = _CONTROLS.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    return _drop_joiners(_SURROGATE.sub("\ufffd", text))


def _drop_joiners(text: str) -> str:
    """Remove the joiners that have no character before them to join, as they have in emoji.

    Rich counts the width of a text with them in two ways, and fails when it cuts one.
    """
    if _JOINER not in text:
        return text
    kept = []
    joins = False
    for character in text:
        if character == _JOINER:
            if not joins:
                continue
            joins = False
        elif character.isspace():
            joins = False
        elif cell_len(character):
            joins = True
        kept.append(character)
    return "".join(kept)


def _short_text(text: str, width: int, *, cut: bool = False) -> tuple[list[Row], bool]:
    """Show program output, or only its first and last lines; also return if it is shortened."""
    lines = text.removesuffix("\n").split("\n")
    if len(lines) <= _TEXT_LINES:
        return terminal_text(text, width, cut=cut)
    decoder = AnsiDecoder()
    first, _ = _terminal_lines(lines[:_TEXT_ENDS], width, decoder, cut=cut)
    # Colours set in the lines left out still apply after them.
    left_out = "\n".join(lines[_TEXT_ENDS:-_TEXT_ENDS])
    if "\x1b" in left_out:
        for found in _CONTROLS_BUT_SGR.finditer(_ERASE_LINE.sub("", left_out)):
            if found[1]:
                decoder.style = _restyle(decoder.style, found[1])
    last, _ = _terminal_lines(lines[-_TEXT_ENDS:], width, decoder, cut=cut)
    return first + more_row(len(lines) - 2 * _TEXT_ENDS, "line", width) + last, True


def terminal_text(text: str, width: int | None, *, cut: bool = False) -> tuple[list[Row], bool]:
    """Show all of a program's output; see `_terminal_lines`."""
    if not text:
        return [], False
    return _terminal_lines(text.removesuffix("\n").split("\n"), width, AnsiDecoder(), cut=cut)


def _terminal_lines(
    lines: Iterable[str], width: int | None, decoder: AnsiDecoder, *, cut: bool = False
) -> tuple[list[Row], bool]:
    """Show lines as a terminal would, with colours and carriage returns.

    Lines wider than `width` wrap, or are cut if `cut` is set. Also return whether any was cut.
    Without a width, every line is one row.
    """
    rows: list[Row] = []
    shortened = False
    for line in lines:
        # Most output is plain or has only colours; this keeps very long logs fast.
        simple = line.expandtabs(_TAB) if line.isascii() else line
        fits = width is None or (len(simple) <= width and simple.isascii())
        if not decoder.style and fits and simple.isprintable():
            rows.append([Segment(simple)] if simple else [])
            continue
        if width is None and (row := _coloured(line, decoder)) is not None:
            rows.append(row)
            continue
        shown = _overwrite(line, decoder)
        if width is None:
            rows.append(list(shown.render(_CONSOLE)))
            continue
        # Tracebacks start with a rule of dashes that is wider than most panes. A shorter one
        # says as much, so it does not count as cut.
        rule = shown.plain and not shown.plain.strip("-")
        if rule:
            shown.truncate(width, overflow="crop")
        if cut:
            shortened |= shown.cell_len > width
            rows += cut_row(shown, width)
        else:
            rows += wrap(shown, width)
    return rows, shortened


def _coloured(line: str, decoder: AnsiDecoder) -> Row | None:
    """Decode a line with no other codes than colours; None if it has any."""
    parts = _SGR_CODES.split(line)  # text and codes by turns
    if not all(text.isprintable() for text in parts[::2]):
        return None
    row = []
    for i, part in enumerate(parts):
        if i % 2:
            decoder.style = _restyle(decoder.style, part)
        elif part:
            row.append(Segment(part, decoder.style))
    return row


@lru_cache(maxsize=1024)
def _restyle(style: Style, code: str) -> Style:
    """The style after a colour code. Long logs repeat a few of them very often."""
    decoder = AnsiDecoder()
    decoder.style = style
    decoder.decode_line(code)
    return decoder.style


def _overwrite(line: str, decoder: AnsiDecoder) -> Text:
    """Decode one line; text after a carriage return replaces what was there."""
    # What can be seen of each part, from where in it; the last one is the leftmost.
    seen: list[tuple[Text, int]] = []
    for part in _ERASE_LINE.sub("", line).split("\r"):
        erased = _ERASE_TO_END.search(part)
        part = _CONTROLS_BUT_SGR.sub(lambda found: found[1] or "", part)
        if _JOINER in part:  # each piece between colours is cut on its own
            pieces = _SGR_CODES.split(part)
            part = "".join(p if i % 2 else _drop_joiners(p) for i, p in enumerate(pieces))
        new = decoder.decode_line(_SURROGATE.sub("\ufffd", part))
        new.expand_tabs(_TAB)
        if erased:
            seen.clear()
        else:
            _cover(seen, cell_len(new.plain))
        if new:
            seen.append((new, 0))
    shown = Text()
    for text, start in reversed(seen):
        shown.append_text(text[start:] if start else text)
    return shown


def _cover(seen: list[tuple[Text, int]], width: int) -> None:
    """Remove what new text of this width covers, without a look at the rest of the line."""
    if not width:
        return
    size = width + 1
    while True:
        # Enough of the line to be wider: characters without a width can make that longer.
        start, missing = "", size
        for text, first in reversed(seen):
            start += text.plain[first : first + missing]
            missing = size - len(start)
            if not missing:
                break
        covered = _covered(start, width)
        if missing or covered is not None:
            break
        size *= 2
    if covered is None:
        seen.clear()
        return
    while seen and covered > 0:
        text, first = seen.pop()
        left = len(text) - first
        if left > covered:
            seen.append((text, first + covered))
        covered -= left


def _covered(text: str, width: int) -> int | None:
    """Count the characters below new text of this width; None if it covers all of them.

    Not with `set_cell_size`: it fails on some texts that begin with a joiner.
    """
    if text.isascii():  # as wide as it is long: control codes are gone
        return width if len(text) > width else None
    left = 0
    for start, _, size in split_graphemes(text)[0]:
        if left == width:
            return start
        if left + size > width:  # half of a wide character
            return start + 1
        left += size
    return None


def wrap(text: Text, width: int) -> list[Row]:
    lines = text.wrap(_CONSOLE, width, overflow="fold", tab_size=_TAB)
    return [_fit(line.render(_CONSOLE), width) for line in lines]


def cut_row(text: Text, width: int) -> list[Row]:
    """Show a one-line text on one row."""
    text.truncate(width, overflow="ellipsis")
    return [_fit(text.render(_CONSOLE), width)]


def _fit(segments: Iterable[Segment], width: int) -> Row:
    """Crop what cannot be wrapped, such as a wide character in a one-column pane."""
    return Segment.adjust_line_length(list(segments), width, pad=False)


# Code


def _code(source: str, width: int, folded: bool) -> list[Row]:
    source = clean(source).rstrip("\n")
    lines = source.split("\n")
    rows = [row for line in _highlight(source).split("\n") for row in _code_line(line, width)]
    if folded and len(rows) > 1:
        first = next((line for line in lines if line.strip()), "")
        label = Text(f" … {len(lines)} line{'s' if len(lines) > 1 else ''}", DIM)
        text = _highlight(first)
        text.truncate(max(0, width - label.cell_len), overflow="ellipsis")
        return cut_row(text.append_text(label), width)
    return rows


def _about(text: str, width: int) -> list[Row]:
    """Show an explanation, which the store has cleaned, as one paragraph; no rows without one."""
    text = " ".join(text.split())
    return wrap(Text.styled(text, _ABOUT), width) if text else []


def _code_line(line: Text, width: int) -> list[Row]:
    """Wrap one line of code so that its other rows are indented further than its first."""
    line.expand_tabs(_TAB)
    if line.cell_len <= width:
        return [_fit(line.render(_CONSOLE), width)]
    first = line.wrap(_CONSOLE, width, overflow="fold")[0]
    rest = line[len(first.plain) :]
    rest = rest[len(rest.plain) - len(rest.plain.lstrip()) :]
    rows = [_fit(first.render(_CONSOLE), width)]
    if not rest.plain:
        return rows
    indent = len(line.plain) - len(line.plain.lstrip()) + _CONTINUATION
    indent = min(indent, width // 2)
    blank = Segment(" " * indent)
    return rows + [[blank, *row] for row in wrap(rest, width - indent)]


def _shaded(row: Row, width: int, background: Style) -> Row:
    """Give the whole row, up to the pane's edge, a background."""
    filled = Segment.adjust_line_length(row, width)
    return list(Segment.apply_style(filled, background))


def _highlight(source: str) -> Text:
    text = Syntax("", "python", theme=_CODE_THEME).highlight(source)
    text.remove_suffix("\n")
    text.no_wrap = False
    return text


# Tables


# A large table takes over a second to read, and every resize or fold lays its cell out again.
_parsed = lru_cache(maxsize=16)(parse_table)


def _table(table: Table, width: int | None) -> tuple[list[Row], list[Row], list[Row], bool]:
    """Align the columns. Return the text above, the head, the body and if anything is shortened.

    With a width, only the first rows are shown, and text columns are made narrower if needed.
    """
    body = table.body if width is None else table.body[:_TABLE_ROWS]
    head = [[one_line(text) for text in row] for row in table.head]
    lines = [[one_line(text) for text in row] for row in body]
    columns = list(zip(*head, *lines, strict=True))
    widths = [max(map(cell_len, column)) for column in columns]
    values = [[text for text in column if text] for column in zip(*lines, strict=True)]
    numeric = [bool(column) and all(map(_NUMBER.fullmatch, column)) for column in values]
    numeric = numeric or [False] * len(columns)
    gaps = len(_TABLE_GAP) * (len(widths) - 1)
    left_out = len(table.body) - len(body)
    shortened = left_out > 0
    if width is not None and sum(widths) + gaps > width:
        shortened = True
        texts = [i for i, number in enumerate(numeric) if not number]
        room = width - gaps - (sum(widths) - sum(widths[i] for i in texts))
        for i, size in zip(texts, _narrowed([widths[i] for i in texts], room), strict=True):
            widths[i] = size
    if width is None and (sum(widths) + gaps) * len(lines) > _MAX_ALIGNED:
        widths = [min(size, _ALIGNED_COLUMN) for size in widths]
    total = sum(widths) + gaps
    if width is not None:
        total = min(total, width)

    def show(row: list[str], style: Style | None = None) -> Row:
        parts = []
        for text, size, number in zip(row, widths, numeric, strict=True):
            if width is not None:
                text = _shorten(text, size)
            blank = " " * (size - cell_len(text))
            parts.append(blank + text if number else text + blank)
        line = _TABLE_GAP.join(parts)
        return [Segment(line if width is None else _shorten(line, total), style)]

    def note(line: str) -> list[Row]:
        text = Text.styled(one_line(line), DIM)
        return [list(text.render(_CONSOLE))] if width is None else wrap(text, width)

    above = [row for line in [*table.above, table.caption] if line for row in note(line)]
    names = [show(row, Style(bold=True)) for row in head]
    if head:
        names.append([Segment("─" * total, DIM)])
    rows = [show(row) for row in lines]
    if width is not None and left_out:
        rows += more_row(left_out, "row", width)
    rows += [row for line in table.below for row in note(line)]
    return above, names, rows, shortened


def _narrowed(widths: list[int], room: int) -> list[int]:
    """Make the widest columns equally narrow, so that all fit in `room` if that is possible."""
    limit = spare = 0
    for done, size in enumerate(sorted(widths)):
        limit, spare = divmod(room, len(widths) - done)
        if size > limit:
            break
        room -= size
    if limit < _MIN_TABLE_COLUMN:
        limit, spare = _MIN_TABLE_COLUMN, 0
    narrowed = [min(size, limit) for size in widths]
    # What is left over goes to the last ones, one column each.
    wide = [i for i, size in enumerate(widths) if size > limit]
    for i in wide[len(wide) - spare :]:
        narrowed[i] += 1
    return narrowed


def _shorten(text: str, width: int) -> str:
    return text if cell_len(text) <= width else set_cell_size(text, width - 1) + "…"


def one_line(text: str) -> str:
    return " ".join(clean(text).split())


# Markdown


class _Heading(Heading):
    """A heading on one line. A rule marks the first two levels, as all text has one size."""

    _RULES = {"h1": "━", "h2": "─"}

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        text = Text(" ").join(self.text.split("\n"))
        text.truncate(options.max_width, overflow="ellipsis")
        rule = self._RULES.get(self.tag, "") * (options.max_width - text.cell_len - 1)
        if rule:
            text.append(f" {rule}", Style(bold=False, dim=True))
        yield text


class _CodeBlock(CodeBlock):
    """A code block without rich's blank rows around it."""

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        code = self.text.plain.rstrip()
        yield Syntax(code, self.lexer_name, theme=self.theme, word_wrap=True, padding=(0, 2))


class _PicturePlace(MarkdownElement):
    """Rows that tell where a picture belongs; the parser never makes one.

    It is one row, or the code of a diagram, for when that cannot be drawn.
    """

    @classmethod
    def create(cls, markdown: Markdown, token: Token) -> "_PicturePlace":
        code = _CodeBlock.create(markdown, token) if token.content else None
        return cls(token.meta["picture"], code)

    def __init__(self, number: int, code: CodeBlock | None) -> None:
        self._mark = Style(meta={"picture": number})
        self._code = code

    def on_enter(self, context: MarkdownContext) -> None:
        if self._code:
            self._code.on_enter(context)

    def on_text(self, context: MarkdownContext, text: TextType) -> None:
        if self._code:
            self._code.on_text(context, text)

    def on_leave(self, context: MarkdownContext) -> None:
        if self._code:
            self._code.on_leave(context)

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        if self._code:
            yield from Segment.apply_style(
                console.render(self._code, options), post_style=self._mark
            )
            return
        yield Segment("·", self._mark)
        yield Segment.line()


def picture_at(row: Row) -> tuple[int, int] | None:
    """The index of the segment that stands for a picture, and the picture's number."""
    for i, segment in enumerate(row):
        if segment.style and (number := segment.style.meta.get("picture")) is not None:
            return i, number
    return None


class _Markdown(Markdown):
    elements = Markdown.elements | {
        "heading_open": _Heading,
        "fence": _CodeBlock,
        "code_block": _CodeBlock,
        "picture": _PicturePlace,
    }


def markdown_rows(
    source: str,
    width: int,
    change: Callable[[list[Token]], list[Token]] | None = None,
    plain: str | None = None,
) -> list[Row]:
    """Format Markdown. `change` may replace what the parser found.

    A token of the type "picture" becomes a row with a segment that `picture_at` finds, or all
    the rows of its content as code. `plain` is what to show if formatting fails, if that is not
    the source.
    """
    source = clean(source)
    # Without `hyperlinks=False`, addresses would be hidden in terminal link codes.
    try:
        renderable = _Markdown(source, code_theme=_CODE_THEME, hyperlinks=False)
        if change:
            renderable.parsed = change(renderable.parsed)
        lines = _CONSOLE.render_lines(renderable, _CONSOLE.options.update(width=width), pad=False)
    except Exception:
        # rich fails on some input, such as an unmatched </kbd>. Show the source instead.
        return wrap(Text(source if plain is None else clean(plain)), width)
    # Character references such as &#x9b; can bring control codes back.
    rows = [_fit([Segment(clean(s.text), s.style) for s in line], width) for line in lines]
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
    theme=Theme(
        {
            "markdown.code": "cyan",
            "markdown.h1": "bold bright_yellow",
            "markdown.h2": "bold bright_magenta",
            "markdown.h3": "bold bright_blue",
            "markdown.h4": "bold",
            "markdown.h5": "bold",
            "markdown.h6": "bold",
        }
    ),
)
