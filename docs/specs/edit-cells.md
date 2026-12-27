# Edit cells by hand
Goal: the person can change a cell from the pane, without asking the agent or opening Jupyter.
Users / context: today the pane only shows and runs cells ("No editing inside the pane"). A small fix, such as a number in a plot, means asking the agent.

## Acceptance criteria
Editing
- [ ] `e` on a code or Markdown cell opens its text in the person's own terminal editor, over the whole pane. That is `$VISUAL`, then `$EDITOR`, then `nano`, then `vi`. The file ends in `.py` or `.md`, so colours work.
- [ ] Saving and closing puts the text into the notebook. The old output is cleared, as with `zoshyt edit`; `r` runs the cell.
- [ ] Closing without a change, or with an error (`:cq` in vim), changes nothing.
- [ ] Afterwards the pane is as before: same cell, same place, pictures back, also after a resize in the editor.

Together with the agent
- [ ] The notebook is not locked while the editor is open: the agent can go on.
- [ ] If the agent changed or removed the same cell meanwhile, its version stays. The person's text is kept in a file, and the status line says where.
- [ ] Changes to other cells never get lost.

When it does not work
- [ ] No editor, or one that cannot start: the status line says so, and the pane goes on.
- [ ] If the pane is ended while the editor is open, the terminal is left in order.

## How to verify
- `scripts/verify.sh`, with a small program as the editor in a pseudo-terminal.
- By eye in Terminal and in Herdr: vim and nano, a plot in view, a resize, a conflict.

## Out of scope
- Typing directly in the pane, adding, deleting or moving cells, and editing in `zoshyt watch`.
## Decided
- The key is `e`: in Jupyter `a` adds a cell above.
