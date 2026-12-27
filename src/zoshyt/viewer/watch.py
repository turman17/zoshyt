"""The pane of `zoshyt watch`: the feed of a project, newest card at the bottom.

`FeedView` never waits: files are found and pictures are drawn in the background, and the feed
arrives through its file, also from other panes and `zoshyt post`.
"""

import sys
from collections.abc import Collection
from functools import partial
from pathlib import Path

from rich.text import Text

from zoshyt import feed, files
from zoshyt.feed import Card, FeedError, Stamp
from zoshyt.files import Watcher
from zoshyt.pictures import Pictures
from zoshyt.selection import Publisher
from zoshyt.viewer.app import open_pane
from zoshyt.viewer.cards import Cards, has_failed
from zoshyt.viewer.layout import CellSize
from zoshyt.viewer.pane import Pane, Sheet, Zoom
from zoshyt.viewer.render import DIM, Full, Output, Page, clean, wrap
from zoshyt.viewer.texts import Found, Key, Spot, ask

# How many of the newest cards get their pictures before it is known what is in view.
_FIRST_CARDS = 3
# Where a failed run is opened: at the end of its output, however long that turns out to be.
_LAST_ROW = sys.maxsize
_EMPTY = (
    "Nothing here yet.",
    "Images, diagrams and Markdown files appear when they are created or changed in this folder: "
    "{folder}",
    "The agent, or you, can add notes and files with `zoshyt post`.",
)


