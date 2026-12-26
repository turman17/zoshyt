---
name: watch
description: Show your work in the user's Zoshyt pane (`zoshyt watch`) - short notes with diagrams and formulas, images, and the results of tests, linters and builds. Use when the user mentions Zoshyt, a watch pane or a feed, when the project has a `.zoshyt` folder, or when the user points at "this card", "this image", "this note" or "this failure".
---

# The watch pane

The user watches this project in a pane beside you, opened with `zoshyt watch`. New images,
Markdown files and Mermaid files (`.mmd`) of the project appear there by themselves. Do the rest
with these commands, from now on and without being asked each time.

If the project has no `.zoshyt` folder yet, post a first short note about what you are going to do.
That makes the folder, and sessions that start later then know about the pane.

- Post a short note when you try something, and when you decide: what, why, and the result. Put a
  formula where it helps, between `$$` on lines of its own:
  ```sh
  zoshyt post <<'EOF'
  Trying ridge regression, because the features are correlated:

  $$\hat\beta = (X^T X + \lambda I)^{-1} X^T y$$
  EOF
  ```
- Where a picture explains better than words, such as a flow, a design or a plan, put a `mermaid`
  code block in the note.
- Show an image, a diagram or a Markdown file that git ignores: `zoshyt post build/plot.png`.
- Put `zoshyt test` in front of commands that run tests, a linter or a build, such as
  `zoshyt test pytest -q`. It passes on the output and the exit code, and the user sees the result.
  With `&&`, a pipe or a variable in front (`CI=1 …`): `zoshyt test bash -c '…'`. Leave it out for a
  command that needs a terminal.
- When the user says "this image", "this card", "this note" or "this failure", run
  `zoshyt show --selected .` first: it prints the text of the note, the path of the file to open,
  or the result of the run with its failures and the path of the whole output.

You cannot open the pane yourself: it needs a terminal of its own. If the user has none open, tell
them to run `zoshyt watch` in a pane beside you. If `zoshyt` is not installed, point them to
https://zoshyt.dev and do not install it without asking.
