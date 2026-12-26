"""Mermaid diagrams, drawn by the real libraries and checked on their pixels."""

import copy
import io
import os
import re
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest
import resvg_py
from PIL import Image, ImageColor

from zoshyt import diagram
from zoshyt.diagram import DiagramError, to_svg

FOLDER = Path(__file__).parent / "diagrams"
DARK, LIGHT, FAINT = ("#dcd7ba", "#1f2028"), ("#333333", "#ffffff"), ("#839496", "#002b36")
SVG = "{http://www.w3.org/2000/svg}"
SHAPES = {f"{SVG}{name}" for name in ("rect", "path", "circle", "ellipse", "polygon", "line")}
WORDS = {
    "flowchart": "User opens notebook|Kernel running?|Save .ipynb|Run a cell|yes|next cell",
    "sequence": "User|Claude|zoshyt test pytest|[every line]|saves the card|2 tests failed",
    "class": "Pane|«abstract»|+int scroll|+press(key) : None|#_lay_out() : Page|has|many",
    "state": "Idle|run cell|Running|Starting|Busy|Failed",
    "er": "CUSTOMER|LINE_ITEM|customer_id|FK|places|contains",
    "gantt": "Release plan|Check and publish|Feed|Review by another model|Release|01 Dec",
    "mindmap": "zoshyt|Notebook|Images|Test results",
    "ukrainian": "Зошит відкрито|Є ядро?|Запустити клітинку|так|ядро|Перевірка результатів",
    "chinese": "打开笔记本|内核在运行吗?|重新使用内核|是",
    "colours": "Plain|Light fill|Dark fill|Fill and text",
    "areas": "Команда|Claude|Перевір зміни|Нотатка про щось важливе|确定",
    "theme": "Own theme|Readable?|yes|Good",
    "settings": "Settings at the top|First|Second",
}
# The number of boxes with text that `boxes` must find, so that no check passes on nothing.
BOXES = {"flowchart": 6, "sequence": 7, "class": 5, "state": 4, "er": 3, "gantt": 3}
BOXES |= {"mindmap": 7, "ukrainian": 5, "chinese": 4, "colours": 4, "areas": 5}
BOXES |= {"theme": 3, "settings": 2}

type Box = tuple[list[ElementTree.Element], list[ElementTree.Element]]  # shapes, texts


def source(name: str) -> str:
    return (FOLDER / f"{name}.mmd").read_text()


def draw(root: ElementTree.Element, background: str | None = None) -> Image.Image:
    _, _, width, height = map(float, root.get("viewBox", "").split())
    root.set("width", str(round(width * 2)))
    root.set("height", str(round(height * 2)))
    text = ElementTree.tostring(root, encoding="unicode")
    png = resvg_py.svg_to_bytes(svg_string=text, background=background)
    return Image.open(io.BytesIO(png)).convert("RGBA")


def texts_of(group: ElementTree.Element, root: ElementTree.Element) -> list[ElementTree.Element]:
    """Return the texts in a group, also those that it only refers to."""
    known = {element.get("id"): element for element in root.iter()}
    found = list(group.iter(f"{SVG}text"))
    for use in group.iter(f"{SVG}use"):
        found += known[use.get("href", "")[1:]].iter(f"{SVG}text")
    return found


def boxes(root: ElementTree.Element) -> Iterator[Box]:
    for group in root.iter(f"{SVG}g"):
        if "node" in group.get("class", "").split() and (texts := texts_of(group, root)):
            yield [element for element in group.iter() if element.tag in SHAPES], texts
    for parent in root.iter():
        # In a sequence the text of a box follows it.
        for shape, text in zip(list(parent), list(parent)[1:], strict=False):
            kind = shape.get("class", "").split()
            if shape.tag == f"{SVG}rect" and text.tag == f"{SVG}text":
                if "actor" in kind or "note" in kind:
                    yield [shape], [text]
    known = {element.get("id"): element for element in root.iter()}
    for text in root.iter(f"{SVG}text"):
        # In a Gantt chart text may also be beside its bar.
        if re.search(r"\btaskText\d?\b", text.get("class", "")) and "Outside" not in text.get(
            "class", ""
        ):
            yield [known[text.get("id", "").removesuffix("-text")]], [text]


