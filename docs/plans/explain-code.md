# Plan: Explain code   spec: docs/specs/explain-code.md   branch: feat/explain-code

## Approach
- An explanation lives in the cell's metadata: `{"zoshyt": {"about": text, "source": sha256 of the code}}`. It counts only while the fingerprint matches, so changed code needs no clean-up step. Saving takes the notebook lock and skips cells that changed or went away in the meantime.
- A new module `explain.py` is the only one that knows `claude`. It takes cells and returns explanations or a short reason why not. It runs `claude -p --model haiku` without tools, MCP servers, settings, skills or a saved session, in an empty temporary folder. Code goes in on stdin as JSON, and JSON comes back.
- The pane asks for explanations only while `c` hides the code, in one background thread, a batch at a time. Results arrive through the file, as cell outputs already do, so `View` still never waits. Folding one cell with `enter` shows a saved explanation, and asks for one only while `c` hides the code.
- Rejected: the Anthropic SDK (a new dependency and an API key), a separate cache file (explanations would not travel with the notebook), and one request per cell (slow for 35 cells).

## Tasks
- [x] A1 (M) `store.about` and `store.set_abouts`; `explain.py`: batches with a size limit, time limit, checking and cleaning the answer, reasons for failure; measured once with the real command  owns: `src/zoshyt/store.py`, `src/zoshyt/explain.py`, `tests/test_store.py`, `tests/test_explain.py`  verify: `uv run pytest tests/test_store.py tests/test_explain.py`
- [x] B1 (S) `add --about`, `edit --about`, and the explanation in `show`  group: B  needs: A1  owns: `src/zoshyt/cli.py`, `src/zoshyt/commands.py`, `tests/test_cli.py`, `tests/test_commands.py`  verify: `uv run pytest tests/test_cli.py tests/test_commands.py`
- [x] C1 (S) A folded cell shows its explanation, wrapped and in its own style, else its first line  group: C  needs: A1  owns: `src/zoshyt/viewer/render.py`, `tests/test_render.py`  verify: `uv run pytest tests/test_render.py`
- [x] C2 (M) The pane asks in the background while code is hidden: status line, changed cells, failure and retry on `c`, quitting during a request  needs: C1  owns: `src/zoshyt/viewer/app.py`, `tests/test_app.py`  verify: `uv run pytest tests/test_app.py`
- [x] D1 (S) `open --no-ai`; end-to-end test with a stand-in `claude`; README (keys, what is sent and where, snippet with `--about`); AGENTS.md map  needs: B1, C2  owns: `src/zoshyt/cli.py`, `src/zoshyt/viewer/app.py`, `tests/test_cli.py`, `tests/test_e2e.py`, `README.md`, `AGENTS.md`  verify: `scripts/verify.sh`
- [x] E1 (M) Cross-review by Codex, fixes, and a check by eye in Herdr on a copy of a real notebook  needs: D1  verify: `scripts/verify.sh`

## Risks
- Code can hold instructions or secrets. Without tools the model can only return text, which is checked and cleaned; the README says that code is sent as it is, secrets included.
- An agent may edit a cell while its explanation is being written: the fingerprint is checked again under the lock (A1).
- Explanations change row counts when they arrive; the view must keep its place (C2).
- Quitting must end a running `claude` process and not wait for it (C2).
- `claude` may be missing, logged out or out of quota: the pane keeps first lines and says why (A1, C2).
