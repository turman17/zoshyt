# zoshyt

<!-- Read by every agent on every turn: keep it ≤60 lines and concrete.
     Add a line only after an agent made a real mistake. Details go to docs/. -->

## What and why
Zoshyt (зошит, "notebook") is a terminal notebook pane that sits beside a coding agent. The agent adds and runs cells through a CLI; the person watches code, text and plots appear in one scrolling view. Main constraint: the standard `.ipynb` file is the source of truth, and images must render inside Herdr through the Kitty graphics protocol.

## Map
- `src/zoshyt/store.py`: the only notebook file I/O, plus active-cell lookup through the run lock
- `src/zoshyt/cli.py`: commands; imports heavy modules only when needed
- `src/zoshyt/commands.py`: `run`, `show` and `stop`, as plain text for the agent
- `src/zoshyt/feed.py`: the cards of a project; the only module that touches `.zoshyt/`
- `src/zoshyt/runs.py`: runs the command of `zoshyt test`, passes its output on and keeps a copy
- `src/zoshyt/results.py`: test counts, failed names and the part to show, from a command's output
- `src/zoshyt/files.py`: finds new and changed images, diagrams and Markdown files for the feed
- `src/zoshyt/pictures.py`: images, SVG, formulas and diagrams to PNG, in a helper process
- `src/zoshyt/diagram.py`: Mermaid text to SVG; the only module that knows `merman`
- `src/zoshyt/formula.py`: finds formulas in Markdown; readable text for those inside a sentence
- `src/zoshyt/selection.py`: which cell or card is selected in an open pane, and which plot is zoomed,
  for `show --selected`
- `src/zoshyt/table.py`: the table in a cell's HTML output, for the pane and `show`
- `src/zoshyt/explain.py`: explains code cells in plain words; the only module that knows `claude`
- `src/zoshyt/updates.py`: asks GitHub for a newer release when a pane opens
- `src/zoshyt/kernel.py`: control kernels, record the active cell in the run lock and save outputs
- `src/zoshyt/viewer/pane.py`: shared pane layout, selection, opened outputs and empty commands
- `src/zoshyt/viewer/app.py`: notebook pane, consent, key reader, terminal and editor handoff
- `src/zoshyt/viewer/cards.py`: cards of the feed to styled rows and pictures
- `src/zoshyt/viewer/texts.py`: lays out Markdown with its pictures, formulas and diagrams, for both views
- `src/zoshyt/viewer/external.py`: opens pictures in Preview where the terminal cannot show them
- `src/zoshyt/viewer/editor.py`: the person's own editor on a private file, with the terminal to itself
- `src/zoshyt/viewer/watch.py`: the pane of `zoshyt watch`
- `src/zoshyt/viewer/{render,layout,kitty}.py`: cells to styled rows, plot sizes, Kitty graphics
- `herdr-plugin.toml`, `herdr/`: the Herdr plugin, which opens `zoshyt watch` beside an agent
- `claude-plugin/`: the Claude Code plugin, two skills and a hook; `.claude-plugin/` lists it. Its skills
  say the same as the README's "Tell your agent"
- `tests/test_e2e.py`: the installed program with a real kernel in a pseudo-terminal

## Commands
- Install: `uv sync`; run with `uv run zoshyt --help`
- All checks (lint, format and tests side by side, about 30 s): `scripts/verify.sh`
- One test file: `uv run pytest tests/test_app.py` (in the foreground: background jobs of a script
  ignore SIGINT, which fails the Ctrl+C tests)
- Release files and the Homebrew formula: `scripts/release.sh` (publishes nothing). The formula goes to
  `Formula/` in `turman17/homebrew-tap`; its template is `scripts/zoshyt.rb.in`
- A release: raise the version in `pyproject.toml`, `herdr-plugin.toml` and
  `claude-plugin/.claude-plugin/plugin.json`; run `scripts/release.sh`; publish a GitHub release `vX.Y.Z`
  with the files of `dist/`; put `dist/zoshyt.rb` in the tap. `.github/workflows/publish.yml` does PyPI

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
- Claude builds, Antigravity cross-reviews (`docs/agents.md`).

## Rules
- The `.ipynb` file is the source of truth: write it atomically and keep it valid for JupyterLab.
- Run `scripts/verify.sh` before saying done.
- Secrets live only in `.env*`; add new names to `.env.example` without values.

## Docs
Specs `docs/specs/` · Plans `docs/plans/` · Decisions `docs/adr/` · Solved problems `docs/solutions/` · Agents and models `docs/agents.md`
