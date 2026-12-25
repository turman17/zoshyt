# Plan: Test results   spec: docs/specs/test-results.md   branch: feat/test-results

## Approach
- **A new kind of card.** `feed.Card` gets `run`: command, folder, exit code, time taken, counts, names of failed tests, and the part of the output to show (at most 60 lines and 20,000 characters). The page is drawn from that alone. These lines have version 2, which the merged version already skips.
- **The whole output is a file** in `.zoshyt/`, named after the card's id and written before the card. It is read only when `z` opens it, in the background. When a card goes away, its file is deleted under the same lock; only files with such a name are ever deleted.
- **`runs.py` runs the command** with its two output streams on pipes, passes every byte on at once, and keeps a copy in the order it arrived. The child stays in the same process group, so `Ctrl+C` reaches it as before. It knows nothing about cards.
- **`results.py` reads the output**: a pure function from text and exit code to counts, names and the part to show. The exit code alone decides between passed and failed. If a format is not recognised, or its numbers contradict the exit code, there are no counts and the last 20 lines are shown.
- **Formulas in notebooks** use the feed's code: laying out a text with pictures moves from `cards.py` to `viewer/texts.py`, and both views call it. A notebook without formulas takes the old path and starts no helper process.
- Rejected: a pytest plugin (one tool only, and it changes the user's project), reading JUnit files (needs options for every tool), a pseudo-terminal for the command (the agent's output would change).

## Tasks
- [x] A1 (M) `feed.py`: run cards, output files and their deletion, one card per command and folder; one card and one permission per file whatever the capital letters  group: A  owns: `feed.py`, `files.py`, `tests/test_feed.py`, `tests/test_files.py`  verify: `uv run pytest tests/test_feed.py tests/test_files.py`
- [x] B1 (M) `results.py`: pytest, cargo test, go test, vitest, jest, several in one output, and anything else; real outputs of each as test files  group: B  owns: `results.py`, `tests/test_results.py`, `tests/outputs/`  verify: `uv run pytest tests/test_results.py`
- [x] B2 (M) `runs.py`: run, pass on, copy with start and end kept, exit codes, signals, a closed reader such as `| head`, processes that the command leaves behind  group: B  owns: `runs.py`, `tests/test_runs.py`  verify: `uv run pytest tests/test_runs.py`
- [x] C1 (M) `viewer/texts.py` split from `cards.py` with no change in behaviour, then formulas in Markdown cells  group: C  owns: `viewer/{texts,cards,render,app,pane}.py`, `tests/test_{texts,cards,render,app}.py`  verify: those tests, and a comparison of random steps with `main` for notebooks without formulas
- [x] D1 (M) The run card, opening its output, and short titles for files outside the project  needs: A1, C1  owns: `viewer/cards.py`, `viewer/watch.py`, `tests/test_cards.py`, `tests/test_watch.py`  verify: `uv run pytest tests/test_cards.py tests/test_watch.py`
- [x] E1 (M) `zoshyt test`, `show --selected` for runs, end-to-end test, README with the snippet, AGENTS.md map  needs: A1, B1, B2  owns: `cli.py`, `commands.py`, `tests/test_{cli,commands,e2e}.py`, `README.md`, `AGENTS.md`  verify: `scripts/verify.sh`
- [x] F1 (M) Cross-review by Codex, fixes, and a check in Herdr: red, fixed, green, a long run, a notebook with formulas  needs: D1, E1  verify: `scripts/verify.sh`

A, B and C run side by side in three worktrees, then D1 and E1. Paths without a folder are in `src/zoshyt/`.

## Risks
- The command must behave exactly as without `zoshyt test`: bytes, order within a stream, exit code, stdin and signals are compared with a direct run (B2). One difference stays: started by hand in a terminal, a tool may leave out colours, because it writes to a pipe.
- A wrong count is worse than none: every format is tested on real outputs, also cut and mixed ones (B1).
- Outputs are untrusted and can be large: control codes are removed, and a 1 MB output must open without blocking the pane (D1).
- The notebook view changes for the second time: the split is its own commit, checked by comparison before formulas are added (C1).
- A feed from a cloned project could name any file as output: only the file named after the card's id is opened, inside `.zoshyt/` and without following links (A1).
