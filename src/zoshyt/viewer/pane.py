"""The base of every pane: a page of items, one below the other, such as cells or cards.

`Pane` knows where the reader is: position, selection and the opened output. It never touches the
terminal, and leaves what the items are, and where they come from, to its subclasses.
"""

import shlex
from bisect import bisect_right
from collections.abc import Collection, Sequence
from typing import NamedTuple

from rich.cells import cell_len, split_text
from rich.segment import Segment
from rich.style import Style
from rich.text import Text

from zoshyt.pictures import PictureError
from zoshyt.viewer import external
from zoshyt.viewer.kitty import png_size
from zoshyt.viewer.layout import CellSize, Size, Slice, fit_image, visible_slice
from zoshyt.viewer.render import (
    DIM,
    External,
    Full,
    Output,
    Page,
    Plot,
    Row,
    Table,
    clean,
    open_full,
    to_ansi,
    wrap,
)
from zoshyt.viewer.texts import Found, Key, Spot

_WHEEL_ROWS = 3
# How far a key moves an opened table or text sideways.
_SIDE_COLUMNS = 8
# One movement of a trackpad sends many sideways wheel steps.
_WHEEL_COLUMNS = 3
_SHEET_CLOSE = "z close"
_SHEET_HINTS = "↑↓←→ scroll  g/G ends"
_PLOT_CLOSE = "any key closes"
_PLOT_HINTS = "p pin"
_COMPARE_KEYS = "space flips, others close"
_EARLIER = "Earlier output"  # the start of the warning on the page

_SELECTED = Style(color="cyan", bold=True)
_REVERSE = Style(reverse=True)


class Zoom(NamedTuple):
    """The zoomed plot, and where it was among its cell's plots at the last look."""

    cell_id: str
    png: bytes
    number: int
    count: int
    old: bool = False


