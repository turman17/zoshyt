"""Pictures are drawn by the real helper process."""

import base64
import io
import os
import signal
import struct
import subprocess
import sys
import textwrap
import time
import zlib
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from PIL import Image

from zoshyt import pictures
from zoshyt.pictures import Picture, PictureError, Pictures

RED, BLUE = (255, 0, 0, 255), (0, 0, 255, 255)
SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"'
    ' width="20" height="10">{}</svg>'
)
# Minutes of work inside one call of the SVG library.
SLOW_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="2000" height="2000"><filter id="f">'
    '<feTurbulence numOctaves="9" baseFrequency="0.1"/></filter>'
    + '<rect width="2000" height="2000" filter="url(#f)"/>' * 500
    + "</svg>"
)


@pytest.fixture
def drawn() -> Iterator[Pictures]:
    made = Pictures()
    yield made
    made.close()


def wait(ask: Callable[[], Picture | PictureError | None]) -> Picture | PictureError:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if (result := ask()) is not None:
            return result
        time.sleep(0.01)
    raise AssertionError("no picture in time")


def picture(ask: Callable[[], Picture | PictureError | None]) -> Image.Image:
    result = wait(ask)
    assert isinstance(result, Picture), result
    image = Image.open(io.BytesIO(result.png))
    assert image.format == "PNG"
    assert image.size == (result.width, result.height)
    return image.convert("RGBA")


def reason(ask: Callable[[], Picture | PictureError | None]) -> str:
    result = wait(ask)
    assert isinstance(result, PictureError), result
    return result.reason


def svg_file(folder: Path, content: str) -> str:
    path = folder / "drawing.svg"
    path.write_text(content)
    return str(path)


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def group(pid: int) -> list[int]:
    """Return the running processes in the helper's process group."""
    listed = subprocess.run(["ps", "-A", "-o", "pid=,pgid=,stat="], capture_output=True, text=True)
    rows = [line.split() for line in listed.stdout.splitlines()]
    return [int(p) for p, pgid, state in rows if int(pgid) == pid and state[0] != "Z"]


def wait_until(condition: Callable[[], bool], seconds: float = 5) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


@pytest.mark.parametrize("kind", ["PNG", "JPEG", "GIF", "WEBP"])
def test_draws_an_image_whatever_its_name(drawn: Pictures, tmp_path: Path, kind: str) -> None:
    path = tmp_path / "image.dat"
    Image.new("RGB", (30, 20), "red").save(path, kind)
    image = picture(lambda: drawn.image(path, 1))
    assert image.size == (30, 20)
    red, green, blue, alpha = image.getpixel((5, 5))
    assert red > 240 and green < 15 and blue < 15 and alpha == 255


def test_an_animation_shows_its_first_frame(drawn: Pictures, tmp_path: Path) -> None:
    path = tmp_path / "a.gif"
    frames = [Image.new("RGB", (8, 8), colour) for colour in ("red", "blue")]
    frames[0].save(path, save_all=True, append_images=frames[1:])
    assert picture(lambda: drawn.image(path, 1)).getpixel((4, 4)) == RED


def test_transparency_is_kept(drawn: Pictures, tmp_path: Path) -> None:
    path = tmp_path / "a.png"
    Image.new("RGBA", (8, 8), (255, 0, 0, 0)).save(path)
    assert picture(lambda: drawn.image(path, 1)).getpixel((4, 4))[3] == 0


def test_a_16_bit_image_keeps_its_brightness(drawn: Pictures, tmp_path: Path) -> None:
    path = tmp_path / "a.png"
    Image.new("I;16", (8, 8), 128 * 256).save(path)
    assert abs(picture(lambda: drawn.image(path, 1)).getpixel((4, 4))[0] - 128) <= 1


