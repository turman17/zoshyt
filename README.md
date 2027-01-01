<p align="center">
  <a href="https://zoshyt.dev"><img src="https://raw.githubusercontent.com/turman17/zoshyt/main/docs/assets/banner.png" alt="Зoshyt logo, a spiral notebook with a terminal prompt on its cover, and the words: a live notebook in your terminal, beside your coding agent" width="800"></a>
</p>

# zoshyt

[![Release](https://img.shields.io/github/v/release/turman17/zoshyt?label=release&color=E07800&labelColor=2B2B2B)](https://github.com/turman17/zoshyt/releases)
[![Downloads](https://img.shields.io/github/downloads/turman17/zoshyt/total?color=E07800&labelColor=2B2B2B)](https://github.com/turman17/zoshyt/releases)
[![Stars](https://img.shields.io/github/stars/turman17/zoshyt?style=flat&color=E07800&labelColor=2B2B2B)](https://github.com/turman17/zoshyt/stargazers)
[![License](https://img.shields.io/github/license/turman17/zoshyt?color=E07800&labelColor=2B2B2B)](https://github.com/turman17/zoshyt/blob/main/LICENSE)

**See what your coding agent makes, right in your terminal.**

Zoshyt (зошит, "notebook") is a pane that sits beside a coding agent such as Claude Code. Plots,
diagrams, formulas, notes and test results appear there as the agent works, so you do not have to
open a single file.

**Website, docs and guides: [zoshyt.dev](https://zoshyt.dev)**

```sh
brew update && brew trust turman17/tap   # once; Homebrew asks before using a third-party tap
brew install turman17/tap/zoshyt
zoshyt watch                   # in your project, in a pane beside your agent
```

No Homebrew? With [uv](https://docs.astral.sh/uv/), `uvx zoshyt watch` shows the pane without
installing anything. For your agent to use it, [install it](#install).

<p align="center">
  <a href="https://github.com/turman17/zoshyt/blob/main/docs/assets/demo.mp4"><img src="https://raw.githubusercontent.com/turman17/zoshyt/main/docs/assets/demo.gif" alt="A short tour: a prompt to Claude Code, a note with a diagram and a formula, a test card that turns from red to green, a notebook with a table and plots, a plot opened with z, and code replaced by plain words with c" width="100%"></a>
</p>

<p align="center"><sub>Real Claude Code sessions in a made-up project, edited for time.
<a href="https://github.com/turman17/zoshyt/blob/main/docs/assets/demo.mp4">Watch it with sound.</a></sub></p>

It has two views:

| | |
|---|---|
| **`zoshyt watch`** is a feed of a project: new images, diagrams, documents, notes and test results. | **`zoshyt open notes.ipynb`** is a live Jupyter notebook. The agent adds and runs cells, and you both share one Python kernel. |
| <img src="https://raw.githubusercontent.com/turman17/zoshyt/main/docs/assets/feed.png" alt="The feed with a note: a diagram, a formula and text"> | <img src="https://raw.githubusercontent.com/turman17/zoshyt/main/docs/assets/notebook.png" alt="A notebook with code and a plot"> |
| **Test results**: which tests failed and why, until they are green. | **Explanations**: press `c` to read what the code does in plain words. |
| <img src="https://raw.githubusercontent.com/turman17/zoshyt/main/docs/assets/tests.png" alt="A red card with two failed tests and the output of the first"> | <img src="https://raw.githubusercontent.com/turman17/zoshyt/main/docs/assets/explanations.png" alt="The same notebook with sentences in place of the code"> |

Press `z` to open a plot, diagram, table or long text over the whole pane.

## Needs

- macOS or Linux. On Linux it was checked on Debian, with the pictures in kitty: reports about other
  systems and terminals are welcome.
- A terminal with the Kitty graphics protocol, such as kitty or Ghostty, to see pictures in the pane.
  Elsewhere, as in the Terminal of macOS, a picture is one line, and `z` or a click opens it in
  Preview, or on Linux in your image viewer. Over SSH there is only the line.
- Python with `ipykernel` in your project. Cells run in the nearest `.venv` at or above the
  notebook: `uv add --dev ipykernel`, or `uv pip install ipykernel`. Without a `.venv`, zoshyt uses
  the Jupyter kernel named in the notebook.

## Install

With [Homebrew](https://brew.sh):

```sh
brew update && brew trust turman17/tap   # once; Homebrew asks before using a third-party tap
brew install turman17/tap/zoshyt
```

With [uv](https://docs.astral.sh/uv/), which also gets Python if you have none:

```sh
uv tool install zoshyt
```

From a clone of this repository: `uv tool install .`

| | Homebrew | uv |
|---|---|---|
| Update | `brew upgrade zoshyt` | `uv tool upgrade zoshyt` |
| Remove | `brew uninstall zoshyt` | `uv tool uninstall zoshyt` |

When a pane opens, it asks GitHub in the background for the number of the newest release, and shows
one line if yours is older. The request says nothing about you or your project, but like any request
it shows GitHub your IP address. To switch it off, set `ZOSHYT_NO_UPDATE_CHECK=1`.

## Start

1. Open a pane beside your agent, in your project:

   ```sh
   zoshyt watch               # what the agent makes in this project
   zoshyt open notes.ipynb    # or a notebook; the file does not have to exist yet
   ```

2. [Tell your agent](#tell-your-agent) about it, once per project.
3. Work as usual. An empty pane shows a command you can copy. Run it in another terminal in the
   folder the pane names.

   ```sh
   echo 'Trying a **smaller** step: the loss jumps.' | zoshyt post
   echo 'print("hello")' | zoshyt add notes.ipynb
   ```

### In Herdr

[Herdr](https://herdr.dev) can open the pane for you. With zoshyt installed, add its plugin:

```sh
herdr plugin install turman17/zoshyt
```

Then bind a key in Herdr's config. It opens `zoshyt watch` to the right of the focused pane, in the
folder of that pane, and `q` closes it:

```toml
[[keys.command]]
key = "prefix+y"
type = "plugin_action"
command = "turman17.zoshyt.watch"
description = "zoshyt: watch this project"
```

## Tell your agent

### Claude Code

The plugin teaches Claude the commands, so there is nothing to paste:

```sh
claude plugin marketplace add turman17/zoshyt
claude plugin install zoshyt@zoshyt
```

Type `/zoshyt:watch` the first time in a project. Claude posts a first note, and from that card on it
knows about the pane whenever a session starts there. For a notebook, type `/zoshyt:notebook`. The plugin is
[text and one small script](https://github.com/turman17/zoshyt/tree/main/claude-plugin).

### Other agents

Paste this into your project's `AGENTS.md`:

````markdown
## Notebook
I watch `notes.ipynb` in a zoshyt pane. Use these commands and do not edit the file directly.
- Add and run a cell (prints its number, then its output):
  ```sh
  zoshyt add notes.ipynb --run --about "Prints a greeting." <<'EOF'
  print("hello")
  EOF
  ```
- Add text: `zoshyt add notes.ipynb --markdown`, with the text on stdin. Where a picture explains
  better, such as a flow or a design, put a `mermaid` code block in it.
- Fix cell 3: numbers shift when I add a cell, so get its id with
  `zoshyt show notes.ipynb 3 --with-id` and check that it is the cell you mean. Then
  `zoshyt edit notes.ipynb 3 --if-id=ID` with the new source on stdin, and
  `zoshyt run notes.ipynb 3 --if-id=ID`. An error that the cell does not have the id means that
  nothing was changed or run: it names the number to use now. Editing keeps the id. Leave
  `--if-id` out only for a cell with `no saved id`.
- Whenever you add or edit a code cell, pass `--about` with 1-3 plain sentences, without code, that
  say what it does.
- See cell 3 with its plots: `zoshyt show notes.ipynb 3` prints the paths of PNG files; open them.
- When I say "this cell", "this chart" or "this table", I mean the cell selected in my pane. Run
  `zoshyt show notes.ipynb --selected` first: it prints that cell with its number and plots. If I
  opened one plot over the pane, its line starts with `[selected plot:`, and I mean that one.
- Variables persist between cells. `zoshyt run notes.ipynb --all` starts afresh.
````

And this for `zoshyt watch`:

````markdown
## Watch pane
I watch this project in a zoshyt pane. New images, Markdown files and Mermaid files
(`.mmd`) appear there by themselves.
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
  `zoshyt test pytest -q`. It passes on the output and the exit code, and I see the result. With
  `&&`, a pipe or a variable in front (`CI=1 …`): `zoshyt test bash -c '…'`.
- When I say "this image", "this card", "this note" or "this failure", run
  `zoshyt show --selected .` first: it prints the text of the note, the path of the file to open, or
  the result of the run with its failures and the path of the whole output.
````

## In detail

A notebook is a standard `.ipynb` file, and all commands share one live Python kernel. Formulas and
[diagrams](#diagrams) in its text cells are drawn, as in the [watch pane](#watch-a-project).

### Keys

| Key | Action |
|---|---|
| `↓` / `↑` | next / previous cell; one that is taller than the pane is scrolled through first |
| `j` / `k` | next / previous cell, always at once |
| `PgUp` `PgDn` | scroll |
| `g` / `G` | top / bottom |
| `r` | run the selected cell; further cells wait their turn. A mark turns beside the running cell, `*` is beside those that wait, and `✓` or `✗` shows how the last one ended until the next key |
| `i` | cancel your first `r` that has not begun; otherwise interrupt the running cell, also one that a command started |
| `e` | [edit](#edit-a-cell) the selected cell in your own editor |
| `b` | [add](#add-a-cell) a code cell below the selected cell, in your own editor |
| `enter` | toggle the selected cell between code and its explanation. Requests require approval and happen while `c` hides the code |
| `c` | show [explanations](#explanations) in place of all code; again to show the code. New cells follow, and `enter` still works on one cell |
| `z` | open a plot, diagram, long table or long text over the whole pane: the first one in view of the selected cell, else of any cell |
| `q` or `Ctrl+C` | quit; the kernel stays |

The page shows the first 20 rows of a table, and the first and last 10 lines of a text of more than
30. Tracebacks are always whole. Open a table or text to read all of it, also names that were cut
to fit the pane:

| Key in an opened table or text | Action |
|---|---|
| `↑` `↓` `PgUp` `PgDn`, `j` / `k` | scroll |
| `←` `→`, `h` / `l` | scroll sideways |
| `g` / `G` | top / bottom |
| `z`, `esc` or `q` | close |

Any key but `p` closes a zoomed plot. The status line says which one it is, such as `plot 2 of 3`, and
`zoshyt show FILE --selected` marks the same one for the agent. While its cell runs again, the
previous image stays open with the label `old plot` until a replacement appears. The zoom closes if
the run finishes without a matching plot. An opened table or text shows `old output` while it waits
for a replacement.

If `zoshyt run FILE --all` stops at a cell that fails, the results of later cells stay, and a line above
each one says so: `Earlier output · run stopped at cell 2`. `zoshyt show` prints the same line, and the
status line says `Earlier output` while such a result is open. The line goes when the cell runs again
or its code is edited.

To compare a plot with a later one, pin it:

| Key in a zoomed plot | Action |
|---|---|
| `p` | pin the plot, in place of the one pinned before |
| `space` | with a pin, flip between the pinned plot and the current one |

Then run the cell again, or close the plot and zoom another. The status line starts with `pinned` or
`current`. The pinned plot keeps its pixels until you pin another or quit the pane. It is only for
you: while it is shown, `zoshyt show FILE --selected` prints the current cell and marks no plot. This
works in the watch pane too, also when an image file is replaced.

### Mouse

The wheel scrolls and a click selects a cell. A click on a plot or a shortened table or text opens
it, and the next click closes it. The wheel also scrolls an opened table or text, sideways too. A
click on a code cell's number folds the cell.

### Edit a cell

Notebook and watch panes show `Paste ignored` when you paste into them. To paste code or text into a
cell, press `e` and paste in your editor.

`e` opens the selected code or text cell in your terminal editor, over the whole pane: `$VISUAL`, else
`$EDITOR`, else `nano` or `vi`. Save and close it to put the text into the notebook. That clears the
cell's old output, and `r` runs the new code. Close without a change, or with an error such as `:cq` in
vim, and the cell stays as it is.

Runs go on meanwhile, and so can the agent. If it changes or removes the same cell, its version stays.
Your text is then kept in a file, and the status line says where until the next key: in a folder
`/tmp/zoshyt-…`, which the system empties at times. The same happens if the text cannot be saved.

An editor with a window of its own must wait until you close the file, such as
`EDITOR="code --wait"`. Without `--wait` it returns at once, and nothing you write there is saved.

### Add a cell

`b` opens an empty Python file in the same editor. Write some code, save and close it: that puts a new
code cell directly below the selected one, and selects it. Nothing runs until you press `r`. Close the
file empty, or with only spaces and blank lines, and nothing is added.

The agent can go on meanwhile: the new cell goes below the same cell, wherever that is by then. If that
cell is gone, the editor ends with an error or the notebook cannot be saved, nothing is added. What you
wrote is then kept in a file, as with `e`. In a notebook without cell ids, nothing is added either if any
cell changed meanwhile.

The cells below get new numbers. An agent that [checks the id](#commands) of a cell gets an error
then, and does not change or run the wrong one.

### Explanations

An explanation says in a few plain sentences what a cell does. A cell without one shows its first
line. Explanations are saved in the `.ipynb`.
An AI writes them, and details such as counts can be wrong: check the code before you rely on one.

Press `c` to fold the code. When the pane first needs an explanation, it asks whether to send code
through the `claude` command to Anthropic or your configured provider. Press `y` to allow it or `n`
to decline. The answer applies until you close the pane. Saved explanations are available whenever
you fold a cell, including with `zoshyt open FILE --no-ai`, which disables requests and the prompt.

If you approve, Claude can explain new or changed cells automatically while their code stays folded.
Requests use Haiku through your logged-in `claude` command and include up to the first 8,000 characters
of a cell's source, including any secrets written there. Cell outputs stay local.

### Watch a project

`zoshyt watch` shows what your agent makes in a project, not only in a notebook: images, documents,
short notes and [test results](#test-results), newest at the bottom. Scrolling, selecting and `z` work
as in a notebook.

```sh
zoshyt watch
```

Images (PNG, JPEG, GIF, WebP, SVG), Markdown files and [diagrams](#diagrams) (`.mmd`, `.mermaid`)
appear by themselves when they are created or changed while the pane is open. These do not:

- files and folders that git ignores, and hidden ones
- files in submodules and in other repositories inside the project
- more than 10 files at once, such as after a branch switch: they make one line, `34 files changed`

`zoshyt post` shows any image, diagram or Markdown file, also one of these, or a note. It works with
the pane closed too. Files from outside the project are shown only if you posted them on this
computer.

```sh
zoshyt post build/plot.png
echo 'Trying a **smaller** step: the loss jumps.' | zoshyt post
```

A formula alone on a line, between `$$` or `$`, is drawn. Inside a sentence it becomes readable text
such as `x²`, or stays as it is written.

#### Diagrams

A `mermaid` code block in a note, a Markdown file or a notebook's text cell is drawn as a picture in
the colours of your terminal, and so is a `.mmd` or `.mermaid` file. A theme or colours that the
diagram sets itself are kept.

- These kinds of [Mermaid](https://mermaid.js.org) diagram are checked: flowchart, sequence, class,
  state, ER, Gantt and mind map. Others may work.
- `z` opens the text with its diagram over the whole pane. A small diagram fills it, and a long one
  scrolls.
- A broken diagram stays as code, with a line that says why. So does one that is too large, and any
  on a Linux system without a common font such as DejaVu Sans, Liberation Sans or Noto Sans. In a terminal without
  images all diagrams stay as code, and `z` opens the picture in your image viewer.

#### Test results

Put `zoshyt test` in front of a command, and its result becomes a card:

```sh
zoshyt test pytest -q
```

The command runs as usual, with the same output and exit code. The card says `✓ passed` if that code
is 0 and `✗ failed` if not, so it works for tests, linters and builds alike. After `Ctrl+C` it says
`interrupted`. The same command in the same folder has one card: the next run replaces it, at the
bottom. The pane need not be open.

- For pytest, cargo test, go test, vitest and jest, a failed run shows the names of up to 10 failed
  tests and up to 60 lines about the first failure. For anything else, it shows up to 60 lines:
  the start and the end of a longer output.
- For these five, the card also counts the tests, unless the output leaves a doubt. `go test` tells
  how many passed only with `-v`.
- `z` opens the whole output. Of one over 1 MB, only the start and the end are kept, and the card
  has no counts.

It takes one command, not a line for the shell. For `&&` or a pipe, use
`zoshyt test bash -c 'ruff check . && pytest -q'`.

Outputs are saved as they are, **with any passwords or keys that the command prints**. They stay on
this computer in `.zoshyt/`, out of git, and are deleted with their card. One takes up to about 1 MB
and all together up to 50 MB; beyond that the oldest are deleted, and their cards stay.
If git could see them, because `.zoshyt/.gitignore` was changed or git already tracks the feed,
`zoshyt test` saves neither the output nor a card, and prints a warning that says what to do.

#### What is kept

The last 200 cards are kept in `.zoshyt/` in the project. Git ignores that folder without a change
to your `.gitignore`. Nothing in it leaves your computer: watching uses no AI, its only use of the
network is to [look for a new version](#install), and links to images on the web stay links.

### Commands

Cells are numbered from 1. Cell source is read from stdin.

| Command | Action |
|---|---|
| `zoshyt add FILE [--run] [--about TEXT]` | append a code cell and print its number; `--run` also runs it, `--about` saves its explanation |
| `zoshyt add FILE --markdown` | append a text cell |
| `zoshyt edit FILE N [--about TEXT] [--if-id=ID]` | replace a cell's source and clear its output; `--about` explains the new code |
| `zoshyt run FILE N [--if-id=ID]` | run a cell, save its output and print the text |
| `zoshyt run FILE --all` | run every cell on a fresh kernel, up to the first failure |
| `zoshyt show FILE [N]` | print source and output; save plots as PNG files and print their paths |
| `zoshyt show FILE --selected` | the same for the cell selected in the open pane, the one with the bar; a plot that is zoomed there is printed as `[selected plot: PATH]` |
| `zoshyt show FILE … --with-id` | also print the id of each cell, such as `[3] code · id 1f0c2a9b` |
| `zoshyt stop FILE` | end the kernel |
| `zoshyt watch [FOLDER]` | show new images, diagrams, documents, notes and test results of a project; without FOLDER, of the current one |
| `zoshyt post [FILE…]` | show images, diagrams or Markdown files there; without FILE, a Markdown note from stdin |
| `zoshyt test COMMAND…` | run a command, such as tests, with the same output and exit code, and show its result there |
| `zoshyt show FOLDER --selected` | print the card selected in the watch pane: a note's text; the path of a file, as a JSON string if it has unprintable characters; or the result of a run, with its failures and the path of the whole output |

Numbers change when cells are added or removed above, but ids stay. With `--if-id=ID`, `edit` and `run`
do nothing and exit with status 1 if cell N does not have that id, and the error says which cell does.
In notebooks without cell ids (before nbformat 4.5), `--with-id` prints `no saved id` until zoshyt first
saves the file.

A styled table is printed as text. If it has more than 60 rows, only the first and last 30 are.

A cell that fails makes the command exit with status 1, an interrupted one with 130. `--selected`
exits with 1 if the notebook or folder is not open in a pane. With several panes of a notebook, the
one where you last selected, opened or closed something counts; with several watch panes, the one
where the selection moved last.

No plot is marked while the pane shows an `old plot`, or while the plots in the file are not yet
those in the pane. Nor is one in a terminal without images, where plots open in an image viewer.

`zoshyt test` exits with the code of the command, or like a shell with 127 if it is not found and 126
if it cannot be started, such as a script without a `#!` line; then there is no card. If the card
cannot be saved, it prints one warning and the code stays that of the command.

## Known limits

- JupyterLab does not know zoshyt's file lock. With the same notebook open in both, either can
  overwrite the other's changes.
- `Earlier output` only says that `run --all` did not get to the cell. It does not know whether the
  result would be different, and single runs or an interrupted `run --all` add no such line. The number
  is that of the failed cell at the time, also if cells move later. The warning is saved in the
  `.ipynb`, in the cell's metadata, so it travels with a shared notebook. It is ignored once the
  cell's id, code, execution count or output differs. If another program runs the cell with exactly
  the same result and keeps the metadata, the warning stays.
- The pane uses the mouse, so selecting text needs your terminal's bypass key. That is often
  `Shift`, but it depends on the terminal.
- Quitting the pane while a cell started with `r` is running leaves the cell running in the kernel.
  Its output after the last save (about once a second) is lost, and waiting cells are not run. Runs
  started with a command are not affected.
- `zoshyt test` started by hand in a terminal: some tools leave out their colours, because their
  output goes through zoshyt.
- What a command of `zoshyt test` leaves running in the background can print for one more second.
  Send the output of a server that is to stay to a file.
- The kernel lives until `zoshyt stop`, or until its code ends it.
- One run at a time: a cell started during another run waits, and the pane shows it as running.
- The status line shows only the start of an error. If a cell does not start at all,
  `zoshyt run FILE N` prints the full message.
- Editing a long cell above the part you are reading moves that part.
- In notebooks without cell ids (before nbformat 4.5), the selection and folds stay with the position
  when another program moves cells.
- `e` changes one cell in your editor and `b` adds a code cell. The pane cannot add text cells, or
  delete or move cells, and `zoshyt watch` has no editing.
- An editor that is suspended, as with `Ctrl+Z` in vim, comes back at once.
- No widgets, HTML or LaTeX output. Python kernels only.

## License

[MIT](https://github.com/turman17/zoshyt/blob/main/LICENSE)
