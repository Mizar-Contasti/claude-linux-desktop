#!/bin/bash
# Claude's desktop: a separate GNOME (no physical display) with its own mouse and keyboard.
# One per Claude Code session: started by claude-desktop-control-escritorio@<key>.service.
# Does not touch the user's desktop.
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
KEY="$(printf '%s' "${1:-default}" | tr -cd 'a-zA-Z0-9_-' | cut -c1-32)"
KEY="${KEY:-default}"
if [ -z "${CDC_INNER:-}" ]; then
  # Save the real desktop (for the viewer) and enter a dedicated session bus.
  export CDC_REAL_WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}" CDC_REAL_DISPLAY="${DISPLAY:-}"
  export CDC_REAL_DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-}"
  unset WAYLAND_DISPLAY DISPLAY
  export CDC_INNER=1
  # Dedicated session bus with isolated services: nothing started inside may clobber the real
  # session's sockets or data (accessibility, keyring, portals, indexer, dconf...).
  RUN="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/claude-desktop-control-escritorio-$KEY"
  mkdir -p -m 700 "$RUN" "$RUN/servicios" "$RUN/rt"
  rm -f "$RUN/servicios/"*.service
  # Accessibility: its own bus, in a private folder (not /run/user/UID/at-spi/bus).
  cat > "$RUN/servicios/org.a11y.Bus.service" <<EOF
[D-BUS Service]
Name=org.a11y.Bus
Exec=/usr/bin/env XDG_RUNTIME_DIR=$RUN/rt /usr/libexec/at-spi-bus-launcher
EOF
  # Services that share data or sockets with the real session: disabled in here.
  for name in org.freedesktop.secrets org.gnome.keyring org.gnome.keyring.PrivatePrompter \
      org.gnome.keyring.SystemPrompter org.freedesktop.impl.portal.Secret org.freedesktop.portal.Desktop \
      org.freedesktop.portal.Documents org.freedesktop.portal.Tracker org.freedesktop.portal.IBus \
      org.freedesktop.impl.portal.PermissionStore org.freedesktop.impl.portal.desktop.gnome \
      org.freedesktop.impl.portal.desktop.gtk org.freedesktop.LocalSearch3 org.freedesktop.LocalSearch3.Control \
      org.freedesktop.LocalSearch3.Writeback org.freedesktop.Tracker3.Miner.Files \
      org.freedesktop.Tracker3.Miner.Files.Control org.freedesktop.Tracker3.Writeback \
      org.gnome.evolution.dataserver.Sources5 org.gnome.evolution.dataserver.Calendar8 \
      org.gnome.evolution.dataserver.AddressBook10 org.gnome.evolution.dataserver.UserPrompter0 \
      org.gnome.Shell.CalendarServer ca.desrt.dconf org.freedesktop.systemd1 \
      org.gnome.OnlineAccounts org.gnome.Identity; do
    printf '[D-BUS Service]\nName=%s\nExec=/bin/false\n' "$name" > "$RUN/servicios/$name.service"
  done
  cat > "$RUN/bus.conf" <<EOF
<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>session</type>
  <keep_umask/>
  <listen>unix:dir=$RUN</listen>
  <auth>EXTERNAL</auth>
  <servicedir>$RUN/servicios</servicedir>
  <standard_session_servicedirs />
  <policy context="default">
    <allow send_destination="*" eavesdrop="true"/>
    <allow eavesdrop="true"/>
    <allow own="*"/>
  </policy>
</busconfig>
EOF
  exec dbus-run-session --config-file="$RUN/bus.conf" -- "$0" "$@"
fi

SIZE="${CDC_SIZE:-1600x900}"
WL="cdc-claude-$KEY"
export CDC_CLAUDE_DESKTOP=1 CDC_INSTANCE="$KEY"
gnome-shell --headless --wayland --no-x11 --virtual-monitor "$SIZE" --wayland-display=$WL &
SHELL_PID=$!
trap 'kill $SHELL_PID 2>/dev/null' EXIT
if ! gdbus wait --session --timeout 60 local.ClaudeDesktopControl.Shell; then
  echo "Claude's desktop did not start (extension disabled?)" >&2
  exit 1
fi
# Apps (including those launched via D-Bus) must go to Claude's desktop, never the user's.
# Note: no --systemd, so the real session's environment is not changed.
dbus-update-activation-environment WAYLAND_DISPLAY=$WL GDK_BACKEND=wayland QT_QPA_PLATFORM=wayland DISPLAY=
export WAYLAND_DISPLAY=$WL GDK_BACKEND=wayland QT_QPA_PLATFORM=wayland
export CDC_DESKTOP=claude
export CDC_INSTANCE="$KEY"
export CDC_CONFIG_DIR="$HOME/.config/claude-desktop-control/escritorio/$KEY"
export CDC_STATE_DIR="$HOME/.local/state/claude-desktop-control/escritorio/$KEY"
export CDC_RUN_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/claude-desktop-control-escritorio-$KEY"
mkdir -p -m 700 "$CDC_CONFIG_DIR" "$CDC_STATE_DIR"
python3 "$ROOT/daemon/cdcd.py"
