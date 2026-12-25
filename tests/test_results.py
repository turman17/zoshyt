"""The outputs in `tests/outputs/` are real, except those with `handwritten` in their name."""

import time
from pathlib import Path

import pytest

from zoshyt.results import Result, read

OUTPUTS = Path(__file__).parent / "outputs"
CUT = ["pytest-failed", "cargo-failed-all", "go-failed-v", "vitest-failed", "jest-failed"]


def output(name: str) -> bytes:
    return (OUTPUTS / f"{name}.txt").read_bytes()


CALC = "test_calc.py::"
PYTEST_NAMES = (
    f"{CALC}test_text[b - c]",
    f"{CALC}test_text[d e]",
    f"{CALC}TestGroup::test_inside",
    f"{CALC}test_fixture",
)
VITEST_NAMES = (
    "calc.test.js > calc > has 2 failed > 3 passed",
    "calc.test.js > calc > deep > throws",
)
JEST_NAMES = ("calc › has 2 failed > 3 passed", "calc › deep › throws")


@pytest.mark.parametrize(
    ("name", "passed"),
    [
        ("pytest-passed", 5),
        ("pytest-passed-q", 5),
        ("pytest-passed-v", 5),
        ("cargo-passed", 6),
        ("cargo-passed-q", 6),
        ("go-passed", None),  # without -v, go does not say how many
        ("go-passed-v", 7),
        ("vitest-passed", 1),
        ("jest-passed", 1),
    ],
)
def test_passed(name: str, passed: int | None) -> None:
    assert read(output(name), 0) == Result(passed, 0, (), 0, "")


@pytest.mark.parametrize(
    ("name", "passed", "failed", "names", "first", "last"),
    [
        ("pytest-failed", 7, 4, PYTEST_NAMES, "ERROR at setup of", "test_calc.py:25: RuntimeError"),
        ("pytest-failed-q", 7, 4, PYTEST_NAMES, "ERROR at setup of", "py:25: RuntimeError"),
        ("pytest-failed-x", 2, 1, PYTEST_NAMES[:1], "test_text[b - c]", "captured b - c"),
        ("pytest-failed-v-color", 7, 4, PYTEST_NAMES, "ERROR at setup of", "RuntimeError"),
        ("pytest-failed-short", 2, 4, (), "ERROR at setup of", "RuntimeError: no database"),
        ("pytest-failed-no-tb", 2, 4, PYTEST_NAMES, "..FFFEsxX", "1 error in 0.01s"),
        (
            "pytest-failed-line",
            2,
            4,
            PYTEST_NAMES,
            "ERROR at setup of",
            "RuntimeError: no database",
        ),
        (
            "pytest-failed-line-many",
            1,
            30,
            (),
            "E   AssertionError: case 00",
            "⋯",
        ),
        ("pytest-collection", 0, 1, ("test_import.py",), "ERROR collecting", "'missing_module'"),
        (
            "pytest-collection-continue",
            5,
            1,
            ("test_import.py",),
            "ERROR collecting",
            "'missing_module'",
        ),
        ("pytest-no-summary", None, None, PYTEST_NAMES, "ERROR at setup of", "RuntimeError"),
        (
            "pytest-subtests",
            1,
            3,
            ("test_deep.py::test_deep", "test_deep.py::test_subtests"),
            " test_deep ",
            "Captured stdout call",
        ),
        (
            "pytest-xdist-handwritten",
            2,
            1,
            PYTEST_NAMES[:1],
            "test_text[b - c]",
            "test_calc.py:15: AssertionError",
        ),
        ("cargo-failed", 2, 1, ("tests::prices",), "---- tests::prices stdout", "right: 5"),
        (
            "cargo-failed-all",
            4,
            2,
            ("tests::prices", "closes"),
            "---- tests::prices stdout",
            "right: 5",
        ),
        ("cargo-failed-q", 4, 2, ("tests::prices", "closes"), "---- tests::prices", "right: 5"),
        (
            "cargo-failed-color",
            4,
            2,
            ("tests::prices", "closes"),
            "---- tests::prices",
            "note: run",
        ),
        ("go-failed", None, 2, ("TestTable/case_2", "TestSub"), "--- FAIL: TestTable", "want 3"),
        (
            "go-failed-v",
            5,
            2,
            ("TestTable/case_2", "TestSub"),
            "=== RUN   TestTable/case_2",
            "--- FAIL: TestTable/case_2",
        ),
        ("go-parallel-v", 1, 1, ("TestB",), "=== RUN   TestB", "--- FAIL: TestB"),
        ("go-panic", None, 1, ("TestPanics",), "--- FAIL: TestPanics", "testing.go:2260"),
        ("go-panic-v", 3, 1, ("TestPanics",), "=== RUN   TestPanics", "testing.go:2260"),
        ("go-build", None, 1, ("example.com/shop/build",), "# example.com", "undefined: undefined"),
        ("go-timeout", None, 1, ("example.com/shop/hang",), "panic: test timed", "testing.go:2260"),
        ("vitest-failed", 2, 2, VITEST_NAMES, "FAIL  calc.test.js", "})"),
        ("vitest-failed-color", 2, 2, VITEST_NAMES, "FAIL", "})"),
        ("vitest-verbose", 2, 2, VITEST_NAMES, "FAIL  calc.test.js", "})"),
        ("vitest-import", 1, 1, ("import.test.js",), "FAIL  import.test.js", "2|"),
        ("jest-failed", 2, 2, JEST_NAMES, "● calc › has 2", "(calc.test.js:3:80)"),
        ("jest-failed-color", 2, 2, JEST_NAMES, "calc › has 2", "calc.test.js"),
        ("jest-verbose", 2, 2, JEST_NAMES, "● calc › has 2", "(calc.test.js:3:80)"),
        ("jest-import", 1, 1, ("import.test.js",), "● Test suite failed", "(import.test.js:1:24)"),
    ],
)
def test_failed(
    name: str, passed: int | None, failed: int | None, names: tuple[str, ...], first: str, last: str
) -> None:
    result = read(output(name), 1)
    assert (result.passed, result.failed) == (passed, failed)
    assert (result.names, result.more) == (names, 0)
    lines = result.excerpt.split("\n")
    assert first in lines[0]
    assert last in lines[-1]
    assert len(lines) <= 60


