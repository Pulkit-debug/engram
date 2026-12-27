#!/bin/sh
# Start the installed engram. Desktop apps often have a short PATH, so look in the
# places uv and pipx install to as well.
PATH="$PATH:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin"
name="engram-$1"
if command -v "$name" >/dev/null 2>&1; then
  exec "$name"
fi
if [ "$1" = "hook" ]; then
  # Without this message a missing install would look like protection.
  input=$(cat)
  case "$input" in
    *destroy*|*delete*|*DELETE*|*uninstall*|*terminate*|*drop*|*DROP*|*TRUNCATE*|*"rm -"*)
      printf '%s\n' '{"systemMessage":"Engram is not installed, so this command was not checked. Install it with: uv tool install engram-devops"}' ;;
  esac
  exit 0
fi
echo "engram is not installed. Run: uv tool install engram-devops" >&2
exit 1
