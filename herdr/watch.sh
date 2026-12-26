# The pane of the Herdr plugin. Herdr may have been started without the usual places in PATH.
PATH=$PATH:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/home/linuxbrew/.linuxbrew/bin
if command -v zoshyt >/dev/null; then
  exec zoshyt watch
fi
echo "zoshyt is not installed. How to install it:"
echo "https://github.com/turman17/zoshyt#install"
echo
echo "Press Enter to close."
read -r _
exit 1
