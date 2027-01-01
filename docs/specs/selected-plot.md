# Point at the open plot
Goal — Let the agent identify “this chart” in a cell with several images.
### Acceptance criteria
- [x] Zoom the second of three PNGs. The pane says `plot 2 of 3`. Within one second,
  `zoshyt show FILE --selected` prints the whole cell and marks only its second PNG path as selected.
- [x] Count plots from one, ignoring text and tables. Closing zoom clears the marker even in the same cell.
  With several panes the last user selection wins. A passive reload cannot steal it.
- [x] If the saved plot has moved, changed or vanished since publication, show the cell alone until
  the pane publishes a matching zoom. Never mark temporary old output. Plain `show` and watch stay unchanged.
### How to verify
Click PNG 2 between streams, compare its bytes with the marked file, reorder plots before the next
poll, then close zoom. Repeat with identical PNGs and two panes.
### Out of scope
Preview and non-PNG outputs.
