"""Turn the text of a Mermaid diagram into an SVG.

The only module that knows `merman`. Import it only in the helper process of `pictures`: the
library is large and young, and what it reads is untrusted.
"""

import copy
import io
import json
import math
import re
import unicodedata
from contextlib import suppress
from datetime import date
from functools import cache
from xml.etree import ElementTree

import merman
import resvg_py
from PIL import Image, ImageColor

LETTER = 16  # pixels: the size of the text in a diagram that does not choose another

# The library that draws text takes only fonts by name: "sans-serif" is Arial for it.
_FONTS = (
    "Helvetica, Arial, Liberation Sans, DejaVu Sans, Noto Sans, Ubuntu, Ubuntu Sans, Cantarell, "
    "Adwaita Sans, sans-serif"
)
_RED = "#d04545"
_SVG = "{http://www.w3.org/2000/svg}"
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_SHAPES = {
    f"{_SVG}{name}"
    for name in ("rect", "path", "circle", "ellipse", "polygon", "polyline", "line", "image")
}
_MARGIN = 8  # pixels, beside text that needed more room
_MAX_ROOM = 5000  # pixels, on each side
_MAX_MEASURED = 2_000_000  # pixels of the picture that shows where text is
_MAX_WIDTHS = 10_000  # letters whose width is kept
_TEXT_CONTRAST = 4.5
_LINE_CONTRAST = 3.3  # below 3 the library replaces the colour of lines by black or white
_FRONT_MATTER = re.compile(r"\A\s*---[ \t]*\r?\n.*?\n[ \t]*---[ \t]*(?:\r?\n|\Z)", re.S)
_DIRECTIVE = re.compile(r"%%\{.*?\}%%", re.S)
_SECTION = re.compile(r"^[ \t]*section[ \t]+(.*)", re.M | re.I)
_ROOT_COLOUR = re.compile(r"<style>[^{]*\{[^}]*?\bfill:([^;}]+)")
_TRANSLATE = re.compile(r"translate\((-?[\d.]+)")
_DATE_SIZE = 12  # pixels, below a Gantt chart
# Without the name of a theme the library ignores the colours of a diagram. Added at the end, so
# that no line number changes.
_USE_BASE = '\n%%{init: {"theme": "base"}}%%'
_OWN_BACKGROUND = re.compile(r"""(?<![\w-])background["']?\s*:\s*["']?(#?\w+(?:\([^()]*\))?)""")
_MEASURE = merman.MermanTextMeasurementOperation
_MEASURED = {  # the widths that boxes are made for, and the kind of answer that each needs
    _MEASURE.MERMAID_CALCULATE_TEXT_DIMENSIONS: merman.MermanTextMeasurementResultKind.METRICS,
    _MEASURE.TSPAN_B_BOX_WIDTH: merman.MermanTextMeasurementResultKind.LENGTH,
    _MEASURE.RAW_B_BOX_WIDTH: merman.MermanTextMeasurementResultKind.LENGTH,
    _MEASURE.CANVAS_MEASURE_TEXT_WIDTH: merman.MermanTextMeasurementResultKind.LENGTH,
}
_MAX_REASON = 120  # characters


class DiagramError(Exception):
    """Why there is no diagram, as a few words that are safe to print."""


def to_svg(source: str, colour: str, background: str) -> ElementTree.Element:
    """Return a diagram in shades between two colours such as `#dddddd`.

    It is transparent, unless the diagram chooses a theme or colours for all of itself: those are
    made for a certain background, so it gets one.
    """
    if not _has_fonts():
        raise DiagramError("no usable font is installed, for example DejaVu Sans")
    config: dict[str, object] = {"fontFamily": _FONTS, "gantt": _gantt(source)}
    own = _own_background(source)
    if own is None:
        config |= {"theme": "base", "themeVariables": _variables(colour, background)}
    else:
        config |= {"themeVariables": {"fontFamily": _FONTS, "background": own}}
        if not _has_theme(source):
            source += _USE_BASE
    try:
        root = ElementTree.fromstring(_render(source, config))
    except merman.MermanError.Binding as e:
        raise DiagramError(_reason(e, source)) from e
    _correct(root)
    _make_room(root)
    if own is None:
        _soften(root, colour)
        # What the grid of a Gantt chart and the boxes of a sequence are drawn in.
        root.set("color", _mix(background, colour, 0.25))
    else:
        root.set("color", "#999999")
        _fill(root, own)
    return root