def test_a_rotated_photo_is_upright_and_scaled_down(drawn: Pictures, tmp_path: Path) -> None:
    path = tmp_path / "a.jpg"
    image = Image.new("RGB", (5000, 2500), "red")
    image.paste("blue", (0, 0, 2500, 2500))
    exif = Image.Exif()
    exif[0x0112] = 6  # the camera was held upright: turn a quarter clockwise
    image.save(path, exif=exif)
    shown = picture(lambda: drawn.image(path, 1))
    assert shown.size == (1000, 2000)
    assert shown.getpixel((500, 100))[2] > 240
    assert shown.getpixel((500, 1900))[0] > 240


def test_a_huge_image_is_refused_before_unpacking(drawn: Pictures, tmp_path: Path) -> None:
    def chunk(name: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))
        )

    path = tmp_path / "bomb.png"
    header = struct.pack(">IIBBBBB", 50_000, 50_000, 8, 2, 0, 0, 0)
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", b"") + chunk(b"IEND", b"")
    )
    assert reason(lambda: drawn.image(path, 1)) == "the image is too large: 50000×50000 pixels"


def test_a_large_file_is_refused_unread(drawn: Pictures, tmp_path: Path) -> None:
    path = tmp_path / "a.png"
    with path.open("wb") as file:
        file.truncate(60_000_000)
    assert reason(lambda: drawn.image(path, 1)) == "the file is too large: 60 MB"


def test_files_that_cannot_be_shown_say_why(drawn: Pictures, tmp_path: Path) -> None:
    whole = io.BytesIO()
    Image.effect_noise((100, 100), 50).save(whole, "PNG")
    damaged, text, pipe = tmp_path / "damaged.png", tmp_path / "text.png", tmp_path / "pipe.png"
    damaged.write_bytes(whole.getvalue()[:2000])
    text.write_text("hello")
    os.mkfifo(pipe)
    assert reason(lambda: drawn.image(tmp_path / "none.png", 1)) == "no such file or directory"
    assert reason(lambda: drawn.image(damaged, 1)) == "the image is damaged"
    assert reason(lambda: drawn.image(text, 1)) == "not an image that can be shown"
    assert reason(lambda: drawn.image(pipe, 1)) == "not a file"


def test_a_link_is_not_followed(drawn: Pictures, tmp_path: Path) -> None:
    Image.new("RGB", (10, 10)).save(tmp_path / "a.png")
    (tmp_path / "link.png").symlink_to(tmp_path / "a.png")
    assert isinstance(wait(lambda: drawn.image(tmp_path / "a.png", 1)), Picture)
    assert "links" in reason(lambda: drawn.image(tmp_path / "link.png", 1))


def test_folders_do_not_use_up_the_open_files(drawn: Pictures, tmp_path: Path) -> None:
    assert reason(lambda: drawn.image(tmp_path, 0)) == "is a directory"
    helper = drawn.helper_pid

    def open_files() -> int:
        listed = subprocess.run(["lsof", "-p", str(helper)], capture_output=True, text=True)
        return len(listed.stdout.splitlines())

    before = open_files()
    for stamp in range(1, 6):
        reason(lambda stamp=stamp: drawn.image(tmp_path, stamp))
    assert open_files() == before


def test_draws_an_svg(drawn: Pictures, tmp_path: Path) -> None:
    path = svg_file(tmp_path, SVG.format('<rect width="10" height="10" fill="red"/>'))
    image = picture(lambda: drawn.image(path, 1))
    assert image.size == (20, 10)
    assert image.getpixel((5, 5)) == RED
    assert image.getpixel((15, 5))[3] == 0


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        ('width="72pt" height="36pt"', (96, 48)),
        ('width="100%" viewBox="0 0 40 30"', (40, 30)),
        ('width="80" viewBox="0 0 40 30"', (80, 60)),
        ('width="1e6" height="5e5"', (2000, 1000)),
        ('width="1e999" height="-3"', (300, 150)),
        ('viewBox="0 0 1 1000000"', (1, 2000)),
    ],
)
def test_an_svg_has_a_sensible_size(
    drawn: Pictures, tmp_path: Path, size: str, expected: tuple[int, int]
) -> None:
    path = svg_file(tmp_path, f'<svg xmlns="http://www.w3.org/2000/svg" {size}/>')
    assert picture(lambda: drawn.image(path, 1)).size == expected


