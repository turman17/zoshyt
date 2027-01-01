---
name: notebook
description: Work in a live Jupyter notebook (`.ipynb`) that the user watches in a Zoshyt pane (`zoshyt open`) - add, edit and run cells from the shell on a kernel that keeps its variables, and look at the plots. Use when the user mentions Zoshyt together with a notebook, asks for data analysis in a notebook in the terminal, or points at "this cell", "this chart" or "this table".
---

# A notebook in a pane

The user watches the notebook in a pane beside you, opened with `zoshyt open notes.ipynb`. Use the
name of their notebook in place of `notes.ipynb`. Use these commands and do not edit the file
directly.

- Add and run a cell (prints its number, then its output):
  ```sh
  zoshyt add notes.ipynb --run --about "Prints a greeting." <<'EOF'
  print("hello")
  EOF
  ```
- Add text: `zoshyt add notes.ipynb --markdown`, with the text on stdin. Where a picture explains
  better, such as a flow or a design, put a `mermaid` code block in it.
- Fix cell 3: numbers shift when the user adds a cell, so get its id with
  `zoshyt show notes.ipynb 3 --with-id` and check that it is the cell you mean. Then
  `zoshyt edit notes.ipynb 3 --if-id=ID` with the new source on stdin, and
  `zoshyt run notes.ipynb 3 --if-id=ID`. An error that the cell does not have the id means that
  nothing was changed or run: it names the number to use now. Editing keeps the id. Leave
  `--if-id` out only for a cell with `no saved id`.
- Whenever you add or edit a code cell, pass `--about` with 1-3 plain sentences, without code, that
  say what it does.
- See cell 3 with its plots: `zoshyt show notes.ipynb 3` prints the paths of PNG files; open them.
- When the user says "this cell", "this chart" or "this table", they mean the cell selected in the
  pane. Run `zoshyt show notes.ipynb --selected` first: it prints that cell with its number and
  plots. If they opened one plot over the pane, its line starts with `[selected plot:`, and they mean
  that one.
- Variables persist between cells. `zoshyt run notes.ipynb --all` starts afresh.

Cells run in the nearest `.venv` at or above the notebook, which needs `ipykernel`; without a
`.venv`, on the Jupyter kernel named in the notebook. Only if a run fails because `ipykernel` is
missing, offer to add it, for example with `uv add --dev ipykernel`.

You cannot open the pane yourself: it needs a terminal of its own. If the user has none open, tell
them to run `zoshyt open notes.ipynb` in a pane beside you. If `zoshyt` is not installed, point them
to https://zoshyt.dev and do not install it without asking.
