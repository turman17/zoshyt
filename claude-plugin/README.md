# Zoshyt for Claude Code

[Zoshyt](https://zoshyt.dev) is a terminal pane that sits beside your coding agent and shows what it
makes: plots, diagrams, formulas, notes, test results and live Jupyter notebooks. This plugin teaches
Claude to use it, so you do not have to paste instructions into every project.

## Install

1. Install [Zoshyt](https://github.com/turman17/zoshyt#install), for macOS or Linux.
2. Install the plugin:

   ```sh
   claude plugin marketplace add turman17/zoshyt
   claude plugin install zoshyt@zoshyt
   ```

## Use

Open a pane beside Claude with `zoshyt watch`, and type `/zoshyt:watch` the first time in a project.
Claude then posts a first note, and from that card on it knows about the pane at the start of every
session in this project. To stop that, delete the folder `.zoshyt`. For a notebook, open it with `zoshyt open notes.ipynb` and type `/zoshyt:notebook`.

## What it contains

- Two skills, `watch` and `notebook`: text that explains the commands of Zoshyt to Claude.
- One hook that runs when a session starts. It looks for the folder `.zoshyt` in your project, and
  prints a few lines for Claude if there is one, whether or not a pane is open. It writes nothing and uses no network.
