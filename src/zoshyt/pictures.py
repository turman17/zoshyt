"""Turn image files, SVG, formulas and diagrams into PNG, in a helper process.

The pane never waits for a picture, and one that takes too long is given up by ending the helper:
the libraries cannot be interrupted in any other way. They are imported only in the helper, so the
rest of zoshyt starts without them.

What is drawn is untrusted. Sizes are checked before anything is unpacked, and an SVG loads nothing
from outside itself.
"""

import base64
import io
import json
import math
import os
import re
import signal
import stat
import subprocess
import sys
import threading
from collections.abc import Hashable
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import unquote_to_bytes
from xml.etree import ElementTree

if TYPE_CHECKING:
    from PIL.Image import Image

TIMEOUT = 10.0  # seconds for one picture
MAX_SIDE = (
    2000  # pixels of a picture, without padding; the terminal holds it with 4 bytes per pixel
)
MAX_FORMULA = 4000  # characters
MAX_DIAGRAM = 100_000  # characters
_MAX_FILE = 50_000_000
_MAX_SVG = 10_000_000
_MAX_PIXELS = 100_000_000
# Of a diagram. It may be long and narrow, but terminals refuse images with a longer side.
_MAX_DIAGRAM_PIXELS = 4_000_000
_MAX_DIAGRAM_SIDE = 10_000
_DIAGRAM_SCALE = 2.0  # to stay sharp when it is shown larger
# What is kept, and also how many requests may wait.
_MAX_KEPT = 1000
_MAX_KEPT_BYTES = 128_000_000

_SVG = "{http://www.w3.org/2000/svg}svg"
_LENGTH = re.compile(r"\s*\+?(\d+\.?\d*(?:e[+-]?\d+)?|\.\d+(?:e[+-]?\d+)?)\s*([a-z]*)\s*", re.I)
_UNITS = {
    **{"": 1.0, "px": 1.0, "pt": 4 / 3, "pc": 16.0, "em": 16.0, "ex": 8.0},
    **{"in": 96.0, "cm": 96 / 2.54, "mm": 96 / 25.4},
}
_COMMAND = re.compile(r"\\[A-Za-z]+")


@dataclass(frozen=True)
class Picture:
    png: bytes
    width: int
    height: int
    scale: float = 1.0  # pixels of the PNG for each pixel of the size it is meant to have


@dataclass(frozen=True)
class PictureError:
    """Why there is no picture, as a few words that are safe to print."""

    reason: str


type Result = Picture | PictureError
# What to draw and its arguments, for the helper; then what only tells two requests apart.
type _Request = tuple[tuple[str | int | tuple[int, int] | None, ...], Hashable]


