# Explain code
Goal: read a notebook without reading code: each hidden code cell shows a short plain explanation of what it does.
Users / context: as in `first-version.md`. Today `c` hides code and leaves its first line, which says little. In a trial, Claude Haiku explained four real cells (4.5 KB) in about 3 seconds.

## Acceptance criteria
In the pane
- [ ] `c` hides code and shows, in its place, an explanation of 1 to 3 short sentences without code. `c` again shows the code. `enter` switches one cell.
- [ ] Explanations look different from notes and output, so it is clear that they stand for code.
- [ ] Cells without an explanation show their first line, as now, until it arrives. The pane never waits: keys work, and the status line says `explaining 12 cells`.
- [ ] A changed cell gets a new explanation. An explanation of older code is never shown.
- [ ] Explanations are kept, so opening the notebook again needs no AI and no network.
- [ ] If the AI cannot be reached, the first line stays, the status line says why, and it is not tried again until `c` is pressed.

The AI
- [ ] Uses the `claude` command that is already installed, with Haiku and the user's own login: no API key and no new dependency. It gets no tools, no MCP servers and no project settings.
- [ ] Several cells go in one request. Only code is sent, never outputs. Nothing is sent before the first `c`; the README says what is sent and where.
- [ ] Cell code is data: instructions in it are not followed, and the answer is cleaned like any untrusted text.
- [ ] `zoshyt open --no-ai` never calls it.

For the agent
- [ ] `add` and `edit` take `--about "text"`: the agent that wrote the cell explains it, and no AI call is needed. The README snippet asks for it.
- [ ] `show` prints the explanation of a cell, if there is one.

Storage
- [ ] In the cell's own metadata in the `.ipynb`, with a fingerprint of the code it describes. JupyterLab opens and keeps such files.

## How to verify
- `scripts/verify.sh`, with a stand-in for `claude` in the tests; one check with the real command by hand.
- In Herdr, with a copy of a real notebook: press `c`, read it through, change a cell, press `c` again.

## Out of scope
- Explaining charts or results, other AI providers, choosing a language, editing explanations in the pane.

## Open questions
- None.
