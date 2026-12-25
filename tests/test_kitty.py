import base64
import os
import pty
import re
import struct
import threading
import time
import tty
import zlib
from collections.abc import Iterator

import pytest

from zoshyt.viewer.kitty import (
    Images,
    detect_background,
    detect_cell_size,
    detect_text_colour,
    png_size,
)
from zoshyt.viewer.layout import CellSize, ImageSize, Slice

FULL = Slice(row=2, columns=80, rows=20, y=0, width=800, height=400)
CROPPED = Slice(row=0, columns=80, rows=15, y=100, width=800, height=300)


def png(width: int, height: int, *, level: int = 0, shade: int = 0) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = struct.pack(">I", zlib.crc32(kind + data))
        return struct.pack(">I", len(data)) + kind + data + crc

    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    pixels = (b"\0" + bytes([shade]) * width) * height
    body = chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(pixels, level))
    return b"\x89PNG\r\n\x1a\n" + body + chunk(b"IEND", b"")


def commands(data: bytes) -> list[tuple[dict[str, str], bytes]]:
    """Return the (keys, payload) of every graphics command in terminal output."""
    found = re.findall(rb"\x1b_G([^;\x1b]*);?([^\x1b]*)\x1b\\", data)
    return [(dict(k.split("=") for k in keys.decode().split(",")), body) for keys, body in found]


def actions(data: bytes) -> list[str]:
    return [keys["a"] for keys, _ in commands(data) if "a" in keys]


def test_png_size_comes_from_the_header() -> None:
    assert png_size(png(640, 480)) == ImageSize(640, 480)


@pytest.mark.parametrize("data", [b"", b"GIF89a" + b"\0" * 30, png(5, 5)[:20], png(0, 5)])
def test_png_size_rejects_data_without_a_usable_png_header(data: bytes) -> None:
    with pytest.raises(ValueError, match="PNG"):
        png_size(data)


def test_upload_is_chunked_and_complete() -> None:
    image = png(200, 100)
    sent = [c for c in commands(Images().frame([(image, 0, FULL)])) if c[0].get("a") != "p"]
    assert len(sent) > 2
    assert all(len(body) <= 4096 for _, body in sent)
    assert [keys["m"] for keys, _ in sent] == ["1"] * (len(sent) - 1) + ["0"]
    assert (sent[0][0]["a"], sent[0][0]["f"]) == ("t", "100")
    assert base64.b64decode(b"".join(body for _, body in sent)) == image


def test_every_command_suppresses_replies() -> None:
    images = Images()
    data = images.frame([(png(200, 100), 0, FULL)]) + images.frame([]) + images.clear()
    assert all(keys["q"] == "2" for keys, _ in commands(data))


def test_slice_is_drawn_at_its_cell_with_its_source_rectangle() -> None:
    data = Images().frame([(png(8, 4), 6, CROPPED)])
    keys, _ = commands(data)[-1]
    wanted = {"a": "p", "x": "0", "y": "100", "w": "800", "h": "300", "c": "80", "r": "15"}
    assert wanted.items() <= keys.items()
    assert keys["C"] == "1"
    # Terminal positions start at 1.
    assert b"\x1b[1;7H\x1b_Ga=p" in data


def test_scrolling_moves_the_same_placement_without_uploading_again() -> None:
    images = Images()
    first = commands(images.frame([(png(8, 4), 0, FULL)]))[-1][0]
    # An equal PNG, as after the notebook is read again.
    second = commands(images.frame([(png(8, 4), 0, CROPPED)]))
    assert [keys["a"] for keys, _ in second] == ["p"]
    assert (second[0][0]["i"], second[0][0]["p"]) == (first["i"], first["p"])


def test_plot_that_left_the_view_is_removed_but_stays_uploaded() -> None:
    images = Images()
    placed = commands(images.frame([(png(8, 4), 0, FULL)]))[-1][0]
    ((gone, _),) = commands(images.frame([]))
    assert (gone["a"], gone["d"], gone["i"], gone["p"]) == ("d", "i", placed["i"], placed["p"])
    assert images.frame([]) == b""
    assert actions(images.frame([(png(8, 4), 0, FULL)])) == ["p"]


