import struct
from collections.abc import Callable

import pytest

from zoshyt.pictures import Picture, PictureError
from zoshyt.viewer.layout import CellSize, Size
from zoshyt.viewer.texts import Formulas, Image, Laid, format_text

CELL = CellSize(10, 20)


def _png(width: int, height: int) -> bytes:
    """Only the start of a PNG, which is all that is read here."""
    header = struct.pack(">II", width, height) + b"\x08\0\0\0\0"
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + header


class Pictures:
    """Has only the formulas that a test puts there."""

    def __init__(self) -> None:
        self.there: dict[str, Picture | PictureError] = {}
        self.asked: list[tuple[object, ...]] = []

    def add(self, source: str, width: int, height: int) -> None:
        self.there[source] = Picture(_png(width, height), width, height)

    def formula(self, *key: object) -> Picture | PictureError | None:
        self.asked.append(key)
        return self.there.get(key[0])


@pytest.fixture
def pictures() -> Pictures:
    return Pictures()


@pytest.fixture
def show(pictures: Pictures) -> Callable[..., dict[str, Laid]]:
    formulas = Formulas(pictures)

    def show(
        cells: dict[str, str],
        near: set[str] | None = None,
        cell: CellSize | None = CELL,
        width: int = 40,
    ) -> dict[str, Laid]:
        return formulas.lay_out(cells, width, 50, cell, "#dddddd", near)

    show.formulas = formulas
    return show


def _rows(laid: Laid) -> list[str]:
    return ["".join(s.text for s in row).rstrip() for row in laid.rows]


def test_images_become_places_only_if_asked_for() -> None:
    source = "$$x$$\n\n![a](b.png)"
    assert [type(p.what) for p in format_text((), source, 40).places][1:] == [Image]
    text = format_text((), source, 40, images=False)
    assert len(text.places) == 1
    assert "a" in "".join(s.text for s in text.rows[-1])


@pytest.mark.parametrize(
    "source",
    ["", "words", "It costs $5 and $10", "`$x$`", "```\n$$x$$\n```", "a \\* b", "\n\n$5\n"],
)
def test_a_cell_without_formulas_is_left_alone(
    show: Callable[..., dict[str, Laid]], source: str
) -> None:
    assert show({"a": source}) == {}


def test_a_formula_inside_a_sentence_is_text_and_asks_for_nothing(
    show: Callable[..., dict[str, Laid]], pictures: Pictures
) -> None:
    laid = show({"a": "so $x^2$ grows"})["a"]
    assert _rows(laid) == ["so x² grows"]
    assert laid.plots == pictures.asked == []
    assert show.formulas.cells == set()


def test_a_formula_is_drawn_only_near_the_view(
    show: Callable[..., dict[str, Laid]], pictures: Pictures
) -> None:
    cells = {"a": "Before\n\n$$x$$", "b": "$$y$$"}
    pictures.add("y", 100, 40)
    assert _rows(show(cells, near={"a"})["b"]) == ["drawing…"]
    assert [key[0] for key in pictures.asked] == ["x"]
    assert pictures.asked[0][1:] == ("#dddddd", 18, (10, 20))
    assert show.formulas.cells == {"a", "b"}
    assert show(cells, near={"b"})["b"].plots[0].size == Size(10, 2)
    # Far away again, it lets go of the picture and keeps the place.
    laid = show(cells, near=set())["b"]
    assert laid.plots == []
    assert _rows(laid) == ["drawing…", ""]


def test_a_cell_is_laid_out_again_only_if_something_changed(
    show: Callable[..., dict[str, Laid]], pictures: Pictures
) -> None:
    cells = {"a": "$$x$$", "b": "$$y$$"}
    first = show(cells)
    pictures.add("x", 100, 40)
    second = show(cells)
    assert second["a"] is not first["a"]
    assert second["b"] is first["b"]
    pictures.there.clear()  # `Pictures` forgets, but what is on the page is not asked for again
    pictures.asked.clear()
    assert show(cells)["a"] is second["a"]
    assert "x" not in [key[0] for key in pictures.asked]
    assert show(cells, width=30)["a"] is not second["a"]


def test_the_source_is_shown_without_images_and_after_an_error(
    show: Callable[..., dict[str, Laid]], pictures: Pictures
) -> None:
    assert _rows(show({"a": "$$\\foo$$"}, cell=None)["a"]) == ["\\foo"]
    assert pictures.asked == []
    pictures.there["\\foo"] = PictureError("no")
    assert _rows(show({"a": "$$\\foo$$"})["a"]) == ["\\foo"]


def test_a_row_is_found_again_after_a_formula_above_it_arrived(
    show: Callable[..., dict[str, Laid]], pictures: Pictures
) -> None:
    cells = {"a": "$$x$$\n\none\n\n$$y$$\n\ntwo", "b": "words"}
    show(cells)
    formulas = show.formulas
    spot = formulas.spot_in("a", 6)
    assert spot is not None
    assert formulas.spot_in("b", 0) is None
    pictures.add("x", 100, 100)
    pictures.add("y", 100, 60)
    laid = show(cells)["a"]
    row = formulas.row_in("a", spot)
    assert row == 12
    assert _rows(laid)[row] == "two"
    show({"a": "words"})
    assert formulas.row_in("a", spot) is None
