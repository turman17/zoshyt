# Insert a code cell below
Goal — Try a variation below the selected cell without running it or disturbing the agent's work.
### Acceptance criteria
- [x] On the notebook page `b` opens an empty private `.py` draft in the same editor as `e`. Saving
  inserts one code cell directly below the selection, selects it and shows no output until `r`.
- [x] Whitespace alone cancels. An editor error, missing anchor or failed save inserts nothing and
  reports where any changed draft was kept. No insertion in watch, opened outputs or without a selection.
- [x] A moved anchor still works. Concurrent appends survive. An agent using the ID check below gets
  an error on a shifted number before editing or running. `add --run` runs only the cell just added.
### How to verify
Use a test editor in a pseudo-terminal. Move or delete the anchor during editing, insert above a
pending numbered edit and inspect the file and recovery path.
### Out of scope
Markdown creation, deletion and undo.
