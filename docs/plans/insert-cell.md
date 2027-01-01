# Insert a code cell below
Owner decision: insertion waits for guarded agent edits, and existing numbered commands stay compatible.

### Approach
Reuse `Draft` and the terminal handoff. On save, lock, reread, find the anchor by ID and insert with
nbformat using the existing checked atomic write. For position-derived IDs require unchanged cells.
Offer `show --with-id` and `edit/run FILE N --if-id ID` for saved IDs. Check edits under lock and run
by the checked ID. Pass the ID returned by `add_cell` through `--run`. Reject locking during editing
because it stalls the agent, and trusting the original row because numbers shift.
### Tasks
- [x] B1 (M) Guard numbered commands and fix the add/run race. Owns `cli.py`, `commands.py`, `store.py`, `test_cli.py`, `test_commands.py`, `test_store.py`. Verify those tests with a shifted target and no writes on mismatch.
- [x] B2 (S) After B1, insert by anchor and return the new ID. Owns `store.py`, `test_store.py`. Verify `test_store.py` with missing IDs, moves and concurrent appends.
- [x] B3 (M) After B2, wire `b`, recovery and selection. Owns `viewer/app.py`, `test_app.py`, `test_e2e.py`, `README.md`, notebook skill. Verify both tests and the editor flow in Herdr.
### Risks
Legacy commands without an ID still address the current number. Teach agents the guarded form before shipping `b`.
