# Watch
Goal: see everything the agent makes in one pane, without opening files: images, documents, notes and formulas.
Users / context: as in `first-version.md`. `zoshyt open` stays as it is; this is a second view with the same look, keys and mouse. Code changes are not shown: the chat has them.

## Acceptance criteria
In the pane
- [x] `zoshyt watch [FOLDER]` shows a feed of cards for a project, newest at the bottom. It follows new cards unless you have scrolled up.
- [x] Each card has a title (file name or "note") and a time. Scrolling, selecting and opening a card work as in a notebook.
- [x] Images: PNG, JPEG, GIF (first frame), WebP and SVG.
- [x] Documents: formatted Markdown, with its local images and formulas in place. A long one is shortened; `z` opens all of it, images included.
- [x] Formulas: `$$…$$` and `$…$` alone on a line are drawn, in the terminal's text colour, matrices and multi-line ones too. Inside a sentence they are readable text (`x²`, `β`), or the source where that is not possible. One that cannot be drawn shows its source.
- [x] A file that cannot be read is one line that says why. The pane never waits for a large file.

How cards get there
- [x] By themselves: images and Markdown files that are created or changed in the folder while the pane is open. Files that git ignores and hidden folders are skipped.
- [x] A file has one card. When it changes, the card shows the new version and moves to the end; half-written files are not shown.
- [x] More than 10 files at once, such as after a branch switch, make one line: `34 files changed`.
- [x] `zoshyt post` adds a note from stdin (Markdown); `zoshyt post FILE…` shows any image or document, also an ignored one. Both work with the pane closed.

For the agent
- [x] `zoshyt show --selected FOLDER` prints the selected card: its text, or the path of its file. So "this image" works as "this chart" does now.
- [x] The README has a snippet for `AGENTS.md`: post short notes on what is being tried, why, and what was decided, with formulas where they help.

Storage and safety
- [x] Notes and the list of cards are kept in `.zoshyt/` in the project, which git ignores without a change to the project's `.gitignore`. Reopening shows the last 200 cards.
- [x] Nothing leaves the computer: no AI, no network; links to web images stay links.
- [x] Content is untrusted: control codes are removed, and size limits stop huge images. A document loads only images inside the project, and an SVG loads no other file. Files outside the project are shown only if this user posted them.

## How to verify
- `scripts/verify.sh`; an end-to-end test posts a note and writes an image while the pane runs.
- In Herdr on a real project: a plot, a plan, a note with a matrix, a branch switch; scroll and resize.

## Out of scope
- Step 2: test results and diagrams. Step 3: video. Also raw thinking, code changes, PDF and HTML, and formulas in notebooks.

## New dependencies
- `pillow` (image formats), `ziamath` (formulas to SVG), `resvg-py` (SVG to PNG). In a trial, 11 of 11 formulas were drawn; matplotlib failed on 4, among them matrices and multi-line ones.

## Open questions
- None.
