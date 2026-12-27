# Plan: edit cells by hand   spec: docs/specs/edit-cells.md   branch: feat/edit-cells
## Approach
The person's own editor runs in the pane's terminal, as `git commit` does it. The loop leaves the
alternate screen, waits for the editor, and draws everything again. Saving goes through `store.py`
under its lock, by cell id, and only if the cell still has the text that the editor was given.
Rejected: an editor of our own (cursor, undo, selection and Unicode are a project of their own), and
holding the lock while editing (it would stop the agent).
## Tasks
- [x] A1 (S) `store.replace_source`: by id, only over the expected text; says if it was not saved  owns: store.py, test_store.py  verify: pytest test_store.py
- [x] A2 (M) `viewer/editor.py`: which editor, the private file, start and result  owns: viewer/editor.py, test_editor.py  verify: pytest test_editor.py
- [ ] A3 (M) `e` in the notebook pane; the loop hands over the terminal and takes it back, signals and pictures included  owns: viewer/app.py, test_app.py, test_e2e.py  needs: A1, A2  verify: test_e2e.py, by eye
- [ ] A4 (S) README: key, known limits; AGENTS.md map  needs: A3
## Risks
- Ctrl+C and Ctrl+Z in the editor must not end or stop the pane, and ignored signals must not be inherited.
- Editors with a window (`code`) return at once unless `$EDITOR` has `--wait`: then nothing is saved, which the README must say.
