"""Ask the terminal what it can do, and draw PNG images with the Kitty graphics protocol.

A PNG stays in the terminal while there is room; scrolling only sends a new source rectangle. Every
command suppresses the terminal's reply (`q=2`), because replies would arrive as key presses.
Protocol: https://sw.kovidgoyal.net/kitty/graphics-protocol/
"""

import base64
import os
import random
import re
import select
import time
from collections import Counter
from collections.abc import Collection, Iterable

from zoshyt.viewer.layout import CellSize, ImageSize, Slice

_CHUNK = 4096
# What the images may take in the terminal, which holds them decoded: 4 bytes per pixel. Above
# its own limit (320 MB in Kitty), a terminal silently deletes images.
_MAX_BYTES = 64_000_000
_QUERY_ID = 31
# Ask whether a 1x1 image would be accepted, then for the cell size in pixels.
_QUERY = b"\x1b_Gi=%d,s=1,v=1,a=q,t=d,f=24;AAAA\x1b\\\x1b[16t" % _QUERY_ID
_GRAPHICS_REPLY = re.compile(rb"\x1b_Gi=%d[^;\x1b]*;([^\x1b]*)\x1b\\" % _QUERY_ID)
_CELL_REPLY = re.compile(rb"\x1b\[6;(\d+);(\d+)t")
# Ask for a colour, then for the terminal's type. Every terminal answers the second, so there is no
# need to wait for one that does not know the first.
_COLOUR_QUERY = b"\x1b]%d;?\x1b\\\x1b[c"
_TEXT, _BACKGROUND = 10, 11
_COLOUR_REPLY = (
    rb"\x1b\]%d;rgb:([0-9a-fA-F]{2})[0-9a-fA-F]{0,2}/([0-9a-fA-F]{2})[0-9a-fA-F]{0,2}"
    rb"/([0-9a-fA-F]{2})[0-9a-fA-F]{0,2}(?:\x07|\x1b\\)"
)
_TYPE_REPLY = re.compile(rb"\x1b\[\?[\d;]*c")


def detect_cell_size(
    in_fd: int, out_fd: int, timeout: float = 0.5
) -> tuple[CellSize | None, bytes]:
    """Return the cell size in pixels, or None if the terminal cannot show images.

    The second value is all other input that arrived meanwhile, such as keys.

    The terminal must already be in cbreak or raw mode without echo. Call again after a resize:
    the font size may have changed.
    """
    os.write(out_fd, _QUERY)
    size, reply = None, b""
    deadline = time.monotonic() + timeout
    while (left := deadline - time.monotonic()) > 0 and select.select([in_fd], [], [], left)[0]:
        data = os.read(in_fd, 1024)
        if not data:
            break
        reply += data
        graphics, cell = _GRAPHICS_REPLY.search(reply), _CELL_REPLY.search(reply)
        if graphics and cell:
            height, width = int(cell[1]), int(cell[2])
            if graphics[1] == b"OK" and width and height:
                size = CellSize(width, height)
            break
    return size, _CELL_REPLY.sub(b"", _GRAPHICS_REPLY.sub(b"", reply))


def detect_background(
    in_fd: int, out_fd: int, timeout: float = 0.5
) -> tuple[tuple[int, int, int] | None, bytes]:
    """Return the background colour as red, green and blue, or None if the terminal won't tell.

    The second value and the terminal's mode are as for `detect_cell_size`.
    """
    return _detect_colour(_BACKGROUND, in_fd, out_fd, timeout)


def detect_text_colour(
    in_fd: int, out_fd: int, timeout: float = 0.5
) -> tuple[tuple[int, int, int] | None, bytes]:
    """Do the same as `detect_background` for the colour of text."""
    return _detect_colour(_TEXT, in_fd, out_fd, timeout)


def _detect_colour(
    number: int, in_fd: int, out_fd: int, timeout: float
) -> tuple[tuple[int, int, int] | None, bytes]:
    os.write(out_fd, _COLOUR_QUERY % number)
    reply = b""
    deadline = time.monotonic() + timeout
    while (left := deadline - time.monotonic()) > 0 and select.select([in_fd], [], [], left)[0]:
        data = os.read(in_fd, 1024)
        if not data:
            break
        reply += data
        if _TYPE_REPLY.search(reply):
            break
    pattern = re.compile(_COLOUR_REPLY % number)
    found = pattern.search(reply)
    colour = (int(found[1], 16), int(found[2], 16), int(found[3], 16)) if found else None
    return colour, _TYPE_REPLY.sub(b"", pattern.sub(b"", reply))


