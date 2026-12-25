"""Tests of the feed: the project's file of cards, shared by panes and `zoshyt post`."""

import dataclasses
import json
import os
import re
import stat
import struct
import subprocess
import sys
import time
import tracemalloc
from pathlib import Path

import pytest

from zoshyt import feed, files
from zoshyt.feed import Card, FeedError, Run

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


RUNNING = """
import sys
from pathlib import Path
from zoshyt import feed
root, name = Path(sys.argv[1]), sys.argv[2]
for number in range(20):
    text = f"{name}-{number}"
    run = feed.Run(name, ".", 0, 1.0, False, None, None, (), 0, text, 0)
    card = feed.add_run(root, run, text.encode() * 1000)
    assert feed.run_output(root, card) == text.encode() * 1000
    same = feed.Run("same", ".", 0, 1.0, False, None, None, (), 0, text, 0)
    feed.add_run(root, same, text.encode() * 1000)
    feed.add_note(root, text)
"""


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("JUPYTER_RUNTIME_DIR", str(tmp_path / "runtime"))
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
        line_of(note="a" * 100_001),
        line_of(count=3),
        line_of(note=None, count=0),
        line_of(note=None, count="3"),
        line_of(note=None, file="a.png"),
        line_of(note=None, file="a.png", stamp=[1, "2", 3]),
        line_of(note=None, file="a.png", stamp=[1] * 9),
        line_of(note=None, file="a/" * 2048 + "b", stamp=[1, 2, 3]),
        line_of(note=None, file="", stamp=[1, 2, 3]),
        line_of(note=None, file="a\0.png", stamp=[1, 2, 3]),
        line_of(note=None, file="\ud800.png", stamp=[1, 2, 3]),
    ],
)
def test_a_damaged_line_is_skipped(root: Path, line: bytes) -> None:
    feed.add_note(root, "a")
    append(root, line)
    append(root, line_of(id="y"))  # another id, as the later card would win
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
    long = "\x01" * 100_000  # takes the most bytes
    with feed.feed_path(root).open("ab") as f:
        f.writelines(line_of(id=str(n), note=long) + b"\n" for n in range(55))
    feed.add_note(root, long)
    cards = feed.load(root)
    assert 50 < len(cards) < 56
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


def test_the_later_card_wins_when_an_id_is_repeated(root: Path) -> None:
    first = feed.add_note(root, "a")
    append(root, line_of(note="b"))
    append(root, line_of(id=first.id, note="c"))
    assert notes(root) == ["b", "c"]
    feed.add_note(root, "d")
    assert notes(root) == ["b", "c", "d"]
    assert len(feed.feed_path(root).read_bytes().splitlines()) == 3


