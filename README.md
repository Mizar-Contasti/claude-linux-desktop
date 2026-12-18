# Claude Linux Desktop

**English** · [Español](README.es.md)

Let **Claude Code** use your Linux desktop (GNOME on Wayland): see the screen, move the mouse, click, type, open apps and read windows through the accessibility tree. You turn it on and off with a switch in the top bar.

> **Unofficial project.** Not made or endorsed by Anthropic. "Claude" is a trademark of Anthropic.

Everything runs on your machine only. No network port is opened. Each install creates its own local secret; there is nothing to generate by hand.

## Install (with Claude)

In Claude Code:

```
/plugin marketplace add Mizar-Contasti/claude-linux-desktop
/plugin install linux-desktop@linux-desktop
```

Then tell Claude: **"install Claude Linux Desktop"**. Claude does the rest; you only:

1. type your password once (in a terminal, never in the chat) to allow the virtual mouse and keyboard;
2. log out and back in.

Requirements: GNOME 48–50 on Wayland, Python 3.10+ with PyGObject, GTK 4 and libadwaita 1.6+, Node 20+. Tested on Ubuntu 26.04 (GNOME 50).

## Using it

- **Switch** in the top right (mouse icon): on or off. The **Pause** key (or **Ctrl+Alt+P**) also turns it off.
- In its menu you choose **where Claude works**: on your desktop, or on **its own desktop**, a separate session with its own mouse and keyboard, so you keep working ("Watch its desktop" opens a live view). **Each Claude Code session gets its own desktop**, so several sessions can work at once without touching each other; the app lists the connected sessions (by the title you see in Claude), what each one is doing, and lets you pause just one. In the enlarged view you can **click and type on Claude's desktop yourself** (to sign in, type a password or approve something it can't); while you do, Claude's own clicks wait.
- While Claude acts you see an orange border, a bar at the bottom, and hear a short sound.

## What it installs and runs

Full disclosure of everything the plugin does on your machine:

- **MCP server** (`server/index.js`, Node): started by Claude Code over stdio; talks only to the local daemon's Unix socket. No network access.
- **User service** `claude-desktop-control.service` (Python, `~/.local/share/claude-linux-desktop`): the daemon. Optional template unit `claude-desktop-control-escritorio@<session>.service` runs a headless GNOME Shell for each session's own desktop, only when you pick that mode; it starts on the session's first action and stops 2 minutes after the session closes.
- **GNOME Shell extension** `claude-desktop-control@local`: top-bar switch, overlay, silent screenshots, window list.
- **udev rule** `/etc/udev/rules.d/60-claude-desktop-control-uinput.rules` and `/etc/modules-load.d/claude-desktop-control-uinput.conf` (created only by `permiso-uinput.sh`, with your sudo password): lets your logged-in user create virtual input devices.
- **Optional root helper** `daemon/rootd.py`: started through pkexec only when Claude calls `sudo_start` and you approve GNOME's password dialog; ends with sudo mode.
- **Files**: config and token in `~/.config/claude-desktop-control/`, screenshots and action log in `~/.local/state/claude-desktop-control/`. Nothing is sent anywhere except the screenshots and text Claude Code itself receives as tool results.

## How it works

| Part | What it does |
|---|---|
| `daemon/cdcd.py` (user service `claude-desktop-control`) | Does the work. Listens only on a Unix socket (`$XDG_RUNTIME_DIR/claude-desktop-control/cdcd.sock`, folder mode 0700), checks the peer is your user and requires the token in `~/.config/claude-desktop-control/config.json` (0600). |
| `daemon/uinput.py` | Creates a virtual keyboard and an absolute pointer on `/dev/uinput`, so every coordinate lands on its exact pixel across monitors. |
| `daemon/keys.py` | Maps text to keys for your keyboard layout (libxkbcommon). Characters missing from the layout are typed with Ctrl+Shift+U. |
| `daemon/screen.py` | Screenshots. With the extension they are **silent** (no flash or sound, without the orange border); without it, GNOME's Screenshot portal is used. Keeps at most the last 10, none older than an hour. |
| `daemon/a11y.py` | Reads the accessibility tree and runs element actions. Never reads or writes password fields. |
| `extension/claude-desktop-control@local` | GNOME Shell extension: top-bar switch and menu, orange border and bottom bar while Claude acts, silent screenshots, window list with positions, and warnings about password and permission dialogs. |
| `daemon/panel.py` | GTK 4 + libadwaita window: the same switch, where Claude works, and a live view of its own desktop. |
| `server/index.js` | The MCP server (stdio) Claude Code talks to. It only forwards requests to the daemon. |

### Why uinput and not the RemoteDesktop portal

The portal needs no sudo, but asks for approval in a dialog and ties the pointer to one video stream per monitor. uinput needs a one-time udev rule and gives an exact pointer across the whole desktop with no dialogs. The trade-off: any program of your user can simulate input. The visible switch and the action log compensate for that.

## Claude's own desktop