def _render(source: str, config: dict[str, object]) -> str:
    options = {
        "svg": {"pipeline": "resvg-safe"},  # no HTML in labels
        "fixed_today": date.today().isoformat(),  # the library does not look at the clock
        "site_config": config,  # the settings of the diagram itself go before these
    }
    services = merman.MermanEngineServices().with_text_measurer(_Measurer())
    with merman.MermanEngine(None, services) as engine:
        return engine.render_svg(source, json.dumps(options))


class _Measurer(merman.MermanTextMeasurer):
    """Tells the library how wide text is drawn: its own guess is too narrow for capitals."""

    def measure(
        self, request: merman.MermanTextMeasureRequest
    ) -> merman.MermanTextMeasureResult | None:
        kind = _MEASURED.get(request.operation)
        if kind is None or request.font_weight not in (None, "400", "normal"):
            return None  # the library measures it
        size = request.font_size
        width = _width(request.text, request.font_family or _FONTS) * size
        return merman.MermanTextMeasureResult(
            result_kind=kind,
            width=width,
            height=size * 1.1,
            length=width,
            line_count=1,
            bbox_left=None,
            bbox_right=None,
            raw_width=None,
        )


_widths: dict[tuple[str, str], float] = {}  # of a letter in a font, for a font size of 1


def _width(text: str, font: str) -> float:
    if len(_widths) > _MAX_WIDTHS:  # not later: all letters of this text are needed at the end
        _widths.clear()
    new = sorted({letter for letter in text if (font, letter) not in _widths})
    for start in range(0, len(new), 100):
        _measure_letters(new[start : start + 100], font)
    return sum(_widths[font, letter] for letter in text)


def _measure_letters(letters: list[str], font: str) -> None:
    """Draw each letter many times between two bars, and see how far apart these are."""
    size, count, line = 16, 20, 40
    drawn = []
    for letter in letters:
        if unicodedata.east_asian_width(letter) in "WF" or not letter.isprintable():
            _widths[font, letter] = 1.0 if letter.isprintable() else 0.0
        else:
            drawn.append(letter)
    width, height = 3 * size * count, line * (len(drawn) + 1)
    root = ElementTree.Element(f"{_SVG}svg", {"width": str(width), "height": str(height)})
    for row, letter in enumerate(["", *drawn]):
        place = {"x": str(size), "y": str(row * line + 28), "font-size": str(size)}
        place |= {"font-family": font, _XML_SPACE: "preserve"}
        ElementTree.SubElement(root, f"{_SVG}text", place).text = f"|{letter * count}|"
    ink = _ink(root)
    rows = [ink.crop((0, y, width, y + line)).getbbox() for y in range(0, height, line)]
    wide = [box[2] - box[0] if box else 0 for box in rows]
    for letter, both in zip(drawn, wide[1:], strict=True):
        _widths[font, letter] = max(0, both - wide[0]) / count / size


def _ink(root: ElementTree.Element) -> Image.Image:
    """Return how opaque each pixel of an SVG is."""
    png = resvg_py.svg_to_bytes(svg_string=ElementTree.tostring(root, encoding="unicode"))
    return Image.open(io.BytesIO(png)).convert("RGBA").getchannel("A")


@cache
def _has_fonts() -> bool:
    """Tell whether text is drawn at all: without a font it is left out silently."""
    root = ElementTree.Element(f"{_SVG}svg", {"width": "40", "height": "40"})
    place = {"x": "8", "y": "28", "font-size": "16", "font-family": _FONTS}
    ElementTree.SubElement(root, f"{_SVG}text", place).text = "x"
    return _ink(root).getbbox() is not None