@pytest.mark.parametrize("name", ["cargo-build", "pytest-usage", "vitest-none", "pytest-no-tests"])
def test_no_tests_and_other_tools_show_the_output(name: str) -> None:
    result = read(output(name), 1)
    assert (result.failed, result.names) == (None, ())
    assert result.excerpt.split("\n") == output(name).decode().strip("\n").split("\n")


@pytest.mark.parametrize("count", [59, 60, 61, 300])
def test_a_long_output_of_another_tool_shows_its_start_and_its_end(count: int) -> None:
    # A linter has its first error at the start, a build at the end.
    lines = [f"line {n}" for n in range(count)]
    shown = lines if count <= 60 else [*lines[:20], "⋯", *lines[-39:]]
    assert read(("\n\n" + "\n".join(lines) + "\n\n").encode(), 1).excerpt.split("\n") == shown


def test_go_shows_the_log_of_the_failed_case_only() -> None:
    assert read(output("go-failed-v"), 1).excerpt.split("\n") == [
        "=== RUN   TestTable/case_2",
        "    calc_test.go:10: checking 2",
        "    calc_test.go:12: got 2, want 3",
        "--- FAIL: TestTable (0.00s)",
        "    --- FAIL: TestTable/case_2 (0.00s)",
    ]


@pytest.mark.parametrize("name", ["pytest-failed-v-color", "vitest-failed-color", "cargo-failed"])
def test_the_excerpt_is_a_part_of_the_output_as_it_was(name: str) -> None:
    assert read(output(name), 1).excerpt in output(name).decode()


def test_colours_are_kept() -> None:
    assert "\x1b[31m" in read(output("pytest-failed-v-color"), 1).excerpt


def test_a_message_that_looks_like_a_summary_makes_the_counts_unsure() -> None:
    result = read(output("pytest-failed-ci"), 1)  # with CI=1 messages have all their lines
    assert (result.passed, result.failed) == (None, None)
    assert result.names == ("test_deep.py::test_deep", "test_deep.py::test_subtests")


VERIFY = (
    "→ kernel: python -m pytest -q\n✓ lint: All checks passed!\n✓ kernel: 44 passed in 25.52s\n"
)


def test_parts_of_verify_are_added_up() -> None:
    passed = VERIFY + "✓ rest: 300 passed, 2 skipped in 61.00s (0:01:01)\n"
    assert read(passed.encode(), 0) == Result(344, 0, (), 0, "")
    failed = (
        VERIFY.encode()
        + "✗ rest\n".encode()
        + output("pytest-failed-q")
        + b"\xe2\x9c\x93 a: 1 passed in 1.00s\n"
    )
    result = read(failed, 1)
    assert (result.passed, result.failed, result.names) == (52, 4, PYTEST_NAMES)


