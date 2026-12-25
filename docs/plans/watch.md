# Plan: Watch   spec: docs/specs/watch.md   branch: feat/watch

## Approach
- **One pane, two views.** `View` in `app.py` mixes moving around a page with running and explaining cells. The first part (position, selection, opened outputs, drawing) becomes a base class `Pane` in `viewer/pane.py`. `View` keeps the notebook part; a new `FeedView` shows cards. Both produce the same `Page`, so the loop, keys, mouse and images are shared.
- **The feed is a file:** `.zoshyt/feed.jsonl` in the project, one card per line: id, time, and a note's text or a file's path and stamp. `feed.py` is the only module that touches it, with a lock and atomic replacement; it keeps the last 200 cards. `.zoshyt/.gitignore` contains `*`, so git ignores the folder. The project is the nearest folder upwards with `.zoshyt`, else the git root, else the current folder, so `post` and `watch` agree.
- **Finding files:** a background thread looks about once a second, with `git ls-files` (tracked and untracked, not ignored), or a folder walk outside git. A file counts once it looks the same in two looks. What was there when the pane opened makes no cards.
- **Drawing pictures:** a helper process turns images, SVG and formulas into PNG. The pane never waits for it, and a picture that takes over 10 seconds is given up by ending the process.
- Rejected: storing the feed as a notebook (file cards, moving and trimming do not fit cells), a file-watching library (another dependency; polling is enough), and drawing in a thread (it cannot be ended).

## Tasks
- [x] A1 (M) Split `Pane` from `View` with no change in behaviour; an opened text can hold images  owns: `viewer/app.py`, `viewer/pane.py`, `viewer/render.py`, `viewer/layout.py`, their tests  verify: existing tests pass with only imports changed
- [x] B1 (M) `feed.py`: find the project, add notes and files, one card per file, trim, survive a damaged line and two panes at once  group: B  owns: `feed.py`, `tests/test_feed.py`  verify: `uv run pytest tests/test_feed.py`
- [x] B2 (M) `files.py`: find new and changed images and Markdown; ignored, hidden, half-written, more than 10 at once, outside git  group: B  needs: B1  owns: `files.py`, `tests/test_files.py`  verify: `uv run pytest tests/test_files.py`, on real git repositories
- [x] C1 (M) `pictures.py`: the helper process, image formats, SVG, formulas in the text colour, size and time limits; add the three libraries  group: C  owns: `pictures.py`, `tests/test_pictures.py`, `pyproject.toml`, `uv.lock`  verify: `uv run pytest tests/test_pictures.py`
- [x] C2 (S) `formula.py`: find formulas in Markdown, not in code or prices such as `$5 and $10`; readable text for those inside a sentence  group: C  owns: `formula.py`, `tests/test_formula.py`  verify: `uv run pytest tests/test_formula.py`
- [x] D1 (M) `viewer/cards.py`: cards to a `Page`: titles, images, documents with images and formulas in place, shortened and in full  needs: A1, B1, C1, C2  owns: `viewer/cards.py`, `tests/test_cards.py`  verify: `uv run pytest tests/test_cards.py`
- [x] D2 (M) `viewer/watch.py`: `FeedView`, following new cards, keeping the place, changed and missing files, quitting while a picture is drawn  needs: B2, D1  owns: `viewer/watch.py`, `tests/test_watch.py`  verify: `uv run pytest tests/test_watch.py`
- [x] E1 (M) `watch`, `post` and `show --selected FOLDER`; end-to-end test; README with the snippet; AGENTS.md map  needs: D2  owns: `cli.py`, `commands.py`, `tests/test_cli.py`, `tests/test_commands.py`, `tests/test_e2e.py`, `README.md`, `AGENTS.md`  verify: `scripts/verify.sh`
- [ ] F1 (M) Cross-review by Codex and fixes (done, two rounds), and a check by eye in Herdr on a real project (open)  needs: E1  verify: `scripts/verify.sh`

A1, B and C run side by side, in three worktrees. Paths without a folder are in `src/zoshyt/`.

## Risks
- The split touches the notebook view, which must not change: it is its own commit, before anything uses it (A1).
- An image can be huge when unpacked, and an SVG can point to other files: sizes are checked before unpacking, and an SVG loads nothing from outside itself, which is stricter than the spec (C1).
- A document's image path can lead out of the project, also through a link: the real path is checked (D1).
- Large repositories: one look may take longer than a second. Looks never overlap, and the time is measured on a big one (B2).
- Card heights change when a picture arrives; the view must keep its place (D2).