def paint(root: ElementTree.Element, shapes: bool) -> Image.Image:
    """Draw either the boxes or their texts, those of box number N in the colour N, no others."""
    root = copy.deepcopy(root)
    for style in root.iter(f"{SVG}style"):
        style.text = re.sub(r"(fill|stroke|opacity|filter)[^;{}]*:[^;}]*", "", style.text or "")
    colours: dict[ElementTree.Element, str] = {}
    for number, (box, texts) in enumerate(boxes(root), 1):
        colours |= dict.fromkeys(box if shapes else texts, f"#{number * 8:02x}0000")
    for element in root.iter():
        if element.tag not in SHAPES | {f"{SVG}text", f"{SVG}tspan"}:
            continue
        for name in ("filter", "opacity", "fill-opacity", "stroke"):
            element.attrib.pop(name, None)
        style = re.sub(
            r"(?<![\w-])(fill|stroke|opacity|filter)[\w-]*:[^;]*", "", element.get("style", "")
        )
        style = ";".join(part for part in style.split(";") if part.strip())
        colour = colours.get(element)
        if colour is None and element.tag != f"{SVG}tspan":
            colour = "none"
        if colour is not None:
            style += f";fill:{colour}"
        element.attrib.pop("fill", None)
        element.set("style", style.strip(";"))
    return draw(root)


def contrast(first: tuple[int, ...], second: tuple[int, ...]) -> float:
    def luminance(colour: tuple[int, ...]) -> float:
        parts = [value / 255 for value in colour[:3]]
        red, green, blue = (
            x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4 for x in parts
        )
        return 0.2126 * red + 0.7152 * green + 0.0722 * blue

    dark, light = sorted((luminance(first), luminance(second)))
    return (light + 0.05) / (dark + 0.05)


@pytest.mark.parametrize("name", WORDS)
def test_all_words_are_there(name: str) -> None:
    root = to_svg(source(name), *DARK)
    parts = ("".join(text.itertext()) for text in root.iter(f"{SVG}text"))
    shown = " ".join(" ".join(parts).split())
    for words in WORDS[name].split("|"):
        assert words in shown


@pytest.mark.parametrize("name", WORDS)
def test_words_are_inside_their_boxes(name: str) -> None:
    assert_inside_boxes(to_svg(source(name), *DARK), BOXES[name])


