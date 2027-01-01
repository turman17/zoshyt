import base64
import re
import struct
import time
import zlib
from collections.abc import Callable
from pathlib import Path

import pytest
from nbformat import NotebookNode
from nbformat.v4 import new_code_cell, new_markdown_cell, new_notebook, new_output, new_raw_cell
from rich.cells import cell_len
from rich.segment import Segment
from rich.style import Style

from zoshyt import store
from zoshyt.table import Table
from zoshyt.viewer import render
from zoshyt.viewer.layout import CellSize, Size
from zoshyt.viewer.render import Full, Page, Plot, Renderer, open_full, to_ansi
from zoshyt.viewer.texts import Laid

CELL = CellSize(width=10, height=20)
WIDTH = 44
GUTTER = 4
COLUMN = WIDTH - GUTTER


def png(width: int, height: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = struct.pack(">I", zlib.crc32(kind + data))
        return struct.pack(">I", len(data)) + kind + data + crc

    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    pixels = zlib.compress((b"\0" + b"\0" * width) * height)
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")
    )


PNG = png(100, 40)


def page(*cells: NotebookNode, width: int = WIDTH, cell: CellSize | None = CELL) -> Page:
    return Renderer().render(new_notebook(cells=list(cells)), width, 50, cell)


def plain(shown: Page) -> list[str]:
    return ["".join(s.text for s in row).rstrip() for row in shown.rows]


def body(shown: Page) -> list[str]:
    """The rows without the cell number column."""
    return [row[GUTTER:] for row in plain(shown)]


def code(source: str = "x", *outputs: NotebookNode) -> NotebookNode:
    return new_code_cell(source, outputs=list(outputs))


def stream(text: str, name: str = "stdout") -> NotebookNode:
    return new_output("stream", name=name, text=text)


def display(**data: str) -> NotebookNode:
    return new_output("display_data", data={k.replace("_", "/"): v for k, v in data.items()})


def plot(data: bytes) -> NotebookNode:
    return display(image_png=base64.b64encode(data).decode(), text_plain="<Figure size 1x1>")


def output(*outputs: NotebookNode, width: int = WIDTH) -> list[str]:
    """The rows below the one-line source and its blank row."""
    return body(page(code("x", *outputs), width=width))[2:]


def style_of(shown: Page, text: str) -> Segment:
    return next(s for row in shown.rows for s in row if text in s.text)


# Cells


def test_cells_are_numbered_by_position_with_a_blank_row_between() -> None:
    first = code("a = 1")
    first.execution_count = 7
    assert plain(page(first, code("b\nc"))) == ["  1 a = 1", "", "  2 b", "    c"]


def test_first_row_of_each_cell_is_reported() -> None:
    shown = page(code("a\nb", stream("out\n")), new_markdown_cell("text"), code(""), code("z"))
    assert shown.starts == [0, 5, 7, 9]
    assert [plain(shown)[row][:3] for row in shown.starts] == ["  1", "  2", "  3", "  4"]


def test_empty_notebook_has_no_rows() -> None:
    assert page() == Page(rows=[], plots=[], starts=[], outputs=[])


def test_number_column_grows_for_large_notebooks() -> None:
    shown = page(*[code("x") for _ in range(1000)])
    assert plain(shown)[0] == "   1 x"
    assert plain(shown)[-1] == "1000 x"


def test_narrow_pane_drops_the_number_column() -> None:
    assert plain(page(code("abc"), width=6)) == ["abc"]


def test_code_is_highlighted() -> None:
    shown = page(code("def f(): pass"))
    keyword = style_of(shown, "def").style
    assert keyword is not None and keyword.color is not None


def test_long_code_wraps_without_losing_text() -> None:
    rows = body(page(code("x = '" + "a" * 100 + "'")))
    assert len(rows) > 1
    assert "".join(rows).replace(" ", "") == "x='" + "a" * 100 + "'"


def test_wrapped_code_is_indented_below_its_line() -> None:
    rows = body(page(code("if x:\n    total = " + "value + " * 8 + "1\ny = 2")))
    assert rows[1].startswith("    total = value")
    assert all(re.match(r" {8}\S", row) for row in rows[2:-1])
    assert rows[-1] == "y = 2"


def test_code_has_a_full_width_background_and_output_has_none() -> None:
    nb = new_notebook(cells=[code("x\n\ny", stream("out\n"))])
    shown = Renderer().render(nb, WIDTH, 50, CELL, shade="#2b2b34")
    for row in shown.rows[:3]:
        assert sum(cell_len(s.text) for s in row) == WIDTH
        assert row[0].style is None or row[0].style.bgcolor is None
        assert all(s.style and s.style.bgcolor for s in row[1:])
    assert not any(s.style and s.style.bgcolor for row in shown.rows[3:] for s in row)


def test_raw_cell_is_plain_text() -> None:
    assert body(page(new_raw_cell("# not *markdown*"))) == ["# not *markdown*"]


def test_folded_code_takes_one_line_and_keeps_its_output() -> None:
    cell = code("\nfirst = 1\nsecond = 2", stream("out\n"))
    nb = new_notebook(cells=[cell])
    shown = Renderer().render(nb, WIDTH, 50, CELL, folded={cell.id})
    assert body(shown) == ["first = 1 … 3 lines", "", "out"]


