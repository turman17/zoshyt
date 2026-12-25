<p align="center">
  <img src="docs/assets/banner.png" alt="Зoshyt logo, a spiral notebook with a terminal prompt on its cover, and the words: a live notebook in your terminal, beside your coding agent" width="800">
</p>

# zoshyt

Zoshyt (зошит, "notebook") is a terminal notebook pane that sits beside a coding agent. The agent
adds and runs cells with commands; you watch code, text and plots appear in one scrolling view.
Everything is kept in a standard `.ipynb` file, and all commands share one live Python kernel.

## Needs

- macOS or Linux, and [uv](https://docs.astral.sh/uv/). So far it has only been tested on macOS.
- A terminal with the Kitty graphics protocol to see plots. Elsewhere a plot is a one-line
  placeholder.
- Python with `ipykernel` in your project. Cells run in the nearest `.venv` at or above the
  notebook: `uv add --dev ipykernel`, or `uv pip install ipykernel`. Without a `.venv`, zoshyt uses
  the Jupyter kernel named in the notebook.

## Install

From a clone of this repository:

```sh
uv tool install .
```

## Use

Open the pane; the file does not have to exist yet:

```sh
zoshyt open notes.ipynb
```

Then add cells from another pane, or let your agent do it:

```sh
echo 'print("hello")' | zoshyt add notes.ipynb --run
```

### Keys

| Key | Action |
|---|---|
| `j` / `k` | next / previous cell |
| `↑` `↓` `PgUp` `PgDn` | scroll |
| `g` / `G` | top / bottom |
| `r` | run the selected cell; further cells wait their turn |
| `i` | cancel your first `r` that has not begun; otherwise interrupt the running cell, also one that a command started |
| `enter` | fold or unfold the cell's code |
| `c` | hide all code, leaving one line for each cell; again to show it. New cells follow, and `enter` still works on one cell |
| `z` | open a plot, long table or long text over the whole pane: the first one in view of the selected cell, else of any cell |
| `q` or `Ctrl+C` | quit; the kernel stays |

The page shows the first 20 rows of a table, and the first and last 10 lines of a text of more than
30. Tracebacks are always whole. Open a table or text to read all of it, also names that were cut
to fit the pane:

| Key in an opened table or text | Action |
|---|---|
| `↑` `↓` `PgUp` `PgDn`, `j` / `k` | scroll |
| `←` `→`, `h` / `l` | scroll sideways |
| `g` / `G` | top / bottom |
| `z`, `esc` or `q` | close |

Any key closes an opened plot. A new run of the cell updates what is open. Until the output is there
again, the last one stays and the status line says `old output`.

### Mouse

The wheel scrolls and a click selects a cell. A click on a plot or a shortened table or text opens
it, and the next click closes it. The wheel also scrolls an opened table or text, sideways too. A
click on a code cell's number folds the cell.

### Commands

Cells are numbered from 1. Cell source is read from stdin.

| Command | Action |
|---|---|
| `zoshyt add FILE [--run]` | append a code cell and print its number; `--run` also runs it |
| `zoshyt add FILE --markdown` | append a text cell |
| `zoshyt edit FILE N` | replace a cell's source and clear its output |
| `zoshyt run FILE N` | run a cell, save its output and print the text |
| `zoshyt run FILE --all` | run every cell on a fresh kernel, up to the first failure |
| `zoshyt show FILE [N]` | print source and output; save plots as PNG files and print their paths |
| `zoshyt show FILE --selected` | the same for the cell selected in the open pane, the one with the bar |
| `zoshyt stop FILE` | end the kernel |

A styled table is printed as text. If it has more than 60 rows, only the first and last 30 are.

A cell that fails makes the command exit with status 1, an interrupted one with 130. `--selected`
exits with 1 if the notebook is not open in a pane. With several panes, the one where the selection
moved last counts.

## Tell your agent

Paste this into your project's `AGENTS.md`:

````markdown
## Notebook
I watch `notes.ipynb` in a zoshyt pane. Use these commands and do not edit the file directly.
- Add and run a cell (prints its number, then its output):
  ```sh
  zoshyt add notes.ipynb --run <<'EOF'
  print("hello")
  EOF
  ```
- Add text: the same with `--markdown` in place of `--run`.
- Fix cell 3: `zoshyt edit notes.ipynb 3` with the new source on stdin, then
  `zoshyt run notes.ipynb 3`.
- See cell 3 with its plots: `zoshyt show notes.ipynb 3` prints the paths of PNG files; open them.
- When I say "this cell", "this chart" or "this table", I mean the cell selected in my pane. Run
  `zoshyt show notes.ipynb --selected` first: it prints that cell with its number and plots.
- Variables persist between cells. `zoshyt run notes.ipynb --all` starts afresh.
````

## Known limits

- JupyterLab does not know zoshyt's file lock. With the same notebook open in both, either can
  overwrite the other's changes.
- The pane uses the mouse, so selecting text needs your terminal's bypass key. That is often
  `Shift`, but it depends on the terminal.
- Quitting the pane while a cell started with `r` is running leaves the cell running in the kernel.
  Its output after the last save (about once a second) is lost, and waiting cells are not run. Runs
  started with a command are not affected.
- The kernel lives until `zoshyt stop`, or until its code ends it.
- One run at a time: a cell started during another run waits, and the pane shows it as running.
- The status line shows only the start of an error. If a cell does not start at all,
  `zoshyt run FILE N` prints the full message.
- Editing a long cell above the part you are reading moves that part.
- In notebooks without cell ids (before nbformat 4.5), the selection and folds stay with the position
  when another program moves cells.
- No editing inside the pane, and no widgets, HTML or LaTeX output. Python kernels only.
