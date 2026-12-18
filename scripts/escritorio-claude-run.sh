#!/bin/bash
# Escritorio de Claude: un GNOME aparte (sin pantalla física) con su propio ratón y teclado.
# Lo arranca el servicio claude-desktop-control-escritorio.service. No toca el escritorio del usuario.
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [ -z "${CDC_INNER:-}" ]; then
  # Guardamos el escritorio real (para el visor) y entramos en un bus de sesión propio.
  export CDC_REAL_WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}" CDC_REAL_DISPLAY="${DISPLAY:-}"
  export CDC_REAL_DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-}"
  unset WAYLAND_DISPLAY DISPLAY
  export CDC_INNER=1
  # Bus de sesión propio con servicios aislados: nada de lo que se arranque dentro debe pisar los
  # sockets ni los datos de la sesión real (accesibilidad, llavero, portales, indexador, dconf...).
  RUN="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/claude-desktop-control-escritorio"
  mkdir -p -m 700 "$RUN" "$RUN/servicios" "$RUN/rt"
  rm -f "$RUN/servicios/"*.service
  # Accesibilidad: su propio bus, en una carpeta privada (no en /run/user/UID/at-spi/bus).
  cat > "$RUN/servicios/org.a11y.Bus.service" <<EOF
[D-BUS Service]
Name=org.a11y.Bus
Exec=/usr/bin/env XDG_RUNTIME_DIR=$RUN/rt /usr/libexec/at-spi-bus-launcher
EOF
  # Servicios que comparten datos o sockets con la sesión real: desactivados aquí dentro.
  for name in org.freedesktop.secrets org.gnome.keyring org.gnome.keyring.PrivatePrompter \
      org.gnome.keyring.SystemPrompter org.freedesktop.impl.portal.Secret org.freedesktop.portal.Desktop \
      org.freedesktop.portal.Documents org.freedesktop.portal.Tracker org.freedesktop.portal.IBus \
      org.freedesktop.impl.portal.PermissionStore org.freedesktop.impl.portal.desktop.gnome \
      org.freedesktop.impl.portal.desktop.gtk org.freedesktop.LocalSearch3 org.freedesktop.LocalSearch3.Control \
      org.freedesktop.LocalSearch3.Writeback org.freedesktop.Tracker3.Miner.Files \
      org.freedesktop.Tracker3.Miner.Files.Control org.freedesktop.Tracker3.Writeback \
      org.gnome.evolution.dataserver.Sources5 org.gnome.evolution.dataserver.Calendar8 \
      org.gnome.evolution.dataserver.AddressBook10 org.gnome.evolution.dataserver.UserPrompter0 \
      org.gnome.Shell.CalendarServer ca.desrt.dconf org.freedesktop.systemd1; do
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
WL=cdc-claude
export CDC_CLAUDE_DESKTOP=1
gnome-shell --headless --wayland --no-x11 --virtual-monitor "$SIZE" --wayland-display=$WL &
SHELL_PID=$!
trap 'kill $SHELL_PID 2>/dev/null' EXIT
if ! gdbus wait --session --timeout 60 local.ClaudeDesktopControl.Shell; then
  echo "el escritorio de Claude no arrancó (¿extensión desactivada?)" >&2
  exit 1
fi
# Las apps (también las que se abren por D-Bus) deben ir al escritorio de Claude, nunca al del usuario.
# Ojo: sin --systemd, para no cambiar el entorno de la sesión real.
dbus-update-activation-environment WAYLAND_DISPLAY=$WL GDK_BACKEND=wayland QT_QPA_PLATFORM=wayland DISPLAY=
export WAYLAND_DISPLAY=$WL GDK_BACKEND=wayland QT_QPA_PLATFORM=wayland
export CDC_DESKTOP=claude
export CDC_CONFIG_DIR="$HOME/.config/claude-desktop-control/escritorio"
export CDC_RUN_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/claude-desktop-control-escritorio"
mkdir -p -m 700 "$CDC_CONFIG_DIR"
python3 "$ROOT/daemon/cdcd.py"