- Apps opened there are separate instances, but they use **your same files and settings**: if Claude saves something, it lands in your home folder. A Firefox you already have open may refuse to open the same profile.
- It is isolated from your session: its own session bus and accessibility bus; the keyring, portals, indexer and dconf don't start inside it.
- The main switch (and the Pause key) also pauses it. Sudo mode is not available there.
- Text with characters outside the keyboard layout is pasted from that desktop's own clipboard, not yours.

## Manual install (without the plugin)

```bash
git clone https://github.com/Mizar-Contasti/claude-linux-desktop.git
cd claude-linux-desktop
bash scripts/instalar.sh                 # no password needed
bash ~/.local/share/claude-linux-desktop/scripts/permiso-uinput.sh   # once, asks for your password
claude mcp add --scope user desktop-control -- node "$PWD/server/index.js"
```

Then log out and back in. To remove everything: `bash ~/.local/share/claude-linux-desktop/scripts/desinstalar.sh`.

## Safety

- **Off switch.** In the top bar, in the **control bar** at the bottom while Claude acts, or with the **Pause** key / **Ctrl+Alt+P**. Pausing releases any held key or button and stops typing midway.
- **While off, Claude waits.** Commands don't fail; they wait until you turn it back on. A pending mouse, keyboard or sudo action is then **not** run: Claude is told to take a fresh screenshot, because the screen may have changed.
- **Only you can turn it back on.** Claude can pause, but resuming is only accepted from GNOME Shell or the fallback window.
- **Activity indicator.** Orange border, the label "Claude is using your computer" and a red icon while Claude acts; they disappear 2.5 s after the last action or when you pause.
- **Screens.** In the menu you choose whether Claude uses both screens or only one. With one: screenshots only of it, clicks outside it are refused, only its windows are listed, and Claude won't type if the focused window is on the other screen. (Accessibility-tree reads are not limited yet.)
- **Control bar.** Claude can't click it or press the pause keys: the daemon refuses.
- **Small Claude window.** While acting, the Claude app window shrinks to the bottom-right corner and comes back 15 s after the last action or when you pause.
- **Sudo mode.** With `sudo_start`, GNOME shows its admin password dialog (pkexec) and **you** type the password. Claude can then run commands as root with `sudo_run` until the Claude app closes, the service stops or you press "End sudo mode". Every command is logged to `/var/log/claude-desktop-control-root.log`. It is a very broad permission: end it when not needed.
- **Log.** Every command is written to `~/.local/state/claude-desktop-control/acciones.log` with time, client, arguments and result.
- **Passwords.** Fields with the *password text* role are never read or written. The daemon also refuses to type or click when the focus is on a password field, when a terminal shows a password prompt, or when a polkit, keyring, permission-portal or GNOME Shell modal dialog is open. Those are always approved by you.
- **Important limit.** The switch controls the MCP tools. A Claude with unrestricted terminal access could bypass it (e.g. by editing the config or restarting the service). For sensitive work, don't grant Bash without confirmation.

## MCP tools

| Tool | Use |
|---|---|
| `status` | State: paused, monitors, extension, uinput access, where Claude works. |
| `screenshot` | One monitor, all (`"all"`) or a region. Defaults to the monitor under the pointer. |
| `mouse_move`, `click`, `drag`, `scroll` | Coordinates in pixels of the **last screenshot**, or real screen pixels with `space: "screen"`. |
| `type_text`, `press_key` | Type text or press shortcuts: `ctrl+s`, `alt+f4`, `super`… |
| `windows_list`, `window_focus` | List windows and focus one. |
| `apps_search`, `app_launch` | Find applications (.desktop) and open them, optionally with files. |
| `a11y_tree`, `a11y_find`, `a11y_action`, `a11y_focus`, `a11y_click`, `a11y_get_text`, `a11y_set_text` | Work with the accessibility tree; each element has a `ref_N`. |
| `screenshot_series` | "Comic strip": several screenshots in a row, as a numbered grid or as the first frame plus crops of what changed. |
| `sudo_start`, `sudo_run`, `sudo_stop` | Sudo mode (see Safety). |
| `wait`, `action_log` | Wait a few seconds, or show the latest log entries. |

## Development

```bash
npm install
npm run test:e2e   # moves the real mouse and types: don't touch anything for ~30 s
```

To test the extension without logging out, use Claude's own desktop (`systemctl --user start claude-desktop-control-escritorio@test.service`). **Don't start `gnome-shell --headless` under a plain `dbus-run-session`**: it starts its own accessibility bus at `/run/user/UID/at-spi/bus`, replaces your session's one and deletes it on exit. `scripts/escritorio-claude-run.sh` avoids that with its own D-Bus config.

## Known issues

- **Launched apps don't get focus.** GNOME doesn't focus apps opened by a background service and shows "… is ready" instead. After `app_launch`, use `window_focus` or click the window.
- **Without the extension there is less information.** `windows_list` has no positions and `a11y_click` doesn't work.
- **Some apps don't expose an accessibility tree** (Electron/Chromium without accessibility enabled). Password fields can't be detected there either, so don't type sensitive data in them.

## License

MIT
