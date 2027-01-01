# Results skipped by Run All
Owner decision: the warnings travel with shared notebooks, in optional cell metadata.

### Approach
This changes the `.ipynb`. Add `metadata.zoshyt.skipped` on each affected cell beside any explanation.
Store the original stop number, cell ID and a fingerprint of source, count and outputs. Match the batch
snapshot under the store lock. Write atomically on `FAILED` before yielding, since the CLI can return there.
Remove the mark on source or output replacement. Include the validated warning in the render cache key.
Reject a local side file because it loses the warning on copy, and clearing outputs because it loses evidence.
### Tasks
- [x] S1 (M) Match, save, validate and clear marks. Owns `store.py`, `test_store.py`. Verify `test_store.py` with moved, changed and copied cells, preserving other metadata.
- [x] S2 (S) After S1, record skipped results before the caller stops reading. Owns `kernel.py`, `test_kernel.py`. Verify `test_kernel.py` with a real failure and early return.
- [x] S3 (M) After S1, show the warning and explain its limits. Owns `viewer/render.py`, `viewer/app.py`, `viewer/pane.py`, `commands.py`, `test_render.py`, `test_app.py`, `test_commands.py`, `README.md`. Verify those tests and the JupyterLab flow after S2.
### Risks
JupyterLab ignores the lock and can overwrite changes. An external rerun with identical saved data
and retained metadata is undetectable. The mark cannot prove that the result is still out of date.
