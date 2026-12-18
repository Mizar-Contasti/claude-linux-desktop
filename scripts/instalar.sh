#!/usr/bin/env bash
# Instala Claude Linux Desktop para este usuario. No pide contraseña.
# Copia el programa a ~/.local/share/claude-linux-desktop (ruta fija, aunque el plugin se actualice),
# instala el servicio de usuario, la extensión de GNOME y el icono.
set -euo pipefail
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
ROOT="$HOME/.local/share/claude-linux-desktop"
UUID="claude-desktop-control@local"

echo "== Copiando el programa a $ROOT"
mkdir -p "$ROOT"
if [ "$SRC" != "$ROOT" ]; then
  for d in daemon extension scripts systemd icons dist; do
    rm -rf "${ROOT:?}/$d"
    cp -r "$SRC/$d" "$ROOT/$d"
  done
  find "$ROOT" -name "__pycache__" -prune -exec rm -rf {} + 2>/dev/null || true
fi
chmod +x "$ROOT"/scripts/*.sh

echo "== Servicio de usuario (systemd --user)"
mkdir -p "$HOME/.config/systemd/user"
sed "s|@ROOT@|$ROOT|g" "$ROOT/systemd/claude-desktop-control.service" > "$HOME/.config/systemd/user/claude-desktop-control.service"
sed "s|@ROOT@|$ROOT|g" "$ROOT/systemd/claude-desktop-control-escritorio.service" > "$HOME/.config/systemd/user/claude-desktop-control-escritorio.service"
mkdir -p "$HOME/.local/share/applications" "$HOME/.local/share/icons/hicolor/scalable/apps"
sed "s|@ROOT@|$ROOT|g" "$ROOT/systemd/local.ClaudeDesktopControl.App.desktop" > "$HOME/.local/share/applications/local.ClaudeDesktopControl.App.desktop"
cp "$ROOT/icons/local.ClaudeDesktopControl.App.svg" "$HOME/.local/share/icons/hicolor/scalable/apps/"
systemctl --user daemon-reload
systemctl --user enable claude-desktop-control.service >/dev/null
systemctl --user restart claude-desktop-control.service
systemctl --user --no-pager --lines=0 status claude-desktop-control.service | head -3

echo "== Extensión de GNOME Shell (interruptor de la barra superior)"
DEST="$HOME/.local/share/gnome-shell/extensions/$UUID"
mkdir -p "$DEST"
cp "$ROOT/extension/$UUID/"{extension.js,metadata.json,stylesheet.css} "$DEST/"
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
  echo "   Activa."
else
  echo "   Instalada. GNOME la cargará cuando cierres sesión y vuelvas a entrar."
fi

echo "== Permiso de ratón y teclado (/dev/uinput)"
if [ -e /etc/udev/rules.d/60-claude-desktop-control-uinput.rules ] && [ -w /dev/uinput ]; then
  echo "   Listo."
else
  echo "   FALTA (una vez, pide tu contraseña): bash $ROOT/scripts/permiso-uinput.sh"
fi

if [ -z "${CLAUDE_PLUGIN_ROOT:-}" ]; then
  echo
  echo "== Si no lo usas como plugin, regístralo en Claude Code:"
  echo "   claude mcp add --scope user desktop-control -- node \"$ROOT/dist/server.mjs\""
fi