class Pictures:
    """Draws pictures one at a time in the background, and keeps the ones used last.

    Asking returns None until the picture is there. What was asked last is drawn first, so ask
    again for what is on the screen. Ask only for what is near the screen: pictures above the
    limit are forgotten, and drawn again when asked for.
    """

    def __init__(self) -> None:
        self._changed = threading.Condition()  # guards everything below
        self._kept: dict[_Request, Result] = {}  # the most recently used last
        self._wanted: dict[_Request, None] = {}  # the most urgent last
        self._drawing: _Request | None = None
        self._new = False
        self._closed = False
        self._thread: threading.Thread | None = None
        self._helper: subprocess.Popen[bytes] | None = None
        self._held = -1  # our end of the helper's lifeline

    @property
    def helper_pid(self) -> int | None:
        """The helper, which leads its own process group, or None if it is not running."""
        with self._changed:
            return self._helper.pid if self._helper else None

    def image(self, path: str | os.PathLike[str], stamp: Hashable) -> Result | None:
        """Return the image or SVG in a file; a new `stamp` means that the file has changed.

        A path that ends in a link is not followed: resolve it first.
        """
        return self._ask((("image", os.path.abspath(path)), stamp))

    def formula(
        self, source: str, colour: str, height: int, cell: tuple[int, int] | None = None
    ) -> Result | None:
        """Return a LaTeX formula in a colour such as `#dddddd`, on a transparent background.

        `height` is the font size in pixels: a matrix or a fraction is higher than that.
        With `cell`, the width and height of a terminal cell in pixels, it is padded to whole
        cells, so that the terminal does not stretch it: at the right, and evenly above and below.
        """
        if len(source) > MAX_FORMULA:
            return PictureError("the formula is too long")
        return self._ask((("formula", source, colour, height, cell), None))

    def diagram(
        self, source: str, colour: str, background: str, height: int, solid: bool = False
    ) -> Result | None:
        """Return a Mermaid diagram in shades between two colours such as `#dddddd`.

        `height` is the size of its letters in pixels. The picture has `scale` times the size that
        follows from it. It is transparent, unless it is to be `solid` or the diagram chooses a
        theme of its own.
        """
        if len(source) > MAX_DIAGRAM:
            return PictureError("the diagram is too large")
        return self._ask((("diagram", source, colour, background, height, solid), None))

    def poll(self) -> bool:
        """Return whether a picture has become ready since the last call."""
        with self._changed:
            new, self._new = self._new, False
            return new

    def close(self) -> None:
        """End the helper, also in the middle of a picture. Nothing is drawn after this."""
        with self._changed:
            self._closed = True
            self._wanted.clear()
            if self._helper:
                _kill(self._helper)
            self._changed.notify_all()
        if self._thread:
            self._thread.join()

    def _ask(self, request: _Request) -> Result | None:
        with self._changed:
            if (result := self._kept.pop(request, None)) is not None:
                self._kept[request] = result
                return result
            if self._closed or request == self._drawing:
                return None
            self._wanted.pop(request, None)
            self._wanted[request] = None
            if len(self._wanted) > _MAX_KEPT:
                del self._wanted[next(iter(self._wanted))]
            if self._thread is None:
                self._thread = threading.Thread(target=self._work, daemon=True)
                self._thread.start()
            self._changed.notify_all()
            return None

    def _work(self) -> None:
        while True:
            with self._changed:
                self._changed.wait_for(lambda: self._wanted or self._closed)
                if self._closed:
                    break
                request, _ = self._wanted.popitem()
                self._drawing = request
            result = self._draw(request)
            with self._changed:
                self._drawing = None
                self._new = True
                self._keep(request, result)
        self._end()

    def _keep(self, request: _Request, result: Result) -> None:
        self._kept[request] = result
        size = sum(len(kept.png) for kept in self._kept.values() if isinstance(kept, Picture))
        while len(self._kept) > max(1, _MAX_KEPT) or (
            size > _MAX_KEPT_BYTES and len(self._kept) > 1
        ):
            oldest = self._kept.pop(next(iter(self._kept)))
            size -= len(oldest.png) if isinstance(oldest, Picture) else 0

    def _draw(self, request: _Request) -> Result:
        used = self._helper is not None
        try:
            result = self._try(request)
            if result is None and used:  # the helper may have ended before this request
                result = self._try(request)
        except OSError as e:
            return PictureError(f"cannot start the helper: {e.strerror}")
        return result or PictureError("cannot be drawn")

    def _try(self, request: _Request) -> Result | None:
        """Return None if the helper ended. Raises OSError if it cannot be started."""
        helper = self._start()
        late = threading.Event()

        def give_up() -> None:
            late.set()
            _kill(helper)

        timer = threading.Timer(TIMEOUT, give_up)
        timer.daemon = True
        timer.start()
        try:
            result = _exchange(helper, request)
        except (OSError, ValueError):  # it ended, perhaps in the middle of its answer
            result = None
        timer.cancel()
        timer.join()  # it must not end the helper during the next picture
        if result is None or late.is_set():
            self._end()
        if result is None and late.is_set():
            return PictureError("it takes too long to draw")
        return result

    def _start(self) -> subprocess.Popen[bytes]:
        """Return the running helper; start one if there is none."""
        if self._helper and self._helper.poll() is None:
            return self._helper
        self._end()
        lifeline, held = os.pipe()  # nothing is sent: it closes when the pane ends, however it ends
        try:
            helper = subprocess.Popen(
                # -P: never import from the current folder, which is not trusted.
                [sys.executable, "-P", "-m", "zoshyt.pictures", str(lifeline)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                pass_fds=(lifeline,),
                start_new_session=True,  # to end it with its guard, and keep Ctrl+C away from it
            )
        except OSError:
            os.close(held)
            raise
        finally:
            os.close(lifeline)
        with self._changed:
            self._helper, self._held = helper, held
            if self._closed:  # `close` came too early to see it
                _kill(helper)
        return helper

    def _end(self) -> None:
        with self._changed:
            helper, self._helper = self._helper, None
            if helper is None:
                return
            _kill(helper)
            os.close(self._held)
        for pipe in (helper.stdin, helper.stdout):
            with suppress(OSError):  # an unsent request
                if pipe:
                    pipe.close()
        helper.wait()


def _kill(helper: subprocess.Popen[bytes]) -> None:
    # macOS refuses when only processes that have already ended are left.
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(helper.pid, signal.SIGKILL)


def _exchange(helper: subprocess.Popen[bytes], request: _Request) -> Result:
    """Send a request and wait for the answer. Raises OSError or ValueError if there is none."""
    assert helper.stdin and helper.stdout
    helper.stdin.write(json.dumps(request[0]).encode() + b"\n")
    helper.stdin.flush()
    answer = json.loads(helper.stdout.readline())
    if isinstance(answer, str):
        return PictureError(answer)
    width, height, scale, length = answer
    png = helper.stdout.read(length)
    if len(png) < length:
        raise ValueError("the answer is cut off")
    return Picture(png, width, height, scale)


# From here on: the helper process.


class _Refused(Exception):
    """Carries the reason for a `PictureError`."""


def main() -> None:
    """Answer requests, one JSON line each, until the pane closes the pipe."""
    _start_guard(int(sys.argv[1]))
    answers = os.fdopen(os.dup(1), "wb")
    with open(os.devnull, "wb") as nothing:
        os.dup2(nothing.fileno(), 1)  # a library that prints must not disturb the answers
    draw = {"image": _file, "formula": _formula, "diagram": _diagram}
    for line in sys.stdin.buffer:
        kind, *arguments = json.loads(line)
        try:
            picture = draw[kind](*arguments)
        except _Refused as e:
            answers.write(json.dumps(str(e)).encode() + b"\n")
        except Exception:  # whatever a library raises on bad input
            answers.write(json.dumps("cannot be drawn").encode() + b"\n")
        else:
            header = [picture.width, picture.height, picture.scale, len(picture.png)]
            answers.write(json.dumps(header).encode() + b"\n" + picture.png)
        answers.flush()


def _start_guard(lifeline: int) -> None:
    """Start a process that ends the helper when the pane is gone.

    The helper cannot notice it while a library is busy, as that may block all its threads.
    """
    if os.fork():
        return
    os.close(1)  # or the pane would not notice that the helper has ended
    os.read(lifeline, 1)  # returns when the other end is closed
    os.killpg(0, signal.SIGKILL)


def _file(path: str) -> Picture:
    from PIL import UnidentifiedImageError

    data = _read(path)
    try:
        image = _open(data)
    except UnidentifiedImageError:
        return _svg_file(data)
    return _finish(image)


def _read(path: str) -> bytes:
    try:
        with open(path, "rb", opener=_open_at_once) as file:
            status = os.fstat(file.fileno())
            if not stat.S_ISREG(status.st_mode):
                raise _Refused("not a file")
            if status.st_size > _MAX_FILE:
                raise _Refused(f"the file is too large: {status.st_size / 1e6:.0f} MB")
            return file.read(_MAX_FILE)
    except OSError as e:
        raise _Refused((e.strerror or "the file cannot be read").lower()) from e


def _open_at_once(path: str, flags: int) -> int:
    """Open a file; a named pipe too, without waiting for its other end.

    Not a link: the caller has checked where the path leads, and it may have changed since.
    """
    return os.open(path, flags | os.O_NONBLOCK | os.O_NOFOLLOW)


def _open(data: bytes) -> "Image":
    """Read an image's header, and refuse it if it is too large to unpack."""
    from PIL import Image

    Image.MAX_IMAGE_PIXELS = None  # the check below replaces Pillow's
    image = Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "GIF", "WEBP"))
    if image.width * image.height > _MAX_PIXELS:
        raise _Refused(f"the image is too large: {image.width}×{image.height} pixels")
    return image


