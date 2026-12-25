"""Tests of finding new and changed files, on real folders and git repositories."""

import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from zoshyt import feed, files
from zoshyt.files import Watcher


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    """Return a folder outside git."""
    path = tmp_path.resolve() / "project"
    path.mkdir()
    return path


@pytest.fixture
def repo(folder: Path) -> Path:
    git(folder, "init", "-q")
    return folder


def git(folder: Path, *args: str) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "-C", folder, *identity, *args], check=True, capture_output=True)


def write(path: Path, text: str = "a") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def opened(folder: Path) -> Watcher:
    """Return a watcher that has seen what is there now."""
    watcher = Watcher(folder)
    watcher.look()
    return watcher


def settle(watcher: Watcher) -> None:
    watcher.look()
    watcher.look()
    assert watcher.problem == ""


def cards(root: Path) -> list[str | int | None]:
    return [str(card.file) if card.file else card.count for card in feed.load(root)]


def wait_for(condition: Callable[[], object]) -> None:
    deadline = time.monotonic() + 20
    while not condition():
        assert time.monotonic() < deadline, "waited too long"
        time.sleep(0.01)


@pytest.mark.parametrize(
    "name", "a.png a.jpg a.jpeg a.gif a.webp a.svg a.md a.markdown a.mmd a.mermaid A.PNG".split()
)
def test_images_and_documents_are_shown(name: str) -> None:
    assert files.is_shown(Path("docs") / name)


@pytest.mark.parametrize("name", ["a.py", "a.pdf", "a.html", "png", "a.png.tmp", "a.md~"])
def test_other_files_are_not_shown(name: str) -> None:
    assert not files.is_shown(Path(name))


# What makes a card


def test_new_and_changed_files_make_cards(repo: Path) -> None:
    write(repo / "tracked.md")
    write(repo / "untracked.md")
    write(repo / "same.md")
    git(repo, "add", "tracked.md")
    watcher = opened(repo)
    settle(watcher)
    assert cards(repo) == []
    write(repo / "tracked.md", "changed")
    settle(watcher)
    write(repo / "untracked.md", "changed")
    settle(watcher)
    write(repo / "docs" / "plot.png")
    write(repo / "docs" / "code.py")
    settle(watcher)
    assert cards(repo) == ["tracked.md", "untracked.md", "docs/plot.png"]


def test_a_file_that_changes_again_moves_its_card(repo: Path) -> None:
    watcher = opened(repo)
    for name in ("a.md", "b.md"):
        write(repo / name)
        settle(watcher)
    write(repo / "a.md", "changed")
    settle(watcher)
    assert cards(repo) == ["b.md", "a.md"]


def test_a_file_counts_once_it_stops_changing(repo: Path) -> None:
    watcher = opened(repo)
    for text in ("a", "ab", "abc"):
        write(repo / "plot.png", text)
        watcher.look()
        assert cards(repo) == []
    watcher.look()
    assert cards(repo) == ["plot.png"]


def test_a_deleted_file_makes_no_card(repo: Path) -> None:
    write(repo / "old.md")
    git(repo, "add", "old.md")
    watcher = opened(repo)
    write(repo / "new.md")
    watcher.look()
    (repo / "old.md").unlink()
    (repo / "new.md").unlink()
    settle(watcher)
    assert cards(repo) == []


def test_a_file_made_before_the_first_look_ends_makes_a_card(repo: Path) -> None:
    write(repo / "old.md")
    write(repo / "changed.md")
    time.sleep(0.05)  # the clock of the file system can be a little behind
    watcher = Watcher(repo)
    time.sleep(0.05)
    write(repo / "new.md")
    write(repo / "changed.md", "changed")
    watcher.look()
    settle(watcher)
    assert sorted(cards(repo)) == ["changed.md", "new.md"]


def test_files_that_appear_together_are_in_order_of_time(repo: Path) -> None:
    watcher = opened(repo)
    for number, name in enumerate(["c.md", "a.md", "b.md"]):
        write(repo / name)
        os.utime(repo / name, (number, number))
    settle(watcher)
    assert cards(repo) == ["c.md", "a.md", "b.md"]


def test_ten_files_at_once_are_ten_cards(repo: Path) -> None:
    watcher = opened(repo)
    for number in range(10):
        write(repo / f"{number}.md")
    settle(watcher)
    assert len(cards(repo)) == 10


