"""Finds out, when a pane opens, whether a newer zoshyt was released."""

import os
import re
import sys
import threading
import tomllib
import urllib.request
from importlib.metadata import version
from pathlib import Path

# GitHub answers with the address of the newest release, which ends in its tag. Unlike its API,
# this has no small limit on how often one may ask.
_LATEST = "https://github.com/turman17/zoshyt/releases/latest"
_TAG = re.compile(r".*/tag/v([0-9]{1,5}(?:\.[0-9]{1,5}){1,3})")
_TIMEOUT = 10  # seconds


class Check:
    """Asks once, on a daemon thread. Without an answer there is no news, and no error."""

    def __init__(self) -> None:
        self._news = ""
        self._thread = threading.Thread(target=self._work, daemon=True)
        if not os.environ.get("ZOSHYT_NO_UPDATE_CHECK"):
            self._thread.start()

    def take(self) -> str:
        """Return the news for the status line, the first time after they arrive."""
        news, self._news = self._news, ""
        return news

    def _work(self) -> None:
        try:
            newest = _newest()
            if newest and _parts(newest) > _parts(version("zoshyt")):
                command = _command()
                # Short: a pane beside an agent is narrow.
                self._news = f"update {newest}" + (f": {command}" if command else " is out")
        except Exception:  # no network, or a proxy with its own idea of an answer
            pass


def _newest() -> str:
    request = urllib.request.Request(_LATEST, method="HEAD", headers={"User-Agent": "zoshyt"})
    with urllib.request.urlopen(request, timeout=_TIMEOUT) as answer:
        found = _TAG.fullmatch(answer.url)
    return found[1] if found else ""


def _parts(number: str) -> list[int]:
    return [int(part) for part in number.split(".")]


def _command() -> str:
    """How to update this copy; empty if that depends on how the user got it."""
    prefix = Path(sys.prefix).resolve()
    if "Cellar" in prefix.parts:
        return "brew upgrade zoshyt"
    try:
        receipt = tomllib.loads((prefix / "uv-receipt.toml").read_text())
        sources = receipt["tool"]["requirements"]
    except (OSError, ValueError, KeyError):
        return ""
    # From a folder, uv would only install the same clone again.
    is_folder = any({"directory", "editable", "path"} & source.keys() for source in sources)
    return "" if is_folder else "uv tool upgrade zoshyt"