def test_an_svg_loads_no_other_file(drawn: Pictures, tmp_path: Path) -> None:
    red = tmp_path / "red.png"
    Image.new("RGB", (20, 10), "red").save(red)
    nested = SVG.format(f'<image width="20" height="10" href="{red}"/>')
    encoded = base64.b64encode(nested.encode()).decode()
    size = 'width="20" height="10"'
    attacks = {
        "path": f'<image {size} href="{red}"/>',
        "old attribute": f'<image {size} xlink:href="{red}"/>',
        "relative": f'<image {size} href="red.png"/>',
        "address": f'<image {size} href="{red.as_uri()}"/>',
        "filter": f'<filter id="f"><feImage href="{red}"/></filter><rect {size} filter="url(#f)"/>',
        "nested": f'<image {size} href="data:image/svg+xml;base64,{encoded}"/>',
        "entity": f"<image {size} href='&red;'/>",
        "style": f'<style>image {{ href: "{red}"; href: url({red}) }}</style><image {size}/>',
    }
    # The library itself does load files, so the test would notice.
    import resvg_py

    unsafe = resvg_py.svg_to_bytes(svg_string=SVG.format(attacks["path"]))
    assert Image.open(io.BytesIO(unsafe)).convert("RGBA").getpixel((5, 5)) == RED

    doctype = f'<!DOCTYPE svg [<!ENTITY red "{red}">]>'
    for stamp, (name, content) in enumerate(attacks.items()):
        path = svg_file(tmp_path, doctype + SVG.format(content))
        image = picture(lambda path=path, stamp=stamp: drawn.image(path, stamp))
        assert image.getpixel((5, 5)) != RED, name


def test_an_svg_shows_the_images_inside_it(drawn: Pictures, tmp_path: Path) -> None:
    inner = io.BytesIO()
    Image.new("RGB", (20, 10), "blue").save(inner, "PNG")
    data = base64.b64encode(inner.getvalue()).decode()
    path = svg_file(
        tmp_path,
        SVG.format(f'<image width="20" height="10" xlink:href="data:image/png;base64,{data}"/>'),
    )
    assert picture(lambda: drawn.image(path, 1)).getpixel((5, 5)) == BLUE


@pytest.mark.parametrize(
    "source",
    [
        r"x^2 + \beta",
        r"\begin{pmatrix} a & b \\ c & d \end{pmatrix}",
        r"\begin{aligned} a &= b \\ c &= d \end{aligned}",
        r"\text{привіт}",
    ],
)
def test_draws_a_formula_in_the_text_colour(drawn: Pictures, source: str) -> None:
    image = picture(lambda: drawn.formula(source, "#ff8000", 40))
    colours = {pixel for _, pixel in image.getcolors(1 << 20) or []}
    assert (255, 128, 0, 255) in colours
    assert image.getpixel((0, 0))[3] == 0


def test_the_height_of_a_formula_is_that_of_its_text(drawn: Pictures) -> None:
    small = picture(lambda: drawn.formula("x", "#ffffff", 20))
    large = picture(lambda: drawn.formula("x", "#ffffff", 80))
    rows = picture(lambda: drawn.formula(r"\begin{matrix}x\\x\\x\end{matrix}", "#ffffff", 20))
    assert large.height > 3 * small.height
    assert rows.height > 2 * small.height