def test_different_tools_are_added_up() -> None:
    names = ["pytest-failed", "cargo-failed-all", "go-failed-v", "vitest-failed", "jest-import"]
    result = read(b"".join(map(output, names)), 1)
    assert (result.passed, result.failed) == (7 + 4 + 5 + 2 + 1, 4 + 2 + 2 + 2 + 1)
    assert (len(result.names), result.more) == (10, 1)
    assert "ERROR at setup" in result.excerpt


@pytest.mark.parametrize("first", ["pytest-failed", "pytest-failed-x", "pytest-passed-q", *CUT[1:]])
def test_two_runs_are_added_up(first: str) -> None:
    for second in ["pytest-failed-no-tb", "pytest-collection", "cargo-passed", *CUT]:
        both = read(output(first) + output(second), 1)
        one, two = read(output(first), 1), read(output(second), 1)
        assert both.passed == (one.passed or 0) + (two.passed or 0), second
        assert both.failed == ((one.failed or 0) + (two.failed or 0) or None), second


def test_runs_that_cannot_be_told_apart_are_unsure() -> None:
    result = read(output("pytest-failed-short") + output("pytest-failed-no-tb"), 1)
    assert (result.passed, result.failed) == (None, None)


@pytest.mark.parametrize("name", ["pytest-failed-short", "pytest-failed-line-many"])
def test_no_counts_when_another_tool_follows_a_report_without_a_summary(name: str) -> None:
    """The end of such a report may be what a failed test printed, and the real one never came."""
    for second in ("cargo-passed", "go-failed-v", "vitest-failed", "jest-failed"):
        both = read(output(name) + output(second), 1)
        assert (both.passed, both.failed, both.names) == (None, None, ())
        assert both.excerpt == read(output(name), 1).excerpt


def test_an_inner_run_and_another_tool_in_a_report_that_was_killed_are_not_counted() -> None:
    killed = (
        b"F                                                                        [100%]\n"
        b"=================================== FAILURES ===================================\n"
        b"__________________________________ test_outer __________________________________\n"
        b"test_outer.py:9: in test_outer\n"
        b"    assert False\n"
        b"E   assert False\n"
        b"----------------------------- Captured stdout call -----------------------------\n"
        b"...F                                                                     [100%]\n"
        b"1 failed, 3 passed in 0.01s\n"
    ) + output("cargo-passed")
    result = read(killed, 1)
    assert (result.passed, result.failed) == (None, None)


def test_a_printed_end_does_not_let_the_next_tool_in() -> None:
    """The output of a failed test has an end like that of pytest; the real one never came."""
    printed = b"3 passed in 0.10s\n" + output("cargo-passed")
    whole = output("pytest-failed-short").replace(b"captured d e\n", printed)
    assert whole.count(b"3 passed in 0.10s") == 1
    assert read(whole, 1).passed is None
    killed = whole.partition(printed)[0] + printed
    assert (read(killed, 1).passed, read(killed, 1).failed) == (None, None)


def test_a_printed_end_with_the_right_number_is_unsure_when_the_report_goes_on() -> None:
    message = b"E   RuntimeError: no database\n"
    printed = message + b"1 failed in 0.10s\n" + output("cargo-passed")
    result = read(output("pytest-failed-short").replace(message, printed), 1)
    assert (result.passed, result.failed) == (None, None)


def test_failures_of_one_line_end_before_the_next_tool() -> None:
    first = output("pytest-failed-line-many").partition(b"E   AssertionError: case 02")[0]
    text = first + b"2 failed, 29 passed in 0.01s\n" + output("cargo-passed")
    result = read(text, 1)
    assert result.excerpt.endswith("/work/py/test_many.py:6: AssertionError: case 01")


NO_TESTS = {"cargo-build", "pytest-usage", "vitest-none", "pytest-no-tests"}


def test_all_pairs_of_outputs_give_the_sum_or_no_count() -> None:
    texts = {path.stem: path.read_bytes() for path in sorted(OUTPUTS.glob("*.txt"))}
    known = {}
    for name, text in texts.items():
        one, unfailed = read(text, 1), read(text, 0)  # a known 0 is shown only for exit code 0
        failed = unfailed.failed if one.failed is None else one.failed
        known[name] = {"passed": one.passed, "failed": failed}
        if name in NO_TESTS:
            known[name] = {"passed": one.passed or 0, "failed": failed or 0}
    for first in texts:
        for second in texts:
            both = read(texts[first] + texts[second], 1)
            for kind in ("passed", "failed"):
                count = getattr(both, kind)
                if count is not None:
                    counts = known[first][kind], known[second][kind]
                    assert None not in counts, (first, second, kind, count)
                    assert count == sum(counts), (first, second, kind)