def _finish(image: "Image") -> Picture:
    from PIL import Image, ImageOps

    try:
        image.draft(None, (MAX_SIDE, MAX_SIDE))  # a large JPEG is unpacked at a smaller size
        image.load()
    except Exception as e:
        raise _Refused("the image is damaged") from e
    if image.mode.startswith("I"):  # 16 bits, which `convert` would cut off at 255
        image = image.convert("F").point(lambda value: value * (1 / 256) + 0).convert("L")
    exif = image.getexif()
    image = image.convert("RGBA" if image.has_transparency_data else "RGB")
    image.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
    image.info = {"exif": exif.tobytes()} if exif else {}
    image = ImageOps.exif_transpose(image)
    image.info = {}
    png = io.BytesIO()
    image.save(png, "PNG")
    return Picture(png.getvalue(), image.width, image.height)


def _svg_file(data: bytes) -> Picture:
    if len(data) > _MAX_SVG:
        raise _Refused("not an image that can be shown")
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError as e:
        damaged = b"<svg" in data[:10_000]
        raise _Refused("the SVG is damaged" if damaged else "not an image that can be shown") from e
    if root.tag != _SVG:
        raise _Refused("not an image that can be shown")
    return _svg(root)


def _svg(
    root: ElementTree.Element, system_fonts: bool = True, scale: float | None = None
) -> Picture:
    """Draw an SVG in its own size within the limit, or with `scale` pixels for each unit."""
    import resvg_py

    _keep_inside(root)
    width, height = _set_size(root, scale)
    # Written anew from the checked elements: the library sees no entities or other surprises.
    text = ElementTree.tostring(root, encoding="unicode")
    try:
        png = resvg_py.svg_to_bytes(svg_string=text, skip_system_fonts=not system_fonts)
    except ValueError as e:
        raise _Refused("the SVG cannot be drawn") from e
    return Picture(png, width, height)