def assert_inside_boxes(root: ElementTree.Element, count: int) -> None:
    inside, letters = paint(root, shapes=True), paint(root, shapes=False)
    seen: Counter[int] = Counter()
    for box, text in zip(inside.get_flattened_data(), letters.get_flattened_data(), strict=True):
        if text[3] == 255 and text[0] % 8 == 0:
            assert box[3] == 255 and box[0] == text[0], f"text of box {text[0] // 8} is outside"
            seen[text[0] // 8] += 1
    assert set(seen) == set(range(1, count + 1))


@pytest.mark.parametrize("name", WORDS)
def test_no_text_is_cut_off_at_the_edge(name: str) -> None:
    assert_not_cut_off(to_svg(source(name), *DARK))


def assert_not_cut_off(root: ElementTree.Element) -> None:
    left, top, width, height = map(float, root.get("viewBox", "").split())
    for element in root.iter():
        if element.tag in SHAPES:
            element.set("style", "display:none")
    root.set("viewBox", f"{left - 900} {top - 50} {width + 1800} {height + 100}")
    ink = draw(root).getchannel("A").getbbox()
    assert ink is not None
    assert ink[0] >= 1800 and ink[1] >= 100
    assert ink[2] <= (width + 900) * 2 + 1 and ink[3] <= (height + 50) * 2 + 1


@pytest.mark.parametrize("colours", [DARK, LIGHT, FAINT], ids=["dark", "light", "faint"])
@pytest.mark.parametrize("name", WORDS)
def test_text_stands_out_from_its_box(name: str, colours: tuple[str, str]) -> None:
    root = to_svg(source(name), *colours)
    letters, inside = paint(root, shapes=False), paint(root, shapes=True)
    shown = draw(root, colours[1])
    text: dict[int, Counter[tuple[int, ...]]] = {}
    box: dict[int, Counter[tuple[int, ...]]] = {}
    for letter, shape, pixel in zip(
        letters.get_flattened_data(),
        inside.get_flattened_data(),
        shown.get_flattened_data(),
        strict=True,
    ):
        if letter[3] == 255 and letter[0] % 8 == 0:
            text.setdefault(letter[0], Counter())[pixel] += 1
        elif letter[3] == 0 and shape[3] == 255:
            box.setdefault(shape[0], Counter())[pixel] += 1
    assert text
    for number, pixels in text.items():
        ratio = contrast(pixels.most_common(1)[0][0], box[number].most_common(1)[0][0])
        assert ratio > (3 if colours == FAINT else 4.5), number // 8


LONG = "Дуже довга назва, яка має багато слів і нікуди не вміщується"
CAPITALS, WIDE = "COMMAND MANAGER GATEWAY", "WMWMWMWM"
TASKS = "".join(f" {WIDE}WM{'M' * (i % 3)} :2026-12-10, {10 + i}d\n" for i in range(8))


@pytest.mark.parametrize(
    ("text", "count"),
    [
        (f"sequenceDiagram\nparticipant A as {WIDE * 6}\nA->>A: there", 2),
        (
            f"sequenceDiagram\nparticipant A as {CAPITALS}\nparticipant B as {WIDE * 3}\n"
            f"A->>B: x\nNote over A: {CAPITALS}\nNote right of B: {WIDE * 3}",
            6,
        ),
        (f"sequenceDiagram\nA->>B: x\nNote right of B: {LONG}\nNote left of A: {LONG}", 6),
        (f"flowchart LR\nA[{CAPITALS}] --> B({WIDE * 3}) --> C{{{WIDE}}} --> D(({WIDE}))", 4),
        (f"classDiagram\nclass {WIDE} {{\n+{WIDE * 2}() int\n}}", 1),
        (f"stateDiagram-v2\nA: {WIDE * 3}\nB: {CAPITALS}", 2),
        (f'erDiagram\n{WIDE} {{\nstring {WIDE * 2} PK "{CAPITALS}"\n}}', 1),
        (f"mindmap\n root(({WIDE}))\n  {WIDE * 3}\n  {CAPITALS}\n  ){CAPITALS}(", 4),
        (
            f"gantt\ndateFormat YYYY-MM-DD\nsection S\nz :2026-12-01, 60d\n{TASKS}",
            6,
        ),  # the other texts are beside their bars
    ],
    ids=["one name", "sequence", "notes", "flowchart", "class", "state", "er", "mindmap", "gantt"],
)
def test_wide_letters_stay_inside(text: str, count: int) -> None:
    assert_inside_boxes(to_svg(text, *DARK), count)
    assert_not_cut_off(to_svg(text, *DARK))


@pytest.mark.parametrize(
    "text",
    [
        f"title {LONG} {LONG}\nsection S\nx :2026-12-10, 20d",
        f"section S\n{LONG} {LONG} :2026-12-10, 1d\nx :2026-12-01, 20d",
        f"section {LONG} {LONG} {LONG}\nx :2026-12-10, 20d",
    ],
    ids=["title", "task", "section"],
)
def test_a_gantt_chart_has_room_for_long_text(text: str) -> None:
    assert_not_cut_off(to_svg(f"gantt\ndateFormat YYYY-MM-DD\n{text}", *DARK))


@pytest.mark.parametrize("keyword", ["section", "Section"])
def test_bars_of_a_gantt_chart_do_not_cover_a_long_section(keyword: str) -> None:
    root = to_svg(f"gantt\ndateFormat YYYY-MM-DD\n{keyword} {LONG}\nx :2026-12-10, 20d", *DARK)
    bar = 0.0
    for shape in root.iter(f"{SVG}rect"):
        if "task" in shape.get("class", "").split():
            bar = float(shape.get("x", "0"))
    for element in root.iter():
        titled = "sectionTitle" in element.get("class", "")
        if element.tag in SHAPES or (element.tag == f"{SVG}text" and not titled):
            element.set("style", "display:none")
    ink = draw(root).getchannel("A").getbbox()
    assert ink is not None and ink[2] / 2 < bar


def test_measuring_stays_within_its_pixels(monkeypatch: pytest.MonkeyPatch) -> None:
    areas = []
    ink = diagram._ink

    def noted(root: ElementTree.Element) -> Image.Image:
        image = ink(root)
        areas.append(image.width * image.height)
        return image

    monkeypatch.setattr(diagram, "_ink", noted)
    for width in range(40_000, 40_010):
        settings = f'%%{{init: {{"gantt": {{"useWidth": {width}}}}}}}%%'
        to_svg(f"{settings}\ngantt\ndateFormat YYYY-MM-DD\nx :2026-12-10, 20d", *DARK)
    assert 1_900_000 < max(areas) <= 2_000_000


def is_opened(pipe: Path, code: str, text: str) -> bool:
    """Run code with this text on stdin, and return whether it opens the named pipe."""
    process = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, text=True)
    assert process.stdin
    process.stdin.write(text)
    process.stdin.close()
    deadline = time.monotonic() + 20
    try:
        while process.poll() is None:
            assert time.monotonic() < deadline
            try:  # works only while somebody has it open for reading
                os.close(os.open(pipe, os.O_WRONLY | os.O_NONBLOCK))
                return True
            except OSError:
                time.sleep(0.005)
        assert process.returncode == 0
        return False
    finally:
        process.kill()
        process.wait()