def test_a_branch_switch_is_one_line(repo: Path) -> None:
    write(repo / "readme.md")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "a")
    git(repo, "switch", "-qc", "other")
    for number in range(34):
        write(repo / f"{number}.md")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "b")
    git(repo, "switch", "-q", "-")
    watcher = opened(repo)
    git(repo, "switch", "-q", "other")
    settle(watcher)
    settle(watcher)
    assert cards(repo) == [34]


def test_many_files_spread_over_two_looks_are_one_line(repo: Path) -> None:
    watcher = opened(repo)
    for number in range(8):
        write(repo / f"{number}.md")
    watcher.look()
    for number in range(8, 20):
        write(repo / f"{number}.md")
    settle(watcher)
    assert cards(repo) == [20]


def test_a_file_that_never_settles_does_not_hold_back_many_others(repo: Path) -> None:
    watcher = opened(repo)
    for number in range(20):
        write(repo / f"{number}.md")
    for number in range(20):
        write(repo / "busy.md", "a" * number)
        watcher.look()
    assert cards(repo) == [20]


def test_a_late_look_does_not_bring_back_an_older_stamp(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    late = opened(repo)
    write(repo / "a.md")
    late.look()
    real = late._find

    def find() -> dict[str, os.stat_result]:
        found = real()
        write(repo / "a.md", "newer")
        feed.add_file(repo, repo / "a.md", files.stamp(repo / "a.md"))
        return found

    monkeypatch.setattr(late, "_find", find)
    late.look()
    monkeypatch.undo()
    assert [card.stamp for card in feed.load(repo)] == [files.stamp(repo / "a.md")]
    write(repo / "a.md", "newest!")
    settle(late)
    assert [card.stamp for card in feed.load(repo)] == [files.stamp(repo / "a.md")]


def test_many_files_at_once_update_the_cards_that_are_there(repo: Path) -> None:
    watcher = opened(repo)
    write(repo / "docs" / "a.md")
    settle(watcher)
    write(repo / "docs" / "a.md", "newer")
    for number in range(20):
        write(repo / f"{number}.md")
    settle(watcher)
    assert cards(repo) == ["docs/a.md", 21]
    assert feed.load(repo)[0].stamp == files.stamp(repo / "docs" / "a.md")


# Which files are found


def test_ignored_and_hidden_files_are_skipped(repo: Path) -> None:
    write(repo / ".gitignore", "out/\n")
    watcher = opened(repo)
    write(repo / "out" / "plot.png")
    write(repo / ".hidden.md")
    write(repo / ".github" / "template.md")
    git(repo, "add", ".github", ".hidden.md")
    settle(watcher)
    assert cards(repo) == []


def test_only_the_given_part_of_a_project_is_watched(repo: Path) -> None:
    (repo / "docs").mkdir()
    watcher = opened(repo / "docs")
    write(repo / "outside.md")
    write(repo / "docs" / "inside.md")
    settle(watcher)
    assert cards(repo) == ["docs/inside.md"]


def test_a_worktree_is_watched(repo: Path) -> None:
    git(repo, "commit", "-qm", "a", "--allow-empty")
    tree = repo.parent / "tree"
    git(repo, "worktree", "add", "-q", str(tree))
    watcher = opened(tree)
    write(tree / "a.md")
    settle(watcher)
    assert cards(tree) == ["a.md"]


def test_outside_git_the_folders_of_tools_are_skipped(folder: Path) -> None:
    write(folder / "old.md")
    watcher = opened(folder)
    for name in ("node_modules", "venv", "__pycache__", ".venv", "docs"):
        write(folder / name / "deep" / "a.md")
    settle(watcher)
    assert cards(folder) == ["docs/deep/a.md"]


def test_outside_git_other_repositories_are_skipped(folder: Path) -> None:
    watcher = opened(folder)
    write(folder / "docs" / "a.md")
    write(folder / "docs" / "repo" / "sub" / "b.md")
    git(folder / "docs" / "repo", "init", "-q")
    write(folder / "worktree" / "c.md")
    write(folder / "worktree" / ".git", "gitdir: /elsewhere")
    settle(watcher)
    assert cards(folder) == ["docs/a.md"]


@pytest.mark.parametrize("in_git", [True, False])
def test_unusual_names_work(folder: Path, in_git: bool) -> None:
    if in_git:
        git(folder, "init", "-q")
    watcher = opened(folder)
    names = [" two words.md", "line\nbreak.md", "зошит β.md", '"quoted"\t\\.md', "-n.md"]
    for name in names:
        write(folder / name)
    settle(watcher)
    assert sorted(cards(folder)) == sorted(names)


@pytest.mark.parametrize("in_git", [True, False])
def test_links_out_of_the_folder_are_skipped(folder: Path, in_git: bool) -> None:
    if in_git:
        git(folder, "init", "-q")
    outside = folder.parent / "outside"
    write(outside / "secret.md")
    write(folder / "real.md")
    watcher = opened(folder)
    (folder / "file.md").symlink_to(outside / "secret.md")
    (folder / "folder").symlink_to(outside)
    (folder / "broken.md").symlink_to(folder / "gone.md")
    (folder / "inside.md").symlink_to(folder / "real.md")
    settle(watcher)
    assert cards(folder) == ["inside.md"]


def test_a_tracked_folder_replaced_by_a_link_is_skipped(repo: Path) -> None:
    write(repo / "docs" / "a.md")
    git(repo, "add", ".")
    watcher = opened(repo)
    (repo / "docs").rename(repo.parent / "outside")
    write(repo.parent / "outside" / "a.md", "changed")
    (repo / "docs").symlink_to(repo.parent / "outside")
    settle(watcher)
    assert cards(repo) == []


def test_only_regular_files_count(folder: Path) -> None:
    watcher = opened(folder)
    os.mkfifo(folder / "pipe.md")
    (folder / "folder.md").mkdir()
    settle(watcher)
    assert cards(folder) == []


# Capital letters


@pytest.fixture
def other(repo: Path) -> Path:
    """The repository, spelled with other letters."""
    path = repo.with_name("PROJECT")
    if sys.platform != "darwin" or not path.exists():
        pytest.skip("this disk tells the names apart")
    return path


def test_a_folder_typed_with_other_letters_is_the_same(repo: Path, other: Path) -> None:
    write(repo / "Docs" / "old.md")
    watchers = [opened(repo / "Docs"), opened(other / "docs")]
    write(repo / "Docs" / "a.md")
    for watcher in watchers:
        settle(watcher)
    assert cards(repo) == ["Docs/a.md"]


def test_a_link_inside_the_folder_may_use_other_letters(repo: Path, other: Path) -> None:
    write(repo / "real.md")
    watcher = opened(repo)
    (repo / "link.md").symlink_to(other / "REAL.md")
    settle(watcher)
    assert cards(repo) == ["link.md"]


def test_a_file_that_git_names_twice_counts_once(repo: Path, other: Path) -> None:
    for number in range(8):
        write(repo / f"a{number}.md")
    git(repo, "add", ".")
    git(repo, "config", "core.ignorecase", "false")
    for number in range(8):
        (repo / f"a{number}.md").rename(repo / f"A{number}.md")
    watcher = opened(repo)
    assert len(watcher._find()) == 16, "git no longer names them twice, so this proves nothing"
    for number in range(8):
        write(repo / f"A{number}.md", "changed")
    settle(watcher)
    assert cards(repo) == [f"A{number}.md" for number in range(8)]


# Git


def test_no_program_from_the_config_of_the_repository_runs(repo: Path) -> None:
    ran = repo.parent / "ran"
    program = repo.parent / "program"
    program.write_text(f'#!/bin/sh\necho "$0" >> "{ran}"\n')
    program.chmod(0o755)
    write(repo / "a.md")
    git(repo, "add", ".")
    for key in ("core.fsmonitor", "core.pager", "pager.ls-files", "core.sshCommand"):
        git(repo, "config", key, str(program))
    subprocess.run(["git", "-C", repo, "ls-files", "-o"], check=True, capture_output=True)
    assert ran.exists(), "git itself no longer runs it, so this test proves nothing"
    ran.unlink()
    watcher = opened(repo)
    write(repo / "b.md")
    settle(watcher)
    assert cards(repo) == ["b.md"]
    assert not ran.exists()


def test_git_variables_of_the_caller_do_not_change_the_repository(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_DIR", str(repo.parent / "elsewhere"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(repo.parent / "index"))
    watcher = opened(repo)
    write(repo / "a.md")
    settle(watcher)
    assert cards(repo) == ["a.md"]


def test_a_problem_is_shown_until_it_is_gone(repo: Path) -> None:
    write(repo / "old.md")
    watcher = opened(repo)
    config = (repo / ".git" / "config").read_text()
    (repo / ".git" / "config").write_text("[broken")
    write(repo / "a.md")
    watcher.look()
    assert "bad config" in watcher.problem
    assert "\n" not in watcher.problem
    (repo / ".git" / "config").write_text(config)
    settle(watcher)
    assert cards(repo) == ["a.md"]


def test_control_codes_in_a_problem_are_removed(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    programs = repo.parent / "bin"
    write(programs / "git", "#!/bin/sh\nprintf 'fatal: \\033[31mred\\n' >&2\nexit 128\n")
    (programs / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{programs}{os.pathsep}{os.environ['PATH']}")
    assert opened(repo).problem == "fatal: red"


def test_a_missing_git_is_a_problem(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(repo))
    watcher = opened(repo)
    assert watcher.problem == "git is not installed"


def test_a_git_that_hangs_is_given_up_and_tried_again(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    watcher = opened(repo)
    write(repo / "a.md")
    programs = repo.parent / "bin"
    pid = repo.parent / "pid"
    # The other program keeps the output open after git was killed.
    write(programs / "git", f'#!/bin/sh\nsleep 8 &\necho $$ > "{pid}"\nexec sleep 60\n')
    (programs / "git").chmod(0o755)
    monkeypatch.setattr(files, "_GIT_SECONDS", 1)
    with monkeypatch.context() as patch:
        patch.setenv("PATH", f"{programs}{os.pathsep}{os.environ['PATH']}")
        started = time.monotonic()
        watcher.look()
        assert time.monotonic() - started < 5
    assert watcher.problem == "git took longer than 1 seconds; trying again later"
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)
    settle(watcher)
    assert cards(repo) == ["a.md"]


@pytest.mark.parametrize("in_git", [True, False])
def test_a_missing_folder_is_a_problem(folder: Path, in_git: bool) -> None:
    if in_git:
        git(folder, "init", "-q")
    (folder / "docs").mkdir()
    watcher = opened(folder / "docs")
    (folder / "docs").rmdir()
    watcher.look()
    assert "not a folder" in watcher.problem


def test_a_file_is_not_lost_when_the_feed_cannot_be_used(repo: Path) -> None:
    watcher = opened(repo)
    (repo / ".zoshyt").write_text("in the way")
    write(repo / "a.md")
    watcher.look()
    watcher.look()
    assert "not a folder" in watcher.problem
    (repo / ".zoshyt").unlink()
    watcher.look()
    assert watcher.problem == ""
    assert cards(repo) == ["a.md"]


# In the background


def test_it_watches_in_the_background(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(files, "PAUSE", 0.05)
    write(repo / "old.md")
    time.sleep(0.05)
    watcher = Watcher(repo)
    watcher.start()
    time.sleep(0.05)
    write(repo / "new.md")
    wait_for(lambda: cards(repo))
    watcher.close()
    assert cards(repo) == ["new.md"]
    write(repo / "later.md")
    time.sleep(0.3)
    assert cards(repo) == ["new.md"]


def test_closing_does_not_wait_for_git(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    programs = repo.parent / "bin"
    pid = repo.parent / "pid"
    write(
        programs / "git",
        f'#!/bin/sh\necho $$ > "{pid}.new"\nmv "{pid}.new" "{pid}"\nexec sleep 60\n',
    )
    (programs / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{programs}{os.pathsep}{os.environ['PATH']}")
    before = threading.active_count()
    watcher = Watcher(repo)
    watcher.start()
    wait_for(pid.exists)
    watcher.close()
    assert threading.active_count() == before  # it gives up on a thread after a second
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)


def test_closing_twice_or_before_the_start_is_fine(repo: Path) -> None:
    watcher = Watcher(repo)
    watcher.close()
    watcher.close()


def test_a_slow_look_is_followed_by_a_longer_pause() -> None:
    assert files.pause_after(0.01) == files.PAUSE
    assert files.pause_after(2) > 2
