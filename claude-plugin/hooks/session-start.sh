# What this prints, Claude reads at the start of a session. It prints nothing in a project
# without a feed, which is the folder `.zoshyt` in the project or above it, up to the git root.
command -v zoshyt >/dev/null || exit 0
folder=${CLAUDE_PROJECT_DIR:-$PWD}
until [ -d "$folder/.zoshyt" ]; do
  if [ -e "$folder/.git" ] || [ "$folder" = / ] || [ "$folder" = . ]; then exit 0; fi
  folder=$(dirname "$folder")
done
cat <<'TEXT'
The user watches this project in a Zoshyt pane beside you. While you work:
- Put `zoshyt test` in front of every command that runs tests, a linter or a build, such as
  `zoshyt test pytest -q`. Its output and exit code stay the same, and the user sees the result.
- Post a short note with `zoshyt post` (Markdown on stdin) when you try something and when you
  decide: what, why, and the result.
- When the user says "this image", "this card", "this note" or "this failure", run
  `zoshyt show --selected .` first.
The skill zoshyt:watch has the details, and zoshyt:notebook is for Jupyter notebooks.
TEXT
