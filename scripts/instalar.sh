#!/usr/bin/env bash
# Installs Claude Linux Desktop for this user. Does not ask for a password.
# Copies the program to ~/.local/share/claude-linux-desktop (fixed path, even when the plugin updates),
# installs the user service, the GNOME extension and the icon.
set -euo pipefail
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
ROOT="$HOME/.local/share/claude-linux-desktop"
UUID="claude-desktop-control@local"

echo "== Copying the program to $ROOT"
mkdir -p "$ROOT"
if [ "$SRC" != "$ROOT" ]; then
  for d in daemon extension scripts systemd icons; do
    rm -rf "${ROOT:?}/$d"
    cp -r "$SRC/$d" "$ROOT/$d"
  done
  find "$ROOT" -name "__pycache__" -prune -exec rm -rf {} + 2>/dev/null || true
fi
chmod +x "$ROOT"/scripts/*.sh

echo "== User service (systemd --user)"
mkdir -p "$HOME/.config/systemd/user"
sed "s|@ROOT@|$ROOT|g" "$ROOT/systemd/claude-desktop-control.service" > "$HOME/.config/systemd/user/claude-desktop-control.service"
# Claude's own desktop: one per Claude Code session (template unit). Replaces the old single unit.
systemctl --user stop claude-desktop-control-escritorio.service 2>/dev/null || true
rm -f "$HOME/.config/systemd/user/claude-desktop-control-escritorio.service"
sed "s|@ROOT@|$ROOT|g" "$ROOT/systemd/claude-desktop-control-escritorio@.service" > "$HOME/.config/systemd/user/claude-desktop-control-escritorio@.service"
mkdir -p "$HOME/.local/share/applications" "$HOME/.local/share/icons/hicolor/scalable/apps"
sed "s|@ROOT@|$ROOT|g" "$ROOT/systemd/local.ClaudeDesktopControl.App.desktop" > "$HOME/.local/share/applications/local.ClaudeDesktopControl.App.desktop"
cp "$ROOT/icons/local.ClaudeDesktopControl.App.svg" "$HOME/.local/share/icons/hicolor/scalable/apps/"
systemctl --user daemon-reload
systemctl --user enable claude-desktop-control.service >/dev/null
systemctl --user restart claude-desktop-control.service
systemctl --user --no-pager --lines=0 status claude-desktop-control.service | head -3

echo "== GNOME Shell extension (top bar toggle)"
DEST="$HOME/.local/share/gnome-shell/extensions/$UUID"
mkdir -p "$DEST"
cp "$ROOT/extension/$UUID/"{extension.js,metadata.json,stylesheet.css,stylesheet-dark.css,stylesheet-light.css} "$DEST/"
python3 - "$UUID" <<'PY'
import ast, subprocess, sys
uuid = sys.argv[1]
cur = subprocess.run(["gsettings", "get", "org.gnome.shell", "enabled-extensions"], capture_output=True, text=True).stdout
lst = ast.literal_eval(cur.replace("@as ", "")) if cur.strip() else []
if uuid not in lst:
    lst.append(uuid)
    subprocess.run(["gsettings", "set", "org.gnome.shell", "enabled-extensions", str(lst)], check=True)
PY
if gnome-extensions info "$UUID" 2>/dev/null | grep -qi "state: active"; then
  echo "   Active."
else
  echo "   Installed. GNOME will load it after you log out and back in."
fi

echo "== Mouse and keyboard permission (/dev/uinput)"
if [ -e /etc/udev/rules.d/60-claude-desktop-control-uinput.rules ] && [ -w /dev/uinput ]; then
  echo "   Done."
else
  echo "   MISSING (once, asks for your password): bash $ROOT/scripts/permiso-uinput.sh"
fi

if [ -z "${CLAUDE_PLUGIN_ROOT:-}" ]; then
  echo
  echo "== MCP server dependencies"
  (cd "$SRC" && npm install --omit=dev --no-audit --no-fund --silent)
  echo "== If you don't use it as a plugin, register it in Claude Code:"
  echo "   claude mcp add --scope user desktop-control -- node \"$SRC/server/index.js\""
fi