def _variables(colour: str, background: str) -> dict[str, object]:
    def shade(part: float) -> str:
        return _mix(background, colour, part)

    faint, box, strong = shade(0.05), shade(0.1), shade(0.2)
    lines = (shade(part / 20) for part in range(11, 20))
    line = next((shade for shade in lines if _contrast(shade, strong) > _LINE_CONTRAST), colour)
    critical = _mix(background, _RED, 0.4)
    names = {
        colour: "primaryTextColor textColor titleColor noteTextColor taskTextColor"
        " taskTextOutsideColor taskTextLightColor taskTextDarkColor taskTextClickableColor",
        background: "background edgeLabelBackground altSectionBkgColor sectionBkgColor2 rowOdd"
        " sequenceNumberColor",
        faint: "tertiaryColor sectionBkgColor doneTaskBkgColor rowEven",
        box: "primaryColor taskBkgColor",
        strong: "secondaryColor noteBkgColor activeTaskBkgColor",
        line: "primaryBorderColor lineColor noteBorderColor taskBorderColor doneTaskBorderColor",
        shade(0.25): "gridColor",
        critical: "critBkgColor",
        _RED: "critBorderColor todayLineColor",
    }
    variables: dict[str, object] = {
        name: value for value, listed in names.items() for name in listed.split()
    }
    variables |= {"activeTaskBorderColor": colour, "git0": strong, "gitBranchLabel0": colour}
    for number in range(12):  # the branches of a mind map
        variables[f"cScale{number}"] = strong
        variables[f"cScaleLabel{number}"] = colour
        variables[f"cScaleInv{number}"] = line
    return variables | {"darkMode": _is_light(colour), "fontFamily": _FONTS}


def _mix(first: str, second: str, part: float) -> str:
    pairs = zip(bytes.fromhex(first[1:]), bytes.fromhex(second[1:]), strict=True)
    return "#" + "".join(f"{round(a + (b - a) * part):02x}" for a, b in pairs)


def _contrast(first: str, second: str) -> float:
    """Return the contrast ratio of WCAG: 1 for equal colours, 21 for black and white."""
    dark, light = sorted((_luminance(first), _luminance(second)))
    return (light + 0.05) / (dark + 0.05)


def _luminance(colour: str) -> float:
    parts = [value / 255 for value in ImageColor.getrgb(colour)[:3]]
    red, green, blue = (x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4 for x in parts)
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _is_light(colour: str) -> bool:
    return _luminance(colour) > 0.18  # as far from black as from white


def _gantt(source: str) -> dict[str, int]:
    """Return sizes that make a Gantt chart as readable as the other kinds."""
    names = _SECTION.findall(source)
    size = 14
    left = max([75, *(20 + math.ceil(_width(name.strip(), _FONTS) * size) for name in names)])
    return {
        "fontSize": size,
        "sectionFontSize": size,
        "barHeight": 26,
        "barGap": 6,
        "leftPadding": left,
        "useWidth": 800 + max(0, left - 300),  # leaves room for the bars
    }


def _settings(source: str) -> str:
    front = _FRONT_MATTER.match(source)
    return (front[0] if front else "") + "\n".join(_DIRECTIVE.findall(source))


def _probe(source: str, theme: str) -> str:
    """Return a tiny diagram with the settings of this one, where they leave the theme to us."""
    return _render(_settings(source) + "\nflowchart TD\nA", {"theme": theme})


def _has_theme(source: str) -> bool:
    return _probe(source, "dark") == _probe(source, "forest")


def _own_background(source: str) -> str | None:
    """Return a background for a diagram that chooses its theme or colours, or None."""
    settings = _settings(source)
    if "theme" not in settings:
        return None
    try:
        if not _has_theme(source):
            if "themeVariables" not in settings:
                return None
            source += _USE_BASE
        found = _ROOT_COLOUR.search(_probe(source, "base"))
    except merman.MermanError.Binding:
        return None  # drawing the diagram itself will say why
    for name in _OWN_BACKGROUND.findall(settings.partition("themeVariables")[2])[-1:]:
        with suppress(ValueError):  # not a colour
            return "#" + bytes(ImageColor.getrgb(name)[:3]).hex()
    try:
        return "#333333" if found and _is_light(found[1]) else "#ffffff"
    except ValueError:
        return "#ffffff"


def _correct(root: ElementTree.Element) -> None:
    for parent in root.iter():
        for child in list(parent):
            # Lines drawn a second time where they cross a group, black on a light background.
            if child.get("class") == "merman-edge-surface-ink":
                parent.remove(child)
        if parent.get("class") == "grid":  # the dates of a Gantt chart
            _correct_dates(parent)
        # Labels are measured with other letters, and would be cut off where the difference shows.
        if parent.tag == f"{_SVG}svg" and parent is not root:
            style = parent.get("style", "")
            parent.set("style", style.replace("overflow:hidden", "overflow:visible"))


