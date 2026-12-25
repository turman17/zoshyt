"""Where plots go: pure size and crop rules, with no terminal access.

Rows and columns are terminal cells counted from 0; image sizes are pixels.
"""

from typing import NamedTuple

MAX_PLOT_HEIGHT = 0.6


class CellSize(NamedTuple):
    """One terminal cell, in pixels."""

    width: int
    height: int


class ImageSize(NamedTuple):
    """A whole image, in pixels."""

    width: int
    height: int


class Size(NamedTuple):
    """The cells a whole image takes up."""

    columns: int
    rows: int


class Slice(NamedTuple):
    """The visible part of an image: a pane area and the full-width pixel band to draw there."""

    row: int
    columns: int
    rows: int
    y: int
    width: int
    height: int


def fit_image(
    image: ImageSize,
    column_width: int,
    pane_rows: int,
    cell: CellSize,
    *,
    max_height: float | None = MAX_PLOT_HEIGHT,
    enlarge_to: int | None = None,
) -> Size:
    """Fill the column width; if that is taller than `max_height` of the pane, narrow the plot.

    With `enlarge_to`, an image is not enlarged beyond that many columns; one that is wider by
    itself keeps its own size, if there is room. Without a `max_height`, it can be higher than the
    pane. Proportions are kept to the nearest whole cell.
    """
    if enlarge_to is not None:
        own = round(image.width / cell.width)
        column_width = min(column_width, max(1, own, enlarge_to))
    rows = round(column_width * cell.width * image.height / image.width / cell.height)
    max_rows = rows if max_height is None else max(1, int(pane_rows * max_height))
    if rows <= max_rows:
        return Size(column_width, max(1, rows))
    columns = round(max_rows * cell.height * image.width / image.height / cell.width)
    return Size(min(column_width, max(1, columns)), max_rows)


def visible_slice(image: ImageSize, size: Size, top: int, pane_rows: int) -> Slice | None:
    """Return the part of the image inside the pane, or None if it is scrolled out of view.

    `top` is the pane row of the image's first row; it is negative above the pane.
    """
    first = max(0, -top)
    last = min(size.rows, pane_rows - top)
    if first >= last:
        return None
    # Round outwards, so that even an image with fewer pixels than rows keeps one pixel.
    y = first * image.height // size.rows
    end = -(-last * image.height // size.rows)
    return Slice(top + first, size.columns, last - first, y, image.width, end - y)