def test_folding_leaves_one_line_code_and_markdown_alone() -> None:
    cells = [code("one"), new_markdown_cell("a\n\nb")]
    nb = new_notebook(cells=cells)
    shown = Renderer().render(nb, WIDTH, 50, CELL, folded={c.id for c in cells})
    assert body(shown) == ["one", "", "a", "", "b"]


def test_code_that_wraps_over_several_rows_folds_to_one() -> None:
    cell = code("numbers = [" + "1, " * 50 + "]", stream("out\n"))
    shown = Renderer().render(new_notebook(cells=[cell]), WIDTH, 50, CELL, folded={cell.id})
    first, *rest = body(shown)
    assert first.startswith("numbers = [1, 1")
    assert first.endswith("… … 1 line")
    assert rest == ["", "out"]


def explained(cell: NotebookNode, text: str) -> NotebookNode:
    """The cell with an explanation, as the store saves it."""
    store._set_about(cell, text)
    return cell


def folded(*cells: NotebookNode, width: int = WIDTH, shade: str | None = None) -> Page:
    nb = new_notebook(cells=list(cells))
    return Renderer().render(nb, width, 50, CELL, folded={c.id for c in cells}, shade=shade)


def test_folded_code_shows_its_explanation_wrapped() -> None:
    text = "Loads the sales of last year and\n adds them up for each month."
    shown = folded(explained(code("a = 1\nb = 2", stream("out\n")), text))
    assert body(shown) == [
        "Loads the sales of last year and adds",
        "them up for each month.",
        "",
        "out",
    ]


def test_an_explanation_also_stands_for_one_line_of_code() -> None:
    assert body(folded(explained(code("a = 1"), "Sets a."))) == ["Sets a."]


def test_an_explanation_is_not_shown_beside_code_or_for_other_code() -> None:
    cell = explained(code("a = 1\nb = 2"), "Sets both.")
    assert body(page(cell)) == ["a = 1", "b = 2"]
    cell.source = "a = 1\nb = 3"
    assert body(folded(cell)) == ["a = 1 … 2 lines"]


def test_an_explanation_looks_different_from_code_notes_and_output() -> None:
    cell = explained(code("words = 1", stream("words\n")), "words")
    looks = [
        style_of(shown, "words").style or Style()
        for shown in (
            folded(cell),
            page(code("words = 1")),
            page(new_markdown_cell("words")),
            page(new_markdown_cell("*words*")),
            page(code("x", stream("words\n"))),
        )
    ]
    assert looks[0] not in looks[1:]
    row = folded(cell, shade="#2b2b34").rows[0]
    assert all(s.style and s.style.bgcolor for s in row[1:])  # it stands for code


@pytest.mark.parametrize("text", ["\x1b[2J", "\x07 \n"])
def test_an_explanation_with_nothing_to_show_leaves_the_first_line(text: str) -> None:
    assert body(folded(explained(code("a\nb"), text))) == ["a … 2 lines"]


def test_a_changed_explanation_replaces_the_cached_one() -> None:
    cell = code("a\nb")
    nb = new_notebook(cells=[cell])
    renderer = Renderer()
    for text in ("First.", "Second."):
        renderer.render(nb, WIDTH, 50, CELL, {cell.id})
        explained(cell, text)
        assert body(renderer.render(nb, WIDTH, 50, CELL, {cell.id})) == [text]


# Markdown


class Drawn:
    """Lays out every cell but "words" as a formula of 2 rows below a line of text."""

    def lay_out(self, cells: dict[str, str], *_: object) -> dict[str, Laid]:
        rows = [[Segment("so")], [], []]
        laid = Laid(rows, [Plot(PNG, 1, 2, Size(5, 2))], False, False, [range(1, 3)])
        return {name: laid for name, source in cells.items() if source != "words"}


def test_formulas_have_their_place_in_a_markdown_cell_and_nowhere_else() -> None:
    cells = [code("$$x$$"), new_markdown_cell("$$x$$"), new_markdown_cell("words")]
    cells.append(new_raw_cell("$$x$$"))
    shown = Renderer(Drawn()).render(new_notebook(cells=cells), WIDTH, 50, CELL)
    assert body(shown) == ["$$x$$", "", "so", "", "", "", "words", "", "$$x$$"]
    assert shown.plots == [Plot(PNG, 3, GUTTER + 2, Size(5, 2))]
    assert shown.outputs == []


@pytest.mark.parametrize("level", range(1, 7))
def test_heading_is_one_bold_line_without_a_box(level: int) -> None:
    shown = page(new_markdown_cell("#" * level + " Title"))
    [row] = body(shown)
    assert row.rstrip("━─ ") == "Title"
    style = style_of(shown, "Title").style
    assert style is not None and style.bold


def test_large_headings_end_in_a_rule_over_the_whole_column() -> None:
    assert body(page(new_markdown_cell("# Title"))) == ["Title " + "━" * (COLUMN - 6)]
    assert body(page(new_markdown_cell("## Title"))) == ["Title " + "─" * (COLUMN - 6)]
    assert body(page(new_markdown_cell("### Title"))) == ["Title"]