def png_size(png: bytes) -> ImageSize:
    """Read the pixel size from the PNG header. Raises ValueError if there is none."""
    if len(png) < 24 or png[:8] != b"\x89PNG\r\n\x1a\n" or png[12:16] != b"IHDR":
        raise ValueError("not a PNG image")
    size = ImageSize(int.from_bytes(png[16:20]), int.from_bytes(png[20:24]))
    if not (size.width and size.height):
        raise ValueError("PNG image has no pixels")
    return size


class Images:
    """The images this process has in the terminal.

    Methods return the bytes to write, and assume that they are written, in order.
    """

    def __init__(self) -> None:
        self._ids: dict[bytes, int] = {}  # the most recently shown last
        self._placed: set[tuple[int, int]] = set()
        # Other programs may share the terminal's ids, so do not start at 1.
        self._next_id = random.randrange(1 << 10, 1 << 31)

    def frame(self, plots: Iterable[tuple[bytes, int, Slice]]) -> bytes:
        """Show exactly these (png, left column, slice) plots; remove any others.

        Write the frame's text first: text drawn over a plot can erase it. For the same reason
        every visible plot is placed again in each frame. Moves the cursor.
        """
        plots = list(plots)
        freed = self._make_room({png for png, _, _ in plots})
        uploads, places = [], []
        placed: set[tuple[int, int]] = set()
        uses: Counter[int] = Counter()
        for png, column, part in plots:
            if png not in self._ids:
                self._ids[png] = self._next_id
                self._next_id += 1
                uploads.append(_upload(self._ids[png], png))
            image_id = self._ids[png]
            uses[image_id] += 1
            placement = (image_id, uses[image_id])
            placed.add(placement)
            places.append(_place(*placement, column, part))
        removed = [_command(f"a=d,d=i,i={i},p={p}") for i, p in sorted(self._placed - placed)]
        self._placed = placed
        return b"".join([freed, *uploads, *removed, *places])

    def _make_room(self, visible: set[bytes]) -> bytes:
        """Free the plots shown least recently until all, with the `visible` ones, fit."""
        kept = [png for png in self._ids if png not in visible]
        self._ids = {png: self._ids[png] for png in [*kept, *(visible & self._ids.keys())]}
        size = sum(map(_decoded_bytes, [*kept, *visible]))
        while kept and size > _MAX_BYTES:
            size -= _decoded_bytes(kept.pop(0))
        return self.keep_only([*kept, *visible])

    def keep_only(self, pngs: Collection[bytes]) -> bytes:
        """Free the images that are not in `pngs`; call after the notebook changes."""
        gone = self._ids.keys() - set(pngs)
        ids = {self._ids.pop(png) for png in gone}
        self._placed = {(i, p) for i, p in self._placed if i not in ids}
        return b"".join(_command(f"a=d,d=I,i={i}") for i in sorted(ids))

    def clear(self) -> bytes:
        """Remove and free every image; call before leaving the terminal."""
        return self.keep_only(())


def _decoded_bytes(png: bytes) -> int:
    size = png_size(png)
    return size.width * size.height * 4


def _command(keys: str, payload: bytes = b"") -> bytes:
    body = b";" + payload if payload else b""
    return b"\x1b_G" + keys.encode() + b",q=2" + body + b"\x1b\\"


def _upload(image_id: int, png: bytes) -> bytes:
    data = base64.b64encode(png)
    chunks = [data[i : i + _CHUNK] for i in range(0, len(data), _CHUNK)]
    out = []
    for number, chunk in enumerate(chunks, 1):
        more = f"m={int(number < len(chunks))}"
        out.append(_command(f"a=t,f=100,i={image_id},{more}" if number == 1 else more, chunk))
    return b"".join(out)


def _place(image_id: int, placement_id: int, column: int, part: Slice) -> bytes:
    move = f"\x1b[{part.row + 1};{column + 1}H".encode()
    source = f"x=0,y={part.y},w={part.width},h={part.height}"
    target = f"c={part.columns},r={part.rows},C=1"
    return move + _command(f"a=p,i={image_id},p={placement_id},{source},{target}")
