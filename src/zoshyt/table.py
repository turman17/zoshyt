"""Read the table in a cell's HTML output, such as a styled pandas table."""

from html.parser import HTMLParser
from typing import NamedTuple

# HTML with anything else is more than a table, so its plain text form is the better one.
_TAGS = frozenset(
    "a b br caption col colgroup div em i p span strong style".split()
    + "table tbody td tfoot th thead tr".split()
)
# These start a new line, and so does the text after them.
_BREAKS = frozenset({"br", "div", "p"})
# Untrusted HTML can ask for billions of columns, or for millions of cells with one wide row.
_MAX_COLUMNS = 200
# pandas styles tables of up to 262,144 cells, not counting the index.
_MAX_CELLS = 300_000
# Pieces of text and line breaks. pandas writes two or three for each cell.
_MAX_PIECES = 1_000_000
# With more text beside it, the table is only a part of the output.
_MAX_BESIDE_LINES = 10
_MAX_BESIDE_LENGTH = 2000


class Table(NamedTuple):
    """The text of every table cell. All rows are equally long."""

    caption: str
    head: list[list[str]]
    body: list[list[str]]
    above: tuple[str, ...] = ()  # lines of text before the table
    below: tuple[str, ...] = ()  # and after it, such as the size of a shortened pandas table


def parse_table(html: str) -> Table | None:
    """Return the table if the HTML is one table, and at most a little text beside it.

    Never raises: HTML that cannot be read, or is too large, counts as no table.
    """
    if "<table" not in html:
        return None
    # Reading the HTML of a table that is too large would take seconds.
    if html.count("<td") + html.count("<th") > _MAX_CELLS:
        return None
    parser = _Parser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        # Not only _NotATable: HTMLParser itself fails on some input, such as "<![note]".
        return None
    if parser.tables != 1 or not parser.width:
        return None
    above, below = _lines(parser.above), _lines(parser.below)
    beside = [*above, *below]
    if len(beside) > _MAX_BESIDE_LINES or sum(map(len, beside)) > _MAX_BESIDE_LENGTH:
        return None
    head, body = (
        [["".join(cell) for cell in row] + [""] * (parser.width - len(row)) for row in rows]
        for rows in (parser.head, parser.body)
    )
    return Table("".join(parser.caption), _join_index_names(head), body, above, below)


def _lines(pieces: list[str]) -> tuple[str, ...]:
    lines = (" ".join(line.split()) for line in "".join(pieces).split("\n"))
    return tuple(line for line in lines if line)


def _join_index_names(head: list[list[str]]) -> list[list[str]]:
    """Put pandas' extra row of index names into the empty places of the row above it."""
    if len(head) < 2:
        return head
    above, last = head[-2:]
    if any(a.strip() and b.strip() for a, b in zip(above, last, strict=True)):
        return head
    return [*head[:-2], [a if a.strip() else b for a, b in zip(above, last, strict=True)]]


class _NotATable(Exception):
    """The HTML has something that a table of text cannot show. Ends the parsing early."""


class _Parser(HTMLParser):
    """Collects texts as lists of pieces: there can be a million, too many to add one by one."""

    def __init__(self) -> None:
        super().__init__()
        self.head: list[list[list[str]]] = []
        self.body: list[list[list[str]]] = []
        self.caption: list[str] = []
        self.above: list[str] = []
        self.below: list[str] = []
        self.tables = 0
        self.width = 0  # of the widest row
        self._pieces = 0
        self._in_head = False
        self._in_style = False
        self._row: list[list[str]] | None = None
        self._beside = self.above
        self._text = self._beside  # where text goes: a cell, the caption or beside the table
        self._spans: dict[int, int] = {}  # column: rows still covered by a cell further up

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in _TAGS:
            raise _NotATable
        if tag == "table":
            self.tables += 1
            if self.tables > 1:
                raise _NotATable
        elif tag == "thead":
            self._in_head = True
        elif tag == "tbody":
            self._in_head = False
        elif tag == "caption":
            self._text = self.caption
        elif tag == "style":
            self._in_style = True
        elif tag == "tr":
            self._row = []
            self._text = self._beside
            (self.head if self._in_head else self.body).append(self._row)
            self._check_size()
        elif tag in ("td", "th") and self._row is not None:
            self._add_cell(self._row, dict(attrs))
        elif tag in _BREAKS:
            self._add("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th", "caption"):
            self._text = self._beside
        elif tag == "tr" and self._row is not None:
            self._skip_covered(self._row)
            self._row = None
            self._text = self._beside
        elif tag == "thead":
            self._in_head = False
        elif tag == "table":
            self._row = None
            self._text = self._beside = self.below
        elif tag == "style":
            self._in_style = False
        elif tag in _BREAKS:
            self._add("\n")

    def handle_data(self, data: str) -> None:
        if not self._in_style:
            # In HTML the end of a line is only a space; "\n" stands for a real break.
            self._add(data.replace("\n", " "))

    def _add(self, piece: str) -> None:
        self._text.append(piece)
        self._pieces += 1
        if self._pieces > _MAX_PIECES:
            raise _NotATable

    def _add_cell(self, row: list[list[str]], attrs: dict[str, str | None]) -> None:
        self._skip_covered(row)
        start = len(row)
        if start >= _MAX_COLUMNS:
            raise _NotATable
        columns = min(_span(attrs.get("colspan")), _MAX_COLUMNS - start)
        self._text = []
        row += [self._text, *([] for _ in range(columns - 1))]
        if (rows := _span(attrs.get("rowspan"))) > 1:
            self._spans |= dict.fromkeys(range(start, start + columns), rows - 1)
        self.width = max(self.width, len(row))
        self._check_size()

    def _check_size(self) -> None:
        if (len(self.head) + len(self.body)) * self.width > _MAX_CELLS:
            raise _NotATable

    def _skip_covered(self, row: list[list[str]]) -> None:
        """Leave the places empty that a cell of an earlier row covers."""
        while (left := self._spans.pop(len(row), 0)) > 0:
            if left > 1:
                self._spans[len(row)] = left - 1
            row.append([])


def _span(value: str | None) -> int:
    return max(1, int(value)) if value and value.isdecimal() and len(value) < 10 else 1