@pytest.mark.parametrize(
    "content",
    [
        '<image width="9" height="9" href="{}"/>',
        '<image width="9" height="9" xlink:href="{}"/>',
        '<g><pattern id="p" width="9" height="9"><image width="9" height="9" href="{}"/></pattern>'
        '<text y="20" fill="url(#p)">x</text></g>',
        '<filter id="f"><feImage href="{}"/></filter><text y="20" filter="url(#f)">x</text>',
    ],
    ids=["image", "old attribute", "pattern", "filter"],
)
def test_measuring_opens_no_other_file(tmp_path: Path, content: str) -> None:
    pipe = tmp_path / "pipe.png"
    os.mkfifo(pipe)
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"'
        ' viewBox="0 0 50 50" width="50" height="50">'
        f"{content.format(pipe)}<text>words</text></svg>"
    )
    draw_it = "import sys, resvg_py; resvg_py.svg_to_bytes(svg_string=sys.stdin.read())"
    assert is_opened(pipe, draw_it, svg)  # the library itself does, so the test would notice
    measure = (
        "import sys; from xml.etree import ElementTree; from zoshyt import diagram;"
        "diagram._make_room(ElementTree.fromstring(sys.stdin.read()))"
    )
    assert not is_opened(pipe, measure, svg)


def test_the_measured_copy_has_no_references_that_lead_out() -> None:
    root = ElementTree.fromstring(
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:x="http://www.w3.org/1999/xlink"'
        ' xmlns:o="other"><g HREF="/a" x:hRef="/b" o:href=" file:///c" href=" #d"/>'
        '<use href="#e"/><g><IMAGE href="#f"/><image/><feImage/></g><o:image/></svg>'
    )
    diagram._remove_references(root)
    kept = [value for element in root.iter() for value in element.attrib.values()]
    assert kept == [" #d", "#e"]
    assert [element.tag.rpartition("}")[2] for element in root.iter()] == ["svg", "g", "use", "g"]


def test_the_kept_widths_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diagram, "_widths", {})
    monkeypatch.setattr(diagram, "_MAX_WIDTHS", 5)
    width = diagram._width("abcdefgh", "Helvetica")  # more than fit, but one text
    assert width == diagram._width("abcdefgh", "Helvetica") > 0
    for font in ("Helvetica", "Arial", "Times"):
        diagram._width("xyz", font)
    assert len(diagram._widths) <= 6