def test_same_png_in_two_cells_is_uploaded_once_and_placed_twice() -> None:
    data = Images().frame([(png(8, 4), 0, FULL), (png(8, 4), 0, CROPPED)])
    assert actions(data) == ["t", "p", "p"]
    placements = [keys["p"] for keys, _ in commands(data) if keys.get("a") == "p"]
    assert len(set(placements)) == 2


def test_different_pngs_get_different_ids() -> None:
    data = Images().frame([(png(8, 4), 0, FULL), (png(8, 4, shade=9), 0, CROPPED)])
    assert len({keys["i"] for keys, _ in commands(data) if "i" in keys}) == 2


def test_keep_only_frees_images_that_left_the_notebook() -> None:
    images = Images()
    old, new = png(8, 4), png(8, 4, shade=9)
    old_id = commands(images.frame([(old, 0, FULL)]))[-1][0]["i"]
    images.frame([(new, 0, FULL)])
    ((freed, _),) = commands(images.keep_only([new]))
    assert (freed["a"], freed["d"], freed["i"]) == ("d", "I", old_id)
    assert actions(images.frame([(new, 0, FULL)])) == ["p"]
    assert "t" in actions(images.frame([(old, 0, FULL)]))


def test_clear_frees_every_image_and_forgets_it() -> None:
    images = Images()
    drawn = images.frame([(png(8, 4), 0, FULL), (png(8, 4, shade=9), 0, CROPPED)])
    cleared = commands(images.clear())
    assert {keys["i"] for keys, _ in cleared} == {
        keys["i"] for keys, _ in commands(drawn) if "i" in keys
    }
    assert {keys["d"] for keys, _ in cleared} == {"I"}
    assert images.clear() == b""
    assert actions(images.frame([(png(8, 4), 0, FULL)])) == ["t", "p"]


# 1000x1000 pixels take 4 MB, so 16 of them fit.
BIG = [png(1000, 1000, level=9, shade=i) for i in range(20)]


def held(data: bytes, before: set[str] = frozenset()) -> set[str]:
    """The ids of the images in the terminal after this output."""
    ids = set(before)
    for keys, _ in commands(data):
        if keys.get("a") == "t":
            ids.add(keys["i"])
        elif keys.get("d") == "I":
            ids.remove(keys["i"])
        elif keys.get("a") == "p":
            assert keys["i"] in ids
    return ids


def test_the_plots_shown_least_recently_make_room() -> None:
    images, ids = Images(), set()
    for image in BIG[:16]:
        ids = held(images.frame([(image, 0, FULL)]), ids)
    assert len(ids) == 16
    assert actions(images.frame([(BIG[0], 0, FULL)])).count("t") == 0  # now the most recent
    data = images.frame([(BIG[16], 0, FULL)])
    # Freed first, so that the terminal never holds more than the limit.
    assert [k["a"] + k.get("d", "") for k, _ in commands(data) if "a" in k][:2] == ["dI", "t"]
    assert len(held(data, ids)) == 16
    assert "t" not in actions(images.frame([(BIG[0], 0, FULL)]))
    assert "t" in actions(images.frame([(BIG[1], 0, FULL)]))


def test_visible_plots_are_kept_even_above_the_limit() -> None:
    images = Images()
    everything = [(image, 0, FULL) for image in BIG]
    ids = held(images.frame(everything))
    assert len(ids) == 20
    assert set(actions(images.frame(everything))) == {"p"}
    assert len(held(images.frame(everything[:1]), ids)) == 16


@pytest.fixture
def terminal() -> Iterator[tuple[int, int]]:
    """A pseudo-terminal in raw mode: (terminal side, program side)."""
    outer, inner = pty.openpty()
    tty.setraw(inner)
    yield outer, inner
    os.close(outer)
    os.close(inner)


def answer(terminal_fd: int, *parts: bytes) -> threading.Thread:
    def reply() -> None:
        asked = b""
        while not asked.endswith((b"\x1b[16t", b"\x1b[c")):
            asked += os.read(terminal_fd, 1024)
        for part in parts:
            if b"ID" in part:
                part = part.replace(b"ID", commands(asked)[0][0]["i"].encode())
            os.write(terminal_fd, part)

    thread = threading.Thread(target=reply, daemon=True)
    thread.start()
    return thread


