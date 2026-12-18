#!/usr/bin/env bash
# Quita el servicio, la extensión y el registro del MCP. No borra el registro de acciones ni la configuración.
set -uo pipefail
UUID="claude-desktop-control@local"
systemctl --user disable --now claude-desktop-control.service 2>/dev/null
rm -f "$HOME/.config/systemd/user/claude-desktop-control.service"
rm -f "$HOME/.config/systemd/user/claude-desktop-control-escritorio.service" "$HOME/.local/share/applications/local.ClaudeDesktopControl.App.desktop" "$HOME/.local/share/icons/hicolor/scalable/apps/local.ClaudeDesktopControl.App.svg"
systemctl --user stop claude-desktop-control-escritorio.service 2>/dev/null
systemctl --user daemon-reload
gnome-extensions disable "$UUID" 2>/dev/null
rm -rf "$HOME/.local/share/gnome-shell/extensions/$UUID"
CLAUDE="$(ls -1d "$HOME"/.config/Claude/claude-code/*/*/claude 2>/dev/null | sort -V | tail -1)"
[ -n "$CLAUDE" ] && "$CLAUDE" mcp remove --scope user desktop-control 2>/dev/null
[ -n "$CLAUDE" ] && "$CLAUDE" mcp remove --scope user escritorio-claude 2>/dev/null
echo "Desinstalado. Para quitar también el permiso de uinput (necesita sudo):"
echo "  sudo rm /etc/udev/rules.d/60-claude-desktop-control-uinput.rules /etc/modules-load.d/claude-desktop-control-uinput.conf"
