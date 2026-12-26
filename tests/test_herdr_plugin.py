import json
import os
import shlex
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

REPO = Path(__file__).parent.parent
PATH = "/usr/bin:/bin"


def program(folder: Path, name: str, lines: str = "") -> None:
    """A stand-in that writes its folder and arguments to `<name>.log`, one on each line."""
    file = folder / name
    file.write_text(
        f'#!/bin/sh\n{{ pwd; printf "%s\\n" "$@"; echo; }} >>"{folder}/{name}.log"\n{lines}'
    )
    file.chmod(0o755)


def calls(folder: Path, name: str) -> list[list[str]]:
    log = folder / f"{name}.log"
    runs = log.read_text().split("\n\n")[:-1] if log.exists() else []
    return [run.split("\n") for run in runs]


def script(name: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", REPO / "herdr" / name],
        env={"PATH": PATH, **env},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=20,
    )


def open_from(folder: Path, context: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run the action with a stand-in for Herdr that opens the pane w1:p9."""
    pane = '{"id":"x","result":{"pane":{"cwd":"/a","pane_id":"w1:p9","tab_id":"w1:t1"}}}'
    program(folder, "herdr", f"[ \"$2\" != split ] || echo '{pane}'\n")
    return script(
        "open.sh",
        HERDR_BIN_PATH=str(folder / "herdr"),
        HERDR_PLUGIN_ROOT="/plugins/it's here",
        HERDR_PANE_ID="w1:p2",
        HERDR_PLUGIN_CONTEXT_JSON=json.dumps(context, ensure_ascii=False, separators=(",", ":")),
    )


def test_manifest_starts_the_action() -> None:
    manifest = tomllib.loads((REPO / "herdr-plugin.toml").read_text())
    assert manifest["id"] == "turman17.zoshyt"
    (action,) = manifest["actions"]
    assert action["id"] == "watch"
    # Herdr runs an action in the folder of the plugin.
    assert action["command"] == ["sh", "herdr/open.sh"]


@pytest.mark.parametrize("name", ["app", "my app", 'a "b" \\c', "зошит", "$HOME `x`"])
def test_pane_opens_in_the_folder_of_the_agent(tmp_path: Path, name: str) -> None:
    folder = tmp_path / name
    folder.mkdir()
    context = {
        "workspace_label": 'a "focused_pane_cwd":"/wrong" label',
        "focused_pane_cwd": str(folder),
        "focused_pane_agent": "claude",
    }
    result = open_from(tmp_path, context)
    assert result.returncode == 0, result.stderr
    split, rename, run = (call[1:] for call in calls(tmp_path, "herdr"))
    options = ["--direction", "right", "--cwd", str(folder), "--no-focus"]
    assert split == ["pane", "split", "w1:p2", *options]
    assert rename == ["pane", "rename", "w1:p9", "zoshyt"]
    assert run[:3] == ["pane", "run", "w1:p9"]
    # What the shell in the new pane makes of the command.
    assert shlex.split(run[3]) == ["exec", "sh", "/plugins/it's here/herdr/watch.sh"]


@pytest.mark.parametrize("context", [{}, {"focused_pane_cwd": "/no/such/folder"}])
def test_unknown_folder_is_an_error(tmp_path: Path, context: dict[str, str]) -> None:
    result = open_from(tmp_path, context)
    assert result.returncode == 1
    assert "folder" in result.stderr
    assert calls(tmp_path, "herdr") == []


def test_pane_runs_zoshyt_from_a_usual_place(tmp_path: Path) -> None:
    bin_folder = tmp_path / ".local" / "bin"
    bin_folder.mkdir(parents=True)
    program(bin_folder, "zoshyt")
    result = script("watch.sh", HOME=str(tmp_path))
    assert result.returncode == 0
    assert calls(bin_folder, "zoshyt") == [[os.getcwd(), "watch"]]


@pytest.mark.skipif(
    shutil.which("zoshyt", path="/opt/homebrew/bin:/usr/local/bin:/home/linuxbrew/.linuxbrew/bin")
    is not None,
    reason="zoshyt is installed where the pane looks for it",
)
def test_pane_says_how_to_install_zoshyt(tmp_path: Path) -> None:
    result = script("watch.sh", HOME=str(tmp_path))
    assert result.returncode == 1
    assert "https://github.com/turman17/zoshyt#install" in result.stdout
