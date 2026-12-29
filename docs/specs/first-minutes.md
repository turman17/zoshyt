# The first ten minutes
Goal: someone new can neither run code by accident nor get stuck, and knows what is sent to an AI.
Evidence: found by reading and by isolated checks on 0.1.4, 29 December 2026.
## Acceptance criteria
- [ ] A paste into a notebook or watch pane does nothing, whatever it holds and however it is split
      across reads, and the status line says so ("Paste ignored", in a notebook with how to edit a cell).
      A paste whose end never arrives does not leave the pane deaf to keys.
- [ ] Bracketed paste is on only while the pane has the terminal: off on every exit, during the editor,
      and on again after it. Pasting in the editor works as before.
- [ ] An empty pane shows one complete command that works when copied as it is, with the file name
      quoted for the shell, and says to run it in another terminal in the folder that it names.
      It needs no kernel. In a narrow pane the hint for quitting stays visible.
- [ ] A zoomed plot stays open while its cell runs again and has no output yet, marked as old, and is
      replaced by the new plot. It closes if the run ends without a plot that can take its place.
- [ ] Before the first code is sent for explanations, the pane asks, naming who gets it. Without a yes
      nothing is sent, and the code is still folded. The answer holds until the pane closes and covers
      later cells. Saved explanations show without asking. `--no-ai` never asks.
## How to verify
- `scripts/verify.sh`; the paste, the question and the empty panes also in the e2e tests, by eye in Herdr.
## Out of scope
- Terminals without bracketed paste: do not guess from typing speed. Remembering the answer on disk.
## Open questions
- none
