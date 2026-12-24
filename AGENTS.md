# zoshyt

<!-- Read by every agent on every turn: keep it ≤60 lines and concrete.
     Add a line only after an agent made a real mistake. Details go to docs/. -->

## What and why
Zoshyt (зошит, "notebook") is a terminal notebook pane that sits beside a coding agent. The agent adds and runs cells through a CLI; the person watches code, text and plots appear in one scrolling view. Main constraint: the standard `.ipynb` file is the source of truth, and images must render inside Herdr through the Kitty graphics protocol.

## Map
- `src/zoshyt/store.py`: the only module that reads or writes the `.ipynb`
- `src/zoshyt/cli.py`: commands; imports heavy modules only when needed
- Being built: `docs/plans/first-version.md`

## Commands
- Install: `uv sync`; run with `uv run zoshyt --help`
- Fast checks (lint + types + unit): `scripts/verify.sh`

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
