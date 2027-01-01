# Point at the open plot
### Approach
Extend the locked runtime selection record with optional plot position, count and digest of decoded bytes.
Read old cell-only records. Publish zoom changes separately from the time of the last user action.
Match the cell ID, position, count and bytes against the same notebook read used for PNG export.
Reject a raw output index because the renderer joins streams, and a digest alone because plots can repeat.
### Tasks
- [ ] T1 (S) Extend selection reads and writes. Owns `selection.py`, `test_selection.py`. Verify `test_selection.py` with legacy records, competing panes and crashes.
- [ ] T2 (M) After T1, label zoom and publish on open, close and refresh. Owns `viewer/pane.py`, `viewer/app.py`, `test_app.py`. Verify `test_app.py` with click, `z` and rerun.
- [ ] T3 (M) After T1, mark the matching export. Owns `commands.py`, `test_commands.py`. Verify `test_commands.py` with duplicate, invalid and reordered PNGs.
- [ ] T4 (S) After T2 and T3, document and exercise the handoff. Owns `README.md`, notebook skill, `test_e2e.py`. Verify `test_e2e.py` and the two-pane flow.
### Risks
The pane and exporter reject different malformed PNGs. If their numbering disagrees, omit the marker.