def test_long_heading_is_cut_to_one_line() -> None:
    rows = body(page(new_markdown_cell("# " + "word " * 30)))
    assert len(rows) == 1
    assert rows[0].endswith("…")


def test_markdown_paragraph_wraps_and_list_and_table_show() -> None:
    source = "word " * 12 + "\n\n- item\n\n| a | b |\n|---|---|\n| 1 | 2 |"
    rows = body(page(new_markdown_cell(source)))
    assert rows[:2] == [("word " * 8).strip(), ("word " * 4).strip()]
    assert " • item" in rows
    assert any(re.fullmatch(r"\s*1\s+2", row) for row in rows)


def test_markdown_link_shows_its_address_and_is_not_a_terminal_link() -> None:
    shown = page(new_markdown_cell("[docs](https://example.com) ![pic](https://example.com/a.png)"))
    assert "docs (https://example.com)" in body(shown)[0]
    assert not any(s.style and s.style.link for row in shown.rows for s in row)


def test_markdown_that_rich_cannot_render_shows_its_source() -> None:
    assert body(page(new_markdown_cell("a</kbd></kbd> b"))) == ["a</kbd></kbd> b"]


# Text outputs


def test_stream_text_follows_the_code_after_a_blank_row() -> None:
    assert body(page(code("x", stream("one\n\ntwo\n")))) == ["x", "", "one", "", "two"]


def test_empty_output_adds_no_blank_row() -> None:
    assert body(page(code("x", stream("")))) == ["x"]


def test_result_shows_its_plain_text() -> None:
    result = new_output("execute_result", data={"text/plain": "42"}, execution_count=1)
    assert output(result) == ["42"]


def test_table_uses_plain_text_and_is_cut_not_wrapped() -> None:
    table = "   a  " + "b" * 50 + "\n0  1  2"
    rows = output(display(text_html="<table></table>", text_plain=table))
    assert rows == ["   a  " + "b" * (COLUMN - 7) + "…", "0  1  2"]


def test_styled_table_shows_as_a_table() -> None:
    html = (
        "<style>#T { color: red }</style><table><caption>Spend</caption><thead>"
        "<tr><th>&nbsp;</th><th>spend</th><th>on</th></tr>"
        "<tr><th>campaign</th><th>&nbsp;</th><th>&nbsp;</th></tr></thead><tbody>"
        "<tr><th>JK  BOOST</th><td>$6,291</td><td>yes</td></tr>"
        "<tr><th>Nail</th><td>$42</td><td>no</td></tr></tbody></table>"
    )
    styler = "<pandas.io.formats.style.Styler at 0x1>"
    assert output(display(text_html=html, text_plain=styler)) == [
        "Spend",
        "campaign   spend  on",
        "─" * 21,
        "JK BOOST  $6,291  yes",
        "Nail         $42  no",
    ]


def test_wide_table_shortens_text_before_numbers() -> None:
    html = f"<table><tr><th>{'name ' * 20}</th><td>$10,449</td><td>60.2%</td></tr></table>"
    [row] = output(display(text_html=html, text_plain="x"))
    assert cell_len(row) == COLUMN
    assert row.endswith("…  $10,449  60.2%")


def test_table_cells_can_span_rows_and_columns() -> None:
    html = (
        "<table><tr><th rowspan='2'>a</th><td>1</td><td>2</td></tr>"
        "<tr><td>3</td><td>4</td></tr><tr><th colspan='2'>b</th><td>5</td></tr></table>"
    )
    assert output(display(text_html=html, text_plain="x")) == ["a  1  2", "   3  4", "b     5"]


@pytest.mark.parametrize(
    "html",
    [
        "<b>bold</b>",
        "<table></table>",
        "<table><tr><td>1</td></tr></table><table><tr><td>2</td></tr></table>",
        "<table><tr><td>1</td></tr></table><script>x</script>",
        f"<table><tr>{'<td>1</td>' * 201}</tr></table>",
        f"<table><tr>{'<td>1</td>' * 200}</tr>{'<tr></tr>' * 5000}</table>",
        f"<table>{'<tr></tr>' * 5000}<tr>{'<td>1</td>' * 200}</tr></table>",
        f"<table><tr><td>1</td></tr></table>{'<p>a</p>' * 50}",
        f"<p>{'word ' * 1000}</p><table><tr><td>1</td></tr></table>",
    ],
    ids=[
        "no table",
        "empty",
        "two tables",
        "other content",
        "too many columns",
        "too many cells",
        "too many cells, wide row last",
        "too many lines of text",
        "too much text",
    ],
)
def test_other_html_shows_its_plain_text(html: str) -> None:
    assert output(display(text_html=html, text_plain="plain")) == ["plain"]


@pytest.mark.parametrize("evil", ["<![note] x", "<![ x", "<![1[", f"&#{'9' * 5000};"])
def test_html_that_cannot_be_read_shows_its_plain_text(evil: str) -> None:
    html = f"<table><tr><td>see {evil} here</td></tr></table>"
    assert output(display(text_html=html, text_plain="plain")) == ["plain"]


