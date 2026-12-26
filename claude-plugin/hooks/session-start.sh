# What this prints, Claude reads at the start of a session. It prints nothing in a project
# without a feed. It looks for the feed where zoshyt does: the folder `.zoshyt` here or above, up
# to the git root, and outside git not in the home folder.
command -v zoshyt >/dev/null || exit 0
start=$(pwd -P) || exit 0
home=$(cd "${HOME:-/}" 2>/dev/null && pwd -P)
folder=$start
until [ -d "$folder/.zoshyt" ]; do
  [ ! -e "$folder/.git" ] || exit 0
  folder=${folder%/*}
  [ -n "$folder" ] || exit 0
done
if [ "$folder" = "$home" ] && [ "$folder" != "$start" ] && [ ! -e "$folder/.git" ]; then exit 0; fi
cat <<'TEXT'
This project has a Zoshyt feed, which the user watches in a pane beside you. While you work:
- Put `zoshyt test` in front of commands that run tests, a linter or a build, such as
  `zoshyt test pytest -q`. It passes on the output and the exit code, and the user sees the result.
- Post a short note with `zoshyt post` (Markdown on stdin) when you try something and when you
  decide: what, why, and the result.
- When the user says "this image", "this card", "this note" or "this failure", run
  `zoshyt show --selected .` first.
The skill zoshyt:watch has the details, and zoshyt:notebook is for Jupyter notebooks.
TEXT
