#!/usr/bin/env bash
# Da a tu usuario (solo mientras tiene la sesión activa en este equipo) permiso para crear
# teclado y ratón virtuales en /dev/uinput. Pide tu contraseña de sudo UNA vez.
# Nota: con este permiso, cualquier programa tuyo puede simular teclado y ratón.
set -euo pipefail
RULE=/etc/udev/rules.d/60-claude-desktop-control-uinput.rules
echo "Se va a crear $RULE y cargar el módulo uinput al arrancar."
echo 'KERNEL=="uinput", SUBSYSTEM=="misc", OPTIONS+="static_node=uinput", TAG+="uaccess"' | sudo tee "$RULE" >/dev/null
echo uinput | sudo tee /etc/modules-load.d/claude-desktop-control-uinput.conf >/dev/null
sudo modprobe uinput
sudo udevadm control --reload-rules
sudo udevadm trigger --sysname-match=uinput
sleep 1
if [ -w /dev/uinput ]; then echo "Listo: tienes acceso a /dev/uinput."; else echo "Algo falló: /dev/uinput sigue sin permiso."; fi
read -r -p "Pulsa Enter para cerrar." _ || true