def test_text_beside_a_table_shows_dim_where_it_stood() -> None:
    html = (
        "<div><style>p { color: red }</style><p>WARNING:\n<b>only</b> partial\x1b[2J data</p>as of"
        " May<br>draft<table><caption>Spend</caption><tr><td>a</td><td>1</td></tr></table>\n"
        "<p>100 rows × 2 columns</p></div>"
    )
    table = display(text_html=html, text_plain="x")
    above = ["WARNING: only partial data", "as of May", "draft"]
    assert output(table) == [*above, "Spend", "a  1", "100 rows × 2 columns"]
    shown = page(code("x", table))
    for text in ("WARNING", "100 rows"):
        style = style_of(shown, text).style
        assert style is not None and style.dim
    full = open_full(shown.outputs[0].content)
    assert full.head == []
    assert texts(full.body) == [*above, "Spend", "a  1", "100 rows × 2 columns"]
    assert (full.above, full.count) == (4, 1)


def test_only_the_column_names_and_their_rule_are_the_head_of_a_full_table() -> None:
    html = f"<p>note</p>{table_html(3)}<p>below</p>".replace(
        "<thead>", "<caption>C</caption><thead>"
    )
    [shown] = page(code("x", display(text_html=html, text_plain="x")), width=14).outputs
    full = open_full(shown.content)
    assert texts(full.head) == ["name  value", "─" * 11]
    assert texts(full.body) == ["note", "C", "n0        0", "n1        1", "n2        2", "below"]
    assert (full.above, full.count) == (2, 3)


def styler_html(rows: int, columns: int) -> str:
    """A table with the white space and attributes that pandas writes."""
    names = "".join(f'\n      <th class="col{i}" >c{i}</th>' for i in range(columns))
    cells = "".join(f'\n      <td class="data col{i}" >0.5</td>' for i in range(columns))
    body = f'\n    <tr>\n      <th class="row" >1</th>{cells}\n    </tr>' * rows
    return (
        f"<table>\n  <thead>\n    <tr>\n      <th >&nbsp;</th>{names}\n    </tr>\n  </thead>"
        f"\n  <tbody>{body}\n  </tbody>\n</table>"
    )


def test_a_table_as_large_as_pandas_allows_is_shown_and_opens_fast() -> None:
    cell = code("x", display(text_html=styler_html(26_214, 10), text_plain="<Styler>"))
    renderer = Renderer()
    nb = new_notebook(cells=[cell])
    [shown] = renderer.render(nb, WIDTH, 50, CELL).outputs
    assert isinstance(shown.content, Table)
    start = time.monotonic()
    full = open_full(shown.content)
    # Takes half a second; the rest is for a busy machine.
    assert time.monotonic() - start < 2
    assert full.count == 26_214
    start = time.monotonic()
    renderer.render(nb, WIDTH - 1, 50, CELL)
    assert time.monotonic() - start < 0.5  # reading the HTML again would take well over a second


def test_a_table_that_is_too_large_is_not_read_first() -> None:
    html = styler_html(100_000, 3)
    start = time.monotonic()
    assert output(display(text_html=html, text_plain="plain")) == ["plain"]
    assert time.monotonic() - start < 0.5


def test_one_long_cell_does_not_pad_every_row_of_a_full_table() -> None:
    long = "x" * 100_000
    rows = [["a", "1"]] * 2000 + [[long, "2"]]
    full = open_full(Table("", [["name", "value"]], rows))
    assert sum(len(s.text) for row in full.body for s in row) < 1_000_000
    assert texts(full.body)[0] == "a" + " " * 105 + "1"
    assert texts(full.body)[-1] == f"{long}      2"
    assert texts(full.head)[0] == "name" + " " * 98 + "value"


def test_text_beside_a_long_table_wraps_and_follows_the_row_count() -> None:
    note = "a long note " * 8
    html = f"{table_html(21)}<p>{note}</p>"
    rows = output(display(text_html=html, text_plain="x"))
    more = rows.index("… 1 more row · z opens")
    assert len(rows) > more + 2
    assert " ".join(rows[more + 1 :]).split() == note.split()


def test_text_after_a_cell_without_an_end_tag_is_not_in_the_cell() -> None:
    html = "<table><tr><td>1<tr><td>2</table>after"
    assert output(display(text_html=html, text_plain="x")) == ["1", "2", "after"]


@pytest.mark.parametrize(
    ("sizes", "shown"),
    [
        ((30, 30, 4), (20, 21, 4)),
        ((40, 12, 30), (16, 12, 17)),
        ((9, 60, 9), (9, 27, 9)),
        ((90, 90, 90, 90, 90, 2), (8, 8, 8, 8, 9)),
    ],
    ids=["two", "one is narrow enough", "one is wide", "no room for all"],
)
def test_the_widest_text_columns_are_shortened(
    sizes: tuple[int, ...], shown: tuple[int, ...]
) -> None:
    cells = "".join(f"<td>{'x' * size}</td>" for size in sizes)
    html = f"<table><tr>{cells}</tr></table>"
    [row] = output(display(text_html=html, text_plain="x"), width=GUTTER + 49)
    assert tuple(map(len, row.split())) == shown


