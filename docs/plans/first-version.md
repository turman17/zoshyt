# Plan: first version   spec: docs/specs/first-version.md   branch: feat/first-version

## Approach
- **File as the interface.** The CLI and viewer never talk to each other; both use `store.py`, which locks, re-reads, changes and atomically replaces the `.ipynb`. Cells are matched by nbformat cell id, so outputs land correctly if cells move during a run.
- **Kernel outlives commands.** The first `run` starts a detached kernel (`independent=True`). Its connection file sits in a user-only runtime directory, keyed by the notebook's real path. No daemon of our own. One run at a time owns the kernel through a separate run lock, so interrupts and saves cannot reach another cell; the file lock is never held while a cell runs, so editing stays possible; outputs are saved at most once a second and at the end.
- **Kernel Python:** nearest `.venv` at or above the notebook, else the notebook's kernelspec. If `ipykernel` is missing there, stop and print the install command. Otherwise a `uv tool` install would run cells in zoshyt's own environment, without the user's packages.
- **Viewer:** `rich` turns cells into styled rows; plots reserve blank rows. A small loop draws the visible rows, then places images. Each PNG is sent once and drawn with a Kitty source rectangle, so scrolling only changes the crop (same method as euporie, seen working in Herdr).
- **Reload:** check the file's mtime, size and inode every 0.25 s; keep the last good view if parsing fails.
- Runtime dependencies: `jupyter_client`, `jupyter_core`, `nbformat`, `rich`. `ipykernel`, `matplotlib`, `pytest`, `ruff` are dev only.
- Rejected: extending euporie (no live reload seen, large codebase); Textual (its screen drawing would compete with raw image placement).

## Tasks
- [x] A1 (M) Scaffold, `store.py` (load, add, edit, set outputs), CLI with `add`/`edit`, and argument parsing that lazily imports the modules below.
      owns: pyproject.toml, uv.lock, scripts/verify.sh, src/zoshyt/{__init__,cli,store}.py, tests/test_store.py, tests/test_cli.py
      verify: parallel-process test where 20 simultaneous adds lose no cell; a half-written file raises a clear error
- [x] B1 (L) Kernel: choose Python, start, reconnect, run, interrupt, stop. Exposes `run_cell(path, cell_id) -> bool`.   group: B   needs: A1
      owns: src/zoshyt/kernel.py, tests/test_kernel.py
      verify: real kernel; a variable survives between two processes; two simultaneous first runs start one kernel; a dead kernel is replaced
- [x] B2 (M) Commands `run`, `run --all`, `show`, `stop`, and `add --run`.   group: B   needs: B1
      owns: src/zoshyt/commands.py, tests/test_commands.py
      verify: an error exits non-zero with its traceback; `show` writes a readable PNG
- [x] C1 (M) Images and layout: Kitty support query, upload, crop, delete; size rules (left edge, column width, 60% height cap).   group: C   needs: A1
      owns: src/zoshyt/viewer/{__init__,kitty,layout}.py, tests/test_kitty.py, tests/test_layout.py
      verify: unit tests for crop and size at top, bottom, narrow and tall; a script draws a cropped plot in a Herdr pane
- [x] C2 (M) Cell rendering: markdown, one-line headings, code, text, tables, tracebacks, placeholder.   group: C   needs: C1
      owns: src/zoshyt/viewer/render.py, tests/test_render.py
      verify: row tests per output type; terminal control codes in outputs are stripped, colours kept
- [x] C3 (M) App loop: keys, folding, zoom, resize, live reload, follow mode, terminal restored on exit or crash.   group: C   needs: C2
      owns: src/zoshyt/viewer/app.py, tests/test_app.py
      verify: pseudo-terminal test for reload, half-written file and quit
- [x] C4 (S) Mouse: wheel, select, zoom, fold (requested by the user during the build).   group: C   needs: C3
      owns: src/zoshyt/viewer/app.py, tests/test_app.py
      verify: view tests per action; pseudo-terminal test that mouse reporting is off after every kind of exit
- [ ] D1 (M) Join the groups: `r` runs a cell in the background without freezing the view; end-to-end test; README.   needs: B2, C4
      owns: src/zoshyt/viewer/app.py, tests/test_e2e.py, README.md, AGENTS.md (map and commands)
      verify: `scripts/verify.sh`, then the spec's Herdr check by eye

Order: A1, then B and C in parallel worktrees, then D1. Codex cross-reviews B1 (concurrency) and the final diff.

## Risks
- Image remnants or flicker in Herdr: C1 tests this before the rest of the viewer is built.
- JupyterLab open on the same notebook ignores our lock and can overwrite changes. Document it; not solved in this version.
- Slow command startup: heavy imports stay inside the commands that need them.
