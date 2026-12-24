"""Read the table in a cell's HTML output, such as a styled pandas table."""

from html.parser import HTMLParser
from typing import NamedTuple

# HTML with anything else is more than a table, so its plain text form is the better one.
_TAGS = frozenset(
    "a b br caption col colgroup div em i p span strong style".split()
    + "table tbody td tfoot th thead tr".split()
)
# Untrusted HTML can ask for billions of columns.
_MAX_COLUMNS = 200


class Table(NamedTuple):
    """The text of every table cell. All rows are equally long."""

    caption: str
    head: list[list[str]]
    body: list[list[str]]


def parse_table(html: str) -> Table | None:
    """Return the table if the HTML is one table and nothing else worth showing."""
    if "<table" not in html:
        return None
    parser = _Parser()
    parser.feed(html)
    parser.close()
    rows = [*parser.head, *parser.body]
    width = max(map(len, rows), default=0)
    if parser.other or parser.tables != 1 or not width:
        return None
    for row in rows:
        row += [""] * (width - len(row))
    return Table(parser.caption, _join_index_names(parser.head), parser.body)


def _join_index_names(head: list[list[str]]) -> list[list[str]]:
    """Put pandas' extra row of index names into the empty places of the row above it."""
    if len(head) < 2:
        return head
    above, last = head[-2:]
    if any(a.strip() and b.strip() for a, b in zip(above, last, strict=True)):
        return head
    return [*head[:-2], [a if a.strip() else b for a, b in zip(above, last, strict=True)]]


class _Parser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.head: list[list[str]] = []
        self.body: list[list[str]] = []
        self.caption = ""
        self.tables = 0
        self.other = False
        self._in_head = False
        self._in_caption = False
        self._row: list[str] | None = None
        self._in_cell = False
        self._columns = 1  # how many the open cell spans
        self._spans: dict[int, int] = {}  # column: rows still covered by a cell further up

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.other |= tag not in _TAGS
        if tag == "table":
            self.tables += 1
        elif tag == "thead":
            self._in_head = True
        elif tag == "tbody":
            self._in_head = False
        elif tag == "caption":
            self._in_caption = True
        elif tag == "tr":
            self._row = []
            (self.head if self._in_head else self.body).append(self._row)
        elif tag in ("td", "th") and self._row is not None:
            self._skip_covered(self._row)
            self._in_cell = len(self._row) < _MAX_COLUMNS
            if self._in_cell:
                spans = dict(attrs)
                start = len(self._row)
                columns = min(_span(spans.get("colspan")), _MAX_COLUMNS - start)
                self._row += [""] * columns
                self._columns = columns
                if (rows := _span(spans.get("rowspan"))) > 1:
                    self._spans |= dict.fromkeys(range(start, start + columns), rows - 1)
        elif tag == "br":
            self.handle_data(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th"):
            self._in_cell = False
        elif tag == "tr" and self._row is not None:
            self._skip_covered(self._row)
            self._row = None
        elif tag == "thead":
            self._in_head = False
        elif tag == "caption":
            self._in_caption = False

    def handle_data(self, data: str) -> None:
        if self._in_caption:
            self.caption += data
        elif self._in_cell and self._row:
            self._row[-self._columns] += data

    def _skip_covered(self, row: list[str]) -> None:
        """Leave the places empty that a cell of an earlier row covers."""
        while (left := self._spans.pop(len(row), 0)) > 0:
            if left > 1:
                self._spans[len(row)] = left - 1
            row.append("")


def _span(value: str | None) -> int:
    return max(1, int(value)) if value and value.isdecimal() and len(value) < 10 else 1
