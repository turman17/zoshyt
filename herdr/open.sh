# The action of the Herdr plugin: opens `zoshyt watch` to the right of the focused pane, in its folder.
herdr=${HERDR_BIN_PATH:-herdr}

folder=$(
  printf '%s' "$HERDR_PLUGIN_CONTEXT_JSON" |
    sed -nE 's/.*"focused_pane_cwd":"(([^"\\]|\\.)*)".*/\1/p' |
    sed -E 's/\\(["\\/])/\1/g'
)
if [ ! -d "$folder" ]; then
  echo "zoshyt: the folder of the focused pane is not known" >&2
  exit 1
fi

# Not a pane of the plugin itself: Herdr 0.9.5 does not tell such a pane the size of its characters
# in pixels until it is resized, and without that zoshyt cannot show pictures.
pane=$(
  "$herdr" pane split "$HERDR_PANE_ID" --direction right --cwd "$folder" --no-focus |
    sed -nE 's/.*"pane_id":"([^"]*)".*/\1/p'
)
[ -n "$pane" ] || exit 1
"$herdr" pane rename "$pane" zoshyt
script=$(printf '%s' "$HERDR_PLUGIN_ROOT/herdr/watch.sh" | sed "s/'/'\\\\''/g")
"$herdr" pane run "$pane" "exec sh '$script'"
