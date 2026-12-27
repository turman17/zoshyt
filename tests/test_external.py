"""Pictures in a terminal that cannot show them: what the pane says, and what `z` opens."""

import base64
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

import nbformat
import pytest
from nbformat.v4 import new_code_cell, new_markdown_cell, new_notebook, new_output
from test_app import _png as png
from test_watch import Pictures, _add, _press, _settle, _text

from zoshyt import feed
from zoshyt.pictures import PictureError
from zoshyt.viewer import app, external, watch
from zoshyt.viewer.app import View
from zoshyt.viewer.layout import CellSize
from zoshyt.viewer.watch import FeedView

KITTY = "to see it here, use kitty or Ghostty"
FLOW = "graph LR\n  a --> b\n"


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """What was opened in the image viewer, which is there."""
    shown: list[bytes] = []
    monkeypatch.setattr(external, "viewer", lambda: "Preview")
    monkeypatch.setattr(external, "show", lambda data: shown.append(data) or "opening in Preview")
    return shown


@pytest.fixture
def pictures(monkeypatch: pytest.MonkeyPatch) -> Pictures:
    fake = Pictures()
    monkeypatch.setattr(watch, "Pictures", lambda: fake)
    monkeypatch.setattr(app, "Pictures", lambda: fake)
    return fake


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("JUPYTER_RUNTIME_DIR", str(tmp_path / "runtime"))
    folder = tmp_path / "project"
    folder.mkdir()
    return folder


@pytest.fixture
def notebook(root: Path, pictures: Pictures) -> Callable[..., View]:
    def notebook(*cells: object) -> View:
        path = root / "a.ipynb"
        nbformat.write(new_notebook(cells=list(cells)), path)
        view = View(path)
        view.resize(100, 30, None)
        view.poll()
        return view

    return notebook