def test_a_feed_that_grows_while_it_is_read_is_not_read_whole(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    feed.add_note(root, "a" * 2000)
    monkeypatch.setattr(feed, "_MAX_BYTES", 1000)
    real = os.fstat

    def smaller(fd: int) -> os.stat_result:
        info = list(real(fd))
        info[stat.ST_SIZE] = 10
        return os.stat_result(info)

    monkeypatch.setattr(os, "fstat", smaller)
    with pytest.raises(FeedError, match="larger than"):
        feed.load(root)


def test_only_the_last_lines_are_parsed(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    feed.add_note(root, "a")
    parsed = []
    real = feed._parse
    monkeypatch.setattr(feed, "_parse", lambda line: parsed.append(line) or real(line))
    with feed.feed_path(root).open("ab") as f:
        f.write(b"\n \n" * 100_000)
    feed.load(root)
    assert len(parsed) <= 1  # blank lines are skipped
    parsed.clear()
    with feed.feed_path(root).open("ab") as f:
        f.write(b"damaged\n" * 5000)
    feed.load(root)
    assert len(parsed) == 1000
    parsed.clear()
    for number in range(300):
        append(root, line_of(id=str(number)))
    assert len(feed.load(root)) == len(parsed) == 200


# Files that were changed, as the watcher reports them


def test_a_file_that_changed_since_it_was_seen_is_not_added(root: Path) -> None:
    path = root / "a.md"
    path.write_text("old")
    old = files.stamp(path)
    path.write_text("newer")
    card = feed.add_file(root, path, files.stamp(path))
    assert feed.add_file(root, path, old, automatic=True) is None
    assert feed.load(root) == [card]
    path.unlink()
    assert feed.add_file(root, path, card.stamp, automatic=True) is None


def test_a_count_updates_the_cards_of_its_files_in_place(root: Path) -> None:
    for name in ("a.md", "b.md", "c.md"):
        (root / name).write_text("old")
        feed.add_file(root, root / name, files.stamp(root / name))
    old = feed.load(root)
    (root / "a.md").write_text("newer")
    (root / "b.md").write_text("newer")
    seen = {root / name: files.stamp(root / name) for name in ("a.md", "b.md", "new.md")}
    (root / "b.md").write_text("newest")  # so what was seen is old
    feed.add_count(root, 34, seen)
    a, b, c, count = feed.load(root)
    assert a == dataclasses.replace(old[0], stamp=files.stamp(root / "a.md"))
    assert [b, c] == old[1:]
    assert count.count == 34


def test_a_count_that_is_there_already_still_updates_the_cards(root: Path) -> None:
    path = root / "a.md"
    path.write_text("old")
    feed.add_file(root, path, files.stamp(path))
    count = feed.add_count(root, 34)
    path.write_text("newer")
    assert feed.add_count(root, 34, {path: files.stamp(path)}) == count
    assert [card.stamp for card in feed.load(root)] == [files.stamp(path), None]


# What may be read


def test_files_inside_the_project_are_allowed(root: Path) -> None:
    (root / "link.png").symlink_to(root / "a.png")
    for name in ("a.png", "link.png", "sub/../a.png"):
        assert feed.allowed(root, Card("x", 1, file=Path(name))) == root / "a.png"
    link = root.parent / "link"
    link.symlink_to(root)
    assert feed.allowed(link, Card("x", 1, file=Path("a.png"))) == root / "a.png"
    assert feed.allowed(root, Card("x", 1, note="a")) is None


def test_a_cloned_feed_cannot_show_files_from_outside(root: Path) -> None:
    outside = root.parent / "project-2" / "secret.png"
    (root / "link.png").symlink_to(outside)
    (root / "folder").symlink_to(outside.parent)
    for name in (outside, "../project-2/secret.png", "link.png", "folder/secret.png"):
        assert feed.allowed(root, Card("x", 1, file=Path(name))) is None


@pytest.mark.parametrize("name", ["../secret.png", "link.png"])
def test_a_posted_file_from_outside_is_allowed_in_this_project_only(root: Path, name: str) -> None:
    outside = root.parent / "secret.png"
    (root / "link.png").symlink_to(outside)
    other = root.parent / "other"
    other.mkdir()
    feed.add_file(root, root / name, STAMP)
    card = feed.load(root)[0]
    assert feed.allowed(root, card) == outside
    assert feed.allowed(other, Card("x", 1, file=outside)) is None
    if name == "link.png":
        (root / name).unlink()
        (root / name).symlink_to(root.parent / "another.png")
        assert feed.allowed(root, card) is None


def test_the_watcher_allows_nothing(root: Path) -> None:
    outside = root.parent / "secret.png"
    outside.write_text("x")
    (root / "link.png").symlink_to(outside)
    card = feed.add_file(root, root / "link.png", files.stamp(outside), automatic=True)
    assert feed.allowed(root, card) is None


def test_posting_a_file_that_has_a_card_already_allows_it(root: Path) -> None:
    outside = root.parent / "secret.png"
    feed.add_note(root, "a")
    append(root, line_of(note=None, file=str(outside), stamp=STAMP))
    assert feed.allowed(root, feed.load(root)[1]) is None
    feed.add_file(root, outside, STAMP)
    assert feed.allowed(root, feed.load(root)[1]) == outside


def test_the_list_of_posted_files_is_private_and_read_only_when_it_changed(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = [Path(os.fsdecode(b"/caf\xe9 \n.png")), Path("/b.png")]
    cards = [feed.add_file(root, name, STAMP) for name in names]
    (file,) = (root.parent / "runtime" / "zoshyt").iterdir()
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    assert stat.S_IMODE(file.parent.stat().st_mode) == 0o700
    assert [feed.allowed(root, card) for card in cards] == names
    monkeypatch.setattr(json, "loads", lambda _: pytest.fail("read again"))
    assert [feed.allowed(root, card) for card in cards] == names
    monkeypatch.undo()
    monkeypatch.setenv("JUPYTER_RUNTIME_DIR", str(root.parent / "runtime"))
    third = feed.add_file(root, Path("/c.png"), STAMP)
    assert feed.allowed(root, third) == Path("/c.png")
    for damaged in (b"\xff", b"{", b"5", b"[5]"):
        file.write_bytes(damaged)
        assert feed.allowed(root, third) is None
    feed.add_file(root, Path("/c.png"), STAMP)
    assert feed.allowed(root, third) == Path("/c.png")


def test_a_feed_that_is_too_large_is_refused_unread(root: Path) -> None:
    (root / ".zoshyt").mkdir()
    with feed.feed_path(root).open("wb") as f:
        f.truncate(32 * 1024 * 1024 + 1)
    tracemalloc.start()
    try:
        with pytest.raises(FeedError, match="larger than 32 MB"):
            feed.load(root)
        assert tracemalloc.get_traced_memory()[1] < 1_000_000
    finally:
        tracemalloc.stop()


def test_a_very_long_line_is_not_parsed(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    feed.add_note(root, "a")
    append(root, line_of(v=2, video="x" * (1 << 20)))
    parsed = []
    real = feed._parse
    monkeypatch.setattr(feed, "_parse", lambda line: parsed.append(line) or real(line))
    assert notes(root) == ["a"]
    assert len(parsed) == 1


@pytest.mark.parametrize("character", ["📈", "\x01", '"', "\ud800", "é"])
def test_the_longest_note_can_be_read_again(root: Path, character: str) -> None:
    note = character * feed.MAX_NOTE
    feed.add_note(root, note)
    assert notes(root) == [note]


@pytest.fixture
def deep(root: Path) -> Path:
    """The first of many links, each to the next one, with a real file at the end."""
    (root / "1500.png").write_text("x")
    for number in reversed(range(1500)):
        (root / f"{number}.png").symlink_to(f"{number + 1}.png")
    with pytest.raises(RecursionError):
        os.path.realpath(root / "0.png")
    return root / "0.png"


def test_a_path_that_cannot_be_followed_is_not_allowed(
    root: Path, deep: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    card = Card("x", 1, file=Path("0.png"))
    assert feed.allowed(root, card) is None
    for path in (deep, deep / "a.png"):
        with pytest.raises(FeedError, match="cannot be followed"):
            feed.add_file(root, path, STAMP)
    assert feed.load(root) == []
    for error in (OSError("no"), ValueError("no")):

        def fail(*_: object, error: Exception = error, **__: object) -> str:
            raise error

        monkeypatch.setattr(os.path, "realpath", fail)
        assert feed.allowed(root, card) is None


def test_a_post_that_fails_allows_nothing(root: Path) -> None:
    outside = root.parent / "secret.png"
    card = Card("x", 1, file=outside)
    (root / ".zoshyt").mkdir()
    with feed.feed_path(root).open("wb") as f:
        f.truncate(32 * 1024 * 1024 + 1)
    with pytest.raises(FeedError, match="larger than 32 MB"):
        feed.add_file(root, outside, STAMP, again=True)
    assert feed.allowed(root, card) is None


def test_a_path_is_allowed_only_after_its_card_was_written(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = root.parent / "secret.png"
    before = []
    real = feed._write

    def write(folder: int, data: bytes) -> None:
        real(folder, data)
        before.append(feed.allowed(root, Card("x", 1, file=outside)))

    monkeypatch.setattr(feed, "_write", write)
    card = feed.add_file(root, outside, STAMP)
    assert before == [None]
    assert feed.allowed(root, card) == outside


# Capital letters


@pytest.fixture
def other(root: Path) -> Path:
    """The project, spelled with other letters; it has the file Docs/a.md."""
    (root / "Docs").mkdir()
    (root / "Docs" / "a.md").write_text("a")
    path = root.with_name("PROJECT")
    if sys.platform != "darwin" or not path.exists():
        pytest.skip("this disk tells the names apart")
    return path


def test_the_project_can_be_spelled_in_another_case(root: Path, other: Path) -> None:
    card = feed.add_file(root, Path("/b.png"), STAMP)
    assert feed.allowed(other, card) == Path("/b.png")


@pytest.mark.parametrize("marker", [".git", ".zoshyt", "Docs"])
def test_the_project_is_spelled_as_on_disk(root: Path, other: Path, marker: str) -> None:
    (root / marker).mkdir(exist_ok=True)
    expected = root / "Docs" if marker == "Docs" else root
    assert feed.project_root(other / "docs") == expected


def test_the_home_folder_is_known_in_any_case(
    root: Path, other: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(other))
    (root / ".zoshyt").mkdir()
    assert feed.project_root(root / "Docs") == root / "Docs"


def test_a_file_has_one_card_however_it_is_spelled(root: Path, other: Path) -> None:
    first = feed.add_file(root, root / "Docs" / "a.md", STAMP)
    feed.add_note(root, "a")
    again = feed.add_file(root, other / "docs" / "A.MD", STAMP)
    assert again == first  # nothing has changed, so it stays in place
    last = feed.add_file(other, other / "docs" / "A.MD", LATER)
    assert (last.id, last.file) == (first.id, Path("Docs/a.md"))
    assert [card.file for card in feed.load(root)] == [None, Path("Docs/a.md")]


def test_cards_of_an_older_version_in_other_letters_become_one(root: Path, other: Path) -> None:
    feed.add_note(root, "a")
    for number, name in enumerate(["docs/a.md", str(other / "Docs/A.md"), "docs/b.md"]):
        append(root, line_of(id=str(number), note=None, file=name, stamp=STAMP))
    for card in feed.load(root)[1:]:
        assert feed.allowed(root, card) is not None
    card = feed.add_file(root, root / "Docs" / "a.md", STAMP)
    assert card.file == Path("Docs/a.md")
    assert [c.file for c in feed.load(root)] == [None, Path("docs/b.md"), Path("Docs/a.md")]


def test_a_count_finds_the_card_in_any_case(root: Path, other: Path) -> None:
    path = root / "Docs" / "a.md"
    feed.add_note(root, "a")
    append(root, line_of(note=None, file="docs/A.md", stamp=STAMP))
    feed.add_count(root, 34, {path: files.stamp(path)})
    assert feed.load(root)[1].stamp == files.stamp(path)


def test_a_renamed_file_gets_its_new_title(root: Path, other: Path) -> None:
    path = root / "Docs" / "a.md"
    old = feed.add_file(root, path, files.stamp(path))
    path.rename(root / "Docs" / "A.md")
    new = feed.add_file(root, path, files.stamp(path), automatic=True)
    assert (new.id, new.file) == (old.id, Path("Docs/A.md"))
    assert feed.load(root) == [new]


def test_a_link_keeps_its_name_as_spelled_on_disk(root: Path, other: Path) -> None:
    (root / "Latest.md").symlink_to("docs/A.md")
    (root / "Broken.md").symlink_to("gone")
    assert feed.add_file(root, other / "latest.md", STAMP).file == Path("Latest.md")
    assert feed.add_file(root, other / "broken.md", STAMP).file == Path("Broken.md")


def test_a_second_name_of_a_file_is_another_file(root: Path, other: Path) -> None:
    os.link(root / "Docs" / "a.md", root / "Second.md")
    feed.add_file(root, other / "docs" / "A.md", STAMP)
    feed.add_file(root, other / "second.md", STAMP)
    assert [card.file for card in feed.load(root)] == [Path("Docs/a.md"), Path("Second.md")]


def test_an_unreadable_file_is_spelled_as_on_disk_too(root: Path, other: Path) -> None:
    (root / "Docs" / "a.md").chmod(0)
    assert feed.add_file(root, other / "docs" / "A.md", STAMP).file == Path("Docs/a.md")


def test_a_link_into_the_project_may_use_other_letters(root: Path, other: Path) -> None:
    (root / "link.md").symlink_to(other / "docs" / "A.md")
    path = feed.allowed(root, Card("x", 1, file=Path("link.md")))
    assert path is not None
    assert path.samefile(root / "Docs" / "a.md")


def test_a_posted_file_is_allowed_in_any_case(root: Path, other: Path) -> None:
    outside = root.parent / "Secret.md"
    outside.write_text("a")
    typed = root.parent / "SECRET.md"
    card = Card("x", 1, file=typed)
    assert feed.allowed(root, card) is None
    assert feed.add_file(root, typed, STAMP).file == outside
    for path in (typed, outside, root.parent / "secret.md"):
        found = feed.allowed(other, Card("x", 1, file=path))
        assert found is not None
        assert found.samefile(outside)
    assert feed.allowed(root, Card("x", 1, file=root.parent / "secret2.md")) is None


def test_many_cards_stay_fast(root: Path) -> None:
    for number in range(200):
        (root / str(number)).mkdir()
        (root / str(number) / "README.md").write_text("a")
    (root / ".zoshyt").mkdir()
    for number in range(200):
        append(root, line_of(id=str(number), note=None, file=f"{number}/README.md", stamp=STAMP))
    started = time.monotonic()
    feed.add_file(root, root / "0" / "README.md", LATER)
    cards = feed.load(root)
    assert all(feed.allowed(root, card) for card in cards)
    assert len(cards) == 200
    assert time.monotonic() - started < 1  # really about 0.05


# Runs


def run_of(command: str = "pytest -q", **changes: object) -> Run:
    values = {
        "folder": ".",
        "code": 1,
        "seconds": 45.2,
        "interrupted": False,
        "passed": 1346,
        "failed": 2,
        "names": ("test_a", "test_β[\udce9]"),
        "more": 0,
        "excerpt": "\x1b[31mE  assert 1 == 2\x1b[0m\n",
        "missing": 0,
    }
    return Run(command, **{**values, **changes})


def run_line(**changes: object) -> bytes:
    run = {**dataclasses.asdict(run_of()), **changes}
    return line_of(v=2, note=None, run={k: v for k, v in run.items() if v != "left out"})


def outputs(root: Path) -> list[Path]:
    return sorted((root / ".zoshyt").glob("*.out"))


def test_a_run_and_its_output_are_kept(root: Path) -> None:
    run = run_of()
    card = feed.add_run(root, run, b"all \xff\r\n of it")
    assert feed.load(root) == [card]
    assert card.run == run
    assert (card.note, card.file, card.stamp, card.count) == (None, None, None, None)
    assert feed.run_output(root, card) == b"all \xff\r\n of it"
    (file,) = outputs(root)
    assert file.name.startswith(card.id)
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    with pytest.raises(dataclasses.FrozenInstanceError):
        card.run.code = 0


def test_the_path_of_an_output_is_given_only_if_it_can_be_read(root: Path) -> None:
    old = feed.add_run(root, run_of(), b"old")
    card = feed.add_run(root, run_of(), b"new")
    path = feed.output_path(root, card)
    assert path is not None
    assert path.read_bytes() == b"new"
    assert path.parent == root / ".zoshyt"
    assert feed.output_path(root, old) is None
    assert feed.output_path(root, feed.add_note(root, "a")) is None
    path.unlink()
    path.symlink_to("/etc/hosts")
    assert feed.output_path(root, card) is None


@pytest.mark.parametrize(
    "content",
    [b"", b"# mine\n", b"*.png\n", b"*\n!*.out\n", b"!a\n*\n", b"\xef\xbb\xbf!a\n*\n", b"a\r*\n"],
)
def test_no_run_is_saved_where_git_could_see_it(root: Path, content: bytes) -> None:
    feed.add_note(root, "a")
    ignore = root / ".zoshyt" / ".gitignore"
    ignore.write_bytes(content)
    before = feed.feed_path(root).read_bytes()
    with pytest.raises(FeedError) as error:
        feed.add_run(root, run_of(), b"secret")
    assert str(ignore) in str(error.value)
    assert "`*`" in str(error.value) and "`!`" in str(error.value)
    assert outputs(root) == []
    assert feed.feed_path(root).read_bytes() == before
    feed.add_note(root, "b")
    feed.add_file(root, root / "a.md", STAMP)
    assert notes(root) == ["a", "b", None]
    assert ignore.read_bytes() == content


@pytest.mark.parametrize("kind", ["link", "lost link", "folder", "pipe", "unreadable", "huge"])
def test_no_run_is_saved_without_a_regular_gitignore(root: Path, kind: str) -> None:
    ignore = root / ".zoshyt" / ".gitignore"
    ignore.parent.mkdir()
    outside = root.parent / "outside"
    match kind:
        case "link":
            outside.write_text("*\n")
            ignore.symlink_to(outside)
        case "lost link":
            ignore.symlink_to(outside)
        case "folder":
            ignore.mkdir()
        case "pipe":
            os.mkfifo(ignore)
        case "unreadable":
            ignore.write_text("*\n")
            ignore.chmod(0)
        case "huge":
            ignore.write_bytes(b"*\n" + b"#" * (1 << 20))
    with pytest.raises(FeedError, match=re.escape(str(ignore))):
        feed.add_run(root, run_of(), b"secret")
    assert [path.name for path in ignore.parent.iterdir()] == [".gitignore"]


@pytest.mark.parametrize("content", [b"*", b"*\r\n", b"# all\n*\n\n", b"\xef\xbb\xbf*\n"])
def test_a_run_is_saved_where_git_ignores_everything(root: Path, content: bytes) -> None:
    subprocess.run(["git", "init", "-q", root], check=True)
    feed.add_note(root, "a")
    (root / ".zoshyt" / ".gitignore").write_bytes(content)
    card = feed.add_run(root, run_of(), b"all")
    assert feed.run_output(root, card) == b"all"
    status = ["git", "-C", root, "status", "--porcelain", "--untracked-files=all"]
    assert subprocess.run(status, check=True, capture_output=True).stdout == b""


def git(folder: Path, *args: str) -> str:
    argv = ["git", "-C", folder, "-c", "user.name=a", "-c", "user.email=a@b", *args]
    return subprocess.run(argv, check=True, capture_output=True, text=True).stdout


def track(top: Path, name: str) -> None:
    """Put a file into the index under this name, whatever its letters on disk."""
    blob = git(top, "hash-object", "-w", os.devnull).strip()
    git(top, "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")


@pytest.mark.parametrize(
    ("project", "name"),
    [
        (".", ".zoshyt/feed.jsonl"),
        (".", ".Zoshyt/FEED.jsonl"),
        ("sub/É [a]", "sub/É [a]/.zoshyt/feed.jsonl"),
        ("sub/É [a]", "Sub/é [a]/.zoshyt/feed.jsonl"),
    ],
)
def test_no_run_is_saved_in_a_feed_that_git_tracks(root: Path, project: str, name: str) -> None:
    git(root, "init", "-q")
    folder = root / project
    folder.mkdir(parents=True, exist_ok=True)
    feed.add_note(folder, "a")
    track(root, name)
    git(root, "commit", "-qm", "a")  # as in a clone
    before = feed.feed_path(folder).read_bytes()
    with pytest.raises(FeedError, match="rm --cached") as error:
        feed.add_run(folder, run_of(), b"secret")
    assert outputs(folder) == []
    assert feed.feed_path(folder).read_bytes() == before
    feed.add_note(folder, "b")
    # What the message says to do helps, from any folder.
    command = str(error.value).split("`")[1]
    subprocess.run(command, shell=True, check=True, cwd="/", capture_output=True)
    card = feed.add_run(folder, run_of(), b"all")
    assert feed.run_output(folder, card) == b"all"


def test_the_environment_does_not_hide_a_tracked_feed(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git(root, "init", "-q")
    track(root, ".zoshyt/feed.jsonl")
    monkeypatch.setenv("GIT_LITERAL_PATHSPECS", "1")
    monkeypatch.setenv("GIT_INDEX_FILE", "/gone")
    with pytest.raises(FeedError, match="rm --cached"):
        feed.add_run(root, run_of(), b"secret")


def test_other_tracked_files_do_not_matter(root: Path) -> None:
    git(root, "init", "-q")
    for name in (".zoshyt/.gitignore", ".zoshyt/a.md", "other/.zoshyt/feed.jsonl", "feed.jsonl"):
        track(root, name)
    assert feed.add_run(root, run_of(), b"a") in feed.load(root)


def test_a_repository_that_git_cannot_read_counts_as_tracked(root: Path) -> None:
    git(root, "init", "-q")
    (root / ".git" / "index").write_text("damaged")
    with pytest.raises(FeedError, match="git"):
        feed.add_run(root, run_of(), b"secret")
    assert not (root / ".zoshyt").exists()


def test_a_git_that_takes_too_long_counts_as_tracked(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git(root, "init", "-q")
    program = tmp_path / "bin" / "git"
    program.parent.mkdir()
    program.write_text("#!/bin/sh\nexec sleep 20\n")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{program.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(feed, "_GIT_SECONDS", 0.2)
    began = time.monotonic()
    with pytest.raises(FeedError, match="git"):
        feed.add_run(root, run_of(), b"secret")
    assert time.monotonic() - began < 5
    assert not (root / ".zoshyt").exists()


@pytest.mark.parametrize("case", ["no git", "no repository", "empty .git"])
def test_without_git_or_a_repository_runs_are_saved(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    if case == "no git":
        git(root, "init", "-q")
        track(root, ".zoshyt/feed.jsonl")
        monkeypatch.setenv("PATH", str(tmp_path))
    elif case == "empty .git":
        (root / ".git").mkdir()
    card = feed.add_run(root, run_of(), b"all")
    assert feed.run_output(root, card) == b"all"


def test_the_question_to_git_runs_no_program_of_the_project(root: Path, tmp_path: Path) -> None:
    git(root, "init", "-q")
    program = tmp_path / "program"
    program.write_text(f"#!/bin/sh\ntouch '{tmp_path}/ran'\n")
    program.chmod(0o755)
    for key in ("core.fsmonitor", "core.pager", "pager.ls-files", "core.sshCommand"):
        git(root, "config", key, str(program))
    git(root, "ls-files", "-o")
    assert (tmp_path / "ran").exists(), "git runs no such program, so this proves nothing"
    (tmp_path / "ran").unlink()
    feed.add_run(root, run_of(), b"a")
    assert not (tmp_path / "ran").exists()


def test_an_empty_output_is_not_a_missing_one(root: Path) -> None:
    card = feed.add_run(root, run_of(passed=None, failed=None, names=(), excerpt=""), b"")
    assert feed.run_output(root, card) == b""


def test_other_cards_have_no_output(root: Path) -> None:
    assert feed.run_output(root, Card("x", 1, run=run_of())) is None  # no feed yet
    assert feed.run_output(root, feed.add_note(root, "a")) is None


def test_only_lines_of_runs_have_version_2(root: Path) -> None:
    feed.add_note(root, "a")
    feed.add_file(root, root / "a.md", STAMP)
    feed.add_count(root, 34)
    feed.add_run(root, run_of(), b"")
    lines = feed.feed_path(root).read_bytes().splitlines()
    assert [json.loads(line)["v"] for line in lines] == [1, 1, 1, 2]


def test_a_new_run_replaces_the_old_one_and_moves_to_the_end(root: Path) -> None:
    red = feed.add_run(root, run_of(), b"red")
    other = feed.add_run(root, run_of("cargo test"), b"other")
    elsewhere = feed.add_run(root, run_of(folder="docs"), b"elsewhere")
    green = feed.add_run(root, run_of(code=0, failed=0, names=()), b"green")
    assert feed.load(root) == [other, elsewhere, green]
    assert green.id == red.id
    found = [feed.run_output(root, card) for card in (other, elsewhere, green)]
    assert found == [b"other", b"elsewhere", b"green"]
    assert feed.run_output(root, red) is None  # not the new output
    assert len(outputs(root)) == 3


def test_runs_in_the_same_moment_have_their_own_outputs(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "time", lambda: 1e9)
    old = feed.add_run(root, run_of(), b"old")
    new = feed.add_run(root, run_of(), b"new")
    assert (feed.run_output(root, old), feed.run_output(root, new)) == (None, b"new")


def test_the_folder_of_a_run_has_one_spelling(root: Path) -> None:
    (root / "docs").mkdir()
    (root.parent / "link").symlink_to(root / "docs")
    for folder in ("docs", "./docs/", "docs/../docs", str(root / "docs"), "../link"):
        assert feed.add_run(root, run_of(folder=folder), b"").run.folder == "docs"
    assert feed.add_run(root, run_of(folder=str(root)), b"").run.folder == "."
    assert feed.add_run(root, run_of(folder=".."), b"").run.folder == str(root.parent)
    assert len(feed.load(root)) == 3


def test_the_folder_of_a_run_is_spelled_as_on_disk(root: Path, other: Path) -> None:
    feed.add_run(root, run_of(folder="Docs"), b"")
    card = feed.add_run(other, run_of(folder=str(other / "docs")), b"")
    assert card.run.folder == "Docs"
    assert feed.load(root) == [card]


def test_the_output_is_there_before_the_card(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old = feed.add_run(root, run_of(), b"old")
    seen = []
    real = feed._write

    def write(folder: int, data: bytes) -> None:
        seen.append([feed.run_output(root, card) for card in feed.load(root)])
        real(folder, data)
        seen.append([feed.run_output(root, card) for card in feed.load(root)])

    monkeypatch.setattr(feed, "_write", write)
    feed.add_run(root, run_of(), b"new")
    assert seen == [[b"old"], [b"new"]]
    assert feed.run_output(root, old) is None


def test_a_run_that_cannot_be_saved_leaves_no_output(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = feed.add_run(root, run_of(), b"old")

    def full(*_: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(feed, "_write", full)
    with pytest.raises(FeedError, match="No space left"):
        feed.add_run(root, run_of(), b"new")
    assert feed.load(root) == [old]
    assert feed.run_output(root, old) == b"old"
    assert len(outputs(root)) == 1


def test_runs_of_several_processes_keep_their_outputs(root: Path) -> None:
    argv = [sys.executable, "-c", RUNNING, str(root)]
    running = [subprocess.Popen([*argv, name]) for name in "abc"]
    while any(process.poll() is None for process in running):
        for card in feed.load(root):
            if card.run:  # never the output of another run
                expected = card.run.excerpt.encode() * 1000
                assert feed.run_output(root, card) in (None, expected)
    assert [process.returncode for process in running] == [0, 0, 0]
    runs = [card for card in feed.load(root) if card.run]
    assert sorted(card.run.command for card in runs) == ["a", "b", "c", "same"]
    for card in runs:
        assert feed.run_output(root, card) == card.run.excerpt.encode() * 1000
    assert len(outputs(root)) == 4


# Outputs that go


def test_the_output_goes_with_a_trimmed_card(root: Path) -> None:
    feed.add_run(root, run_of("first"), b"first")
    kept = feed.add_run(root, run_of("second"), b"second")
    with feed.feed_path(root).open("ab") as f:
        f.writelines(line_of(id=str(n), note="a") + b"\n" for n in range(198))
    feed.add_note(root, "last")
    assert feed.load(root)[0] == kept
    assert feed.run_output(root, kept) == b"second"
    assert len(outputs(root)) == 1


def test_the_output_goes_when_the_card_is_gone_from_the_feed(root: Path) -> None:
    feed.add_run(root, run_of(), b"a")
    feed.feed_path(root).unlink()
    feed.add_note(root, "a")
    assert outputs(root) == []


def test_only_files_named_by_this_module_are_deleted(root: Path) -> None:
    card = feed.add_run(root, run_of(), b"a")
    folder = root / ".zoshyt"
    name = outputs(root)[0].name
    ours = "0" * 32 + name[len(card.id) :]
    others = [f"{card.id}.out", f"{name}.txt", f"a {name}", "notes.out", "x.md", f"{name}\n"]
    end = name[len(card.id) :]
    others += [f"build{end}", f"{'0' * 31}{end}", f"{'0' * 33}{end}", f"{'0' * 31}g{end}"]
    for other in (ours, *others):
        (folder / other).write_text("a")
    (folder / f"1{ours[1:]}").mkdir()
    feed.add_note(root, "a")
    assert not (folder / ours).exists()
    assert all((folder / other).exists() for other in others)
    assert (folder / f"1{ours[1:]}").is_dir()
    assert feed.run_output(root, card) == b"a"


def test_a_card_with_another_id_never_names_an_output(root: Path) -> None:
    feed.add_note(root, "a")
    line = json.loads(run_line(folder="."))
    append(root, json.dumps({**line, "id": "build"}).encode())
    old = feed.load(root)[-1]
    file = root / ".zoshyt" / f"build-{struct.pack('>d', old.time).hex()}.out"
    file.write_text("not ours")
    assert feed.run_output(root, old) is None
    assert feed.output_path(root, old) is None
    new = feed.add_run(root, run_of(), b"new")
    assert re.fullmatch("[0-9a-f]{32}", new.id)
    assert feed.load(root)[1:] == [new]
    assert feed.run_output(root, new) == b"new"
    assert feed.add_run(root, run_of(), b"newer").id == new.id
    assert file.read_text() == "not ours"


def test_a_file_that_a_newer_version_may_use_is_kept(root: Path) -> None:
    card = feed.add_run(root, run_of(), b"a")
    path = feed.feed_path(root)
    path.write_bytes(path.read_bytes().replace(b'"v": 2', b'"v": 3'))
    feed.add_note(root, "a")
    assert [c.note for c in feed.load(root)] == ["a"]
    assert feed.run_output(root, card) == b"a"


def test_the_oldest_outputs_go_when_all_are_too_large(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(feed, "_MAX_OUTPUTS", 250)
    cards = [feed.add_run(root, run_of(str(n)), b"a" * 100) for n in range(3)]
    small = feed.add_run(root, run_of("small"), b"a" * 50)
    assert feed.load(root) == [*cards, small]
    found = [feed.run_output(root, card) is not None for card in (*cards, small)]
    assert found == [False, True, True, True]


def test_the_limit_of_all_outputs_is_50_mb() -> None:
    assert feed._MAX_OUTPUTS == 50 * 1024 * 1024


# Runs that cannot be trusted


@pytest.mark.parametrize(
    "changes",
    [
        {"command": ""},
        {"command": 5},
        {"command": "a" * 20_001},
        {"command": "left out"},
        {"folder": ""},
        {"folder": None},
        {"folder": "a\0"},
        {"folder": "\ud800"},
        {"folder": "a/" * 2049},
        {"code": None},
        {"code": 1.5},
        {"code": True},
        {"code": 1 << 40},
        {"seconds": -1},
        {"seconds": float("nan")},
        {"seconds": float("inf")},
        {"seconds": "1"},
        {"seconds": True},
        {"interrupted": 1},
        {"passed": -1},
        {"passed": "1"},
        {"failed": 1.0},
        {"failed": 1 << 80},
        {"names": "abc"},
        {"names": ["a"] * 11},
        {"names": ["a", 5]},
        {"names": ["a" * 1001]},
        {"more": -1},
        {"more": None},
        {"excerpt": None},
        {"excerpt": "a" * 20_001},
        {"excerpt": "a\n" * 61},
        {"missing": -1},
        {"missing": "left out"},
    ],
)
def test_a_damaged_run_is_skipped(root: Path, changes: dict[str, object]) -> None:
    feed.add_note(root, "a")
    append(root, run_line(**changes))
    append(root, run_line())
    assert len(feed.load(root)) == 2


@pytest.mark.parametrize("line", [line_of(v=2, note=None, run=[]), line_of(v=2, run={})])
def test_a_damaged_line_of_a_run_is_skipped(root: Path, line: bytes) -> None:
    feed.add_note(root, "a")
    append(root, line)
    append(root, line_of(id="y", note=None, run=dataclasses.asdict(run_of())))  # version 1
    assert notes(root) == ["a"]


def test_the_largest_run_can_be_read_again(root: Path) -> None:
    run = run_of(
        "\x01" * 20_000,
        names=("\x01" * 1000,) * 10,
        excerpt="\x01" * 19_940 + "\n" * 60,
    )
    card = feed.add_run(root, run, b"a" * feed.MAX_OUTPUT)
    assert feed.load(root) == [card]
    assert card.run == run
    assert feed.run_output(root, card) == b"a" * feed.MAX_OUTPUT


def test_a_long_name_is_cut(root: Path) -> None:
    card = feed.add_run(root, run_of(names=("a" * 100_000, "b")), b"")
    assert card.run.names == ("a" * 999 + "…", "b")
    assert feed.load(root) == [card]


@pytest.mark.parametrize(
    "changes", [{"names": ("a",) * 11}, {"excerpt": "\n" * 61}, {"code": None}]
)
def test_a_run_that_could_not_be_read_again_is_an_error(
    root: Path, changes: dict[str, object]
) -> None:
    with pytest.raises(FeedError, match="cannot be saved"):
        feed.add_run(root, run_of(**changes), b"")
    assert feed.load(root) == []


def test_a_very_large_output_is_an_error(root: Path) -> None:
    with pytest.raises(FeedError, match="larger than 2 MB"):
        feed.add_run(root, run_of(), b"a" * (feed.MAX_OUTPUT + 1))
    assert feed.load(root) == []


def test_an_output_is_only_read_from_a_regular_file(root: Path) -> None:
    card = feed.add_run(root, run_of(), b"a")
    secret = root.parent / "secret"
    secret.write_text("secret")
    (file,) = outputs(root)
    file.unlink()
    file.symlink_to(secret)
    assert feed.run_output(root, card) is None
    file.unlink()
    os.mkfifo(file)
    assert feed.run_output(root, card) is None  # and does not wait
    file.unlink()
    file.mkdir()
    assert feed.run_output(root, card) is None
    file.rmdir()
    with file.open("wb") as f:
        f.truncate(feed.MAX_OUTPUT + 1)
    assert feed.run_output(root, card) is None


def test_an_output_is_not_read_through_a_linked_folder(root: Path) -> None:
    card = feed.add_run(root, run_of(), b"a")
    (root / ".zoshyt").rename(root.parent / "outside")
    (root / ".zoshyt").symlink_to(root.parent / "outside")
    assert feed.run_output(root, card) is None


def test_no_output_is_written_or_deleted_through_a_link(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "time", lambda: 1e9)
    card = feed.add_run(root, run_of(), b"a")
    (file,) = outputs(root)
    feed.feed_path(root).unlink()
    secret = root.parent / "secret"
    secret.write_text("secret")
    file.unlink()
    file.symlink_to(secret)
    monkeypatch.setattr("uuid.uuid4", lambda: type("Id", (), {"hex": card.id}))
    again = feed.add_run(root, run_of(), b"b")
    assert feed.run_output(root, again) == b"b"
    assert secret.read_text() == "secret"
