# Compare plots
Goal — Keep a chart in view for comparison after the agent replaces it.
### Acceptance criteria
- [x] In notebook or watch, press `p` on a zoomed inline plot. It stays open and confirms the pin.
- [x] Close it and zoom another plot, or rerun the cell or replace the watched image. Space flips
  between the original pixels and the latest plot, each fitted to the whole pane on every resize.
- [x] Start the status line with `pinned` or `current` while comparing. Keep the rerun's `old output`
  warning on the live side. While pinned, `show --selected` returns the live cell or card, no plot marker.
- [x] Pinning a live plot replaces the pin. Closing zoom keeps it, quitting loses it. Click, Esc and
  other keys still close zoom, including Space without a pin. No change to tables, text or Preview.
### How to verify
Pin A, replace it with B, flip twice, resize, then zoom C and compare with A. Check both panes,
the agent's selection on each side and a fresh pane.
### Out of scope
History, split view and export.
