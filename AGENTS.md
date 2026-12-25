# zoshyt

<!-- Read by every agent on every turn: keep it ≤60 lines and concrete.
     Add a line only after an agent made a real mistake. Details go to docs/. -->

## What and why
Zoshyt (зошит, "notebook") is a terminal notebook pane that sits beside a coding agent. The agent adds and runs cells through a CLI; the person watches code, text and plots appear in one scrolling view. Main constraint: the standard `.ipynb` file is the source of truth, and images must render inside Herdr through the Kitty graphics protocol.

## Map
- `src/zoshyt/store.py`: the only module that reads or writes the `.ipynb`
- `src/zoshyt/cli.py`: commands; imports heavy modules only when needed
- `src/zoshyt/commands.py`: `run`, `show` and `stop`, as plain text for the agent
- `src/zoshyt/selection.py`: which cell is selected in an open pane, for `show --selected`
- `src/zoshyt/table.py`: the table in a cell's HTML output, for the pane and `show`
- `src/zoshyt/explain.py`: explains code cells in plain words; the only module that knows `claude`
- `src/zoshyt/kernel.py`: start, reuse, interrupt and stop the kernel; run cells and save outputs
- `src/zoshyt/viewer/app.py`: state of the pane, opened outputs, its loop, and running cells in the background
- `src/zoshyt/viewer/{render,layout,kitty}.py`: cells to styled rows, plot sizes, Kitty graphics
- `tests/test_e2e.py`: the installed program with a real kernel in a pseudo-terminal

## Commands
- Install: `uv sync`; run with `uv run zoshyt --help`
- All checks (lint, format and tests side by side, about 30 s): `scripts/verify.sh`
- One test file: `uv run pytest tests/test_app.py` (in the foreground: background jobs of a script
  ignore SIGINT, which fails the Ctrl+C tests)

## Language and tools
- Python 3.12+, type hints on all functions. Code, docs, commits and CLI text are in English.
- `uv` for everything: `uv add`, `uv run`. Never `pip install`; commit `uv.lock`.
- `ruff` for lint and format, `pytest` for tests.
- Kernels and notebook files go through `jupyter_client` and `nbformat`; never reimplement them.
- Ask before adding any other runtime dependency.

## How we work
- Spec → plan → build → review → commit. The user approves the spec and the plan before code.
- One branch per feature (`feat/…`, `fix/…`); never commit on `main`. Reviewed work with a green `scripts/verify.sh` may be committed to feature branches; ask before every push and PR.
- Conventional Commits, no AI attribution.
- Test first. Kernel behaviour is tested on a real kernel, not a mock.
- Image or layout changes are also checked by eye in a Herdr pane, including scroll and resize.
- Claude builds, Codex cross-reviews (`docs/agents.md`).

## Rules
- The `.ipynb` file is the source of truth: write it atomically and keep it valid for JupyterLab.
- Run `scripts/verify.sh` before saying done.
- Secrets live only in `.env*`; add new names to `.env.example` without values.

## Gotchas
- (add as they are discovered)

## Docs
Specs `docs/specs/` · Plans `docs/plans/` · Decisions `docs/adr/` · Solved problems `docs/solutions/` · Agents and models `docs/agents.md`