@pytest.mark.parametrize("cell", [(9, 21), (50, 200)])
def test_a_formula_is_padded_to_whole_cells(drawn: Pictures, cell: tuple[int, int]) -> None:
    source = r"\frac{a}{b}"
    bare = picture(lambda: drawn.formula(source, "#ffffff", 40))
    padded = picture(lambda: drawn.formula(source, "#ffffff", 40, cell))
    width, height = cell
    assert padded.width % width == 0 and 0 <= padded.width - bare.width < width
    assert padded.height % height == 0 and 0 <= padded.height - bare.height < height
    # The same pixels, at the left and in the middle, and nothing else.
    top = (padded.height - bare.height) // 2
    box = (0, top, bare.width, top + bare.height)
    assert padded.crop(box).tobytes() == bare.tobytes()
    assert padded.getchannel("A").getbbox() == (
        lambda left, upper, right, lower: (left, upper + top, right, lower + top)
    )(*bare.getchannel("A").getbbox())


def test_the_cell_size_tells_formulas_apart(drawn: Pictures) -> None:
    widths = [
        picture(lambda cell=cell: drawn.formula("x", "#ffffff", 40, cell)).width
        for cell in ((101, 20), (103, 20), None, (101, 20))
    ]
    assert widths[0] == widths[3] == 101
    assert widths[1] == 103
    assert widths[2] < 101


def test_a_very_wide_formula_is_scaled_down_before_it_is_padded(drawn: Pictures) -> None:
    image = picture(lambda: drawn.formula("x+" * 900 + "x", "#ffffff", 40, (9, 21)))
    assert image.size == (2007, 21)
    assert image.getchannel("A").getbbox()[2] <= 2000


def test_a_very_wide_formula_is_scaled_down(drawn: Pictures) -> None:
    assert picture(lambda: drawn.formula("x+" * 900 + "x", "#ffffff", 40)).width == 2000


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (r"\frac{1}{", "the formula cannot be read"),
        ("", "the formula cannot be read"),
        ("{" * 3000, "the formula cannot be read"),
        (r"x \unknown y", r"unknown command \unknown"),
        ("漢", "the formula has characters that cannot be drawn"),
        ("x" * 5000, "the formula is too long"),
    ],
)
def test_a_formula_that_cannot_be_drawn_says_why(
    drawn: Pictures, source: str, expected: str
) -> None:
    assert reason(lambda: drawn.formula(source, "#ffffff", 40)) == expected


DIAGRAM = "flowchart LR\n A[One] --> B[Two]"


def diagram(
    drawn: Pictures, source: str = DIAGRAM, height: int = 16, background: str = "#111111"
) -> Picture:
    result = wait(lambda: drawn.diagram(source, "#dddddd", background, height))
    assert isinstance(result, Picture), result
    return result


def test_a_diagram_has_twice_the_size_that_fits_its_letters(drawn: Pictures) -> None:
    small, large = diagram(drawn, height=16), diagram(drawn, height=32)
    assert small.scale == large.scale == 2
    assert abs(large.width - 2 * small.width) <= 2
    assert abs(large.height - 2 * small.height) <= 2
    # Two boxes of 152 and a line of 48 between them, with a margin.
    assert 340 < small.width / small.scale < 400
    image = Image.open(io.BytesIO(small.png)).convert("RGBA")
    assert image.size == (small.width, small.height)
    assert image.getpixel((0, 0))[3] == 0


@pytest.mark.parametrize("direction", ["LR", "TD"])
def test_a_large_diagram_has_a_limited_number_of_pixels(drawn: Pictures, direction: str) -> None:
    chain = "\n".join(f"n{i} --> n{i + 1}" for i in range(100))
    made = diagram(drawn, f"flowchart {direction}\n{chain}", 20)
    assert 0 < made.scale < 2
    assert made.width * made.height <= 4_000_000
    assert max(made.width, made.height) <= 10_000


def test_rounding_does_not_go_above_the_limit(drawn: Pictures) -> None:
    source = (Path(__file__).parent / "diagrams" / "flowchart.mmd").read_text()
    for height in range(30, 36):
        made = diagram(drawn, source, height)
        assert 3_980_000 < made.width * made.height <= 4_000_000