def test_an_unknown_part_makes_the_sum_unknown() -> None:
    result = read(output("pytest-passed") + output("go-passed"), 0)
    assert (result.passed, result.failed) == (None, 0)


def test_counts_that_contradict_the_exit_code_are_dropped() -> None:
    assert read(output("pytest-failed"), 0) == Result(None, None, (), 0, "")
    result = read(output("pytest-passed"), 1)  # such as too little coverage
    assert (result.passed, result.failed) == (5, None)
    assert "5 passed" in result.excerpt


@pytest.mark.parametrize("name", CUT)
def test_a_cut_output_never_gives_more_than_the_whole(name: str) -> None:
    lines = output(name).split(b"\n")
    whole = read(output(name), 1)
    assert whole.passed is not None and whole.failed is not None
    for end in range(len(lines)):
        for kept in (lines[:end], lines[end:]):
            result = read(b"\n".join(kept), 1)
            assert (result.passed or 0) <= whole.passed
            assert (result.failed or 0) <= whole.failed


def test_a_run_that_was_killed_has_no_counts() -> None:
    cut = output("pytest-failed").rpartition(b"====")[0].rpartition(b"\n")[0]
    result = read(cut + b"\n" + output("cargo-passed"), 1)
    assert (result.passed, result.failed) == (None, None)


def test_test_output_inside_a_failure_is_not_counted() -> None:
    inner = output("jest-failed") + output("cargo-passed") + b"3 passed in 0.10s\n"
    whole = output("pytest-failed").replace(b"captured d e\n", inner)
    result = read(whole, 1)
    assert (result.passed, result.failed, result.names) == (7, 4, PYTEST_NAMES)


def test_pytest_inside_pytest_is_unsure() -> None:
    whole = output("pytest-failed").replace(b"captured d e\n", output("pytest-failed"))
    result = read(whole, 1)
    assert (result.passed, result.failed) == (None, None)


def test_windows_line_ends_and_progress_lines() -> None:
    text = b"collecting 1\rcollecting 2\r" + output("pytest-failed-q").replace(b"\n", b"\r\n")
    assert read(text, 1).passed == 7
    assert "\r" not in read(text, 1).excerpt


def test_a_long_failure_keeps_its_start_and_end() -> None:
    body = b"".join(b"    line %d\n" % n for n in range(500))
    text = output("pytest-failed-x").replace(b"text = 'b - c'\n", body)
    lines = read(text, 1).excerpt.split("\n")
    assert len(lines) == 60
    assert "test_text[b - c]" in lines[0]
    assert "E       AssertionError: assert 'b - c' == 'a'" in lines
    assert lines[-1] == "test_calc.py:15: AssertionError"  # captured output goes first


def test_long_lines_are_cut() -> None:
    excerpt = read(b"\x1b[31mwide " * 200_000 + b"\nend\n", 1).excerpt
    assert len(excerpt) <= 20_000
    assert excerpt.endswith("\nend")
    many = b"".join(b"x" * 5000 + b"\n" for _ in range(30))
    assert len(read(many, 1).excerpt) <= 20_000


def test_many_failures_of_one_line_are_cut_at_the_end() -> None:
    lines = read(output("pytest-failed-line-many"), 1).excerpt.split("\n")
    assert len(lines) == 60
    assert lines[0] == "E   AssertionError: case 00"
    assert lines[2] == "/work/py/test_many.py:6: AssertionError: case 00"
    assert lines[3] == "E   AssertionError: case 01"


@pytest.mark.parametrize(
    ("before", "codes"),
    [
        ("\x1b[31m", "\x1b[31m"),
        ("\x1b[1;31mx\x1b[0m", ""),
        ("\x1b[1;31mx\x1b[m\x1b[4m", "\x1b[4m"),
        ("\x1b[31m\x1b[1m\x1b[32m", "\x1b[1m\x1b[32m"),
        ("\x1b[1;2;31;44mx\x1b[22;39m", "\x1b[44m"),
        ("\x1b[38;5;208m\x1b[48;2;1;2;3m", "\x1b[38;5;208m\x1b[48;2;1;2;3m"),
        ("\x1b[0;38;5;1m", "\x1b[38;5;1m"),
        ("\x1b[31;0;1m", "\x1b[1m"),
        ("\x1b[38;5m\x1b[38m\x1b[2J", ""),
        ("\x1b[31mgone\x1b[2K", ""),  # as the pane has it
        ("\x1b[31mover\rwritten", "\x1b[31m"),
    ],
)
def test_colours_from_before_the_excerpt_are_kept(before: str, codes: str) -> None:
    text = f"{before}\n=== FAILURES ===\n___ test_a ___\nE   oh\n\x1b[0m\n"
    assert read(text.encode(), 1).excerpt == f"{codes}___ test_a ___\nE   oh"
    # And from the part that is left out.
    head, tail = [f"head {i}" for i in range(20)], [f"tail {i}" for i in range(39)]
    text = "\n".join([*head, before, "left out", *tail])
    assert read(text.encode(), 1).excerpt.split("\n") == [*head, "⋯", codes + tail[0], *tail[1:]]


