# First version
Goal: watch a notebook grow in a terminal pane while a coding agent adds and runs its cells on a live kernel.
Users / context: one person in Herdr (WezTerm outside), agent on the left, `zoshyt open` on the right. The `.ipynb` file is the source of truth.

## Acceptance criteria
Viewer: `zoshyt open <file.ipynb>`
- [ ] Shows markdown, highlighted code, text, tables, tracebacks and PNG plots in one scrolling document, in file order, with cell numbers.
- [ ] Every plot starts at the code's left edge and fills the column width, keeping its proportions; height is capped at 60% of the pane (a capped plot is narrower).
- [ ] Partly visible plots are cropped at the pane edge; scrolling, resizing and quitting leave no image remnants.
- [ ] Headings take one line, without boxes.
- [ ] A file change from any program appears within 1 second. The view follows new cells if it was at the bottom; otherwise it keeps its position.
- [ ] A half-written file never crashes the viewer or blanks the last good view.
- [ ] Keys: `j/k` cell, arrows/PgUp/PgDn scroll, `g/G` top/bottom, `enter` fold code, `r` rerun cell, `z` zoom plot, `q` quit.
- [ ] Mouse: the wheel scrolls, a click selects a cell, a click on a plot zooms it (any click closes the zoom), a click on a code cell's number folds it.
- [ ] Without Kitty graphics, plots show as a one-line placeholder.

CLI for the agent
- [ ] `add <file>` appends a cell with source from stdin (`--markdown` for text), creates the file if missing, and prints the cell number. `--run` also runs it.
- [ ] `edit <file> <n>` replaces a cell's source from stdin and clears its old output.
- [ ] `run <file> <n>` (or `--all`, on a fresh kernel) saves outputs to the file and prints text output; a cell error exits non-zero with the traceback.
- [ ] `show <file> [n]` prints source and text output, and writes plots to temporary PNG files whose paths it prints, so the agent can look at them.
- [ ] Variables persist between `run` calls and are shared with `r` in the viewer. `stop <file>` ends the kernel.
- [ ] Simultaneous writes by zoshyt processes never lose a cell; saved files open in JupyterLab.

## How to verify
- `scripts/verify.sh`: unit tests, plus an integration test on a real kernel.
- In Herdr: open a demo notebook, add and run a plot cell from the left pane, then scroll, resize, zoom and quit.

## Out of scope
- Editing cells inside the pane, widgets, HTML/JS/LaTeX rendering, Sixel/iTerm2 images, remote kernels, non-Python kernels, publishing to PyPI or Homebrew.

## Open questions
- None.