def _make_room(root: ElementTree.Element) -> None:
    """Widen the diagram where text goes over its left or right edge, as in Gantt charts."""
    left, top, width, height = map(float, root.get("viewBox", "0 0 1 1").split())
    texts = copy.deepcopy(root)
    _remove_references(texts)
    longest = 0
    for element in texts.iter():
        if element.tag in _SHAPES:
            element.set("style", "display:none")
        elif element.tag == f"{_SVG}text":
            longest = max(longest, len("".join(element.itertext())))
    around = min(longest * LETTER, _MAX_ROOM)
    area = (width + 2 * around) * height
    scale = min(1.0, math.sqrt(_MAX_MEASURED / max(1.0, area)))
    texts.set("viewBox", f"{left - around} {top} {width + 2 * around} {height}")
    texts.set("width", str(max(1, int((width + 2 * around) * scale))))
    texts.set("height", str(max(1, int(height * scale))))
    box = _ink(texts).getbbox()
    if box is None:
        return
    before = around - box[0] / scale
    after = box[2] / scale - around - width
    if before <= 0 and after <= 0:
        return
    # The line for today is not on the chart, only its place beyond the edge.
    for parent in root.iter():
        for line in parent.findall(f"{_SVG}line[@class='today']"):
            if not left <= float(line.get("x1", "0")) <= left + width:
                parent.remove(line)
    before, after = (room + _MARGIN if room > 0 else 0 for room in (before, after))
    root.set("viewBox", f"{left - before} {top} {width + before + after} {height}")


def _remove_references(root: ElementTree.Element) -> None:
    """Remove what leads out of an SVG, and all images: the library would load local files."""
    for element in root.iter():
        for name, value in list(element.attrib.items()):
            is_reference = name.rpartition("}")[2].lower() == "href"
            if is_reference and not value.strip().startswith("#"):
                del element.attrib[name]
        for child in list(element):
            if str(child.tag).rpartition("}")[2].lower() in ("image", "feimage"):
                element.remove(child)


def _correct_dates(grid: ElementTree.Element) -> None:
    """Make the dates larger, and leave out those that would lie over the one before."""
    free = -math.inf
    for tick in grid.findall(f"{_SVG}g"):
        place = _TRANSLATE.match(tick.get("transform", ""))
        for text in tick.findall(f"{_SVG}text"):
            half = len(text.text or "") * _DATE_SIZE * 0.3
            if place is None or float(place[1]) - half < free:
                tick.remove(text)
                continue
            text.set("font-size", str(_DATE_SIZE))
            free = float(place[1]) + half + _DATE_SIZE / 2


def _soften(root: ElementTree.Element, colour: str) -> None:
    """Let the background through areas of a sequence that text in our colour is hard to read on."""
    for area in root.iter(f"{_SVG}rect"):
        if area.get("class") != "rect":
            continue
        if area.get("stroke"):  # it is always black
            area.set("stroke", "currentColor")
        try:
            readable = _contrast(area.get("fill", ""), colour) > _TEXT_CONTRAST
        except ValueError:  # `transparent`, or a colour with an opacity of its own
            continue
        if not readable:
            area.set("fill-opacity", "0.2")


def _fill(root: ElementTree.Element, colour: str) -> None:
    left, top, width, height = root.get("viewBox", "0 0 0 0").split()
    place = {"x": left, "y": top, "width": width, "height": height}
    root.insert(0, ElementTree.Element(f"{_SVG}rect", place | {"style": f"fill:{colour}"}))


def _reason(error: "merman.MermanError.Binding", source: str) -> str:
    if error.resource:
        return "the diagram is too large"
    if error.code_name == "MERMAN_NO_DIAGRAM" or (
        error.diagnostic and error.diagnostic.code == "merman.parse.no_diagram_detected"
    ):
        return "not a kind of diagram that is known"
    text = re.sub(r"^Diagram parse error \([^)]*\): ", "", error.message)
    text = "".join(c if c.isprintable() else " " for c in text)
    text = " ".join(text.split())
    if len(text) > _MAX_REASON:
        text = text[: _MAX_REASON - 1] + "…"
    span = error.diagnostic.span if error.diagnostic else None
    if span is None:
        return text
    # The place may be the end of the text, after its last line.
    lines = source.rstrip().count("\n") + 1
    line = source.encode()[: span.start].count(b"\n") + 1
    return f"line {min(line, lines)}: {text}"
