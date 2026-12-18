---
name: install
description: Installs or repairs Claude Linux Desktop on this computer (GNOME on Wayland) so Claude can use the desktop. Use it when the user says "install Claude Linux Desktop", when the desktop-control tools report that the service is not running, or to check the installation.
---

# Install Claude Linux Desktop

Talk to the user in their own language, with very simple steps. You do everything you can; the user only
types their password (once) and logs back in.

## Rules

- Never type or ask for the user's password in chat. If something needs `sudo`, open it in a terminal tab
  (or give them the command) so they type it themselves.
- Do not install any system software beyond what this guide says without asking.
- There is no key to generate by hand: the service creates its own on startup, for this computer only.

## Steps

1. **Check the computer.** Run `echo $XDG_SESSION_TYPE; gnome-shell --version; python3 --version; node --version`.
   It needs GNOME 48–50 on Wayland, Python 3.10+ with PyGObject (`python3 -c "import gi"`), and Node 20+.
   If something is missing, explain what and how to install it (on Ubuntu: `sudo apt install python3-gi gir1.2-atspi-2.0 gir1.2-adw-1 nodejs`)
   and open it in a terminal for them so they can enter their password.
2. **Install.** Run `bash "${CLAUDE_PLUGIN_ROOT}/scripts/instalar.sh"`. It copies the program to
   `~/.local/share/claude-linux-desktop`, starts the user service, and enables the GNOME extension.
   It does not ask for a password.
3. **Mouse and keyboard permission (once, with password).** If the installer says the `/dev/uinput` permission
   is missing, open `bash ~/.local/share/claude-linux-desktop/scripts/permiso-uinput.sh` in a terminal tab
   and tell the user to type their password there. Wait until they tell you it finished.
4. **Log back in.** Tell them to log out and log back in, so GNOME loads the toggle in the top bar
   (mouse icon at the top right).
5. **Verify.** Call the desktop-control `status` tool: `uinput_access` must be `true`, and so must
   `extension` (after logging back in).
6. **Explain how to use it, in three sentences:** the toggle at the top right turns it on or off (so does the
   Pause key); its menu lets them choose whether Claude works on their desktop or on a separate one of its own;
   while Claude is acting, an orange border and a bar at the bottom are shown.

## Uninstall

`bash ~/.local/share/claude-linux-desktop/scripts/desinstalar.sh` (and, if they want, remove the uinput rule:
`sudo rm /etc/udev/rules.d/60-claude-desktop-control-uinput.rules /etc/modules-load.d/claude-desktop-control-uinput.conf`).
