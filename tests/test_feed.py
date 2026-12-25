"""Tests of the feed: the project's file of cards, shared by panes and `zoshyt post`."""

import dataclasses
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from zoshyt import feed
from zoshyt.feed import FeedError

STAMP = (1, 2, 3)
LATER = (4, 5, 6)

POSTING = """
import sys
from pathlib import Path
from zoshyt import feed
for number in range(20):
    feed.add_note(Path(sys.argv[1]), f"{sys.argv[2]}-{number}")
    feed.add_file(Path(sys.argv[1]), Path("same.png"), (number, 0, 0))
"""


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = tmp_path.resolve() / "project"
    folder.mkdir()
    return folder


def notes(root: Path) -> list[str | None]:
    return [card.note for card in feed.load(root)]


def append(root: Path, line: bytes) -> None:
    with feed.feed_path(root).open("ab") as f:
        f.write(line + b"\n")


def line_of(**changes: object) -> bytes:
    card = {"v": 1, "id": "x", "time": 5.0, "note": "made by hand", **changes}
    return json.dumps({k: v for k, v in card.items() if v is not None}).encode()


# The project


def test_the_project_is_the_nearest_folder_with_a_feed(root: Path) -> None:
    (root / ".git").mkdir()
    inner = root / "a"
    (inner / ".zoshyt").mkdir(parents=True)
    (inner / "b" / "c").mkdir(parents=True)
    assert feed.project_root(inner / "b" / "c") == inner


def test_a_feed_above_the_git_root_does_not_count(root: Path) -> None:
    (root / ".zoshyt").mkdir()
    (root / "repo" / ".git").mkdir(parents=True)
    assert feed.project_root(root / "repo") == root / "repo"


def test_a_feed_in_the_home_folder_counts_only_there(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(root))
    (root / ".zoshyt").mkdir()
    (root / "a" / "b").mkdir(parents=True)
    assert feed.project_root(root / "a" / "b") == root / "a" / "b"
    assert feed.project_root(root) == root
    (root / "a" / ".zoshyt").mkdir()
    assert feed.project_root(root / "a" / "b") == root / "a"


@pytest.mark.parametrize("worktree", [False, True])
def test_without_a_feed_the_project_is_the_git_root(root: Path, worktree: bool) -> None:
    if worktree:
        (root / ".git").write_text("gitdir: elsewhere\n")
    else:
        (root / ".git").mkdir()
    (root / "a" / "b").mkdir(parents=True)
    assert feed.project_root(root / "a" / "b") == root


def test_outside_git_the_project_is_the_folder_itself(root: Path) -> None:
    assert feed.project_root(root) == root


