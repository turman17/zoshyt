"""The pane of `zoshyt watch`: the feed of a project, newest card at the bottom.

`FeedView` never waits: files are found and pictures are drawn in the background, and the feed
arrives through its file, also from other panes and `zoshyt post`.
"""

from bisect import bisect_right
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
from zoshyt.viewer.cards import Cards, Spot
from zoshyt.viewer.layout import CellSize
from zoshyt.viewer.pane import Pane, Sheet, Zoom
from zoshyt.viewer.render import DIM, Full, Output, Page, clean, wrap

# How many of the newest cards get their pictures before it is known what is in view.
_FIRST_CARDS = 3
_EMPTY = (
    "Nothing here yet.",
    "Images and Markdown files appear when they are created or changed in this folder: {folder}",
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
        # The row where an opened document is, and what is there.
        self._spot: tuple[int, Spot | None] | None = None
        # The card at the top of the view, which of its rows, and what is there.
        self._top: tuple[tuple[str, int], Spot | None] | None = None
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
        if self._reload() or self._cards.poll():
            self._update()
        if (problems := self._problems()) != self._shown_problems:
            self._shown_problems = problems
            self.changed = True

    def resize(self, columns: int, lines: int, cell: CellSize | None) -> None:
        super().resize(columns, lines, cell)
        self._load_near()

    def press(self, key: str) -> None:
        super().press(key)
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

    def _update(self) -> None:
        """Show the feed as it is now, at the same place or at its end."""
        ids = [card.id for card in self._feed]
        follow = self._at_bottom()
        self._near = self._in_reach()
        if follow:
            self._near.update(ids[-_FIRST_CARDS:])
        self._take(ids, follow=follow, moved=_moved(self._ids, ids))
        self._load_near()

    def _load_near(self) -> None:
        """Get the pictures of the cards that came near the view, and let go of others."""
        near = self._in_reach()
        if near != self._near:
            self._near = near
            self._take(self._ids, follow=self._at_bottom())

    def _take(self, ids: list[str], *, follow: bool, moved: Collection[str] = ()) -> None:
        chosen = self.selected
        self._show(ids, self._lay_out(), follow=follow, moved=moved)
        if not follow and chosen in ids:
            self._selected = ids.index(chosen)  # also if it is out of view now
        self.changed = True

    def _in_reach(self) -> set[str]:
        """The selected card, and those within a screen of the view."""
        if not self._ids:
            return set()
        first, last = self.scroll - self._pane_rows, self.scroll + 2 * self._pane_rows
        extents = map(self._extent, range(len(self._ids)))
        near = {
            card_id
            for card_id, (start, end) in zip(self._ids, extents, strict=True)
            if start < last and end > first
        }
        return near | {self._ids[self._selected]}

    def _lay_out(self) -> Page:
        self._note_top()
        page = self._cards.page(  # also without cards, to let go of the last ones
            self._feed, self._columns, self._pane_rows, self.cell, self.text_colour, self._near
        )
        return page if self._feed else self._empty_page()

    def _note_top(self) -> None:
        """Remember what is at the top of the view, before the page changes."""
        if not self._ids:
            return
        index = bisect_right(self._page.starts, self.scroll) - 1
        at = self._ids[index], self.scroll - self._page.starts[index]
        if self._top is None or self._top[0] != at:
            self._top = at, self._cards.spot_in(*at)

    def _find_row(self, item_id: str, row: int) -> int | None:
        if self._top is None or self._top[0] != (item_id, row) or self._top[1] is None:
            return None
        spot = self._top[1]
        found = self._cards.row_in(item_id, spot)
        if found is not None:  # used again until the reader moves, as in an opened document
            self._top = (item_id, found), spot
        return found

    def _empty_page(self) -> Page:
        if not self._loaded:
            return Page([], [], [], [])
        rows = []
        for text in _EMPTY:
            text = clean(text.format(folder=self._folder)).replace("\n", " ")
            rows += [*wrap(Text.styled(text, DIM), max(1, self._columns)), []]
        return Page(rows[:-1], [], [], [])

    # Opened cards

    def _open(self, output: Output) -> None:
        self._spot = None
        super()._open(output)

    def _full(self, output: Output) -> Full:
        return self._cards.full(output)

    def _may_return(self, sheet: Sheet) -> bool:
        """Keep a document open while its file is missing: it may be about to be replaced."""
        return True

    def _find_opened(self, sheet: Sheet) -> Sheet | None:
        if self._spot is None or self._spot[0] != sheet.row:
            last = max(0, len(sheet.full.body) - 1)
            self._spot = sheet.row, self._cards.spot(min(max(0, sheet.row), last))
        spot = self._spot[1]
        found = super()._find_opened(sheet)
        if found is None or found.old:
            return found
        full = self._cards.full(found.output)  # it may have other pictures or another width
        row = self._cards.row_of(spot) if spot else found.row
        self._spot = row, spot  # used again until the reader moves, or every resize adds an error
        return found._replace(full=full, row=row)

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
