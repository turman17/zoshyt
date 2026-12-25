import pytest

from zoshyt.viewer.layout import CellSize, ImageSize, Size, Slice, fit_image, visible_slice

CELL = CellSize(width=10, height=20)


def test_wide_plot_fills_the_column_and_keeps_proportions() -> None:
    # 80 columns are 800 px wide, so the plot is 400 px high: 20 rows.
    assert fit_image(ImageSize(1000, 500), 80, 50, CELL) == Size(columns=80, rows=20)


def test_small_plot_is_enlarged_to_the_column() -> None:
    assert fit_image(ImageSize(100, 50), 80, 50, CELL) == Size(columns=80, rows=20)


def test_tall_plot_is_capped_at_60_percent_of_the_pane_and_gets_narrower() -> None:
    # 60% of 50 rows is 30 rows, 600 px; half as wide is 300 px: 30 columns.
    assert fit_image(ImageSize(500, 1000), 80, 50, CELL) == Size(columns=30, rows=30)


def test_height_cap_rounds_down() -> None:
    assert fit_image(ImageSize(500, 1000), 80, 24, CELL).rows == 14


def test_height_cap_can_be_raised_for_zoom() -> None:
    size = fit_image(ImageSize(500, 1000), 80, 50, CELL, max_height=1.0)
    assert size == Size(columns=50, rows=50)


@pytest.mark.parametrize(
    ("image", "size"),
    [
        (ImageSize(100, 50), Size(columns=30, rows=8)),  # 10 columns wide, enlarged to 30
        (ImageSize(400, 200), Size(columns=40, rows=10)),  # wider than 30 already: its own size
        (ImageSize(1000, 500), Size(columns=80, rows=20)),  # wider than the pane
        (ImageSize(100, 1000), Size(columns=6, rows=30)),  # the height limit comes first
    ],
)
def test_an_image_is_enlarged_only_up_to_a_number_of_columns(image: ImageSize, size: Size) -> None:
    assert fit_image(image, 80, 50, CELL, enlarge_to=30) == size


def test_an_image_can_keep_its_own_size() -> None:
    assert fit_image(ImageSize(100, 50), 80, 50, CELL, enlarge_to=0) == Size(columns=10, rows=2)
    assert fit_image(ImageSize(1, 1), 80, 50, CELL, enlarge_to=0) == Size(columns=1, rows=1)
    assert fit_image(ImageSize(100, 50), 5, 50, CELL, enlarge_to=30).columns == 5


def test_an_image_can_be_higher_than_the_pane() -> None:
    size = fit_image(ImageSize(300, 3000), 80, 50, CELL, max_height=None, enlarge_to=0)
    assert size == Size(columns=30, rows=150)
    assert fit_image(ImageSize(5000, 1), 80, 50, CELL, max_height=None).rows == 1


@pytest.mark.parametrize("image", [ImageSize(5000, 1), ImageSize(1, 5000)])
@pytest.mark.parametrize(("column_width", "pane_rows"), [(1, 1), (3, 2), (80, 50)])
def test_size_is_at_least_one_cell_and_never_exceeds_the_column(
    image: ImageSize, column_width: int, pane_rows: int
) -> None:
    size = fit_image(image, column_width, pane_rows, CELL)
    assert 1 <= size.columns <= column_width
    assert 1 <= size.rows <= pane_rows


IMAGE = ImageSize(800, 400)
SIZE = Size(columns=80, rows=20)


def test_fully_visible_plot_is_not_cropped() -> None:
    assert visible_slice(IMAGE, SIZE, top=5, pane_rows=50) == Slice(
        row=5, columns=80, rows=20, y=0, width=800, height=400
    )


def test_plot_above_the_top_edge_loses_its_top() -> None:
    assert visible_slice(IMAGE, SIZE, top=-5, pane_rows=50) == Slice(
        row=0, columns=80, rows=15, y=100, width=800, height=300
    )


def test_plot_below_the_bottom_edge_loses_its_bottom() -> None:
    assert visible_slice(IMAGE, SIZE, top=45, pane_rows=50) == Slice(
        row=45, columns=80, rows=5, y=0, width=800, height=100
    )


def test_plot_taller_than_the_pane_is_cropped_at_both_edges() -> None:
    assert visible_slice(IMAGE, SIZE, top=-5, pane_rows=10) == Slice(
        row=0, columns=80, rows=10, y=100, width=800, height=200
    )


@pytest.mark.parametrize("top", [-20, -21, 50, 51])
def test_plot_outside_the_pane_has_no_slice(top: int) -> None:
    assert visible_slice(IMAGE, SIZE, top=top, pane_rows=50) is None


@pytest.mark.parametrize("image_height", [1, 7, 333, 401])
def test_slice_stays_inside_the_image_when_rows_and_pixels_do_not_divide(image_height: int) -> None:
    for top in range(-19, 50):
        part = visible_slice(ImageSize(800, image_height), SIZE, top=top, pane_rows=50)
        assert part is not None
        assert part.height >= 1
        assert 0 <= part.y <= image_height - part.height
