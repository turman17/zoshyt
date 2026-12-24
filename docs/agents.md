# Agents and models
<!-- Written by /kickoff, read by the pipeline. Defaults below until kickoff runs. -->
kickoff: pending
mode: balanced          # quality | balanced | lean
autonomy: ask           # ask | commit | pr
max_parallel: 3
herdr: yes              # yes | no

| Tier | Provider · model · effort | Plan |
|---|---|---|
| top | claude · opus · medium (high for plan/review) | ? |
| mid | claude · sonnet · low | ? |
| cheap | claude · haiku | ? |
| cross-review | codex · (default model) · high | ? |

## Project
stack: ?
deploy: ?
external APIs: ?
