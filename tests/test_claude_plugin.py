import json
import subprocess
import tomllib
from pathlib import Path

import pytest

REPO = Path(__file__).parent.parent
PLUGIN = REPO / "claude-plugin"


def start_session(folder: Path, *, installed: bool = True) -> str:
    """Run the hook as Claude Code does in `folder`, and return what Claude would read."""
    programs = folder.parent / "bin"
    programs.mkdir(exist_ok=True)
    if installed:
        (programs / "zoshyt").write_text("#!/bin/sh\n")
        (programs / "zoshyt").chmod(0o755)
    hooks = json.loads((PLUGIN / "hooks" / "hooks.json").read_text())["hooks"]
    ((entry,),) = [group["hooks"] for group in hooks["SessionStart"]]
    done = subprocess.run(
        ["sh", "-c", entry["command"]],
        env={
            "PATH": f"{programs}:/usr/bin:/bin",
            "HOME": str(folder.parent),
            "CLAUDE_PLUGIN_ROOT": str(PLUGIN),
        },
        cwd=folder,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert (done.returncode, done.stderr) == (0, "")
    return done.stdout


@pytest.fixture
def project(tmp_path: Path) -> Path:
    folder = tmp_path / "it's a project"
    (folder / ".git").mkdir(parents=True)
    return folder


def test_versions_are_those_of_the_program() -> None:
    version = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["version"]
    plugin = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text())
    herdr = tomllib.loads((REPO / "herdr-plugin.toml").read_text())
    assert (plugin["version"], herdr["version"]) == (version, version)


def test_marketplace_lists_the_plugin() -> None:
    market = json.loads((REPO / ".claude-plugin" / "marketplace.json").read_text())
    (entry,) = market["plugins"]
    plugin = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text())
    assert entry["name"] == plugin["name"] == "zoshyt"
    assert (REPO / entry["source"]).resolve() == PLUGIN


def test_a_project_with_a_feed_tells_claude(project: Path) -> None:
    (project / ".zoshyt").mkdir()
    text = start_session(project)
    assert "zoshyt test" in text and "zoshyt post" in text and "show --selected" in text


def test_a_folder_inside_the_project_counts_too(project: Path) -> None:
    (project / ".zoshyt").mkdir()
    (project / "src" / "deep").mkdir(parents=True)
    assert "zoshyt test" in start_session(project / "src" / "deep")


def test_other_projects_stay_silent(project: Path) -> None:
    assert start_session(project) == ""


def test_a_feed_above_the_git_root_does_not_count(project: Path) -> None:
    (project.parent / ".zoshyt").mkdir()
    assert start_session(project) == ""


def test_a_link_into_the_project_finds_its_feed(project: Path) -> None:
    (project / ".zoshyt").mkdir()
    (project / "src").mkdir()
    link = project.parent / "link"
    link.symlink_to(project / "src")
    assert "zoshyt test" in start_session(link)


def test_a_feed_in_the_home_folder_counts_only_there(tmp_path: Path) -> None:
    home = tmp_path / "home"  # `start_session` takes the parent of the folder as home
    folder = home / "notes"
    folder.mkdir(parents=True)
    (home / ".zoshyt").mkdir()
    assert start_session(folder) == ""


def test_without_the_program_the_hook_is_silent(project: Path) -> None:
    (project / ".zoshyt").mkdir()
    assert start_session(project, installed=False) == ""


@pytest.mark.parametrize("skill", ["watch", "notebook"])
def test_skills_have_a_description_that_is_not_cut(skill: str) -> None:
    lines = (PLUGIN / "skills" / skill / "SKILL.md").read_text().split("\n")
    assert lines[0] == "---"
    (description,) = [x for x in lines[: lines.index("---", 1)] if x.startswith("description: ")]
    assert 100 < len(description) < 1536  # Claude Code cuts longer ones
