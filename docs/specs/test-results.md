# Test results
Goal: see in the watch pane whether the tests pass, and only what failed, without reading the agent's terminal.
Users / context: the agent runs tests many times an hour in Python, Rust, Go and TypeScript projects. Adds to `watch.md`; also finishes three small things left from it.

## Acceptance criteria
Running
- [ ] `zoshyt test COMMAND…`, such as `zoshyt test pytest -q` or `zoshyt test scripts/verify.sh`, runs the command here and makes a card. The agent sees the same output, live, and gets the same exit code, so it can put `zoshyt test` before any command.
- [ ] Exit code 0 is passed, anything else failed. That works for every tool, also linters and builds.
- [ ] `Ctrl+C` reaches the command, and the card says `interrupted`. A command that cannot be started gives an error and no card.
- [ ] A problem with the feed is a warning: the command still runs and its exit code counts.

The card
- [ ] Title: the command and time. Then one line, green or red: `✓ passed · 1,348 tests · 45 s` or `✗ failed · 2 of 1,348 tests · 45 s`. The count is there if the output is from pytest, cargo test, go test, vitest or jest; several of them in one run are added up.
- [ ] Failed: the names of the failed tests, up to 10, then the part of the output about the first failure. For other tools, up to 60 lines: the start and the end of a longer output. Colours are kept. Passed: nothing more.
- [ ] `z` opens the whole output, also of a passed run. Of a very long one the start and end are kept (1 MB in all), and it says how much is missing.
- [ ] The same command in the same folder has one card: a new run replaces it and moves it to the end, so red turns green.
- [ ] `zoshyt show FOLDER --selected` prints the command, the result and the failures.

Storage
- [ ] Outputs are kept in `.zoshyt/`, on this computer only, and are deleted with their card. A pane of an older version skips these cards.
- [ ] The README says that outputs are saved as they are, secrets in them included, and its `AGENTS.md` snippet asks the agent to run tests this way.

Small things from `watch.md`
- [ ] A file outside the project has its name as title, and the folder only if there is room.
- [ ] On a disk that ignores case, a path typed with other capital letters is the same file and has one card.
- [ ] Notebooks draw formulas in Markdown cells as the feed does. Other cells look and behave as before.

## How to verify
- `scripts/verify.sh`; real outputs of each tool, passed and failed, are saved as test files.
- In Herdr: a failing test, then fixed; a long run; a notebook with formulas.

## Out of scope
- A card while tests still run, running tests from the pane, history of earlier runs, coverage, reading results that did not go through `zoshyt test`. Diagrams and video.

## New dependencies
- None.

## Open questions
- None.