@pytest.mark.parametrize(
    "html",
    [
        f"<table><tr>{('<td>' + 'x' * 20_000 + '</td>') * 200}</tr></table>",
        f"<table><tr>{'<td>1</td>' * 200}</tr>{'<tr></tr>' * 100_000}</table>",
        f"<table><tr><td>{'<' * 1_000_000}</td></tr></table>",
        f"<table><caption>{'<' * 1_000_000}</caption><tr><td>1</td></tr></table>",
    ],
    ids=["wide", "padded", "pieces", "pieces in the caption"],
)
def test_huge_tables_do_not_hold_up_the_pane(html: str) -> None:
    start = time.monotonic()
    output(display(text_html=html, text_plain="x"))
    # Takes well under half a second; the rest is for a busy machine. It was 5 s or more.
    assert time.monotonic() - start < 2


def test_table_is_safe_with_control_codes_and_huge_spans() -> None:
    html = "<table><tr><td colspan='999999999' rowspan='999999999'>a\x1b[2Jb</td></tr></table>"
    [row] = output(display(text_html=html, text_plain="x"))
    assert row.startswith("ab")


def test_markdown_output_is_rendered() -> None:
    assert output(display(text_markdown="### Hi", text_plain="<Markdown object>")) == ["Hi"]


def test_output_without_text_names_its_type() -> None:
    assert output(display(text_html="<b>hi</b>")) == ["[output not shown: text/html]"]


def test_traceback_keeps_colours() -> None:
    error = new_output(
        "error",
        ename="ValueError",
        evalue="bad",
        traceback=["\x1b[31m" + "-" * 75 + "\x1b[39m", "\x1b[31mValueError\x1b[39m: bad"],
    )
    shown = page(code("x", error))
    assert body(shown)[2:] == ["-" * COLUMN, "ValueError: bad"]
    assert "\x1b[31mValueError" in to_ansi(shown.rows[-1])


def test_error_without_a_traceback_shows_name_and_message() -> None:
    error = new_output("error", ename="ValueError", evalue="bad", traceback=[])
    assert output(error) == ["ValueError: bad"]


def test_colour_continues_over_lines_until_reset() -> None:
    shown = page(code("x", stream("\x1b[32mone\ntwo\x1b[0m\nthree\n")))
    assert "\x1b[32mtwo" in to_ansi(shown.rows[3])
    assert to_ansi(shown.rows[4]).strip() == "three"


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("10%\r50%\r100%\n", ["100%"]),
        ("done\r\nnext\r\n", ["done", "next"]),
        ("100%\r5%", ["5%0%"]),
        ("日本語\rab", ["ab本語"]),
        ("long text\r\x1b[Kshort", ["short"]),
        ("long text\x1b[2K\rshort", ["short"]),
        ("\x1b[31mlong\r\x1b[32mok", ["okng"]),
    ],
)
def test_carriage_return_overwrites_the_line(text: str, shown: list[str]) -> None:
    assert output(stream(text)) == shown


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("abcdef\r\x1b[31mXY\x1b[0m\r1", [("1", None), ("Y", "color(1)"), ("cdef", None)]),
        ("漢字ab\rx", [("x字ab", None)]),  # half of a wide character is dropped
        ("abc\r漢", [("漢c", None)]),
        ("ab\rlonger", [("longer", None)]),
        ("ab\r", [("ab", None)]),
        ("\u200d\u200d漢\ra", [("a", None)]),  # rich cannot cut this one
        ("abc\rx\x1b[K\ry", [("y", None)]),
    ],
)
def test_what_a_carriage_return_leaves_of_a_line(
    text: str, shown: list[tuple[str, str | None]]
) -> None:
    ((row,), _) = render.terminal_text(text, None)
    assert [(s.text, str(s.style) if s.style else None) for s in row] == shown


@pytest.mark.parametrize("start", ["x" * 500_000, "漢" * 200_000, "\x1b[31mab\x1b[0m" * 40_000])
def test_many_carriage_returns_take_linear_time(start: str) -> None:
    began = time.perf_counter()
    render.terminal_text(start + "\r50 %" * 5_000, None)
    assert time.perf_counter() - began < 3  # it took 10 and more


def test_progress_bar_split_over_stream_outputs_stays_on_one_line() -> None:
    parts = [stream(f"\r{n}%", "stderr") for n in (10, 50, 100)]
    assert output(*parts) == ["100%"]


def test_tabs_are_expanded() -> None:
    assert output(stream("a\tb\n")) == ["a       b"]


def test_wide_characters_wrap_at_the_column_width() -> None:
    rows = output(stream("日" * 30))
    assert [cell_len(row) for row in rows] == [40, 20]


# Shortened outputs


def table_html(rows: int, name: str = "n") -> str:
    lines = "".join(f"<tr><td>{name}{i}</td><td>{i}</td></tr>" for i in range(rows))
    head = "<thead><tr><th>name</th><th>value</th></tr></thead>"
    return f"<table>{head}<tbody>{lines}</tbody></table>"


def table(rows: int, name: str = "n") -> NotebookNode:
    return display(text_html=table_html(rows, name), text_plain="x")


def numbered(count: int) -> str:
    return "".join(f"line {i}\n" for i in range(count))


def texts(rows: list[render.Row]) -> list[str]:
    return ["".join(s.text for s in row).rstrip() for row in rows]


