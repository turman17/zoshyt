"""Tests of the feed: the project's file of cards, shared by panes and `zoshyt post`."""

import dataclasses
import json
import os
import stat
import subprocess
import sys
import time
import tracemalloc
from pathlib import Path

import pytest

from zoshyt import feed, files
from zoshyt.feed import Card, FeedError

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


@pytest.mark.skipif(sys.platform != "darwin", reason="file names differ in case")
def test_the_project_can_be_spelled_in_another_case(root: Path) -> None:
    other = root.with_name("PROJECT")
    if not other.exists():
        pytest.skip("this disk tells the names apart")
    card = feed.add_file(root, Path("/b.png"), STAMP)
    assert feed.allowed(other, card) == Path("/b.png")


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
