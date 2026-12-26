# Diagrams
Goal: see the diagrams that the agent writes as text (Mermaid) as pictures, without opening a browser.
Users / context: agents often explain a flow, a design or a plan with a Mermaid block in a note, a Markdown file or a notebook. Adds to `watch.md`. Today the pane shows such a block as code.

## Acceptance criteria
Where
- [ ] A fenced `mermaid` block is drawn in place in notes and Markdown files of `zoshyt watch`, and in Markdown cells of a notebook. Other code blocks, code cells and outputs stay as they are.
- [ ] `.mmd` and `.mermaid` files get a card of their own, by themselves or with `zoshyt post`, and are drawn again when they change, as image files are.

Look
- [ ] Flowchart, sequence, class, state, ER, Gantt and mind map are readable: no words cut off, nothing without contrast, on dark and on light terminals. Colours come from the terminal; colours that a diagram sets itself are kept. Labels in Ukrainian and Chinese work.
- [ ] A diagram is never wider than the pane. A small one is not blown up: its text is about as large as the text around it where there is room.
- [ ] `z` shows it as large as the pane allows, in the feed and in a notebook.
- [ ] While it is drawn its place is held, and the reader's place does not move when it arrives.

When it does not work
- [ ] Broken, unknown or too large diagrams, and terminals without images, show the text of the diagram as code, as today. For a broken one a dim line says why, with the line number if it is known.
- [ ] A diagram that takes too long is given up; the pane stays usable. Drawing loads nothing from the network or from other files, and links in a diagram do nothing.
- [ ] `zoshyt show FOLDER --selected` prints the source for a note, and the path for a file, as today.

Cost
- [ ] A notebook or feed without diagrams looks the same as before and loads nothing new.
- [ ] The README names the kinds that are checked, and its `AGENTS.md` snippet asks for a `mermaid` block where a picture explains better.

## How to verify
- `scripts/verify.sh`; one real diagram of each kind above is a test file, with checks that its words are there and inside their boxes.
- By eye in Herdr: each kind, dark and light, narrow and wide pane, scroll, resize, `z`, a broken one, a notebook.

## Out of scope
- Editing diagrams, other languages (Graphviz, D2, PlantUML), exporting pictures, animation, diagrams in program output. Other Mermaid kinds are drawn if the library can, without a promise. Video.

## New dependencies
- `merman`, the exact version 0.13.1 (MIT or Apache-2.0; 16 MB to download, 37 MB installed; approved by the user). It is young and its Python part is called experimental, so it runs only in the helper process, and each update is checked against the test diagrams.

## Open questions
- None.