def test_long_table_shows_its_head_and_first_rows() -> None:
    shown = page(code("x", table(100)))
    rows = body(shown)[2:]
    assert rows[:3] == ["name  value", "─" * 11, "n0        0"]
    assert rows[21:] == ["n19      19", "… 80 more rows · z opens"]
    note = style_of(shown, "more rows").style
    assert note is not None and note.dim


def test_table_is_shortened_only_above_the_limit() -> None:
    assert output(table(20))[-1] == "n19      19"
    assert output(table(21))[-2:] == ["n19      19", "… 1 more row · z opens"]


@pytest.mark.parametrize("make", [stream, lambda text: display(text_plain=text)])
def test_long_text_shows_its_first_and_last_lines(make: Callable[[str], NotebookNode]) -> None:
    assert output(make(numbered(30))) == numbered(30).splitlines()
    lines = numbered(31).splitlines()
    assert output(make(numbered(31))) == [*lines[:10], "… 11 more lines · z opens", *lines[-10:]]


def test_colour_continues_over_the_lines_left_out() -> None:
    lines = [f"line {i}" for i in range(40)]
    lines[5] = "\x1b[31m" + lines[5]
    lines[15] = "\x1b[32m" + lines[15]
    shown = page(code("x", stream("\n".join(lines))))
    assert "\x1b[31mline 9" in to_ansi(shown.rows[11])
    assert "\x1b[32mline 30" in to_ansi(shown.rows[13])


def test_traceback_is_never_shortened() -> None:
    error = new_output("error", ename="E", evalue="", traceback=[numbered(200)])
    shown = page(code("x", error))
    assert body(shown)[2:] == numbered(200).splitlines()
    assert shown.outputs == []


def test_outputs_report_where_they_are_and_whether_they_can_be_opened() -> None:
    image = png(400, 200)
    cell = code("a", stream("short\n"), table(21), plot(image), stream(numbered(31)))
    shown = page(code("first"), cell)
    assert [(o.cell_id, o.number, o.openable) for o in shown.outputs] == [
        (cell.id, 0, False),
        (cell.id, 1, True),
        (cell.id, 2, True),
        (cell.id, 3, True),
    ]
    rows = [o.rows for o in shown.outputs]
    assert rows == [range(4, 5), range(5, 28), range(28, 38), range(38, 59)]
    assert plain(shown)[rows[1][-1]].endswith("1 more row · z opens")
    assert rows[2][0] == shown.plots[0].row
    assert {o.columns for o in shown.outputs} == {range(GUTTER, WIDTH)}
    _, second, third, last = (o.content for o in shown.outputs)
    assert isinstance(second, Table) and len(second.body) == 21
    assert third == image
    assert last == numbered(31)


def test_table_with_only_shortened_names_can_be_opened() -> None:
    name = "long name " * 10
    [shown] = page(code("x", table(2, name))).outputs
    assert shown.openable
    full = open_full(shown.content)
    assert texts(full.body) == [f"{name}0      0", f"{name}1      1"]


def test_text_that_wraps_is_whole_but_a_cut_line_can_be_opened() -> None:
    long = "word " * 20 + "end"
    [wrapped] = page(code("x", stream(long))).outputs
    [cut] = page(code("x", display(text_html="<b>x</b>", text_plain=long))).outputs
    assert not wrapped.openable
    assert cut.openable
    assert texts(open_full(cut.content).body) == [long]


def test_output_without_a_full_form_is_not_reported() -> None:
    cell = code("x", plot(b"bad"), display(text_markdown="# a"), display(text_html="<b>a</b>"))
    assert page(cell).outputs == []
    assert page(code("x", plot(png(4, 2))), cell=None).outputs == []


def test_full_table_has_its_head_apart_and_nothing_shortened() -> None:
    [shown] = page(code("x", table(100, "name " * 20))).outputs
    full = open_full(shown.content)
    assert texts(full.head) == ["name" + " " * 100 + "value", "─" * 109]
    assert len(full.body) == 100
    assert full.width == 109
    assert {Segment.get_line_length(row) for row in [*full.head, *full.body]} == {109}
    assert not any("…" in row for row in texts(full.body))


def test_full_text_has_one_row_for_each_line() -> None:
    text = "\x1b[31mred " + "日本" * 50 + "\nstill\x1b[0m\n10%\r99%\n\na\tb\n" + "-" * 90
    full = open_full(text)
    assert full.head == []
    assert texts(full.body) == ["red " + "日本" * 50, "still", "99%", "", "a       b", "-" * 90]
    assert "\x1b[31mstill" in to_ansi(full.body[1])
    assert full.width == 204


def test_opened_empty_text_has_no_rows() -> None:
    assert open_full("") == Full([], [], 0, 0, 0)


@pytest.mark.parametrize("width", [1, 5, 14, 20])
def test_shortened_outputs_fit_a_narrow_pane(width: int) -> None:
    shown = page(code("x", table(30, "日本 "), stream(numbered(40))), width=width)
    assert max(Segment.get_line_length(row) for row in shown.rows) <= width


def test_cached_outputs_move_with_their_cell() -> None:
    cell = code("x", stream(numbered(31)))
    renderer = Renderer()
    renderer.render(new_notebook(cells=[cell]), WIDTH, 50, CELL)
    moved = renderer.render(new_notebook(cells=[code("new"), cell]), WIDTH, 50, CELL)
    assert [o.rows for o in moved.outputs] == [range(4, 25)]


