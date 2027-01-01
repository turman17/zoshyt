# Results skipped by Run All
Goal — Keep useful results visible and say which failed batch skipped them.
### Acceptance criteria
- [x] When `zoshyt run FILE --all` fails at cell 2, the pane and all forms of `show` put
  `Earlier output · run stopped at cell 2` above each untouched later code result, even after reopening.
  Leave the failed cell, earlier cells, Markdown, empty outputs and cells added mid-run unmarked.
- [x] Keep `Earlier output` visible when opening that result full screen, including after a metadata-only reload.
- [x] Keep outputs and execution counts intact. A successful rerun clears that cell's mark even for
  identical output. If a rerun fails, its new error replaces the earlier result without inheriting the mark.
- [x] A mark records a Zoshyt batch skip only. JupyterLab can open the notebook normally. Ignore marks
  if ID, source, execution count or outputs differ. After a move the stop number refers to the original run.
### How to verify
Run three cells on a real kernel, break the middle one and run all again. Inspect cell 3 folded and
in `show`, reopen in JupyterLab, move it, change its output and save. Repeat with a successful Zoshyt rerun.
### Out of scope
Dependency analysis, single-cell failures marking other cells, cancellations and setup errors.
