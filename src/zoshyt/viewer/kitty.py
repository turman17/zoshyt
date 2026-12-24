"""Draw PNG images with the Kitty graphics protocol.

Each PNG is sent to the terminal once; scrolling only sends a new source rectangle. Every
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
_QUERY_ID = 31
# Ask whether a 1x1 image would be accepted, then for the cell size in pixels.
_QUERY = b"\x1b_Gi=%d,s=1,v=1,a=q,t=d,f=24;AAAA\x1b\\\x1b[16t" % _QUERY_ID
_GRAPHICS_REPLY = re.compile(rb"\x1b_Gi=%d[^;\x1b]*;([^\x1b]*)\x1b\\" % _QUERY_ID)
_CELL_REPLY = re.compile(rb"\x1b\[6;(\d+);(\d+)t")


def detect_cell_size(in_fd: int, out_fd: int, timeout: float = 0.5) -> CellSize | None:
    """Return the cell size in pixels, or None if the terminal cannot show images.

    The terminal must already be in cbreak or raw mode without echo. Keys pressed during the
    query are lost. Call again after a resize: the font size may have changed.
    """
    os.write(out_fd, _QUERY)
    reply = b""
    deadline = time.monotonic() + timeout
    while (left := deadline - time.monotonic()) > 0 and select.select([in_fd], [], [], left)[0]:
        data = os.read(in_fd, 1024)
        if not data:
            break
        reply += data
        graphics, cell = _GRAPHICS_REPLY.search(reply), _CELL_REPLY.search(reply)
        if graphics and cell:
            height, width = int(cell[1]), int(cell[2])
            return CellSize(width, height) if graphics[1] == b"OK" and width and height else None
    return None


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
        self._ids: dict[bytes, int] = {}
        self._placed: set[tuple[int, int]] = set()
        # Other programs may share the terminal's ids, so do not start at 1.
        self._next_id = random.randrange(1 << 10, 1 << 31)

    def frame(self, plots: Iterable[tuple[bytes, int, Slice]]) -> bytes:
        """Show exactly these (png, left column, slice) plots; remove any others.

        Write the frame's text first: text drawn over a plot can erase it. For the same reason
        every visible plot is placed again in each frame. Moves the cursor.
        """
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
        return b"".join(uploads + removed + places)

    def keep_only(self, pngs: Collection[bytes]) -> bytes:
        """Free the images that are not in `pngs`; call after the notebook changes."""
        gone = self._ids.keys() - set(pngs)
        ids = {self._ids.pop(png) for png in gone}
        self._placed = {(i, p) for i, p in self._placed if i not in ids}
        return b"".join(_command(f"a=d,d=I,i={i}") for i in sorted(ids))

    def clear(self) -> bytes:
        """Remove and free every image; call before leaving the terminal."""
        return self.keep_only(())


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