def test_labels_do_not_cut_off_their_words() -> None:
    root = to_svg(source("mindmap"), *DARK)
    assert [label for label in root.iter(f"{SVG}svg") if label is not root]
    assert "overflow:hidden" not in ElementTree.tostring(root, encoding="unicode")


def test_colours_are_those_of_the_terminal() -> None:
    for colour, background in (DARK, LIGHT):
        image = draw(to_svg("flowchart TD\nA[HHHH] --> B", colour, background))
        shown = {pixel for _, pixel in image.getcolors(1 << 20) or []}
        assert (*ImageColor.getrgb(colour), 255) in shown
        assert image.getpixel((0, 0))[3] == 0


def test_lines_are_not_replaced_by_black_or_white() -> None:
    for colour, background in (DARK, LIGHT, FAINT):
        image = draw(to_svg(source("flowchart"), colour, background))
        shown = {pixel for _, pixel in image.getcolors(1 << 20) or []}
        replaced = {"#000000", "#ffffff"} - {background}
        assert not {(*ImageColor.getrgb(other), 255) for other in replaced} & shown


def test_own_colours_are_kept() -> None:
    image = draw(to_svg(source("colours"), *DARK))
    shown = {pixel for _, pixel in image.getcolors(1 << 20) or []}
    for colour in ("#ffe0b2", "#e65100", "#1a237e", "#ff9966"):
        assert (*ImageColor.getrgb(colour), 255) in shown


@pytest.mark.parametrize(
    ("settings", "background", "colour"),
    [
        ('%%{init: {"theme": "forest"}}%%\n', "#ffffff", "#cde498"),
        ('%%{init: {"theme": "dark"}}%%\n', "#333333", None),
        ("---\nconfig:\n  theme: dark\n---\n", "#333333", None),
        ("---\nconfig:\n  theme: forest\n---\n", "#ffffff", "#cde498"),
        ('%%{init: {"themeVariables": {"primaryColor": "#ffaaaa"}}}%%\n', "#ffffff", "#ffaaaa"),
        (
            '---\nconfig:\n  themeVariables:\n    primaryColor: "#ffaaaa"\n---\n',
            "#ffffff",
            "#ffaaaa",
        ),
    ],
)
@pytest.mark.parametrize("terminal", [DARK, LIGHT], ids=["dark", "light"])
def test_an_own_theme_has_its_background(
    settings: str, background: str, colour: str | None, terminal: tuple[str, str]
) -> None:
    image = draw(to_svg(settings + "flowchart TD\nA --> B", *terminal))
    assert image.getpixel((0, 0)) == (*ImageColor.getrgb(background), 255)
    shown = {pixel for _, pixel in image.getcolors(1 << 20) or []}
    assert colour is None or (*ImageColor.getrgb(colour), 255) in shown


BLACK = "theme: base\n  themeVariables:\n    background: '#000000'\n    textColor: '#888888'"


@pytest.mark.parametrize(
    ("settings", "background"),
    [
        (f"---\nconfig:\n  {BLACK}\n---\n", "#000000"),
        (
            '%%{init: {"theme": "base", "themeVariables": {"primaryColor": "#ffaaaa",'
            ' "background": "#abc"}}}%%\n',
            "#aabbcc",
        ),
        ("%%{init: {'themeVariables': {'background': 'navy'}}}%%\n", "#000080"),
        ("---\nconfig:\n  themeVariables:\n    background: rgb(0, 0, 128)\n---\n", "#000080"),
        ("%%{init: {'themeVariables': {'background': 'hsl(240, 100%, 25%)'}}}%%\n", "#000080"),
        # A setting with a similar name.
        ('%%{init: {"themeVariables": {"edgeLabelBackground": "#000000"}}}%%\n', "#ffffff"),
    ],
)
def test_an_own_background_is_kept(settings: str, background: str) -> None:
    image = draw(to_svg(settings + "flowchart TD\nA --> B", *DARK))
    assert image.getpixel((0, 0)) == (*ImageColor.getrgb(background), 255)


