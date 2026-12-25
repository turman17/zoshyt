"""Read the output of a test run: how many passed, which failed, and the first failure.

One pass over the lines. A few of them mean something (`_EVENT`), and the tool they belong to
decides what. While a tool is in the middle of its report, lines of other tools are ignored:
they are what a failed test printed. A report that has no end, or does not add up, gives no counts.
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import islice

NAMES = 10
LINES = 60
CHARACTERS = 20_000
LAST_LINES = 20
_LOOKED_AT = 2_000  # characters of a line; this also keeps the patterns fast
_NAME = 300

_CODES = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b[ -/]*[0-~]|[\x00-\x08\x0b-\x1f\x7f]"
)
_TALLY = (
    r"(?:no tests ran|\d{1,9} [a-z]+(?: passed)?(?:, \d{1,9} [a-z]+(?: passed)?)*)"
    r" in \d+\.\d\ds(?: \([^()]*\))?"
)
# The name of a group is the tool, then what the line is.
_EVENT = re.compile(
    rf"""
    (?P<pytest_start>=+\ test\ session\ starts\ =+$)
    |(?P<pytest_section>=+\ (?:ERRORS|FAILURES)\ =+$)
    |(?P<pytest_names>=+\ short\ test\ summary\ info\ =+$)
    |(?P<pytest_name>(?:FAILED|ERROR|SUBFAILED\S*)\ .*(?:\.py\b|::))
    |(?P<pytest_progress>[.FEsxXuRp,-]+(?:\ +\[\ *\d+%\])?$)
    |(?P<pytest_end>(?:=+\ )?{_TALLY.replace(" ", r"\ ")}(?:\ =+)?$)
    |(?P<part_end>[^\w\s]\ [\w./-]+:\ {_TALLY.replace(" ", r"\ ")}$)
    |(?P<cargo_start>running\ \d{{1,9}}\ tests?$)
    |(?P<cargo_failure>----\ .+\ stdout\ ----$)
    |(?P<cargo_names>failures:$)
    |(?P<cargo_end>test\ result:\ (?:ok|FAILED)\.\ \d)
    |(?P<go_run>===\ RUN\ +\S)
    |(?P<go_test>\ *---\ (?:PASS|FAIL|SKIP):\ .+\ \([\d.]+s\)$)
    |(?P<go_package>(?:ok\ \ |FAIL)\t\S)
    |(?P<go_trouble>\#\ \S+(?:\ \[\S+\])?$|panic:\ |fatal\ error:\ )
    |(?P<vitest_start>\ (?:RUN|DEV)\ \ v\d)
    |(?P<vitest_failures>⎯+\ Failed\ (?:Suites|Tests)\ \d{{1,9}}\ ⎯+$)
    |(?P<vitest_files>\ Test\ Files\ \ )
    |(?P<vitest_end>\ +Tests\ \ (?:no\ tests|.*\(\d{{1,9}}\))$)
    |(?P<file>\ ?(?:PASS|FAIL)\ {{1,2}}\S)
    |(?P<jest_failure>\ \ ●\ \S)
    |(?P<jest_again>Summary\ of\ all\ failing\ tests$)
    |(?P<jest_files>Test\ Suites:\ )
    |(?P<jest_end>Tests:\ .*\d\ total$)
    """,
    re.VERBOSE,
)
_NUMBER = re.compile(r"(\d{1,9}) ([a-z]+)(?=[,;| ]|$)")
_JS_FILE = re.compile(r" ?(?:PASS|FAIL) {1,2}(?:\./)?(\S.*\.[cm]?[jt]sx?)(?: \(.*\))?$")
# The end of a failure of `pytest --tb=line`, which has no title: `a.py:15: AssertionError: …`
_ONE_LINE = re.compile(r"(?!E  )\S.*?:\d+: ")
_SECTION = re.compile(r"=+ (?:ERRORS|FAILURES) =+$")
_COLOUR = re.compile(r"\x1b\[([0-9;]{0,64})m")
_ERASE = "\x1b[2K"
# What each code that ends a style ends; the colours of text and background go by 39 and 49.
_ENDS = {22: (1, 2), 23: (3,), 24: (4, 21), 25: (5,), 26: (6,), 27: (7,), 28: (8,), 29: (9,)} | {
    39: (39,),
    49: (49,),
    54: (51, 52),
    55: (53,),
}
_SUBTEST = re.compile(r"SUBFAILED(?:\[.*?\])? (?:\(.*?\) )?")


@dataclass(frozen=True)
class Result:
    passed: int | None
    failed: int | None
    names: tuple[str, ...]  # of failed tests, or of files and packages that did not even start
    more: int  # failed ones that are not in `names`
    excerpt: str  # with its terminal codes


def read(output: bytes, code: int) -> Result:
    """Return what the output says about the tests of a command that ended with this exit code."""
    whole = output.decode("utf-8", "replace").split("\n")
    raw = [line.rstrip("\r").rpartition("\r")[2] for line in whole]
    report = _Report([_CODES.sub("", line[:_LOOKED_AT]) for line in raw])
    passed, failed = report.counts()
    if code == 0:
        # Failed tests in a run that passed: something hid them, so nothing is sure.
        return Result(None, None, (), 0, "") if failed else Result(passed, failed, (), 0, "")
    names = list(dict.fromkeys(report.names))
    chosen = report.first_failure() or _last(report.lines)
    excerpt = ["⋯" if i is None else raw[i] for i in chosen]
    if chosen and (start := chosen[0]) is not None:
        colours = _Colours()
        for line in whole[:start]:
            colours.read(line)
        if _ERASE not in raw[start]:
            colours.read(whole[start].rstrip("\r").removesuffix(raw[start]))
        excerpt[0] = str(colours) + excerpt[0]
    return Result(
        passed,
        failed or None,
        tuple(name if len(name) <= _NAME else name[: _NAME - 1] + "…" for name in names[:NAMES]),
        max(0, len(names) - NAMES),
        _fit(excerpt),
    )


class _Colours:
    """The colours and styles that are active after some output, as the codes that set them."""

    def __init__(self) -> None:
        self.active: dict[int, str] = {}

    def read(self, line: str) -> None:
        if "\x1b" not in line:
            return
        for found in _COLOUR.finditer(line.rpartition(_ERASE)[2]):  # the pane drops the rest too
            codes = iter([min(255, int(code or 0)) for code in found[1].split(";")])
            for code in codes:
                self._apply(code, codes)

    def _apply(self, code: int, more: Iterator[int]) -> None:
        if code == 0:
            self.active.clear()
        elif code in _ENDS:
            for ended in _ENDS[code]:
                self.active.pop(ended, None)
        elif code in (38, 48):
            kind = next(more, 0)
            count = {5: 1, 2: 3}.get(kind, 0)
            values = list(islice(more, count))
            if values and len(values) == count:
                self._set(code + 1, ";".join(map(str, [code, kind, *values])))
        elif 30 <= code <= 37 or 90 <= code <= 97:
            self._set(39, str(code))
        elif 40 <= code <= 47 or 100 <= code <= 107:
            self._set(49, str(code))
        elif 1 <= code <= 9 or code == 21 or 51 <= code <= 53:
            self._set(code, str(code))

    def _set(self, what: int, code: str) -> None:
        self.active.pop(what, None)
        self.active[what] = f"\x1b[{code}m"

    def __str__(self) -> str:
        return "".join(self.active.values())


class _Report:
    def __init__(self, lines: list[str]) -> None:
        self.lines = lines
        self.names: list[str] = []
        self.passed = self.failed = 0
        self.known = False  # some tool was recognised
        self.passed_known = self.sure = True
        self.open = ""  # the tool in the middle of its report
        self.first: tuple[str, int] | None = None  # tool and line of the first failure

        self.sections: set[str] = set()  # pytest
        self.listed: int | None = None  # names in the summary; None before it
        self.pending: tuple[int, int] | None = None  # an end that a failed test may have printed
        self.after_pending = False  # and lines of another tool came after it
        self.failures_at = 0  # the first section of the report
        self.believed = False  # an end without a list of names was taken as real
        self.doubtful = False  # the last end may have been part of a message
        self.running = 0  # cargo
        self.names_at = 0
        self.go_tests: list[tuple[int, str, int]] = []  # depth, line and its number
        self.go_runs = 0
        self.trouble: int | None = None
        self.files_at = -2  # vitest and jest
        self.suites = 0
        self.file = ""
        self.listing = False

        for i, line in enumerate(lines):
            if line and (event := _EVENT.match(line)):
                self._event(event.lastgroup or "", i, line)
        if self.pending:
            self.sure = self.sure and not self.after_pending
            self._add(*self.pending)
        elif self.open:
            self.sure = False

    def counts(self) -> tuple[int | None, int | None]:
        if not (self.known and self.sure):
            return None, None
        return self.passed if self.passed_known else None, self.failed

    def _event(self, kind: str, i: int, line: str) -> None:
        if kind == "file":
            if self.open == "vitest":
                kind = "vitest_name"
            elif _JS_FILE.match(line):
                kind = "jest_file"
            else:
                return
        tool, _, what = kind.partition("_")
        if self.pending and tool != "pytest" and self._is_real_end(i):
            self._add(*self.pending)
            self.open, self.sections, self.pending = "", set(), None
            self.after_pending, self.believed = False, True
        if self.open and tool != self.open:
            self.after_pending = self.after_pending or what != "trouble"
            return
        if tool != "pytest":
            self.doubtful = False
        getattr(self, f"_{tool}")(what, i, line)

    def _add(self, passed: int, failed: int) -> None:
        self.known = True
        self.passed += passed
        self.failed += failed

    def _failure(self, tool: str, i: int) -> None:
        if self.first is None:
            self.first = (tool, i)

    # The tools

    def _part(self, what: str, i: int, line: str) -> None:
        """A line of a script that shows only the end of a report: `✓ name: 44 passed in 2.50s`."""
        self._add(*_pytest_numbers(line.partition(": ")[2]))

    def _is_real_end(self, end: int) -> bool:
        """Tell if the end that waits has as many failures as the report showed before it."""
        if not (self.sure and self.pending) or self.after_pending:
            return False
        shown = one_line = 0
        for i in range(self.failures_at, end):
            line = self.lines[i]
            if _SECTION.match(line):
                one_line = not _is_title(self.lines[i + 1])
            elif _ONE_LINE.match(line) if one_line else _is_title(line):
                shown += 1
        return shown == self.pending[1]

    def _pytest(self, what: str, i: int, line: str) -> None:
        if self.believed and what != "name" and (what != "progress" or "%" in line):
            self.sure = False  # another run, or the rest of a report that printed that end
        if what == "progress":
            self.doubtful = False
            if self.pending and "%" in line:
                self.sure = False  # another run, so that was the end, or was it printed too?
        elif what == "name":
            if self.listed is not None:
                self.listed += 1
                self.names.append(_pytest_name(line))
            elif self.doubtful:
                self.sure = False
                self.names.append(_pytest_name(line))
        elif what == "end":
            self._pytest_end(_pytest_numbers(line))
        elif what == "names":
            self.sure = self.sure and self.listed is None
            self.open, self.listed, self.pending = "pytest", 0, None
        else:  # a start or a section
            title = line.strip("= ")
            if self.open and (what == "start" or title in self.sections or self.pending):
                self.sure = False  # a report in a report, or one that was killed
            if self.listed is not None or not self.open:
                self.sections, self.listed, self.failures_at = set(), None, i
            self.open, self.pending, self.doubtful = "pytest", None, False
            if what == "section":
                self.sections.add(title)
                if i + 1 < len(self.lines):
                    is_title = _is_title(self.lines[i + 1])
                    self._failure("pytest" if is_title else "pytest_lines", i + 1)

    def _pytest_end(self, numbers: tuple[int, int]) -> None:
        if self.listed is None and self.sections:
            # Without a list of names, only what follows tells if this is really the end.
            self.sure = self.sure and self.pending is None
            self.pending, self.after_pending = numbers, False
            return
        if self.doubtful:
            self.sure = False
        if self.listed:
            # `-r` can leave out the failed ones or the errors, but not a part of them.
            self.sure = self.sure and self.listed <= numbers[1]
        self.doubtful = self.listed is not None
        self.open, self.sections, self.listed = "", set(), None
        self._add(*numbers)

    def _cargo(self, what: str, i: int, line: str) -> None:
        if what == "start":
            if self.open:
                self.sure = False
            self.open, self.running, self.names_at = "cargo", int(line.split()[1]), 0
        elif what == "end":
            numbers = _numbers(line)
            kinds = ("passed", "failed", "ignored", "measured")
            if not self.open or sum(numbers.get(kind, 0) for kind in kinds) != self.running:
                self.sure = False
            failed = numbers.get("failed", 0)
            if failed and self.names_at:
                for name in self.lines[self.names_at : self.names_at + failed]:
                    if not name.startswith("    "):
                        break
                    self.names.append(name.strip())
            self.open = ""
            self._add(numbers.get("passed", 0), failed)
        elif self.open and what == "failure":
            self._failure("cargo", i)
        elif self.open:
            self.names_at = i + 1  # the last list before the end has the names

    def _go(self, what: str, i: int, line: str) -> None:
        if what == "trouble":
            if self.trouble is None:
                self.trouble = i
            return
        if what == "run":
            self.open = "go"
            self.go_runs += 1
            return
        if what == "test":
            self.open = "go"
            self.go_tests.append((len(line) - len(line.lstrip()), line.strip(), i))
            return
        self._go_package(line)
        self.open, self.go_tests, self.go_runs, self.trouble = "", [], 0, None

    def _go_package(self, line: str) -> None:
        """Count the tests of a package; one with cases counts as its cases."""
        if self.go_runs and self.go_runs != len(self.go_tests):
            self.sure = False
        passed, failed = 0, []
        deeper = -1  # depth of the test after this one
        failed_at: dict[int, bool] = {}  # by depth: a failed case below the test to come
        for depth, test, i in reversed(self.go_tests):
            below = any([failed_at.pop(d) for d in list(failed_at) if d > depth])
            is_failed = test.startswith("--- FAIL")
            if is_failed and not below:
                failed.append((_go_name(test), i))
            elif test.startswith("--- PASS") and deeper <= depth:
                passed += 1
            failed_at[depth] = failed_at.get(depth, False) or is_failed
            deeper = depth
        names = [name for name, _ in reversed(failed)]
        if line.startswith("FAIL"):
            if failed:
                self._failure("go", failed[-1][1])
            else:  # it did not build, or was stopped
                names = [line.split("\t")[1].split(" ")[0]]
                if self.trouble is not None:
                    self._failure("trouble", self.trouble)
        self.names += names
        self._add(passed, len(names))
        if not self.go_runs and "[no tests to run]" not in line:
            self.passed_known = False

    def _vitest(self, what: str, i: int, line: str) -> None:
        if what == "start":
            self.sure = self.sure and not self.open
            self.open, self.suites, self.listing = "vitest", 0, False
        elif not self.open:
            return
        elif what == "failures":
            self.listing = True
            if "Suites" in line:
                self.suites = int(line.split()[3])
        elif what == "name" and self.listing and "FAIL" in line[:5]:
            self.names.append(line[5:].strip().partition(" [ ")[0])
            self._failure("vitest", i)
        elif what == "files":
            self.files_at = i
        elif what == "end":
            self._js_end(i, line, re.search(r"\((\d+)\)$", line))

    def _jest(self, what: str, i: int, line: str) -> None:
        if what == "file":
            if not self.open:
                self.open, self.suites, self.listing = "jest", 0, True
            match = _JS_FILE.match(line)
            self.file = match[1] if match and "FAIL" in line[:5] else ""
        elif not self.open:
            return
        elif what == "failure" and self.file and self.listing:
            name = line[4:].strip()
            if name == "Console":
                return
            if name == "Test suite failed to run":
                self.suites += 1
                name = self.file
            self.names.append(name)
            self._failure("jest", i)
        elif what == "again":
            self.listing = False
        elif what == "files":
            self.files_at = i
        elif what == "end":
            self._js_end(i, line, re.search(r"(\d+) total$", line))

    def _js_end(self, i: int, line: str, total: re.Match[str] | None) -> None:
        if self.files_at != i - 1:
            return  # printed by a test: the real one follows the line about files
        numbers = _numbers(line)
        numbers.pop("total", None)
        if sum(numbers.values()) != (int(total[1]) if total else 0):
            self.sure = False
        self.open = ""
        self._add(numbers.get("passed", 0), numbers.get("failed", 0) + self.suites)

    # The first failure

    def first_failure(self) -> list[int | None]:
        """Return the numbers of its lines, at most `LINES`; none if there is no such part."""
        if self.first is None:
            return []
        tool, start = self.first
        if tool == "go":
            return _middle_cut(self._trim(self._go_failure(start)))
        end = start + 1
        while end < len(self.lines) and not self._ends(tool, self.lines[end]):
            end += 1
        found = self._trim(list(range(start, end)))
        if tool == "pytest_lines":  # all failures, as each has only a few lines
            return [*found] if len(found) <= LINES else [*found[: LINES - 1], None]
        if tool == "pytest" and len(found) > LINES:
            # What the test printed is worth less than the error above it.
            for n, i in enumerate(found):
                if self.lines[i].startswith("---") and " Captured " in self.lines[i]:
                    found = found[: max(n, LINES)]
                    break
        return _middle_cut(found)

    def _ends(self, tool: str, line: str) -> bool:
        if tool == "pytest":
            return _is_title(line) or (line.startswith("=") and line.endswith("="))
        if tool == "pytest_lines":
            event = _EVENT.match(line)
            return bool(
                event and event.lastgroup in ("pytest_end", "pytest_section", "pytest_names")
            )
        if tool == "cargo":
            return line == "failures:" or (line.startswith("---- ") and line.endswith(" ----"))
        if tool == "trouble":
            return line.startswith(("# ", "FAIL\t", "ok  \t"))
        if tool == "vitest":
            return line.startswith("⎯⎯") or line.startswith(" Test Files  ")
        return line.startswith(("  ● ", "Test Suites: ")) or bool(_JS_FILE.match(line))

    def _go_failure(self, start: int) -> list[int]:
        name = _go_name(self.lines[start].strip())
        top = start
        while top and self.lines[top].startswith(" "):
            top -= 1
        # With -v, what a test logs comes before its result, in turns with parallel tests.
        found = []
        own = False
        first = top
        while first and not self.lines[first - 1].startswith(("FAIL", "ok  \t", "?   \t")):
            first -= 1
        for i in range(first, top):
            line = self.lines[i]
            if line.startswith("=== "):
                own = line.split(None, 2)[2:] == [name] and not line.startswith("=== PAUSE")
            elif line.lstrip().startswith("--- "):
                own = False
            if own:
                found.append(i)
        for i in range(top, len(self.lines)):
            line = self.lines[i]
            if i > top and line.startswith(("--- ", "=== RUN", "FAIL", "PASS", "ok  \t")):
                break
            if not line.lstrip().startswith(("--- PASS: ", "--- SKIP: ")):
                found.append(i)
        return found

    def _trim(self, found: list[int]) -> list[int]:
        while found and not self.lines[found[-1]].strip():
            found.pop()
        return found


def _numbers(line: str) -> dict[str, int]:
    return {kind: int(number) for number, kind in _NUMBER.findall(line)}


def _pytest_numbers(line: str) -> tuple[int, int]:
    numbers: dict[str, int] = {}
    for number, kind in _NUMBER.findall(line):
        numbers.setdefault(kind, int(number))
    failed = numbers.get("failed", 0) + numbers.get("error", 0) + numbers.get("errors", 0)
    return numbers.get("passed", 0), failed


def _pytest_name(line: str) -> str:
    """Return the test of a line such as `FAILED a.py::test[x - y] - AssertionError: …`."""
    subtest = _SUBTEST.match(line)
    name = line[subtest.end() :] if subtest else line.partition(" ")[2]
    dash, bracket = name.find(" - "), name.find("[")
    if 0 <= bracket < dash:  # the value in brackets can have a dash too
        end = name.find("] - ", bracket)
        return name if end < 0 else name[: end + 1]
    return name.partition(" - ")[0].strip()


def _go_name(test: str) -> str:
    return test[len("--- FAIL: ") :].rpartition(" (")[0]


def _is_title(line: str) -> bool:
    """Tell a line such as `___ test_a ___` from the `_ _ _` between parts of a traceback."""
    return line.startswith("_") and line.endswith("_") and " " in line and bool(line.strip("_ "))


def _last(lines: list[str]) -> list[int | None]:
    end = len(lines)
    while end and not lines[end - 1].strip():
        end -= 1
    start = max(0, end - LAST_LINES)
    while start < end and not lines[start].strip():
        start += 1
    return list(range(start, end))


def _middle_cut(found: list[int]) -> list[int | None]:
    """Keep the start, which names the test, and the end, which has the error. None: the cut."""
    if len(found) <= LINES:
        return [*found]
    return found[:20] + [None] + found[-(LINES - 21) :]


def _fit(lines: list[str]) -> str:
    if sum(len(line) + 1 for line in lines) > CHARACTERS:
        lines = list(_shorter(lines, CHARACTERS // len(lines) - 1))
    return "\n".join(lines)


def _shorter(lines: list[str], width: int) -> Iterator[str]:
    colours = _Colours()
    for line in lines:
        colours.read(line)
        if len(line) > width:
            # The next lines have the colours that they would have after the whole line.
            end = f"…\x1b[0m{colours}" if "\x1b" in line else "…"
            # Not in the middle of a colour code.
            line = re.sub(r"\x1b[^A-Za-z]*$", "", line[: width - len(end)]) + end
        yield line