def test_a_solid_diagram_has_its_background(drawn: Pictures) -> None:
    result = wait(lambda: drawn.diagram(DIAGRAM, "#222222", "#ffffff", 16, solid=True))
    assert isinstance(result, Picture)
    image = Image.open(io.BytesIO(result.png))
    assert image.mode == "RGB"
    assert image.size == (result.width, result.height)
    assert image.getpixel((0, 0)) == (255, 255, 255)


def test_colours_tell_diagrams_apart(drawn: Pictures) -> None:
    assert diagram(drawn).png != diagram(drawn, background="#0000aa").png


def test_other_pictures_have_their_own_size(drawn: Pictures) -> None:
    made = wait(lambda: drawn.formula("x", "#ffffff", 40))
    assert isinstance(made, Picture) and made.scale == 1


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("flowchart TD\n A[open", "line 2: Unterminated node label (missing `]`)"),
        ("nothing", "not a kind of diagram that is known"),
        ("flowchart TD", "the diagram is empty"),
        ("flowchart TD\n" + "%% long\n" * 20_000, "the diagram is too large"),
    ],
)
def test_a_diagram_that_cannot_be_drawn_says_why(
    drawn: Pictures, source: str, expected: str
) -> None:
    assert reason(lambda: drawn.diagram(source, "#dddddd", "#111111", 16)) == expected


def test_a_diagram_loads_no_other_file(drawn: Pictures, tmp_path: Path) -> None:
    red = tmp_path / "red.png"
    Image.new("RGB", (200, 200), "red").save(red)
    for address in (red, red.as_uri()):
        attacks = [
            f'flowchart TD\n A@{{ img: "{address}", label: "x", w: 200, h: 200 }}',
            f"flowchart TD\n A[\"<img src='{address}' width='200' height='200'/> x\"]",
            f'flowchart TD\n A[x]\n click A href "{address}"',
            f"flowchart TD\n A[x]\n style A fill:url({address})",
            f'%%{{init: {{"themeCSS": "rect {{ fill: url({address}) }}"}}}}%%\nflowchart TD\n A[x]',
        ]
        for source in attacks:
            result = wait(lambda source=source: drawn.diagram(source, "#dddddd", "#111111", 16))
            if isinstance(result, Picture):
                image = Image.open(io.BytesIO(result.png)).convert("RGBA")
                assert RED not in {pixel for _, pixel in image.getcolors(1 << 22) or []}, source


def test_a_damaged_diagram_does_not_stop_the_next_one(drawn: Pictures) -> None:
    for source in ("flowchart TD\n A[\0", "\ud800", "%%{init: {", "---\n", "subgraph a\n" * 3000):
        wait(lambda source=source: drawn.diagram(source, "#dddddd", "#111111", 16))
    assert diagram(drawn).width > 0


def test_poll_says_once_that_something_is_new(drawn: Pictures) -> None:
    assert not drawn.poll()
    assert drawn.formula("x", "#ffffff", 40) is None
    assert wait_until(drawn.poll, 30)
    assert not drawn.poll()
    assert isinstance(drawn.formula("x", "#ffffff", 40), Picture)


def test_a_new_stamp_draws_the_file_again(drawn: Pictures, tmp_path: Path) -> None:
    path = tmp_path / "a.png"
    Image.new("RGB", (8, 8), "red").save(path)
    assert picture(lambda: drawn.image(path, 1)).getpixel((4, 4)) == RED
    Image.new("RGB", (8, 8), "blue").save(path)
    assert picture(lambda: drawn.image(path, 2)).getpixel((4, 4)) == BLUE
    assert picture(lambda: drawn.image(path, 1)).getpixel((4, 4)) == RED


