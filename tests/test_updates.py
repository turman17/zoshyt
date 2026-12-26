"""The look for a new version, against a real server on this computer."""

import sys
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from test_app import Pane

from zoshyt import updates

GIT = '[tool]\nrequirements = [{ name = "zoshyt", git = "https://github.com/turman17/zoshyt" }]\n'
FOLDER = '[tool]\nrequirements = [{ name = "zoshyt", directory = "/a" }]\n'
NEWS = "update 9.0.0"


class Site:
    """Sends a request for the latest release on to the page of that release, as GitHub does."""

    def __init__(self) -> None:
        self.tag, self.wait, self.asked = "v9.0.0", 0.0, []
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_HEAD(self) -> None:
                site.asked.append((self.path, dict(self.headers)))
                time.sleep(site.wait)
                if self.path == "/latest":
                    self.send_response(302 if site.tag else 404)
                    self.send_header("Location", f"/tag/{site.tag}")
                else:
                    self.send_response(200)
                self.end_headers()

            do_GET = do_HEAD

            def log_message(self, *_: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/latest"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    site = Site()
    monkeypatch.setattr(updates, "_LATEST", site.url)
    monkeypatch.delenv("ZOSHYT_NO_UPDATE_CHECK")
    yield site
    site.server.shutdown()
    site.server.server_close()


def answer(check: updates.Check) -> str:
    check._thread.join(10)
    return check.take()


def test_a_newer_release_is_news_once(site: Site) -> None:
    check = updates.Check()
    assert answer(check).startswith(NEWS)
    assert check.take() == ""


def test_the_request_tells_nothing_about_the_user(site: Site) -> None:
    answer(updates.Check())
    path, headers = site.asked[0]
    assert path == "/latest"
    assert set(headers) <= {"Host", "User-Agent", "Accept-Encoding", "Connection"}
    assert headers["User-Agent"] == "zoshyt"


@pytest.mark.parametrize(
    ("installed", "tag", "is_news"),
    [
        ("0.1.9", "v0.1.10", True),
        ("0.9.0", "v0.10", True),
        ("0.1.1", "v0.1.1", False),
        ("0.2.0", "v0.1.9", False),
        ("0.1.1", "v0.2.0-rc1", False),
        ("0.1.1", "v9\x1b[31m", False),
        ("0.1.1", "nightly", False),
        ("0.1.1", "", False),
    ],
)
def test_only_a_higher_number_is_news(
    site: Site, monkeypatch: pytest.MonkeyPatch, installed: str, tag: str, is_news: bool
) -> None:
    monkeypatch.setattr(updates, "version", lambda _: installed)
    site.tag = tag.replace("\x1b", "%1b")
    assert bool(answer(updates.Check())) is is_news


def test_without_a_network_there_is_no_news(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(updates, "_LATEST", "http://127.0.0.1:1/latest")
    assert answer(updates.Check()) == ""


def test_it_can_be_switched_off(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZOSHYT_NO_UPDATE_CHECK", "1")
    check = updates.Check()
    time.sleep(0.2)
    assert check.take() == "" and site.asked == []


@pytest.mark.parametrize(
    ("folder", "receipt", "command"),
    [
        ("Cellar/zoshyt/0.1.1/libexec", None, "brew upgrade zoshyt"),
        ("tools/zoshyt", GIT, "uv tool upgrade zoshyt"),
        ("tools/zoshyt", FOLDER, ""),  # an upgrade would install the same clone again
        ("tools/zoshyt", "not [toml", ""),
        ("project/.venv", None, ""),
    ],
)
def test_the_news_say_how_to_update(
    site: Site,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    folder: str,
    receipt: str | None,
    command: str,
) -> None:
    prefix = tmp_path / folder
    prefix.mkdir(parents=True)
    if receipt:
        (prefix / "uv-receipt.toml").write_text(receipt)
    monkeypatch.setattr(sys, "prefix", str(prefix))
    assert answer(updates.Check()) == (f"{NEWS}: {command}" if command else f"{NEWS} is out")


@pytest.fixture
def open_pane(site: Site, tmp_path: Path) -> Iterator[Callable[[], Pane]]:
    panes: list[Pane] = []

    def start() -> Pane:
        setup = f"from zoshyt import updates\nupdates._LATEST = {site.url!r}"
        panes.append(Pane(tmp_path / "nb.ipynb", setup))
        panes[-1].size(100, 30)
        return panes[-1]

    yield start
    for pane in panes:
        pane.close()


def test_the_pane_shows_the_news_until_a_key(open_pane: Callable[[], Pane]) -> None:
    pane = open_pane()
    pane.wait_for(NEWS.encode())
    pane.output = b""
    pane.send(b"j")
    pane.wait_for(b"q quit")
    assert NEWS.encode() not in pane.output


def test_a_slow_answer_holds_up_nothing(site: Site, open_pane: Callable[[], Pane]) -> None:
    site.wait = 30
    begun = time.monotonic()
    pane = open_pane()
    pane.wait_for(b"q quit")
    pane.send(b"q")
    assert pane.wait_exit() == 0
    assert time.monotonic() - begun < 10