OK = b"\x1b_Gi=ID;OK\x1b\\"
CELL = b"\x1b[6;34;17t"


@pytest.mark.parametrize(
    "parts",
    [(OK, CELL), (CELL, OK), (OK[:4], OK[4:] + CELL[:3], CELL[3:])],
    ids=["in order", "reversed", "split"],
)
def test_detects_kitty_support_and_cell_size(
    terminal: tuple[int, int], parts: tuple[bytes, ...]
) -> None:
    outer, inner = terminal
    thread = answer(outer, *parts)
    assert detect_cell_size(inner, inner, timeout=5) == (CellSize(width=17, height=34), b"")
    thread.join(5)


@pytest.mark.parametrize(
    "parts",
    [(), (CELL,), (OK,), (b"\x1b_Gi=ID;ENOTSUP:no\x1b\\", CELL), (OK, b"\x1b[6;0;0t")],
    ids=["silent", "no graphics", "no cell size", "graphics error", "zero cell size"],
)
def test_no_support_without_both_good_answers(
    terminal: tuple[int, int], parts: tuple[bytes, ...]
) -> None:
    outer, inner = terminal
    thread = answer(outer, *parts)
    assert detect_cell_size(inner, inner, timeout=0.2) == (None, b"")
    thread.join(5)


@pytest.mark.parametrize(
    ("parts", "typed"),
    [
        ((b"q", OK, CELL), b"q"),
        ((OK, b"j", CELL + b"k"), b"jk"),
        ((b"[A" + OK + CELL + b"\x1b[",), b"[A\x1b["),
        ((b"\x1b" + OK + b"[B" + CELL,), b"\x1b[B"),
    ],
    ids=["before", "between", "parts of sequences", "around a reply"],
)
def test_input_during_the_size_query_is_returned(
    terminal: tuple[int, int], parts: tuple[bytes, ...], typed: bytes
) -> None:
    outer, inner = terminal
    thread = answer(outer, *parts)
    assert detect_cell_size(inner, inner, timeout=5) == (CellSize(17, 34), typed)
    thread.join(5)


def test_input_is_returned_even_without_an_answer(terminal: tuple[int, int]) -> None:
    outer, inner = terminal
    thread = answer(outer, b"q")
    assert detect_cell_size(inner, inner, timeout=0.2) == (None, b"q")
    thread.join(5)


DEVICE = b"\x1b[?62;4c"


@pytest.mark.parametrize(
    ("parts", "expected"),
    [
        ((b"\x1b]11;rgb:1f1f/1f1f/2828\x1b\\", DEVICE), ((0x1F, 0x1F, 0x28), b"")),
        ((b"q\x1b]11;rgb:ff/ff/", b"ff\x07j" + DEVICE), ((255, 255, 255), b"qj")),
        ((DEVICE + b"k",), (None, b"k")),
    ],
    ids=["16 bit", "8 bit, split, with keys", "unsupported"],
)
def test_detects_the_background_colour(
    terminal: tuple[int, int],
    parts: tuple[bytes, ...],
    expected: tuple[tuple[int, int, int] | None, bytes],
) -> None:
    outer, inner = terminal
    thread = answer(outer, *parts)
    start = time.monotonic()
    assert detect_background(inner, inner, timeout=5) == expected
    assert time.monotonic() - start < 2.5  # the reply ends the wait, not the timeout
    thread.join(5)


def test_a_silent_terminal_has_no_known_background(terminal: tuple[int, int]) -> None:
    _, inner = terminal
    assert detect_background(inner, inner, timeout=0.1) == (None, b"")


def test_detects_the_text_colour_and_not_a_late_background(terminal: tuple[int, int]) -> None:
    outer, inner = terminal
    late, reply = b"\x1b]11;rgb:0000/0000/0000\x1b\\", b"\x1b]10;rgb:d0d0/e0e0/f0f0\x07"
    os.write(outer, late + reply + b"\x1b[?62c")
    assert detect_text_colour(inner, inner, timeout=5) == ((0xD0, 0xE0, 0xF0), late)
    assert b"\x1b]10;?" in os.read(outer, 1024)
