# Compare plots
### Approach
Keep one immutable PNG and a flag in `Pane`. Leave `Zoom` tracking the live item even while pinned.
Choose the bytes at draw time, include the pin in `pngs()` and track both changes for redraw.
Reset the flag on close or loss of zoom. On the pinned side `p` keeps the same pin.
Reject a saved path because its contents change, and two columns because each plot loses half its width.
### Tasks
- [x] P1 (M) Pin, flip, fit and label. Owns `viewer/pane.py`, `viewer/watch.py`, `test_watch.py`. Verify `test_watch.py` with file replacement and card removal.
- [x] P2 (S) After P1 and T2, suppress the marker while pinned and document keys. Owns `viewer/app.py`, `test_app.py`, `README.md`. Verify `test_app.py` and the Herdr flow above.
### Risks
One large image stays in memory. A reload while pinned must never substitute the pin for a missing live plot.
