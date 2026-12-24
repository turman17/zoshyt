# Reading and pointing
Goal: read a long notebook as a report in the pane, and tell the agent "this cell" without a number.
Users / context: as in `first-version.md`. In a real 35-cell notebook, a 100-row table filled several screens, its shortened names could not be read, and code sat between the results.

## Acceptance criteria
Long outputs
- [x] A table with more than 20 rows shows its head, the first 20 rows and a dim line `… 80 more rows · z opens`.
- [x] Text output longer than 30 lines shows the first 10 and last 10 with a dim `… N more lines · z opens` between them. Tracebacks are never shortened.
- [x] `z`, or a click on the output, opens a table or text that is shortened in any way (rows, lines or cell text) over the whole pane, with nothing shortened. `z` opens the selected cell's first output in view that can be opened, plots included; else the first one in view of any cell; else the selected cell's first, even out of view.
- [x] In an opened table or text: arrows, `h/j/k/l`, PgUp/PgDn, `g/G` and the wheel scroll in all four directions; a table's head stays in view; `z`, `esc`, `q` or a click closes it, back at the same place. Plots open and close as they do now.
- [x] If a new run changes the opened output, the view updates and keeps its position where possible. While the output is missing, the last one stays, marked `old output`. It closes if the cell is gone, if its code changed and the output is not there, or if another kind of output took its place.

Hide code
- [x] `c` folds every code cell to one line; `c` again shows all code. Cells that arrive while code is hidden are folded too.
- [x] `enter` still folds or unfolds one cell in either state. The selected cell stays in view.

Point at a cell
- [x] `zoshyt show <file> --selected` prints the cell selected in the pane (the one with the bar), in the same form as `show <file> <n>`, number included.
- [x] It follows the selection within 1 second, and stays right when cells are added or removed above.
- [x] Without an open pane for that notebook, it says so and exits 1. A pane that crashed does not count as open.
- [x] With several panes on one notebook, the one where the selection moved last counts.
- [ ] The README snippet for `AGENTS.md` tells the agent to use it for "this cell" or "this chart".

## How to verify
- `scripts/verify.sh`, with tests for each point above; `--selected` also end to end with a pane in a pseudo-terminal.
- In Herdr, with a copy of a real notebook: hide code and read through, open a long table and read a full name, select a chart and ask the agent to change "this chart".

## Out of scope
- Sorting or filtering tables, a list of headings, search, editing in the pane, selecting several cells.

## Open questions
- None.
