# Plan: Reading and pointing   spec: docs/specs/reading-and-pointing.md   branch: feat/reading-and-pointing

## Approach
- `render.py` decides what is shortened. `Page` gains `outputs`: for every output that can be opened, its rows on the page and what to open (a plot, a table or text). The full form is rendered only when opened, so long logs stay fast.
- The zoom in `app.py` becomes "the opened output": a plot as now, or rows with a row and column offset. A table's head is drawn apart from its body, so it stays in view.
- Hiding code is a mode in `View`, plus the cells that differ from it, so new cells need no special case.
- Pointing: each pane keeps one small file in the runtime folder with the selected cell's id and holds a lock on it while it lives. The system frees the lock if the pane crashes, so an unlocked file means no pane. Among locked files, the last one written counts. Rejected: writing the selection into the notebook (it would change the user's file on every key), and a socket (more code for the same answer).
- Selection code gets its own module: both the viewer and the CLI need it, and it is not about notebook content.

## Tasks
- [ ] A1 (M) Shorten long tables and text; report openable outputs; render one in full with its head apart  owns: `src/zoshyt/viewer/render.py`, `src/zoshyt/viewer/table.py`, `tests/test_render.py`  verify: `uv run pytest tests/test_render.py`
- [ ] A2 (L) Open tables and text with `z` or a click, scroll in four directions, keep or close on change  needs: A1  owns: `src/zoshyt/viewer/app.py`, `tests/test_app.py`  verify: `uv run pytest tests/test_app.py`
- [ ] A3 (S) `c` hides and shows all code  needs: A2  owns: same as A2  verify: same as A2
- [ ] B1 (M) `selection.py`: publish, and read the live pane's selection; `show --selected`  group: B  owns: `src/zoshyt/selection.py`, `src/zoshyt/commands.py`, `src/zoshyt/cli.py`, `tests/test_selection.py`, `tests/test_commands.py`, `tests/test_cli.py`  verify: `uv run pytest tests/test_selection.py tests/test_commands.py tests/test_cli.py`
- [ ] C1 (M) The pane publishes its selection; end-to-end test; README keys, command and snippet; AGENTS.md map  needs: A3, B1  owns: `src/zoshyt/viewer/app.py`, `tests/test_app.py`, `tests/test_e2e.py`, `README.md`, `AGENTS.md`  verify: `scripts/verify.sh`
- [ ] D1 (M) Cross-review by Codex of the whole branch, including `35ecc09` (code background, heading rules, tables), which had no review; fix the findings  needs: C1  verify: `scripts/verify.sh`

## Risks
- Shortening changes how many rows a cell has while it runs; the view must still follow or keep its place. Covered in A2's tests.
- Very long text (100,000 lines) must open without a noticeable wait: A1 measures it.
- A pane that starts while another cleans up old selection files must not lose its own: B1 tests both orders.
- Wide characters at the left edge of a sideways-scrolled view must not shift the row.