def test_a_relative_start_gives_an_absolute_project(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(root)
    assert feed.project_root(Path(".")) == root


# Cards


def test_a_project_without_a_feed_has_no_cards_and_gets_no_folder(root: Path) -> None:
    assert feed.load(root) == []
    assert list(root.iterdir()) == []


def test_cards_are_kept_oldest_first(root: Path) -> None:
    before = time.time()
    note = feed.add_note(root, "# Why\n\n$$β$$ 📈\n")
    file = feed.add_file(root, root / "plot.png", STAMP)
    count = feed.add_count(root, 34)
    assert feed.load(root) == [note, file, count]
    assert (note.note, note.file, note.stamp, note.count) == (
        "# Why\n\n$$β$$ 📈\n",
        None,
        None,
        None,
    )
    assert (file.note, file.file, file.stamp, file.count) == (None, Path("plot.png"), STAMP, None)
    assert (count.note, count.file, count.stamp, count.count) == (None, None, None, 34)
    assert before <= note.time <= file.time <= count.time <= time.time()
    assert len({note.id, file.id, count.id}) == 3


def test_the_same_count_from_two_panes_is_one_card(root: Path) -> None:
    first = feed.add_count(root, 34)
    assert feed.add_count(root, 34) == first
    other = feed.add_count(root, 35)
    note = feed.add_note(root, "a")
    last = feed.add_count(root, 35)
    assert feed.load(root) == [first, other, note, last]


def test_the_same_count_later_is_a_new_card(root: Path) -> None:
    feed.add_note(root, "a")
    append(root, line_of(note=None, count=34, time=time.time() - 6))
    feed.add_count(root, 34)
    assert [card.count for card in feed.load(root)] == [None, 34, 34]


def test_a_card_cannot_be_changed(root: Path) -> None:
    card = feed.add_note(root, "a")
    with pytest.raises(dataclasses.FrozenInstanceError):
        card.note = "b"


def test_an_empty_note_is_an_error(root: Path) -> None:
    with pytest.raises(FeedError, match="empty"):
        feed.add_note(root, " \n")
    assert feed.load(root) == []


def test_a_very_long_note_is_an_error(root: Path) -> None:
    feed.add_note(root, "a" * 100_000)
    with pytest.raises(FeedError, match="100,000"):
        feed.add_note(root, "a" * 100_001)
    assert len(feed.load(root)) == 1


def test_a_changed_file_keeps_one_card_which_moves_to_the_end(root: Path) -> None:
    old = feed.add_file(root, root / "plot.png", STAMP)
    note = feed.add_note(root, "a")
    new = feed.add_file(root, root / "plot.png", LATER)
    assert feed.load(root) == [note, new]
    assert new.stamp == LATER
    assert new.id == old.id  # so a selected card stays selected


def test_an_unchanged_file_changes_nothing(root: Path) -> None:
    card = feed.add_file(root, root / "plot.png", STAMP)
    feed.add_note(root, "a")
    before = feed.feed_path(root).stat()
    assert feed.add_file(root, root / "plot.png", STAMP) == card
    after = feed.feed_path(root).stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_an_unchanged_file_can_be_added_again(root: Path) -> None:
    old = feed.add_file(root, root / "plot.png", STAMP)
    note = feed.add_note(root, "a")
    new = feed.add_file(root, root / "plot.png", STAMP, again=True)
    assert feed.load(root) == [note, new]
    assert (new.id, new.stamp) == (old.id, STAMP)


def test_a_relative_path_starts_at_the_project(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (root / "docs").mkdir()
    monkeypatch.chdir(root / "docs")
    card = feed.add_file(root, Path("docs/../docs/plan.md"), STAMP)
    assert card.file == Path("docs/plan.md")


def test_a_file_outside_the_project_is_absolute(root: Path) -> None:
    outside = root.parent / "project-2" / "plot.png"
    feed.add_file(root, outside, STAMP)
    assert feed.load(root)[0].file == outside


def test_a_file_has_one_card_through_a_link_to_the_project(root: Path) -> None:
    link = root.parent / "link"
    link.symlink_to(root)
    feed.add_file(root, root / "plot.png", STAMP)
    feed.add_file(link, link / "plot.png", LATER)
    feed.add_file(root, link / "plot.png", LATER)
    assert [card.file for card in feed.load(root)] == [Path("plot.png")]


def test_a_linked_file_keeps_its_own_name(root: Path) -> None:
    (root / "latest.png").symlink_to(root / "run-1.png")
    assert feed.add_file(root, root / "latest.png", STAMP).file == Path("latest.png")


def test_a_name_that_is_not_utf8_survives(root: Path) -> None:
    name = Path(os.fsdecode(b"caf\xe9 \n.png"))
    feed.add_file(root, root / name, STAMP)
    assert feed.load(root)[0].file == name


def test_only_the_last_200_cards_are_kept(root: Path) -> None:
    feed.add_note(root, "first")
    for number in range(205):
        append(root, line_of(id=str(number), note=str(number)))
    assert notes(root) == [str(n) for n in range(5, 205)]
    feed.add_note(root, "last")
    assert notes(root) == [*(str(n) for n in range(6, 205)), "last"]
    assert len(feed.feed_path(root).read_bytes().splitlines()) == 200


# The file


@pytest.mark.parametrize(
    "line",
    [
        b"",
        b'{"v": 1, "id": "x", "ti',
        b"\xff\xfe",
        b"[" * 100_000,
        b"[]",
        b"null",
        line_of(v=None),
        line_of(v="1"),
        line_of(id=None),
        line_of(id=7),
        line_of(id="two words\n"),
        line_of(time="now"),
        line_of(time=float("nan")),
        line_of(time=1e300),
        line_of(note=None),
        line_of(note=5),
        line_of(count=3),
        line_of(note=None, count=0),
        line_of(note=None, count="3"),
        line_of(note=None, file="a.png"),
        line_of(note=None, file="a.png", stamp=[1, "2", 3]),
        line_of(note=None, file="", stamp=[1, 2, 3]),
        line_of(note=None, file="a\0.png", stamp=[1, 2, 3]),
        line_of(note=None, file="\ud800.png", stamp=[1, 2, 3]),
    ],
)
def test_a_damaged_line_is_skipped(root: Path, line: bytes) -> None:
    feed.add_note(root, "a")
    append(root, line)
    append(root, line_of())
    assert notes(root) == ["a", "made by hand"]
    feed.add_note(root, "b")
    assert notes(root) == ["a", "made by hand", "b"]


def test_a_line_of_a_newer_version_is_skipped_but_kept(root: Path) -> None:
    feed.add_note(root, "a")
    newer = line_of(v=2, video="run.mp4")
    append(root, newer)
    assert notes(root) == ["a"]
    feed.add_note(root, "b")
    assert notes(root) == ["a", "b"]
    assert newer in feed.feed_path(root).read_bytes().splitlines()


def test_git_ignores_the_folder(root: Path) -> None:
    subprocess.run(["git", "init", "-q", root], check=True)
    feed.add_note(root, "a")
    status = ["git", "-C", root, "status", "--porcelain", "--untracked-files=all"]
    assert subprocess.run(status, check=True, capture_output=True).stdout == b""


def test_several_processes_lose_nothing(root: Path) -> None:
    argv = [sys.executable, "-c", POSTING, str(root)]
    posting = [subprocess.Popen([*argv, name]) for name in "abc"]
    while any(process.poll() is None for process in posting):
        feed.load(root)  # never sees a partial file
    assert [process.returncode for process in posting] == [0, 0, 0]
    cards = feed.load(root)
    expected = sorted(f"{name}-{number}" for name in "abc" for number in range(20))
    assert sorted(card.note for card in cards if card.note) == expected
    assert [card.file for card in cards if card.file] == [Path("same.png")]


def test_a_crashed_write_does_not_stop_the_next(root: Path) -> None:
    feed.add_note(root, "a")
    (root / ".zoshyt" / "feed.jsonl.tmp").write_text("half")
    feed.add_note(root, "b")
    assert notes(root) == ["a", "b"]


# Links and other things in the way


def test_a_linked_folder_is_refused(root: Path) -> None:
    outside = root.parent / "outside"
    outside.mkdir()
    (root / ".zoshyt").symlink_to(outside)
    with pytest.raises(FeedError, match="not a folder"):
        feed.add_note(root, "a")
    with pytest.raises(FeedError, match="not a folder"):
        feed.load(root)
    assert list(outside.iterdir()) == []


def test_a_linked_feed_is_refused(root: Path) -> None:
    outside = root.parent / "outside"
    outside.write_bytes(line_of())
    (root / ".zoshyt").mkdir()
    feed.feed_path(root).symlink_to(outside)
    with pytest.raises(FeedError, match="not a regular file"):
        feed.load(root)
    with pytest.raises(FeedError, match="not a regular file"):
        feed.add_note(root, "a")
    assert outside.read_bytes() == line_of()


@pytest.mark.parametrize("name", [".gitignore", "feed.jsonl.tmp"])
def test_nothing_is_written_through_a_link(root: Path, name: str) -> None:
    outside = root.parent / "outside"
    (root / ".zoshyt").mkdir()
    (root / ".zoshyt" / name).symlink_to(outside)
    feed.add_note(root, "a")
    assert notes(root) == ["a"]
    assert not outside.exists()


def test_a_huge_feed_is_not_read(root: Path) -> None:
    (root / ".zoshyt").mkdir()
    with feed.feed_path(root).open("wb") as f:
        f.truncate(32 * 1024 * 1024 + 1)
    with pytest.raises(FeedError, match="larger than 32 MB"):
        feed.load(root)
    with pytest.raises(FeedError, match="larger than 32 MB"):
        feed.add_note(root, "a")


def test_long_notes_never_make_the_feed_too_large_to_read(root: Path) -> None:
    feed.add_note(root, "first")
    long = "📈" * 100_000
    with feed.feed_path(root).open("ab") as f:
        f.writelines(line_of(id=str(n), note=long) + b"\n" for n in range(27))
    feed.add_note(root, long)
    cards = feed.load(root)
    assert 20 < len(cards) < 28
    assert cards[-1].note == long


def test_a_pipe_in_place_of_the_feed_does_not_block(root: Path) -> None:
    (root / ".zoshyt").mkdir()
    os.mkfifo(feed.feed_path(root))
    with pytest.raises(FeedError, match="not a regular file"):
        feed.load(root)


def test_a_missing_project_is_a_short_error(root: Path) -> None:
    with pytest.raises(FeedError, match="No such file") as error:
        feed.add_note(root / "gone", "a")
    assert "\n" not in str(error.value)


def test_the_feed_does_not_load_the_notebook_libraries() -> None:
    code = "import sys, zoshyt.feed; sys.exit('nbformat' in sys.modules)"
    subprocess.run([sys.executable, "-c", code], check=True)