def _keep_inside(root: ElementTree.Element) -> None:
    """Remove every reference that leads out of the SVG; the library would load local files."""
    pixels = 0
    for element in root.iter():
        for name, value in list(element.attrib.items()):
            if name.rpartition("}")[2].lower() != "href" or value.strip().startswith("#"):
                continue
            del element.attrib[name]
            if (image := _embedded(value)) is not None:
                data, size = image
                pixels += size
                if pixels > _MAX_PIXELS:
                    raise _Refused("the images in the SVG are too large")
                encoded = base64.b64encode(data).decode()
                # The library looks at the data, not at this type.
                element.set(name, f"data:image/png;base64,{encoded}")


def _embedded(address: str) -> tuple[bytes, int] | None:
    """Return the image in a `data:` address and its number of pixels.

    None for anything else, also for an SVG, which could have references of its own.
    """
    head, comma, body = address.strip().partition(",")
    if not comma or not head.lower().startswith("data:"):
        return None
    try:
        data = unquote_to_bytes(body)
        if head.lower().endswith("base64"):
            data = base64.b64decode(data)
        image = _open(data)
    except (OSError, ValueError):
        return None
    return data, image.width * image.height


def _set_size(root: ElementTree.Element, scale: float | None) -> tuple[int, int]:
    """Give the SVG a size in whole pixels, and return it: see `_svg`."""
    view = _view_box(root.get("viewBox", ""))
    width, height = _length(root.get("width")), _length(root.get("height"))
    # Where the SVG does not say, the shape of the view, else what browsers use.
    shape = view or (300.0, 150.0)
    if width is None and height is None:
        width, height = shape
    elif width is None:
        width = height * shape[0] / shape[1] if view else shape[0]
    elif height is None:
        height = width * shape[1] / shape[0] if view else shape[1]
    if view is None:
        root.set("viewBox", f"0 0 {width} {height}")
    if scale is None:
        scale = min(1.0, MAX_SIDE / max(width, height))
        size = max(1, round(width * scale)), max(1, round(height * scale))
    else:  # rounding up could go above the limit of the caller
        size = max(1, int(width * scale)), max(1, int(height * scale))
    root.set("width", str(size[0]))
    root.set("height", str(size[1]))
    return size


