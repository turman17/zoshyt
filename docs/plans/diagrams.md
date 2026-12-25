# Plan: Diagrams   spec: docs/specs/diagrams.md   branch: feat/diagrams

## Approach
- **`diagram.py` turns Mermaid text into an SVG**, and is the only module that knows `merman`. It sets the colours, asks for SVG without HTML labels, and corrects the clipped words of mind maps. It is imported only in the helper process; `pictures.py` draws the SVG with the code for SVG files, so nothing from outside is loaded and the time limit holds.
- **Interface**, fixed so that A and B can start together: `Pictures.diagram(source, colour, background, height) -> Picture | PictureError | None`. Colours are like `#dddddd`; `height` is the letter size in pixels. `Picture` gets `scale: float = 1.0`: the PNG has that many pixels for each pixel of the diagram's own size. It is drawn at up to twice its own size, to stay sharp when opened, and holds at most 4 million pixels, whatever its shape: as much as the largest image today. The reason in a `PictureError` names the line, as the reader counts it.
- **A diagram is a third kind of picture in a text**, beside formulas and images. `texts.py` replaces a `mermaid` fence with a place for it and keeps the formatted code for when it cannot be drawn. So lists, quotes, held places and the reader's position work as they do now. A `.mmd` file is a document with one diagram.
- **Size**: on a page its own size, at most the width of the text and 60% of the pane's height, and low enough to fit a shortened text. `z` opens the whole text, in a notebook too: there a small diagram grows until it fills the pane, and a long one keeps its own size and scrolls.
- **Colours** are mixed from the terminal's text and background colours; the picture is transparent. A diagram that chooses its own theme gets that theme's background, so that its text stays readable.
- Rejected: drawing in the pane's process (a hang or crash would end the pane), one size for page and `z` (blurred or unreadable), fitting long diagrams into the pane (unreadable).

## Tasks
- [x] A1 (M) `diagram.py` and `Pictures.diagram`; `merman==0.13.1`; one test diagram of each kind, broken, too large, Ukrainian, Chinese, own colours, own theme, settings at the top (`---`)  group: A  owns: `diagram.py`, `pictures.py`, `pyproject.toml`, `uv.lock`, `tests/test_diagram.py`, `tests/test_pictures.py`, `tests/diagrams/`  verify: `uv run pytest tests/test_diagram.py tests/test_pictures.py`
- [ ] B1 (M) Diagrams in the feed: fences in notes and documents, `.mmd` and `.mermaid` files, code and reason when it fails, `z`; the background colour reaches both views  group: B  owns: `files.py`, `viewer/{texts,cards,watch,pane,app,render,layout}.py` and their tests  verify: `uv run pytest tests/test_{files,texts,cards,watch,app,render,layout}.py`
- [ ] B2 (M) Diagrams in Markdown cells of a notebook, with `z`  needs: B1  group: B  owns: as B1  verify: those tests, and a comparison of random steps with `main` for notebooks and feeds without diagrams
- [ ] C1 (S) End-to-end test of the installed program, help texts, README with the checked kinds and the snippet, AGENTS.md map  needs: A1, B2  owns: `cli.py`, `tests/test_{cli,e2e}.py`, `README.md`, `AGENTS.md`  verify: `scripts/verify.sh`
- [ ] D1 (M) Cross-review by Codex, fixes, and a check in Herdr: each kind, dark and light, narrow and wide, scroll, resize, `z`, a broken one, a notebook  needs: C1  verify: `scripts/verify.sh`

A and B run side by side in two worktrees; B tests with a stand-in for `Pictures.diagram` until A is merged. Paths without a folder are in `src/zoshyt/`.

## Risks
- `merman` measures text with other letters than the ones drawn, so words can leave their boxes: checked on the drawn SVG for every kind, also in Ukrainian and Chinese (A1).
- Our colours go in as a first line, which could hide a diagram's own settings or shift line numbers: tested with settings in both notations (A1).
- Diagrams are untrusted: damaged ones, very large ones and ones with links or outside images are tests; a crash or a hang ends only the helper (A1).
- The views without diagrams must not change: compared with `main`, and a test checks that they start no helper and do not load `merman` (B2).
- An update of `merman` can change how diagrams look: the version is exact, and the test diagrams are run before any update.
