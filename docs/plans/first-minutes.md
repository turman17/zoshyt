# Plan: the first ten minutes   spec: docs/specs/first-minutes.md   branch: fix/first-minutes
## Approach
Four small changes, one after another by one builder, as all of them touch `viewer/app.py`. No new
dependency, no change to the notebook format. One commit for each task.
## Tasks
- [x] A1 (M) Swallow pastes: the key reader, terminal modes on enter, leave and around the editor  verify: test_app.py, test_e2e.py
- [x] A2 (S) Empty panes: a complete command, notebook and watch  verify: test_app.py, test_watch.py
- [x] A3 (S) Keep a zoomed plot while its cell runs again, like opened tables and texts  verify: test_app.py
- [x] A4 (M) Ask before the first code is sent  verify: test_app.py, test_e2e.py (a stand-in for `claude`)
- [x] A5 (S) README and AGENTS.md map where they are no longer true  needs: A1-A4
## Risks
- A paste may hold the end marker, control bytes or a mouse report: none may reach the shortcuts.
- A signal between enter and leave must still give the terminal back in its normal state.