# Untrusted content

EVIL = [
    "\x1b]0;title\x07",
    "\x1b]8;;http://evil\x1b\\link\x1b]8;;\x1b\\",
    "\x1b]52;c;AAAA",
    "\x1b_Ga=d\x1b\\",
    "\x1bPq#0\x1b\\",
    "\x1b[2J\x1b[H\x1b[?1049l\x1b[16t",
    "\x1b[?25m\x1b[>4;1m",
    "\x1bc\x1b(0\x1b",
    "\x1b\x1b[2J[2J",
    "\x9b2J\x9d0;t\x9c\x90q\x9c",
    "\x00\x07\x08\x0b\x0c\x0e\x7f\x85",
    "\u202e\u2066\u2028",
    "\ud800",
    "\x1b[" + "9" * 5000 + "m",
    "&#27;[2J&#13;&#x9b;2J&#x202e;",
]


@pytest.mark.parametrize("evil", EVIL)
def test_only_colour_codes_survive(evil: str) -> None:
    text = f"a{evil}b"
    error = new_output("error", ename=text, evalue=text, traceback=[text])
    shown = page(
        code(text, stream(text), error, display(text_plain=text), display(text_html=text)),
        code("x", display(text_markdown=text), display(**{f"x_{evil}": "1"})),
        code("x", new_output("error", ename=text, evalue=text, traceback=[])),
        new_raw_cell(text),
        *[
            new_markdown_cell(form.format(text))
            for form in ("{}", "# {}", "`{}`", "```{0}\n{0}\n```", "[{0}](<http://{0}>)", "- {}")
        ],
    )
    opened = [open_full(o.content) for o in shown.outputs]
    opened.append(open_full(Table(text, [[text]], [[text]], (text,), (text,))))
    rows = [row for full in opened for row in [*full.head, *full.body]]
    rows += folded(explained(code("x"), text)).rows
    sent = "".join(to_ansi(row) for row in [*shown.rows, *rows])
    sent.encode()  # what the viewer writes must be valid UTF-8
    left = re.sub(r"\x1b\[[0-9;]*m", "", sent)
    assert not re.search(r"[\x00-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069]", left)


def test_text_around_a_removed_code_is_kept() -> None:
    assert output(stream("a\x1b]8;;http://evil\x07link\x1b]8;;\x07b\x1b[2Jc")) == ["alinkbc"]


@pytest.mark.parametrize("width", [0, 1, 2, 3, 5, 13, 14, 15, 40, 200])
def test_no_row_is_wider_than_the_pane(width: int) -> None:
    text = "日本 word 👩‍👩‍👧 e\u0301 \t" + "long" * 20
    source = f"# {text}\n{text}\n> > {text}\n\n1. {text}\n   - {text}\n\n```\n{text}\n```\n---\n"
    source += f"\n|{text}|b|\n|-|-|\n|{text}|{text}|\n"
    short = code(f"{text}\n{text}")
    about = explained(code("x"), text)
    cells = [
        short,
        about,
        code(text, stream(text), display(text_html="", text_plain=text), plot(b"bad")),
        code("x", plot(png(100, 50))),
        new_markdown_cell(source),
    ]
    shown = Renderer().render(
        new_notebook(cells=cells), width, 50, CELL, folded={short.id, about.id}
    )
    assert max(Segment.get_line_length(row) for row in shown.rows) <= max(1, width)
    assert all(p.column + p.size.columns <= max(1, width) for p in shown.plots)


# Plots


def test_plot_reserves_rows_at_the_code_column() -> None:
    image = png(400, 200)
    shown = page(code("a"), code("x", stream("above\n"), plot(image), stream("below\n")))
    [placed] = shown.plots
    # The 40-column text column is 400 px wide, so the plot is 200 px high: 10 rows.
    assert placed == (image, 5, GUTTER, Size(40, 10))
    assert plain(shown)[4:] == ["    above", *[""] * 10, "    below"]


def test_plot_height_is_capped_by_the_pane() -> None:
    nb = new_notebook(cells=[code("x", plot(png(100, 1000)))])
    [placed] = Renderer().render(nb, WIDTH, 20, CELL).plots
    assert placed.size.rows == 12


def test_plot_is_a_one_line_placeholder_without_image_support() -> None:
    shown = page(code("x", plot(png(400, 200))), cell=None)
    assert body(shown)[2:] == ["[plot 400×200 · to see it here, use kit…"]
    assert shown.plots == []


@pytest.mark.parametrize("data", ["", "!!!", "é", base64.b64encode(b"GIF89a").decode()])
def test_invalid_png_is_a_placeholder(data: str) -> None:
    shown = page(code("x", display(image_png=data, text_plain="<Figure>")))
    assert body(shown)[2:] == ["[plot: not a valid PNG]"]
    assert shown.plots == []


def test_placeholder_is_dim() -> None:
    placeholder = style_of(page(code("x", plot(b"bad"))), "not a valid").style
    assert placeholder is not None and placeholder.dim


# Reload


