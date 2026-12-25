import json
import os
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from zoshyt import explain
from zoshyt.explain import ExplainError

CELLS = [("a", "x = 1"), ("b", "print(x)")]

Install = Callable[[str], None]


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The only folder on PATH, so that the real `claude` is never found."""
    folder = tmp_path / "bin"
    folder.mkdir()
    monkeypatch.setenv("PATH", str(folder))
    return folder


@pytest.fixture
def install(folder: Path) -> Install:
    """Install a stand-in for `claude` that runs the given Python code."""

    def install(code: str) -> None:
        program = folder / "claude"
        program.write_text(f"#!{sys.executable}\nimport json, os, subprocess, sys, time\n{code}\n")
        program.chmod(0o755)

    return install


def replying(result: object, code: int = 0, **extra: object) -> str:
    reply = json.dumps({"is_error": code != 0, "result": result, **extra})
    return f"sys.stdin.read()\nprint({reply!r})\nsys.exit({code})"


def ask(cells: list[tuple[str, str]] = CELLS) -> dict[str, str]:
    return explain.explain(cells, threading.Event())


def test_sends_code_as_json_and_returns_text_by_cell(install: Install, folder: Path) -> None:
    seen = folder / "seen"
    install(
        "cells = json.load(sys.stdin)\n"
        "seen = {'argv': sys.argv[1:], 'files': os.listdir(), 'cwd': os.getcwd(), 'cells': cells}\n"
        f"open({str(seen)!r}, 'w').write(json.dumps(seen))\n"
        "print(json.dumps({'result': json.dumps({c['id']: 'About ' + c['code'] for c in cells})}))"
    )
    assert ask() == {"a": "About x = 1", "b": "About print(x)"}
    call = json.loads(seen.read_text())
    assert call["cells"] == [{"id": "a", "code": "x = 1"}, {"id": "b", "code": "print(x)"}]
    assert call["files"] == []
    assert not Path(call["cwd"]).exists()
    argv = call["argv"]
    for option, value in [("--model", "haiku"), ("--tools", ""), ("--setting-sources", "")]:
        assert argv[argv.index(option) + 1] == value
    assert {"-p", "--strict-mcp-config", "--no-session-persistence"} <= set(argv)


@pytest.mark.parametrize(
    "answer",
    [
        '{"a": "Sets x."}',
        '```json\n{"a": "Sets x."}\n```',
        'Here it is:\n{"a": "Sets x."}\nDone.',
        '{"a": "Sets x.", "other": "Not asked for.", "b": 5}',
        '{"a": "  Sets\\n\\tx. ", "b": " "}',
        '{"a": "Sets \\u202ex.", "b": "\\u202e\\u2066"}',
        '{"a": "\\u001b[31mSets\\u001b[0m x\\u0007.\\ud800"}',
    ],
)
def test_answer_is_checked_and_cleaned(install: Install, answer: str) -> None:
    install(replying(answer))
    assert ask() == {"a": "Sets x."}


def test_long_text_is_cut(install: Install) -> None:
    install(replying(json.dumps({"a": "word " * 1000})))
    text = ask()["a"]
    assert len(text) <= explain.MAX_TEXT
    assert text.endswith("word…")


@pytest.mark.parametrize(
    ("start", "kept"),
    [
        ("Loads sales. Draws them (by month). ", "Loads sales. Draws them (by month)."),
        ('Titles it "Sales." ', 'Titles it "Sales."'),
        ("Rounds to 2.5 units, e.g. for prices, ", None),
    ],
)
def test_long_text_ends_after_a_whole_sentence_or_word(
    install: Install, start: str, kept: str | None
) -> None:
    text = start + "Then combines " * 100
    install(replying(json.dumps({"a": text})))
    about = ask()["a"]
    if kept is not None:
        assert about == kept
    else:
        assert len(about) <= explain.MAX_TEXT
        assert about.endswith((" Then…", " combines…"))


def test_sentence_that_just_fits_is_kept(install: Install) -> None:
    sentence = "x" * (explain.MAX_TEXT - 1) + "."
    install(replying(json.dumps({"a": sentence + " More."})))
    assert ask() == {"a": sentence}


def test_long_text_without_spaces_is_cut(install: Install) -> None:
    install(replying(json.dumps({"a": "x" * 1000})))
    assert ask() == {"a": "x" * (explain.MAX_TEXT - 1) + "…"}


def test_huge_cell_is_sent_in_part(install: Install) -> None:
    install(
        "cells = json.load(sys.stdin)\n"
        "print(json.dumps({'result': json.dumps({'a': str(len(cells[0]['code']))})}))"
    )
    assert ask([("a", "x" * 1_000_000)]) == {"a": str(explain.MAX_CODE)}


def test_large_batch_reaches_a_program_that_reads_late(install: Install) -> None:
    install(
        "time.sleep(0.3)\n"
        "cells = json.loads(sys.stdin.buffer.read())\n"
        "print(json.dumps({'result': json.dumps({c['id']: c['code'][-9:] for c in cells})}))"
    )
    code = "\U0001f4d3" * (explain.MAX_CODE - 9)  # more bytes than a pipe holds
    cells = [("a", code + "# кінець\ud800"), ("b", code + "# the end")]
    assert ask(cells) == {"a": "# кінець?", "b": "# the end"}


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (replying("Not logged in · Please run /login", 1, api_error="no_credential"), "logged in"),
        (replying("Invalid API key", 1, api_error_status=401), "logged in"),
        (replying("Not logged in · Please run /login", 1), "logged in"),
        (replying("You've hit your limit · resets 3pm", 1), "limit"),
        (replying("Too many requests", 1, api_error_status=429), "limit"),
        (
            replying("Busy\x1b[31m\nnow", 1, api_error_status=529),
            "claude failed: Busy now",
        ),
        ("sys.exit('unknown option')", "claude failed: unknown option$"),
        (
            r"sys.exit('\n\x1b[31merror:\x1b[0m bad\u202e option\nmore')",
            "failed: error: bad option$",
        ),
        ("sys.exit('word ' * 100000)", "claude failed: word .*…$"),
        ("sys.stderr.write('noise')\n" + replying("Busy now", 1), "claude failed: Busy now$"),
        ("sys.stderr.write('details')\n" + replying("", 1), "claude failed: details$"),
        (replying("", 1), "claude failed$"),
        ("print('no JSON')", "unusable"),
        ("print('[' * 100000)", "unusable"),
        ("print('[]')", "unusable"),
        (replying(None), "unusable"),
        (replying("Sorry, no."), "unusable"),
        (replying('["a"]'), "unusable"),
        (replying('{"other": "Text."}'), "unusable"),
        (replying('{"a": "\\u202e"}'), "unusable"),
        (replying('{"a": ' * 100000 + "}"), "unusable"),
        ("sys.stdout.buffer.write(b'\\xff')", "unusable"),
    ],
)
def test_failure_has_a_short_reason(install: Install, code: str, reason: str) -> None:
    install(code)
    with pytest.raises(ExplainError, match=reason) as error:
        ask()
    message = str(error.value)
    assert len(message) <= 100
    assert message.isprintable()


@pytest.mark.usefixtures("folder")
def test_missing_program_is_reported() -> None:
    with pytest.raises(ExplainError, match="not installed"):
        ask()


def test_program_that_cannot_start_is_reported(folder: Path) -> None:
    program = folder / "claude"
    program.write_text("#!/no/such/program\n")
    program.chmod(0o755)
    with pytest.raises(ExplainError, match="cannot start"):
        ask()


def hanging(pids: Path) -> str:
    """A `claude` with a child; both ignore polite signals and would run for a minute."""
    child = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
    return (
        f"child = subprocess.Popen([sys.executable, '-c', {child!r}])\n"
        f"open({str(pids)!r} + '.tmp', 'w').write(f'{{os.getpid()}} {{child.pid}}')\n"
        f"os.rename({str(pids)!r} + '.tmp', {str(pids)!r})\n"
        "time.sleep(60)"
    )


def assert_ended(pids: Path) -> None:
    deadline = time.monotonic() + 5
    for pid in map(int, pids.read_text().split()):
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            assert time.monotonic() < deadline, f"process {pid} is still running"
            time.sleep(0.01)


@pytest.mark.parametrize("ending", ["", "\nos._exit(0)"])
def test_cancelling_ends_the_program_and_its_children(
    install: Install, tmp_path: Path, ending: str
) -> None:
    pids = tmp_path / "pids"
    code = hanging(pids)
    # Also when only the child is left, holding the output open.
    install(code.replace("\ntime.sleep(60)", ending) if ending else code)
    cancelled = threading.Event()
    results: list[dict[str, str]] = []
    thread = threading.Thread(target=lambda: results.append(explain.explain(CELLS, cancelled)))
    thread.start()
    deadline = time.monotonic() + 20
    while not pids.exists() and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.01)
    start = time.monotonic()
    cancelled.set()
    thread.join(timeout=20)
    assert time.monotonic() - start < 1
    assert results == [{}]
    assert_ended(pids)


def test_nothing_starts_if_already_cancelled(install: Install, tmp_path: Path) -> None:
    pids = tmp_path / "pids"
    install(hanging(pids))
    cancelled = threading.Event()
    cancelled.set()
    assert explain.explain(CELLS, cancelled) == {}
    assert not pids.exists()


def test_slow_program_is_ended(
    install: Install, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(explain, "TIMEOUT", 2)
    pids = tmp_path / "pids"
    install(hanging(pids))
    with pytest.raises(ExplainError, match="in time"):
        ask()
    assert_ended(pids)


def test_batches_keep_order_and_limits() -> None:
    small = [(str(n), "x") for n in range(explain.MAX_CELLS * 2 + 1)]
    batches = list(explain.batches(small))
    assert [c for batch in batches for c in batch] == small
    assert [len(b) for b in batches] == [explain.MAX_CELLS, explain.MAX_CELLS, 1]


def test_batches_split_large_code() -> None:
    half = "x" * (explain.MAX_BATCH_CODE // 2)
    cells = [("a", half), ("b", half), ("c", "x"), ("d", "x" * 1_000_000), ("e", "x")]
    batches = [[cell_id for cell_id, _ in batch] for batch in explain.batches(cells)]
    assert batches == [["a", "b"], ["c", "d", "e"]]


def test_no_cells_make_no_batches() -> None:
    assert list(explain.batches([])) == []
