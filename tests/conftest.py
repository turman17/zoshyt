"""Settings for all tests."""

import os
from collections.abc import Callable

import pytest

from zoshyt.viewer import external

# No test may ask the network for a new version; those of `updates` ask a server of their own.
os.environ["ZOSHYT_NO_UPDATE_CHECK"] = "1"


@pytest.fixture(autouse=True)
def real_viewer(monkeypatch: pytest.MonkeyPatch) -> Callable[[], str | None]:
    """No test may open a window. The real function is for the tests of the viewer itself."""
    real = external.viewer
    monkeypatch.setattr(external, "viewer", lambda: None)
    return real