def _length(text: str | None) -> float | None:
    """Return a length in pixels, or None if it is missing, relative or makes no sense."""
    found = _LENGTH.fullmatch(text or "")
    unit = _UNITS.get(found[2].lower()) if found else None
    if found is None or unit is None:
        return None
    return _sensible(float(found[1]) * unit)


def _view_box(text: str) -> tuple[float, float] | None:
    try:
        _, _, width, height = map(float, text.replace(",", " ").split())
    except ValueError:
        return None
    return (width, height) if _sensible(width) and _sensible(height) else None


def _sensible(length: float) -> float | None:
    return length if math.isfinite(length) and 1e-6 < length < 1e15 else None


def _formula(source: str, colour: str, height: int, cell: tuple[int, int] | None) -> Picture:
    import ziamath

    try:
        formula = ziamath.Latex(source, size=height, color=colour)
        root = ElementTree.fromstring(formula.svg())
    except Exception as e:
        raise _Refused("the formula cannot be read") from e
    # The library draws the name of a command that it does not know.
    for element in formula.mathml.iter():
        if unknown := _COMMAND.search(element.text or ""):
            raise _Refused(f"unknown command {unknown[0][:30]}")
    # Glyph 0 of a font is the box for a missing character.
    if any(element.get("id", "").endswith("_0") for element in root.iter()):
        raise _Refused("the formula has characters that cannot be drawn")
    picture = _svg(root, system_fonts=False)
    return _pad(picture, *cell) if cell else picture


def _diagram(source: str, colour: str, background: str, height: int, solid: bool) -> Picture:
    from zoshyt import diagram

    try:
        root = diagram.to_svg(source, colour, background)
    except diagram.DiagramError as e:
        raise _Refused(str(e)) from e
    view = _view_box(root.get("viewBox", ""))
    if view is None or max(view) <= 16:  # only the margins
        raise _Refused("the diagram is empty")
    own = height / diagram.LETTER
    wide, high = view[0] * own, view[1] * own
    scale = min(
        _DIAGRAM_SCALE,
        math.sqrt(_MAX_DIAGRAM_PIXELS / (wide * high)),
        _MAX_DIAGRAM_SIDE / max(wide, high),
    )
    drawn = _svg(root, scale=own * scale)
    png = _on(background, drawn.png) if solid else drawn.png
    return Picture(png, drawn.width, drawn.height, scale)


def _on(background: str, png: bytes) -> bytes:
    """Fill what is transparent."""
    from PIL import Image

    drawn = Image.open(io.BytesIO(png)).convert("RGBA")
    filled = Image.alpha_composite(Image.new("RGBA", drawn.size, background), drawn)
    result = io.BytesIO()
    filled.convert("RGB").save(result, "PNG")
    return result.getvalue()


def _pad(picture: Picture, cell_width: int, cell_height: int) -> Picture:
    """Add transparent pixels up to whole cells: at the right, and evenly above and below."""
    from PIL import Image

    width = math.ceil(picture.width / cell_width) * cell_width
    height = math.ceil(picture.height / cell_height) * cell_height
    padded = Image.new("RGBA", (width, height))
    drawn = Image.open(io.BytesIO(picture.png)).convert("RGBA")
    padded.paste(drawn, (0, (height - picture.height) // 2))
    png = io.BytesIO()
    padded.save(png, "PNG")
    return Picture(png.getvalue(), width, height)


if __name__ == "__main__":
    main()