class Sheet(NamedTuple):
    """An opened table or text, and the first row and column of it in view.

    The position is where the reader went, which can be past the end after the content got
    shorter: a new run starts with a few lines, and the place is right again when it has more.
    `within` gives the position to show.
    """

    output: Output
    source: str  # of the cell, when the output was last there
    full: Full
    row: int = 0
    column: int = 0
    old: bool = False  # the notebook does not have the output now

    def size(self, rows: int) -> tuple[int, int]:
        """How many rows of the head and of the body a pane shows. The body gets half or more.

        While text above the table is in view, less of the head may be, and more of the body.
        """
        body = len(self.full.body)
        head = min(len(self.full.head), rows - min(body, max(1, rows // 2)))
        return head, min(body, rows - head)

    def within(self, columns: int, rows: int) -> "Sheet":
        last_row = len(self.full.body) - self.size(rows)[1]
        last_column = max(0, self.full.width - columns)
        return self._replace(
            row=min(max(0, self.row), last_row), column=min(max(0, self.column), last_column)
        )

    def scrolled(self, key: str, columns: int, rows: int) -> "Sheet":
        """The sheet after a key; the same one if the key does not scroll.

        Only the way it moves is brought within the content; the other place may be past the end.
        """
        shown = self.within(columns, rows)
        row, column = shown.row, shown.column
        page = max(1, self.size(rows)[1] - 1)
        match key:
            case "up" | "k":
                row -= 1
            case "down" | "j":
                row += 1
            case "wheelup":
                row -= _WHEEL_ROWS
            case "wheeldown":
                row += _WHEEL_ROWS
            case "pageup":
                row -= page
            case "pagedown":
                row += page
            case "g":
                row = 0
            case "G":
                row = len(self.full.body)
            case "left" | "h":
                column -= _SIDE_COLUMNS
            case "wheelleft":
                column -= _WHEEL_COLUMNS
            case "wheelright":
                column += _WHEEL_COLUMNS
            case "right" | "l":
                column += _SIDE_COLUMNS
            case _:
                return self
        moved = self._replace(row=row, column=column).within(columns, rows)
        if key in ("left", "right", "h", "l", "wheelleft", "wheelright"):
            return self._replace(column=moved.column)
        return self._replace(row=moved.row)

    def lines(self, columns: int, rows: int) -> list[Row]:
        """The rows in view. A head that is too tall loses its rule, then rows from the top.

        The head comes after the text above the table, and stays once that is scrolled away.
        """
        shown = self.within(columns, rows)
        head, body = self.size(rows)
        top = self.full.head
        if head < len(top):
            content = self.output.content
            if isinstance(content, Table) and content.head:
                top = top[:-1]  # the rule below the column names
            top = top[len(top) - head :]
        start, above, everything = shown.row, self.full.above, self.full.body
        after = max(start, above)
        view = [*everything[start:above], *top, *everything[after : after + body]]
        return [_part(row, shown.column, columns) for row in view[:rows]]

    def plots(self, columns: int, rows: int) -> list[tuple[bytes, int, Slice]]:
        """The images in view, as `Images.frame` takes them.

        A text whose file is gone keeps its layout, so its images may have to be made narrower.
        """
        images = [_narrowed(image, columns) for image in self.full.images if image.column < columns]
        return _in_view(images, self.within(columns, rows).row, rows)

    def external_at(self, row: int, columns: int, rows: int) -> External | None:
        """The picture to open elsewhere that is on this row of the pane."""
        row += self.within(columns, rows).row  # a text with pictures has no head
        return next((picture for place, picture in self.full.external if row in place), None)

    def place(self, columns: int, rows: int) -> list[str]:
        """What is in view, for the status line."""
        shown = self.within(columns, rows)
        total, width = self.full.count, self.full.width
        name = "rows" if isinstance(self.output.content, Table) else "lines"
        # Only rows of the table count, not the text above and below it.
        first = shown.row - self.full.above
        end = min(max(0, first + rows - self.size(rows)[0]), total)
        parts = [f"{name} {min(max(0, first) + 1, end)}–{end}/{total}"]
        if width > columns:
            parts.append(f"columns {shown.column + 1}–{shown.column + columns}/{width}")
        return ["old output", *parts] if self.old else parts


class Pane:
    """The state of a pane: its page, position, selection and opened output.

    `changed` is set when the pane must be drawn again; whoever draws it clears it.

    A subclass gives `_show` a page when its items change, and `_lay_out` makes the page again for
    another size. Every item has an id, which is the `cell_id` of its outputs.
    """

    # What the status line calls an item, the keys it lists, and its answer if `z` finds nothing.
    # A narrow pane shows only the first keys.
    _ITEM = "item"
    _PASTE_HINT = "Paste ignored"
    _HINTS = "z open  ↑↓ item  q quit  g/G ends"
    _NOTHING = "nothing to open in view"
    _NUMBERS_PLOTS = False  # whether the status line tells which plot of its item is zoomed
    needs_text_colour = False  # whether to ask the terminal for `text_colour`, which takes time

    def __init__(self, title: str) -> None:
        self.changed = True
        self.scroll = 0
        self._title = title  # for the status line
        self._selected = 0
        self._zoom: Zoom | None = None  # the opened output is a plot,
        self._sheet: Sheet | None = None  # or a table or text; never both
        self._pin: bytes | None = None  # a PNG to compare zoomed plots with, until the pane closes
        self._on_pin = False  # whether it is shown in place of the zoomed plot
        self._pin_notice = False  # whether the last key pinned it
        # The row where an opened text is that can change its layout, and what is there.
        self._spot: tuple[int, Spot | None] | None = None
        self._external: External | None = None  # to be opened elsewhere once it is drawn
        self._message = ""  # about the last key; the next key clears it
        self._notice = ""  # about zoshyt itself; the next key clears it too
        self._paste_notice = False
        self._went_to_end = False  # with G, and not up again since
        self._ids: list[str] = []
        self._page = Page([], [], [], [])
        # The item at the top of the view, which of its rows, and what is there.
        self._top: tuple[tuple[str, int], Spot | None] | None = None
        self._columns, self._lines, self.cell = 80, 24, None
        self.shade: str | None = None  # the background of code; set before the first resize
        self.text_colour = "#dddddd"  # also set before, if it is needed,
        self.background = "#000000"  # as is the terminal's own background

    @property
    def _pane_rows(self) -> int:
        return max(1, self._lines - 1)

    @property
    def opened(self) -> bool:
        """Whether an output fills the pane."""
        return self._zoom is not None or self._sheet is not None

    @property
    def selected(self) -> str | None:
        """The id of the selected item, if there are any."""
        return self._ids[self._selected] if self._ids else None

    def notify(self, text: str) -> None:
        """Show news about zoshyt itself until the next key."""
        self._notice, self.changed = text, True

    def paste_ignored(self) -> None:
        """Show that the paste did not act on the pane."""
        self._paste_notice, self.changed = True, True

    def tick(self, now: float) -> tuple[int, str] | None:
        """The start of the one line that moves by itself, as its number and text, if any.

        `now` is in seconds. The loop draws only this between two frames.
        """
        return None

    # For subclasses

    def poll(self) -> None:
        """Take in what changed; called about four times a second."""

    def publish(self) -> None:
        """Tell other processes what is selected; called before each frame."""

    def close(self) -> None:
        """End what runs in the background; the process must end after this."""

    def _lay_out(self) -> Page:
        """Return the page of the current items for the current size."""
        return self._page

    def _empty_page(
        self, folder: str, send: tuple[str, ...], receive: tuple[str, ...] | None, detail: str = ""
    ) -> Page:
        """Introduce an empty pane, with a shell pipeline when one can be shown."""
        command = _shell_lines(send, receive, self._columns) if receive else ""
        where = clean(folder).replace("\n", " ")
        rows: list[Row] = []
        for paragraph in (
            "Nothing here yet.",
            command,
            f"Run this in another terminal in {where}" if command else "",
            detail,
        ):
            if paragraph:
                rows.extend(wrap(Text.styled(paragraph, DIM), self._columns))
                rows.append([])
        return Page(rows[:-1], [], [], [])

    def _news(self) -> list[str]:
        """What the status line says after the place; empty texts are left out."""
        return [self._message]

    def _urgent(self) -> list[str]:
        """The news that take the place of everything else if the status line is too long."""
        return []

    def _clear_news(self) -> None:
        """Forget what a key or a click makes old."""
        self._paste_notice = self._pin_notice = False
        self._message = self._notice = ""

    def _click_number(self) -> None:
        """Handle a click on the number of the item that is now selected."""

    def _spot_in(self, item_id: str, row: int) -> Spot | None:
        """What is on this row of an item on the last page, if the subclass can tell."""
        return None

    def _row_in(self, item_id: str, spot: Spot) -> int | None:
        """The row of the item where that is now."""
        return None

    def _full(self, output: Output) -> Full:
        """Lay out a table or text to be opened."""
        return open_full(output.content)

    def _opened_spot(self, row: int) -> Spot | None:
        """What is on this row of the text that `_full` returned last, if it can have pictures."""
        return None

    def _opened_row(self, spot: Spot) -> int:
        """Where that is in the text that `_full` returned last."""
        return 0

    def _draw(self, key: Key) -> Found | None:
        """Return a picture for the image viewer, or None while it is drawn."""
        return None

    def _source(self, item_id: str) -> str:
        """What makes the outputs of an item; an opened one remembers it for `_may_return`."""
        return ""

    def _is_earlier(self, item_id: str) -> bool:
        """Whether the outputs of an item have a warning that a batch did not get to it."""
        return False

    def _may_return(self, sheet: Sheet) -> bool:
        """Whether an opened output that its item does not have now stays open, as an old one."""
        return False

    # Events

    def resize(self, columns: int, lines: int, cell: CellSize | None) -> None:
        """Lay out for this terminal size; the last line is the status line."""
        follow = self._at_bottom()
        self._columns, self._lines, self.cell = columns, lines, cell
        self._show(self._ids, self._lay_out(), follow=follow)
        self.changed = True

    def press(self, key: str) -> None:
        """Handle one key or wheel step, as named by `Keys`; unknown keys do nothing."""
        if self._zoom and key.startswith("wheel"):
            return
        if not self._sheet and key in ("wheelleft", "wheelright"):
            return
        before = self._state()
        self._clear_news()
        if self._zoom and key == "p":
            if not self._on_pin:
                self._pin = self._zoom.png
                self._pin_notice = True
        elif self._zoom and key == " " and self._pin:
            self._on_pin = not self._on_pin
        elif self._zoom:
            self._close_opened()  # any other key closes the zoomed plot
        elif self._sheet:
            if key in ("z", "esc", "q"):
                self._close_opened()
            else:
                self._sheet = self._sheet.scrolled(key, self._columns, self._pane_rows)
        else:
            self._act(key)
        self.changed |= self._state() != before

    def click(self, row: int, column: int) -> None:
        """Handle a left click on this terminal line and column."""
        before = self._state()
        if (
            self._sheet
            and row < self._lines - 1  # not the status line
            and (picture := self._sheet.external_at(row, self._columns, self._pane_rows))
        ):
            self._clear_news()
            self._external = picture
            self._show_external()
        elif self.opened:
            self._close_opened()
        elif (index := self._item_at(row)) is not None:
            self._clear_news()
            self._selected = index  # it is in view already, so the view does not move
            under = [
                output
                for output in self._page.outputs
                if self.scroll + row in output.rows and column in output.columns
            ]
            if under:
                self._open(under[-1])  # a picture comes after the text that it is in
            if column < self._number_width():
                self._click_number()
        self.changed |= self._state() != before

    def _state(self) -> tuple[object, ...]:
        """What a key can change; the pane is drawn again if it did."""
        news = self._message, self._notice, self._paste_notice, self._pin_notice
        pin = self._pin, self._on_pin
        return self.scroll, self._selected, self._zoom, self._sheet, pin, news

    def _act(self, key: str) -> None:
        """Handle a key while no output is open."""
        if not self._ids:
            return
        page = max(1, self._pane_rows - 1)
        if key in ("G", "g", "k", "up", "wheelup", "pageup"):
            self._went_to_end = key == "G"
        match key:
            case "j":
                self._select(self._selected + 1)
            case "k":
                self._select(self._selected - 1)
            case "up":
                self._move(-1)
            case "down":
                self._move(1)
            case "wheelup":
                self._scroll_to(self.scroll - _WHEEL_ROWS)
            case "wheeldown":
                self._scroll_to(self.scroll + _WHEEL_ROWS)
            case "pageup":
                self._scroll_to(self.scroll - page)
            case "pagedown":
                self._scroll_to(self.scroll + page)
            case "g":
                self._selected = 0
                self._scroll_to(0)
            case "G":
                self._selected = len(self._ids) - 1
                self._scroll_to(self._max_scroll())
            case "z":
                self._open_first()

    # Position

    def _max_scroll(self) -> int:
        return max(0, len(self._page.rows) - self._pane_rows)

    def _at_bottom(self) -> bool:
        return self.scroll >= self._max_scroll()

    def _stays_at_end(self) -> bool:
        """Whether to stay at the end when the same items get other heights.

        A page that fits is at its bottom too, but must not jump there when it grows, unless the
        user went there.
        """
        at_end = self._at_bottom() and self._selected == len(self._ids) - 1
        return at_end and (self._max_scroll() > 0 or self._went_to_end)

    def _extent(self, index: int) -> tuple[int, int]:
        """The first row of an item and the row after its last, without the blank row between."""
        starts = self._page.starts
        last = index == len(starts) - 1
        return starts[index], len(self._page.rows) if last else starts[index + 1] - 1

    def _item_at(self, line: int) -> int | None:
        """The item on this terminal line; None on a blank row between items or the status line."""
        row = self.scroll + line
        if not self._ids or line >= self._lines - 1:
            return None
        index = bisect_right(self._page.starts, row) - 1
        return index if row < self._extent(index)[1] else None

    def _number_width(self) -> int:
        """The width of the number column; 0 if the pane is too narrow to have one."""
        # With the column, the page's first row begins with a label such as "  1 ".
        first = self._page.rows[0] if self._page.rows else []
        label = first[0].text if first else ""
        return len(label) if len(label) > 3 and label.strip() == "1" else 0

    def _seen(self) -> tuple[int, int]:
        """The first and the last item in view; there must be items."""
        starts = self._page.starts
        first = bisect_right(starts, self.scroll) - 1
        last = bisect_right(starts, self.scroll + self._pane_rows - 1) - 1
        if first < last and self._extent(first)[1] <= self.scroll:
            first += 1  # only the blank row after it is in view
        return first, last

    def _in_reach(self) -> set[str]:
        """The selected item, and those within a screen of the view."""
        if not self._ids:
            return set()
        first, last = self.scroll - self._pane_rows, self.scroll + 2 * self._pane_rows
        extents = map(self._extent, range(len(self._ids)))
        near = {
            item_id
            for item_id, (start, end) in zip(self._ids, extents, strict=True)
            if start < last and end > first
        }
        return near | {self._ids[self._selected]}

    def _scroll_to(self, row: int) -> None:
        """Scroll, and move the selection to the nearest item in view."""
        self.scroll = min(max(0, row), self._max_scroll())
        if not self._ids:
            return
        first, last = self._seen()
        self._selected = min(max(self._selected, first), last)

    def _move(self, way: int) -> None:
        """Go to the next item, or the previous one, but first through all of a tall one."""
        start, end = self._extent(self._selected)
        is_tall = end - start > self._pane_rows
        end -= self._pane_rows  # where its last row is at the bottom
        if is_tall and way > 0 and self.scroll < end:
            self._scroll_to(min(self.scroll + _WHEEL_ROWS, end))
        elif is_tall and way < 0 and self.scroll > start:
            self._scroll_to(max(self.scroll - _WHEEL_ROWS, start))
        elif not 0 <= self._selected + way < len(self._ids):
            if not is_tall:
                self._select(self._selected)  # show all of the first or last one
        else:
            self._select(self._selected + way)
            start, end = self._extent(self._selected)
            if way < 0 and end - start > self._pane_rows:
                self._scroll_to(end - self._pane_rows)  # from below, a tall one starts at its end

    def _select(self, index: int) -> None:
        if not 0 <= index < len(self._ids):
            return
        self._selected = index
        start, end = self._extent(index)
        if start < self.scroll or end - start > self._pane_rows:
            self._scroll_to(start)
        else:
            self._scroll_to(max(self.scroll, end - self._pane_rows))

    # Layout

    def _show(
        self, ids: list[str], page: Page, *, follow: bool, moved: Collection[str] = ()
    ) -> None:
        """Take a new page, then go to the bottom or keep the same content in place.

        While an output is open, its item stays selected, and the page behind it does not follow
        and may be scrolled past its end: closing puts that right.

        Items in `moved` have another place among the others now. The view goes along with one only
        if nothing else is in view.
        """
        opened = self.opened
        follow = follow and bool(ids) and not opened
        old, old_ids = self._page, self._ids
        chosen = old_ids[self._selected] if old_ids else None
        on_last = self._selected >= len(old_ids) - 1
        self._ids, self._page = ids, page
        if follow and on_last:
            self._selected = max(0, len(self._ids) - 1)
        elif chosen in self._ids:
            self._selected = self._ids.index(chosen)
        else:
            self._selected = min(self._selected, max(0, len(self._ids) - 1))
        place = self._max_scroll() if follow else self._same_place(old, old_ids, moved)
        if not opened:
            self._scroll_to(place)
            return
        self.scroll = max(0, place)
        self._zoom = self._zoom and self._find_zoomed(self._zoom)
        self._sheet = self._sheet and self._find_opened(self._sheet)
        if not self.opened:
            self._close_opened()

    def _same_place(self, old: Page, old_ids: list[str], moved: Collection[str]) -> int:
        """Return the scroll position that keeps the content of page `old` where it was."""
        if not old_ids or not self._ids:
            return 0
        new_starts = dict(zip(self._ids, self._page.starts, strict=True))
        top = bisect_right(old.starts, self.scroll) - 1
        if moved:
            end = bisect_right(old.starts, self.scroll + self._pane_rows - 1)
            if any(i in new_starts and i not in moved for i in old_ids[top:end]):
                new_starts = {i: row for i, row in new_starts.items() if i not in moved}
        offset = self.scroll - old.starts[top]
        start = new_starts.get(old_ids[top])
        # The first row in view stays if its item is the same down to that row.
        if start is not None and _same_rows(old, old.starts[top], self._page, start, offset):
            return start + offset
        # Or the rows below it, such as a long output, if only what is above the view changed.
        if start is not None:
            old_last = top == len(old_ids) - 1
            old_end = len(old.rows) if old_last else old.starts[top + 1] - 1
            end = self._extent(self._ids.index(old_ids[top]))[1]
            below = old.rows[self.scroll : old_end]
            if (
                below
                and len(below) < end - start
                and self._page.rows[end - len(below) : end] == below
            ):
                return end - len(below)
            if self.scroll < old_end:
                row = self._find_row(old_ids[top], offset)
                if row is not None:
                    return min(start + row, end - 1)
        # Otherwise keep the first item that starts in view.
        for item_id, row in zip(old_ids[top + 1 :], old.starts[top + 1 :], strict=True):
            if row >= self.scroll + self._pane_rows:
                break
            if item_id in new_starts:
                return new_starts[item_id] - (row - self.scroll)
        if start is None:
            return self.scroll
        return min(start + offset, self._extent(self._ids.index(old_ids[top]))[1] - 1)

    def _note_top(self) -> None:
        """Remember what is at the top of the view; to be called before the page changes."""
        if not self._ids:
            return
        index = bisect_right(self._page.starts, self.scroll) - 1
        at = self._ids[index], self.scroll - self._page.starts[index]
        if self._top is None or self._top[0] != at:
            self._top = at, self._spot_in(*at)

    def _find_row(self, item_id: str, row: int) -> int | None:
        """Where the content of this row of an item is now, if it was noted and can be found."""
        if self._top is None or self._top[0] != (item_id, row) or self._top[1] is None:
            return None
        spot = self._top[1]
        found = self._row_in(item_id, spot)
        if found is not None:  # used again until the reader moves, or every resize adds an error
            self._top = (item_id, found), spot
        return found

    # Plots and opened outputs

    def _item_plots(self, index: int) -> list[Plot]:
        start, end = self._extent(index)
        return [plot for plot in self._page.plots if start <= plot.row < end]

    def _open_first(self) -> None:
        """Open the selected item's first output in view, or the first one in view of any item.

        Without either, open the selected item's first output, wherever it is.
        """
        end = self.scroll + self._pane_rows
        outputs = [output for output in self._page.outputs if output.openable]
        seen = [o for o in outputs if o.rows.start < end and o.rows.stop > self.scroll]
        chosen = self._ids[self._selected]
        own_seen, own = ([o for o in found if o.cell_id == chosen] for found in (seen, outputs))
        if found := own_seen or seen or own:
            self._open(found[0])
            return
        self._message = self._NOTHING
        if self.cell is None:
            self._message = "nothing to open, no images here"

    def _close_opened(self) -> None:
        """Go back to the page, with the same item selected and in view."""
        self._zoom = self._sheet = None
        self._on_pin = False
        index = self._selected
        self._scroll_to(self.scroll)
        if index != self._selected:
            self._select(index)

    def _open(self, output: Output) -> None:
        """Fill the pane with this output, if it can be opened, and select its item."""
        if not output.openable or output.cell_id not in self._ids:
            return
        index = self._ids.index(output.cell_id)
        if isinstance(output.content, bytes):
            rows = [plot.row for plot in self._item_plots(index)]
            if output.rows.start not in rows:
                return
            self._selected = index
            number = rows.index(output.rows.start)
            self._zoom = Zoom(output.cell_id, output.content, number, len(rows))
        elif isinstance(output.content, External):
            self._selected = index
            self._external = output.content
            self._show_external()
        else:
            self._selected = index
            self._spot = None
            source = self._source(output.cell_id)
            self._sheet = Sheet(output, source, self._full(output))

    def _show_external(self) -> None:
        """Open the picture that waits for it, if it is ready; to be called by `poll` too."""
        if self._external is None:
            return
        found = self._external.what
        if not isinstance(found, bytes):
            found = self._draw(found)
        if found is None:
            message = "drawing…"
        else:
            self._external = None
            if isinstance(found, PictureError):
                message = found.reason
            else:
                message = external.show(found if isinstance(found, bytes) else found.png)
        self.changed |= message != self._message
        self._message = message

    def _find_zoomed(self, zoom: Zoom) -> Zoom | None:
        """Find the zoomed plot after a change, or the one that took its place."""
        if zoom.cell_id not in self._ids:
            return None
        pngs = [plot.png for plot in self._item_plots(self._ids.index(zoom.cell_id))]
        same = [number for number, png in enumerate(pngs) if png == zoom.png]
        if same:
            number = min(same, key=lambda n: abs(n - zoom.number))
        elif len(pngs) == zoom.count:
            number = zoom.number
        else:
            return None  # any choice would be a guess
        return Zoom(zoom.cell_id, pngs[number], number, len(pngs))

    def _find_opened(self, sheet: Sheet) -> Sheet | None:
        """Find the opened table or text after a change, or the one that took its place."""
        old = sheet.output
        if old.cell_id not in self._ids:
            return None
        source = self._source(old.cell_id)
        outputs = [output for output in self._page.outputs if output.cell_id == old.cell_id]
        if same := [output for output in outputs if output.content == old.content]:
            output = min(same, key=lambda o: abs(o.number - old.number))
            return sheet._replace(output=output, source=source, old=False)
        for output in outputs:
            if output.number == old.number and not isinstance(output.content, bytes):
                if type(output.content) is not type(old.content):
                    return None
                full = self._full(output)
                return sheet._replace(output=output, source=source, full=full, old=False)
        return sheet._replace(old=True) if self._may_return(sheet) else None

    def _find_text(self, sheet: Sheet) -> Sheet | None:
        """Do the same for a text with pictures, laid out again, at the same place in it."""
        if self._spot is None or self._spot[0] != sheet.row:
            last = max(0, len(sheet.full.body) - 1)
            self._spot = sheet.row, self._opened_spot(min(max(0, sheet.row), last))
        spot = self._spot[1]
        found = Pane._find_opened(self, sheet)
        if found is None or found.old:
            return found
        full = self._full(found.output)  # it may have other pictures or another width
        row = self._opened_row(spot) if spot else found.row
        self._spot = row, spot  # used again until the reader moves, or every resize adds an error
        return found._replace(full=full, row=row)

    # What to draw

    def lines(self) -> list[str]:
        """The text of every terminal line, the status line last. Lines are not padded."""
        rows: list[Row] = []
        if self._sheet:
            rows = self._sheet.lines(self._columns, self._pane_rows)
        elif not self._zoom:
            rows = self._page.rows[self.scroll : self.scroll + self._pane_rows]
            if self._ids:
                rows = self._mark(rows)
        rows = rows[: self._lines - 1]
        rows += [[] for _ in range(self._lines - 1 - len(rows))]
        return [to_ansi(row) for row in [*rows, self._status()]]

    def plots(self) -> list[tuple[bytes, int, Slice]]:
        """The plots in view, as `Images.frame` takes them."""
        if self._lines < 2:
            return []  # the status line has the only row
        if self._sheet:
            return self._sheet.plots(self._columns, self._pane_rows)
        if self._zoom and self.cell is not None:
            png = self._pin if self._on_pin and self._pin else self._zoom.png
            pixels, rows = png_size(png), self._pane_rows
            size = fit_image(pixels, self._columns, rows, self.cell, max_height=1.0)
            part = visible_slice(pixels, size, 0, rows)
            return [(png, (self._columns - size.columns) // 2, part)] if part else []
        return _in_view(self._page.plots, self.scroll, self._pane_rows)

    def pngs(self) -> list[bytes]:
        """Every plot on the page and in the opened output, in view or not, and the pinned one."""
        images = self._sheet.full.images if self._sheet else ()
        zoomed = [self._zoom.png] if self._zoom else []
        pinned = [self._pin] if self._pin else []
        return [*(plot.png for plot in (*self._page.plots, *images)), *zoomed, *pinned]

    def _mark(self, rows: list[Row]) -> list[Row]:
        """Draw a bar beside the selected item; `rows` are the ones in view."""
        start, end = self._extent(self._selected)
        numbered = self._number_width() > 0
        marked = list(rows)
        for i in range(max(0, start - self.scroll), min(len(rows), end - self.scroll)):
            row = rows[i]
            if numbered:
                marked[i] = [Segment(row[0].text[:-1] + "▌", _SELECTED), *row[1:]]
            elif i == start - self.scroll:
                marked[i] = [Segment(s.text, (s.style or Style()) + _REVERSE) for s in row]
        return marked

    def _status(self) -> Row:
        name = Text(_printable(self._title))
        name.truncate(max(1, self._columns // 2), overflow="ellipsis")
        number = self._selected + 1 if self._ids else 0
        place, hints = [name.plain, f"{self._ITEM} {number}/{len(self._ids)}"], self._HINTS
        if not self._ids:
            place = ["q quit", *place]
            hints = hints.replace("  q quit", "")
        side = ""  # of the comparison with the pinned plot; always first
        if self._sheet:
            # How to leave comes first, and no file name: a pane beside an agent is narrow.
            is_earlier = not self._sheet.old and self._is_earlier(self._sheet.output.cell_id)
            earlier = _EARLIER if is_earlier else ""
            view = self._sheet.place(self._columns, self._pane_rows)
            place = [_SHEET_CLOSE, earlier, place[1], *view]
            hints = _SHEET_HINTS
        elif self._zoom:
            what = earlier = ""
            if self._on_pin:
                side = "pinned"  # and nothing about the live plot
            elif self._zoom.old:
                what = "old plot"
            else:
                if self._NUMBERS_PLOTS:
                    what = f"plot {self._zoom.number + 1} of {self._zoom.count}"
                if self._is_earlier(self._zoom.cell_id):
                    earlier = _EARLIER
            if self._pin:
                side = side or "current"
                done = "plot pinned" if self._pin_notice else ""
                place, hints = [done, earlier, what, _COMPARE_KEYS, *place], ""
            else:
                place, hints = [_PLOT_CLOSE, earlier, what, *place], _PLOT_HINTS
        status = [*place, *self._news(), self._notice]
        urgent = self._urgent()
        paste = self._PASTE_HINT if self._paste_notice else ""
        text = _joined([side, *status, paste] if urgent else [side, paste, *status])
        if urgent and text.cell_len > self._columns:
            close = place[:1] if self.opened and not paste and not side else []
            text = _joined([side, *close, *urgent, paste])
        if hints:
            text.append(f" · {hints}")
        text.truncate(self._columns, overflow="ellipsis", pad=True)
        return [Segment(text.plain, _REVERSE)]


def _shell_lines(send: tuple[str, ...], receive: tuple[str, ...], columns: int) -> str:
    """Break a pipeline into copyable POSIX shell lines."""
    width = max(8, columns - 2)  # space for a continuation, even next to an apostrophe
    words = [*(_shell_word(arg, width) for arg in send), ["|"]]
    words.extend(_shell_word(arg, width) for arg in receive)
    lines: list[str] = []
    line = ""
    for first, *rest in words:
        joined = f"{line} {first}" if line else first
        if line and cell_len(joined) > width:
            lines.append(line if line.endswith(" |") else line + " \\")
            line = first
        else:
            line = joined
        if rest:
            # Line continuations without spaces concatenate parts of the same word.
            lines.extend(part + "\\" for part in [line, *rest[:-1]])
            line = rest[-1]
    return "\n".join([*lines, line])


def _shell_word(word: str, width: int) -> list[str]:
    quoted = shlex.quote(word)
    if cell_len(quoted) <= width:
        return [quoted]
    parts = []
    chunk = ""
    for char in word:
        if chunk and cell_len(shlex.quote(chunk + char)) > width:
            parts.append(shlex.quote(chunk))
            chunk = char
        else:
            chunk += char
    return [*parts, shlex.quote(chunk)]


def _narrowed(plot: Plot, columns: int) -> Plot:
    """The plot, made smaller if it is wider than a pane of so many columns."""
    size, room = plot.size, columns - plot.column
    if size.columns <= room:
        return plot
    return plot._replace(size=Size(room, max(1, round(size.rows * room / size.columns))))


def _in_view(plots: Sequence[Plot], scroll: int, rows: int) -> list[tuple[bytes, int, Slice]]:
    """The plots in a view of this many rows, whose first row is `scroll`."""
    parts = (
        (plot, visible_slice(png_size(plot.png), plot.size, plot.row - scroll, rows))
        for plot in plots
    )
    return [(plot.png, plot.column, part) for plot, part in parts if part]


def _joined(parts: list[str]) -> Text:
    """The parts of the status line that are not empty."""
    return Text(" " + " · ".join(_printable(part) for part in parts if part))


def _same_rows(old: Page, old_start: int, new: Page, start: int, offset: int) -> bool:
    """Whether an item looks the same from its first row down to row `offset`."""
    if offset == 0:
        return True
    before = old.rows[old_start : old_start + offset + 1]
    after = new.rows[start : start + offset + 1]
    # The first row holds the number, which changes when the item moves.
    return before[1:] == after[1:] and before[0][1:] == after[0][1:]


def _part(row: Row, column: int, columns: int) -> Row:
    """What a row shows from `column` on. Half of a wide character at an edge becomes a space."""
    shown = []
    at = 0  # the column of the row where the segment starts
    for text, style, _ in row:
        start, at = at - column, at + cell_len(text)
        if at <= column or start >= columns:
            continue
        # `Segment.split_cells` would also cut joined emoji apart, which changes their width.
        if start < 0:
            _, text = split_text(text, -start)
        room = columns - max(0, start)
        if cell_len(text) > room:
            text, _ = split_text(text, room)
        shown.append(Segment(text, style))
    return shown


def _printable(text: str) -> str:
    """Replace control codes, line breaks and text direction overrides."""
    return "".join(c if c.isprintable() else "\ufffd" for c in text)