@pytest.fixture
def show(
    root: Path, pictures: Pictures, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Callable[..., FeedView]:
    monkeypatch.setattr(watch.Watcher, "start", lambda self: None)

    def show(columns: int = 100, lines: int = 40, cell: CellSize | None = None) -> FeedView:
        view = FeedView(root)
        request.addfinalizer(view.close)
        view.resize(columns, lines, cell)
        _settle(view)
        return view

    return show


def _plots(*images: bytes) -> object:
    data = [{"image/png": base64.b64encode(image).decode()} for image in images]
    return new_code_cell("x", outputs=[new_output("display_data", one) for one in data])


def _bodies(view: FeedView | View) -> list[str]:
    return [line[4:].strip() for line in _text(view)]


# Notebooks


def test_z_opens_a_plot_in_the_viewer(notebook: Callable[..., View], opened: list[bytes]) -> None:
    view = notebook(_plots(png(400, 200)))
    assert f"[plot 400×200 · z opens it in Preview · {KITTY}]" in _bodies(view)
    _press(view, "z")
    assert opened == [png(400, 200)]
    assert not view.opened
    assert "opening in Preview" in _text(view)[-1]
    _press(view, "j")
    assert "opening" not in _text(view)[-1]


def test_a_click_opens_the_plot_under_it(
    notebook: Callable[..., View], opened: list[bytes]
) -> None:
    view = notebook(_plots(png(40, 20), png(50, 20)))
    row = next(i for i, line in enumerate(_text(view)) if "plot 50×20" in line)
    assert "a click opens it" in _text(view)[row]
    view.click(row, 10)
    assert opened == [png(50, 20)]


def test_without_a_viewer_only_the_reason_is_shown(notebook: Callable[..., View]) -> None:
    view = notebook(_plots(png(400, 200)), new_markdown_cell(f"```mermaid\n{FLOW}```"))
    assert f"[plot 400×200 · {KITTY}]" in _bodies(view)
    assert not any("diagram" in line or "z opens it" in line for line in _text(view))
    _press(view, "z")
    assert "nothing to open, no images here" in _text(view)[-1]


def test_z_opens_a_diagram_of_a_text_cell(
    notebook: Callable[..., View], pictures: Pictures, opened: list[bytes]
) -> None:
    view = notebook(new_markdown_cell(f"Before\n\n```mermaid\n{FLOW}```"))
    assert f"[diagram · z opens it in Preview · {KITTY}]" in _bodies(view)
    assert "graph LR" in _bodies(view)
    _press(view, "z")
    assert "drawing…" in _text(view)[-1]
    assert opened == []
    pictures.add(FLOW)
    view.poll()
    assert opened == [pictures.there[FLOW].png]
    view.poll()
    assert len(opened) == 1
    # Dark on white, whatever the colours of the terminal are.
    assert pictures.backgrounds == {"#ffffff"}


# The feed


def test_z_opens_an_image_of_the_feed(
    root: Path, show: Callable[..., FeedView], pictures: Pictures, opened: list[bytes]
) -> None:
    _add(root, "a.png", b"x")
    pictures.add("a.png")
    view = show()
    assert f"[image · z opens it in Preview · {KITTY}]" in _bodies(view)
    assert pictures.asked == set()  # nothing is drawn before it is wanted
    _press(view, "z")
    assert opened == [pictures.there["a.png"].png]


def test_an_image_that_cannot_be_drawn_says_why(
    root: Path, show: Callable[..., FeedView], pictures: Pictures, opened: list[bytes]
) -> None:
    _add(root, "a.png", b"x")
    pictures.there["a.png"] = PictureError("the image is damaged")
    view = show()
    _press(view, "z")
    assert "the image is damaged" in _text(view)[-1]
    assert opened == []


def test_pictures_in_a_document_open_one_by_one(
    root: Path, show: Callable[..., FeedView], pictures: Pictures, opened: list[bytes]
) -> None:
    (root / "b.png").write_bytes(b"x")
    pictures.add("b.png", 10, 10)
    pictures.add(FLOW, 20, 20)
    feed.add_note(root, f"Text\n\n![one](b.png)\n\n```mermaid\n{FLOW}```")
    view = show()
    assert f"[b.png · z opens it in Preview · {KITTY}]" in _bodies(view)
    _press(view, "z")
    assert opened == [pictures.there["b.png"].png]
    view.click(next(i for i, line in enumerate(_text(view)) if "[diagram" in line), 10)
    assert opened[1:] == [pictures.there[FLOW].png]


def test_a_long_document_opens_as_text_with_its_pictures(
    root: Path, show: Callable[..., FeedView], pictures: Pictures, opened: list[bytes]
) -> None:
    lines = "\n".join(f"- line {i}" for i in range(40))
    _add(root, "a.md", f"```mermaid\n{FLOW}```\n\n{lines}")
    view = show()
    hint = f"[diagram · a click opens it in Preview · {KITTY}]"
    _press(view, "g")
    assert hint in _bodies(view)  # `z` is for the text
    _press(view, "z")
    assert view.opened
    assert opened == []
    # A click on the picture opens it, and one elsewhere closes the text.
    pictures.add(FLOW)
    view.click(next(i for i, line in enumerate(_text(view)) if hint in line), 10)
    assert opened == [pictures.there[FLOW].png]
    assert view.opened
    assert "opening in Preview" in _text(view)[-1]
    view.click(20, 10)
    assert not view.opened


def test_a_long_diagram_file_opens_as_a_picture(
    root: Path, show: Callable[..., FeedView], pictures: Pictures, opened: list[bytes]
) -> None:
    source = "graph LR\n" + "".join(f"  n{i} --> n{i + 1}\n" for i in range(50))
    _add(root, "a.mmd", source)
    pictures.add(source)
    pictures.add(source.rstrip("\n"))
    view = show()
    assert any("more lines · z opens" in line for line in _text(view))
    _press(view, "z")
    assert len(opened) == 1
    assert not view.opened


def test_with_images_nothing_changes(
    root: Path, show: Callable[..., FeedView], pictures: Pictures, opened: list[bytes]
) -> None:
    _add(root, "a.png", b"x")
    pictures.add("a.png")
    view = show(cell=CellSize(10, 20))
    _press(view, "z")
    assert view.opened
    assert opened == []


def test_a_narrow_pane_still_shows_the_key(
    root: Path, show: Callable[..., FeedView], opened: list[bytes]
) -> None:
    feed.add_note(root, f"```mermaid\n{FLOW}```")
    text = "\n".join(_text(show(columns=26)))
    assert "z: Preview" in text


def test_a_long_name_does_not_hide_the_key(
    root: Path, show: Callable[..., FeedView], opened: list[bytes]
) -> None:
    name = "a" * 80 + ".png"
    (root / name).write_bytes(b"x")
    feed.add_note(root, f"![one]({name})")
    assert any("… · z opens it in Preview" in line for line in _text(show(columns=60)))


# The viewer


@pytest.fixture
def computer(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[..., None]:
    """Pretends to be another system, with these programs and variables."""

    def computer(platform: str, *programs: str, **variables: str) -> None:
        folder = tmp_path / "bin"
        folder.mkdir()
        for program in programs:
            (folder / program).write_text("#!/bin/sh\n")
            (folder / program).chmod(0o755)
        monkeypatch.setenv("PATH", str(folder))
        for name in ("SSH_CONNECTION", "SSH_TTY", "DISPLAY", "WAYLAND_DISPLAY"):
            monkeypatch.delenv(name, raising=False)
        for name, value in variables.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setattr(sys, "platform", platform)
        monkeypatch.setattr(external, "_folder", None)
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    return computer


@pytest.mark.parametrize(
    ("platform", "programs", "variables", "expected"),
    [
        ("darwin", ["open"], {}, "Preview"),
        ("darwin", ["open"], {"SSH_CONNECTION": "1"}, None),  # it would open on the other computer
        ("linux", ["xdg-open"], {"DISPLAY": ":0"}, "your image viewer"),
        ("linux", ["xdg-open"], {"WAYLAND_DISPLAY": "w"}, "your image viewer"),
        ("linux", ["xdg-open"], {}, None),
        ("linux", [], {"DISPLAY": ":0"}, None),
    ],
)
def test_the_viewer_depends_on_the_computer(
    computer: Callable[..., None],
    real_viewer: Callable[[], str | None],
    platform: str,
    programs: list[str],
    variables: dict[str, str],
    expected: str | None,
) -> None:
    computer(platform, *programs, **variables)
    assert real_viewer() == expected


def test_a_picture_is_a_private_file_for_the_viewer(
    computer: Callable[..., None],
    real_viewer: Callable[[], str | None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    computer("darwin", "open")
    monkeypatch.setattr(external, "viewer", real_viewer)
    calls: list[list[str]] = []
    monkeypatch.setattr(subprocess, "Popen", lambda command, **_: calls.append(command))
    assert external.show(b"one") == external.show(b"one") == "opening in Preview"
    external.show(b"two")
    assert calls[0][:-1] == ["open", "-b", "com.apple.Preview"]
    first, again, second = (Path(call[-1]) for call in calls)
    assert first == again != second
    assert first.read_bytes() == b"one"
    assert first.suffix == ".png"
    assert first.parent.stat().st_mode & 0o077 == 0


def test_a_viewer_that_cannot_start_is_reported(
    computer: Callable[..., None],
    real_viewer: Callable[[], str | None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    computer("darwin", "open")
    monkeypatch.setattr(external, "viewer", real_viewer)

    def fail(*_: object, **__: object) -> None:
        raise OSError(2, "No such file")

    monkeypatch.setattr(subprocess, "Popen", fail)
    assert external.show(b"one") == "cannot open Preview"