class FeedView(Pane):
    """A pane with the cards of a feed."""

    _ITEM = "card"
    _HINTS = "z open  j/k card  q quit  ↑↓ scroll  g/G ends"
    needs_text_colour = True

    def __init__(self, folder: Path) -> None:
        self._folder = folder.resolve()
        super().__init__(self._folder.name or str(self._folder))
        self._root = feed.project_root(self._folder)
        self._path = feed.feed_path(self._root)
        self._feed: list[Card] = []
        self._stamp: Stamp | None = None
        self._loaded = False  # whether the feed is as it was at `_stamp`
        self._problem = ""  # with the feed
        self._shown_problems: list[str] = []
        self._near: set[str] = set()  # the cards that have their pictures
        # Whether pictures made a feed grow that had fitted, and the reader did not move since.
        self._has_grown = False
        self._publisher: Publisher | None = None
        self._pictures = Pictures()
        self._cards = Cards(self._root, self._pictures)
        self._watcher = Watcher(self._folder)
        self._watcher.start()

    def close(self) -> None:
        if self._publisher:
            self._publisher.close()
        self._cards.close()
        self._pictures.close()
        self._watcher.close()

    def publish(self) -> None:
        """Tell other processes which card is selected."""
        if self._publisher is None:
            self._publisher = Publisher(self._path)
        self._publisher.set(self.selected)

    # Events

    def poll(self) -> None:
        """Take in a changed feed, and texts and pictures that are ready."""
        if self._reload():
            self._update(is_new=True)
        elif self._cards.poll():
            self._update()
        self._show_external()
        if (problems := self._problems()) != self._shown_problems:
            self._shown_problems = problems
            self.changed = True

    def resize(self, columns: int, lines: int, cell: CellSize | None) -> None:
        super().resize(columns, lines, cell)
        self._load_near()

    def press(self, key: str) -> None:
        before = self.scroll
        super().press(key)
        if self.scroll != before:
            self._has_grown = False
        self._load_near()

    def click(self, row: int, column: int) -> None:
        super().click(row, column)
        self._load_near()

    def _reload(self) -> bool:
        """Read the feed if it changed; on an error keep the last good one."""
        stamp = files.stamp(self._path)
        if self._loaded and stamp == self._stamp:
            return False
        try:
            cards = feed.load(self._root)
        except FeedError as e:
            self._loaded = False  # try again at the next poll
            self._problem = str(e)
            return False
        self._loaded, self._stamp, self._problem = True, stamp, ""
        self._feed = cards
        return True

    # Layout

    def _at_bottom(self) -> bool:
        """Whether to follow new cards: not if the reader scrolled up or selected an older one."""
        return super()._at_bottom() and self._selected >= len(self._ids) - 1

    def _update(self, *, is_new: bool = False) -> None:
        """Show the feed as it is now, at the same place or at its end.

        A feed that `is_new` is also followed after pictures made it grow; see `_show_last`.
        """
        ids = [card.id for card in self._feed]
        follow = self._at_bottom() or (is_new and self._is_growing())
        self._near = self._in_reach()
        if follow:
            self._near.update(ids[-_FIRST_CARDS:])
        only_drawn = self._cards.only_drawn and follow and not self._stays_at_end()
        if not is_new and (self._is_growing() or only_drawn):
            self._show_last()
        else:
            self._has_grown = False
            self._take(ids, follow=follow, moved=_moved(self._ids, ids))
        self._load_near()

    def _is_growing(self) -> bool:
        """Whether the reader is still where `_show_last` went, at the last card."""
        is_last = self._selected == len(self._ids) - 1
        return self._has_grown and is_last and not self._went_to_end

    def _show_last(self) -> None:
        """Lay out a feed that fitted until its pictures came, and scroll down to its last card.

        Not past the start of that card: the reader may be there, and has not asked for the end.
        """
        self._take(self._ids, follow=False)
        self._has_grown = True
        if self._ids and not self.opened:
            self.scroll = max(self.scroll, min(self._max_scroll(), self._page.starts[-1]))

    def _load_near(self) -> None:
        """Get the pictures of the cards that came near the view, and let go of others."""
        near = self._in_reach()
        if near != self._near:
            self._near = near
            follow = self._stays_at_end()
            if self._is_growing() or (self._at_bottom() and not follow):
                self._show_last()
            else:
                self._take(self._ids, follow=follow)

    def _take(self, ids: list[str], *, follow: bool, moved: Collection[str] = ()) -> None:
        chosen = self.selected
        self._show(ids, self._lay_out(), follow=follow, moved=moved)
        if not follow and chosen in ids:
            self._selected = ids.index(chosen)  # also if it is out of view now
        self.changed = True

    def _lay_out(self) -> Page:
        self._note_top()
        page = self._cards.page(  # also without cards, to let go of the last ones
            self._feed,
            self._columns,
            self._pane_rows,
            self.cell,
            self.text_colour,
            self._near,
            background=self.background,
        )
        return page if self._feed else self._empty_page()

    def _spot_in(self, item_id: str, row: int) -> Spot | None:
        return self._cards.spot_in(item_id, row)

    def _row_in(self, item_id: str, spot: Spot) -> int | None:
        return self._cards.row_in(item_id, spot)

    def _empty_page(self) -> Page:
        if not self._loaded:
            return Page([], [], [], [])
        rows = []
        for text in _EMPTY:
            text = clean(text.format(folder=self._folder)).replace("\n", " ")
            rows += [*wrap(Text.styled(text, DIM), max(1, self._columns)), []]
        return Page(rows[:-1], [], [], [])

    # Opened cards

    def _draw(self, key: Key) -> Found | None:
        return ask(self._pictures, key)

    def _open(self, output: Output) -> None:
        super()._open(output)
        card = next((card for card in self._feed if card.id == output.cell_id), None)
        if self._sheet and card and card.run and has_failed(card.run):
            self._sheet = self._at_rest(self._sheet._replace(row=_LAST_ROW))

    def _close_opened(self) -> None:
        super()._close_opened()
        self._cards.close_output()

    def _at_rest(self, sheet: Sheet) -> Sheet:
        """Once an output is there, its end is a row like any other: the next run keeps it."""
        if sheet.row != _LAST_ROW or self._cards.is_reading:
            return sheet
        return sheet._replace(row=sheet.within(self._columns, self._pane_rows).row)

    def _full(self, output: Output) -> Full:
        return self._cards.full(output)

    def _opened_spot(self, row: int) -> Spot | None:
        return self._cards.spot(row)

    def _opened_row(self, spot: Spot) -> int:
        return self._cards.row_of(spot)

    def _may_return(self, sheet: Sheet) -> bool:
        """Keep a document open while its file is missing: it may be about to be replaced."""
        return True

    def _find_opened(self, sheet: Sheet) -> Sheet | None:
        found = self._find_text(sheet)
        return found if found is None or found.old else self._at_rest(found)

    def _find_zoomed(self, zoom: Zoom) -> Zoom | None:
        """Keep the last picture until the new version of it is drawn."""
        found = super()._find_zoomed(zoom)
        return found or (zoom if zoom.cell_id in self._ids else None)

    def pngs(self) -> list[bytes]:
        return [*super().pngs(), *([self._zoom.png] if self._zoom else [])]

    # The status line

    def _problems(self) -> list[str]:
        problems = [self._problem, self._watcher.problem, self._cards.problem]
        return [_short(problem, self._path, self._folder) for problem in problems if problem]

    def _news(self) -> list[str]:
        return [*super()._news(), *self._shown_problems]

    def _urgent(self) -> list[str]:
        return self._shown_problems


def _short(problem: str, path: Path, folder: Path) -> str:
    """A message without the paths that the pane is about anyway: the status line is narrow."""
    return problem.removeprefix(f"{path}: ").removeprefix(f"{folder}: ")


def _moved(old: list[str], new: list[str]) -> set[str]:
    """The cards that went to the end, past others that were below them."""
    places = {card_id: place for place, card_id in enumerate(old)}
    moved = set()
    last = -1
    for card_id in new:
        if (place := places.get(card_id)) is None:
            continue
        if place < last:
            moved.add(card_id)
        last = max(last, place)
    return moved


def open(folder: Path) -> int:
    """Show the feed of the folder's project until the user quits. Return the exit code."""
    return open_pane(partial(FeedView, folder), "watch")