def test_what_was_asked_last_is_drawn_first(drawn: Pictures) -> None:
    sources = [f"x_{{{number}}}" for number in range(200)]
    for source in sources:
        assert drawn.formula(source, "#ffffff", 40) is None
    wait(lambda: drawn.formula(sources[-1], "#ffffff", 40))
    assert drawn.formula(sources[1], "#ffffff", 40) is None


def test_the_cache_is_bounded(drawn: Pictures, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pictures, "_MAX_KEPT", 2)
    for source in "abc":
        wait(lambda source=source: drawn.formula(source, "#ffffff", 40))
    assert drawn.formula("c", "#ffffff", 40) is not None
    assert drawn.formula("b", "#ffffff", 40) is not None
    assert drawn.formula("a", "#ffffff", 40) is None


def test_the_cache_is_bounded_in_bytes(drawn: Pictures, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pictures, "_MAX_KEPT_BYTES", 1)
    for source in "ab":
        wait(lambda source=source: drawn.formula(source, "#ffffff", 40))
    assert drawn.formula("b", "#ffffff", 40) is not None
    assert drawn.formula("a", "#ffffff", 40) is None


def test_a_slow_picture_is_given_up_and_the_next_one_drawn(
    drawn: Pictures, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wait(lambda: drawn.formula("x", "#ffffff", 40))
    helper = drawn.helper_pid
    assert helper is not None
    monkeypatch.setattr(pictures, "TIMEOUT", 1.0)
    path = svg_file(tmp_path, SLOW_SVG)
    assert reason(lambda: drawn.image(path, 1)) == "it takes too long to draw"
    assert group(helper) == []
    monkeypatch.undo()
    assert isinstance(wait(lambda: drawn.formula("y", "#ffffff", 40)), Picture)


def test_a_helper_that_died_is_started_again(drawn: Pictures) -> None:
    wait(lambda: drawn.formula("x", "#ffffff", 40))
    helper = drawn.helper_pid
    assert helper is not None
    os.kill(helper, signal.SIGKILL)
    assert isinstance(wait(lambda: drawn.formula("y", "#ffffff", 40)), Picture)
    assert group(helper) == []


def test_close_ends_a_busy_helper_promptly(tmp_path: Path) -> None:
    made = Pictures()
    path = svg_file(tmp_path, SLOW_SVG)
    wait(lambda: made.formula("x", "#ffffff", 40))
    helper = made.helper_pid
    assert helper is not None
    made.image(path, 1)
    time.sleep(0.3)
    start = time.monotonic()
    made.close()
    assert time.monotonic() - start < 1
    assert group(helper) == []
    assert made.image(path, 2) is None
    made.close()


def test_nothing_is_started_before_the_first_request() -> None:
    made = Pictures()
    assert made.helper_pid is None
    made.close()


@pytest.mark.parametrize("busy", [False, True])
def test_the_helper_ends_when_the_pane_is_killed(tmp_path: Path, busy: bool) -> None:
    path = svg_file(tmp_path, SLOW_SVG)
    pane = textwrap.dedent(f"""
        import time
        from zoshyt.pictures import Pictures
        made = Pictures()
        while made.formula("x", "#ffffff", 40) is None:
            time.sleep(0.01)
        if {busy}:
            made.image({path!r}, 1)
            time.sleep(0.5)
        print(made.helper_pid, flush=True)
        time.sleep(60)
    """)
    with subprocess.Popen([sys.executable, "-c", pane], stdout=subprocess.PIPE) as process:
        assert process.stdout is not None
        helper = int(process.stdout.readline())
        assert alive(helper)
        process.kill()
    try:
        assert wait_until(lambda: group(helper) == [], 2)
    finally:
        for pid in group(helper):
            os.kill(pid, signal.SIGKILL)


def test_the_libraries_are_loaded_only_in_the_helper() -> None:
    libraries = {"PIL", "ziamath", "resvg_py", "merman"}
    code = f"import sys, zoshyt.pictures; print({libraries} & set(sys.modules))"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "set()"