def test_reload_renders_only_changed_cells(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "a.ipynb"
    for source in ("one", "two", "three"):
        store.add_cell(path, source)
    renderer = Renderer()
    renderer.render(store.load(path), WIDTH, 50, CELL)
    highlighted = []
    highlight = render.Syntax.highlight
    monkeypatch.setattr(
        render.Syntax, "highlight", lambda s, c: highlighted.append(c) or highlight(s, c)
    )
    store.edit_cell(path, 2, "changed")
    shown = renderer.render(store.load(path), WIDTH, 50, CELL)
    assert highlighted == ["changed"]
    assert body(shown) == ["one", "", "changed", "", "three"]


def test_cached_cell_moves_and_follows_new_settings() -> None:
    image = png(400, 200)
    cell = code("a\nb", plot(image))
    renderer = Renderer()
    renderer.render(new_notebook(cells=[cell]), WIDTH, 50, CELL)
    moved = renderer.render(new_notebook(cells=[code("new"), cell]), WIDTH, 50, CELL)
    assert moved.starts == [0, 2]
    assert plain(moved)[2] == "  2 a"
    assert moved.plots[0].row == 5
    nb = new_notebook(cells=[cell])
    assert renderer.render(nb, WIDTH, 5, CELL).plots[0].size.rows == 3
    assert renderer.render(nb, 24, 50, CELL).plots[0].size.columns == 20
    assert renderer.render(nb, WIDTH, 50, None).plots == []
    assert plain(renderer.render(nb, WIDTH, 50, CELL, {cell.id}))[0] == "  1 a … 2 lines"


def test_changed_output_replaces_the_cached_one() -> None:
    cell = code("x", stream("1\n"))
    renderer = Renderer()
    renderer.render(new_notebook(cells=[cell]), WIDTH, 50, CELL)
    changed = code("x", stream("1\n2\n"))
    changed.id = cell.id
    shown = renderer.render(new_notebook(cells=[changed]), WIDTH, 50, CELL)
    assert body(shown) == ["x", "", "1", "2"]


# A joiner that has nothing to join makes rich count the width of a text in two ways, and fail.
JOINERS = [
    "\u200d\u200d漢漢ab",
    "a \ufe0f\u200d漢漢",
    "\u0301\u200d漢漢漢",
    "漢\u200d\ufe0f\u200d\u200d漢漢",
]


@pytest.mark.parametrize("text", JOINERS)
@pytest.mark.parametrize("width", [1, 2, 3, 5])
def test_joiners_without_anything_to_join_do_not_break_the_pane(text: str, width: int) -> None:
    entities = text.replace("\u200d", "&#8205;")
    for cell in (
        code(f"a = '{text}'\n{text}", stream(f"{text}\n\x1b[31m{text}\x1b[0m{text}\n")),
        new_markdown_cell(f"{text}\n\n# {text}\n\n- {text}\n\n`{text}`\n\n{entities}"),
    ):
        shown = page(cell, width=GUTTER + width)
        assert "漢" in "".join(plain(shown)) or width == 1


def test_emoji_made_with_joiners_stay_whole() -> None:
    family, coder, heart = "👩\u200d👩\u200d👧", "👩🏽\u200d💻", "❤️\u200d🔥"
    text = f"{family} {coder} {heart}"
    assert body(page(code("x", stream(f"\x1b[31m{text}\x1b[0m\n"))))[-1] == text
    assert body(page(new_markdown_cell(text))) == [text]


# Results that a stopped batch skipped


def skipped(tmp_path: Path, *outputs: NotebookNode) -> tuple[NotebookNode, NotebookNode]:
    """A notebook whose second cell was skipped, before and after it was marked."""
    path = tmp_path / "nb.ipynb"
    store.add_cell(path, "a")
    _, cell_id = store.add_cell(path, "x\ny", about="Shows x.")
    store.set_outputs(path, cell_id, outputs, 1, source="x\ny")
    before = store.load(path)
    store.mark_skipped(path, before, 1)
    return before, store.load(path)


def test_skipped_result_has_a_warning_above_it(tmp_path: Path) -> None:
    before, after = skipped(tmp_path, stream("1\n"), plot(PNG))
    renderer = Renderer()
    renderer.render(before, WIDTH, 50, CELL)
    shown = renderer.render(after, WIDTH, 50, CELL)  # not the cell from before
    warning = "Earlier output · run stopped at cell 1"
    assert body(shown)[2:7] == ["x", "y", "", warning, "1"]
    assert (shown.plots[0].row, shown.outputs[1].rows.start) == (7, 7)
    assert warning not in body(renderer.render(before, WIDTH, 50, CELL))


def test_warning_stays_on_folded_code_and_wraps_in_a_narrow_pane(tmp_path: Path) -> None:
    _, nb = skipped(tmp_path, stream("1\n"))
    shown = Renderer().render(nb, 24, 50, CELL, folded={nb.cells[1].id})
    assert body(shown)[2:] == ["Shows x.", "", "Earlier output · run", "stopped at cell 1", "1"]


def test_nothing_shown_has_no_warning(tmp_path: Path) -> None:
    _, nb = skipped(tmp_path, display())
    assert body(Renderer().render(nb, WIDTH, 50, CELL))[2:] == ["x", "y"]
