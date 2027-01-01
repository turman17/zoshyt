# Agents and models
kickoff: done
mode: balanced          # quality | balanced | lean
autonomy: commit         # ask | commit | pr
max_parallel: 3
herdr: yes              # yes | no

| Tier | Provider · model · effort | Plan |
|---|---|---|
| top | claude · opus · medium (high for plan/review) | subscription |
| mid | claude · sonnet · low | subscription |
| cheap | claude · haiku | subscription |
| cross-review | antigravity · Gemini 4 Hydrogen · high | subscription |

## Project
stack: Python, uv, Jupyter kernel and notebook libraries
deploy: none yet (local install)
external APIs: none