@pytest.mark.parametrize(
    "settings",
    [
        '%%{init: {"flowchart": {"curve": "linear"}}}%%\n',
        "---\ntitle: The theme\n---\n",
        "---\nconfig:\n  flowchart:\n    curve: linear\n---\n",
    ],
)
def test_other_settings_leave_the_colours_to_the_terminal(settings: str) -> None:
    image = draw(to_svg(settings + "flowchart TD\nA --> B", *DARK))
    assert image.getpixel((0, 0))[3] == 0


def test_light_areas_of_a_sequence_are_softened_only_on_a_dark_background() -> None:
    area = (255, 240, 200, 255)
    for colours, kept in ((DARK, False), (LIGHT, True)):
        image = draw(to_svg(source("areas"), *colours), colours[1])
        assert (area in {pixel for _, pixel in image.getcolors(1 << 20) or []}) is kept


def test_dates_of_a_gantt_chart_do_not_overlap() -> None:
    text = "gantt\ndateFormat YYYY-MM-DD\nsection A\nOne :2026-12-01, 13d"
    dates = [
        float(re.findall(r"translate\(([\d.]+)", tick.get("transform", ""))[0])
        for tick in to_svg(text, *DARK).iter(f"{SVG}g")
        if tick.get("class") == "tick" and tick.find(f"{SVG}text") is not None
    ]
    assert len(dates) > 3
    assert all(after - before > 70 for before, after in zip(dates, dates[1:], strict=False))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("flowchart TD\n A[ok]\n B[open", "line 3: Unterminated node label (missing `]`)"),
        ("flowchart TD\r\n A[Ї]\r\n B[Ї\r\n", "line 3: Unterminated node label (missing `]`)"),
        ("---\ntitle: a\n---\nflowchart TD\n A[x", "line 5: Unterminated"),
        ('%%{init: {"theme": "dark"}}%%\nflowchart TD\n A[x', "line 3: Unterminated"),
        ('%%{init: {"themeVariables": {}}}%%\nflowchart TD\n A[x', "line 3: Unterminated"),
        ("classDiagram\n class A {\n\n\n", "line 2: EOF inside class body"),
        ("gantt\n dateFormat YYYY-MM-DD\n a: x, y, z", "Invalid date:y"),
        ("hello", "not a kind of diagram that is known"),
        ("", "not a kind of diagram that is known"),
        (
            "flowchart TD\n" + "".join(f"n{i} --> n{i + 1}\n" for i in range(3000)),
            "the diagram is too large",
        ),
    ],
)
def test_a_diagram_that_cannot_be_drawn_says_why(text: str, expected: str) -> None:
    with pytest.raises(DiagramError) as caught:
        to_svg(text, *DARK)
    assert str(caught.value).startswith(expected)


def test_a_reason_is_short_and_safe_to_print() -> None:
    with pytest.raises(DiagramError) as caught:
        to_svg("gantt\n dateFormat YYYY-MM-DD\n a: x, \x1b[31m" + "y" * 500 + ", z", *DARK)
    assert str(caught.value).isprintable()
    assert len(str(caught.value)) <= diagram._MAX_REASON


def test_no_diagram_without_its_words(monkeypatch: pytest.MonkeyPatch) -> None:
    """A small Linux system can have no fonts. Boxes without words would look like a mistake."""
    draw = partial(resvg_py.svg_to_bytes, skip_system_fonts=True)
    monkeypatch.setattr(diagram, "resvg_py", SimpleNamespace(svg_to_bytes=draw))
    diagram._has_fonts.cache_clear()
    try:
        with pytest.raises(DiagramError) as caught:
            to_svg("flowchart LR\n a --> b", *DARK)
    finally:
        diagram._has_fonts.cache_clear()
    assert str(caught.value) == "no usable font is installed, for example DejaVu Sans"


@pytest.mark.parametrize("font", ["DejaVu Sans", "Liberation Sans", "Noto Sans", "Cantarell"])
def test_the_usual_fonts_of_linux_are_tried(font: str) -> None:
    assert font in diagram._FONTS.split(", ")