def test_colours_of_the_start_end_where_lines_are_left_out() -> None:
    head, tail = [f"head {i}" for i in range(20)], [f"tail {i}" for i in range(39)]
    for left_out, codes in (("\x1b[0m", ""), ("same", "\x1b[31m")):
        text = "\n".join(["\x1b[31m" + head[0], *head[1:], left_out, "x", *tail])
        assert read(text.encode(), 1).excerpt.split("\n") == [
            *["\x1b[31m" + head[0], *head[1:]],
            *["\x1b[0m⋯", codes + tail[0], *tail[1:]],
        ]


@pytest.mark.parametrize(
    ("first", "shown"),
    [
        ("\x1b[2Kfirst", "\x1b[2K\x1b[31mfirst"),
        ("old\x1b[2Kolder\x1b[2Kfirst", "old\x1b[2Kolder\x1b[2K\x1b[31mfirst"),
        ("old\r\x1b[2K\x1b[1mfirst", "\x1b[2K\x1b[31m\x1b[1mfirst"),
    ],
)
def test_colours_come_after_what_erases_the_first_line(first: str, shown: str) -> None:
    head, rest = [f"head {i}" for i in range(20)], [f"line {i}" for i in range(38)]
    text = "\n".join([*head, "\x1b[31msetup", "left out", first, *rest])
    assert read(text.encode(), 1).excerpt.split("\n") == [*head, "⋯", shown, *rest]


def test_a_cut_line_does_not_end_the_colours_of_the_next() -> None:
    long = "x" * 5000 + "\n"
    text = "\x1b[1m\x1b[38;2;100;100;100m\x1b[48;2;100;100;100m\n" + long * 30
    excerpt = read(text.encode(), 1).excerpt
    assert len(excerpt) <= 20_000
    lines = excerpt.split("\n")
    assert len(lines) == 30
    assert lines[0].startswith("\x1b[1m\x1b[38;2;100;100;100m\x1b[48;2;100;100;100mxxx")
    assert not any("\x1b" in line for line in lines[1:])
    assert lines[0].endswith("\x1b[0m\x1b[1m\x1b[38;2;100;100;100m\x1b[48;2;100;100;100m")


def test_empty_and_binary_output() -> None:
    assert read(b"", 0) == Result(None, None, (), 0, "")
    assert read(b"", 1) == Result(None, None, (), 0, "")
    assert read(b"\xff\xfe\x00oh\n", 1).excerpt.endswith("oh")


@pytest.mark.parametrize(
    "piece",
    [
        b"\n",
        b"\x1bP",
        b"\x1b[",
        b"\x1b]",
        b"\r",
        b"\x1b[1;31m",
        b"\x1b[" + b"1;" * 500 + b"m",
        b"=== FAILURES ===\n_ a _\n1 failed in 0.10s\nrunning 1 test\n",
        b"=",
        b"= ",
        b"_ ",
        b"1 failed, ",
        b"failures:\n",
        b"failures:\n    a\n",
        b"running 1 test\n",
        b"--- FAIL: a (0.00s)\n",
        b"=== RUN   a\n",
        b"=== FAILURES ===\n_ a _\n",
        b"FAILED a.py::b[ - \n",
        b"FAIL a.js\n  \xe2\x97\x8f a\n",
        b"    " * 20 + b"--- FAIL: a/" + b"b/" * 50 + b" (0.00s)\n",
    ],
)
def test_hostile_text_takes_linear_time(piece: bytes) -> None:
    text = piece * (1_000_000 // len(piece))
    start = time.perf_counter()
    result = read(text, 1)
    assert time.perf_counter() - start < 5
    assert len(result.names) <= 10
    assert len(result.excerpt) <= 20_000


def test_lines_of_another_tool_after_a_waiting_end_take_linear_time() -> None:
    text = b"=== FAILURES ===\n_ a _\n2 failed in 0.10s\n" + b"# example.com/pkg\n" * 55_000
    start = time.perf_counter()
    read(text, 1)
    assert time.perf_counter() - start < 5
