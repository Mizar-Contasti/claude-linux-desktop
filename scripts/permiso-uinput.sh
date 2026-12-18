#!/usr/bin/env bash
# Gives your user (only while it has the active session on this machine) permission to create
# a virtual keyboard and mouse in /dev/uinput. Asks for your sudo password ONCE.
# Note: with this permission, any program you run can simulate keyboard and mouse input.
set -euo pipefail
RULE=/etc/udev/rules.d/60-claude-desktop-control-uinput.rules
echo "This will create $RULE and load the uinput module at boot."
echo 'KERNEL=="uinput", SUBSYSTEM=="misc", OPTIONS+="static_node=uinput", TAG+="uaccess"' | sudo tee "$RULE" >/dev/null
echo uinput | sudo tee /etc/modules-load.d/claude-desktop-control-uinput.conf >/dev/null
sudo modprobe uinput
sudo udevadm control --reload-rules
sudo udevadm trigger --sysname-match=uinput
sleep 1
if [ -w /dev/uinput ]; then echo "Done: you have access to /dev/uinput."; else echo "Something went wrong: /dev/uinput is still not accessible."; fi
read -r -p "Press Enter to close." _ || true
