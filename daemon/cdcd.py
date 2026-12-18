#!/usr/bin/env python3
"""Claude Linux Desktop (claude-desktop-control): local daemon that gives Claude Code "computer use" on GNOME Wayland.

- Listens ONLY on a Unix socket ($XDG_RUNTIME_DIR/claude-desktop-control/cdcd.sock, folder 0700),
  checks that the peer is the same user (SO_PEERCRED) and requires the token from
  ~/.config/claude-desktop-control/config.json (0600). It opens no network port.
- Publishes its state on the session bus (local.ClaudeDesktopControl) for the pause switch:
  the GNOME Shell extension (top bar) or, if that is not active, a small window of its own.
- Logs every action to ~/.local/state/claude-desktop-control/acciones.log.
"""
import hmac
import json
import os
import re
import secrets
import signal
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time
import traceback
import warnings

warnings.filterwarnings("ignore", category=DeprecationWarning)

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import gi  # noqa: E402

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

import glob  # noqa: E402

import a11y as a11y_mod  # noqa: E402
import apps  # noqa: E402
import keys  # noqa: E402
import screen  # noqa: E402
import series  # noqa: E402

VERSION = "0.2.0"
HOME = os.path.expanduser("~")
CONFIG_DIR = os.environ.get("CDC_CONFIG_DIR", os.path.join(HOME, ".config", "claude-desktop-control"))
STATE_DIR = os.environ.get("CDC_STATE_DIR", os.path.join(HOME, ".local", "state", "claude-desktop-control"))
RUN_DIR = os.environ.get("CDC_RUN_DIR") or os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"),
                                                      "claude-desktop-control")
SOCK_PATH = os.path.join(RUN_DIR, "cdcd.sock")
# "Claude's own desktop": this daemon runs inside a separate gnome-shell (the user's is left untouched).
CLAUDE_DESKTOP = os.environ.get("CDC_DESKTOP") == "claude"
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")
LOG_FILE = os.path.join(STATE_DIR, "acciones-escritorio-claude.log" if CLAUDE_DESKTOP else "acciones.log")
SHOTS_DIR = os.path.join(STATE_DIR, "capturas")

BUS_NAME = "local.ClaudeDesktopControl"
OBJ_PATH = "/local/ClaudeDesktopControl"
SHELL_NAME = "local.ClaudeDesktopControl.Shell"
SHELL_PATH = "/local/ClaudeDesktopControl/Shell"
SHELL_IFACE = "local.ClaudeDesktopControl.Shell"

IFACE_XML = """
<node>
  <interface name="local.ClaudeDesktopControl">
    <method name="SetPaused"><arg type="b" name="paused" direction="in"/></method>
    <method name="TogglePaused"/>
    <property name="Paused" type="b" access="read"/>
    <property name="Acting" type="b" access="read"/>
    <property name="Status" type="s" access="read"/>
    <method name="StopRoot"/>
    <method name="SetScreens"><arg type="s" name="connector" direction="in"/></method>
    <method name="SetWhere"><arg type="s" name="where" direction="in"/></method>
    <property name="Where" type="s" access="read"/>
    <method name="GetMonitors"><arg type="s" name="json" direction="out"/></method>
    <property name="Screens" type="s" access="read"/>
    <property name="LogPath" type="s" access="read"/>
    <property name="RootActive" type="b" access="read"/>
    <property name="Sessions" type="s" access="read"/>
    <method name="SetSessionPaused"><arg type="s" name="key" direction="in"/><arg type="b" name="paused" direction="in"/></method>
  </interface>
</node>"""

# Apps and windows where Claude never types or clicks (system permission and password prompts).
SENSITIVE_WM = {"xdg-desktop-portal-gnome", "xdg-desktop-portal-gtk", "gcr-prompter", "org.gnome.seahorse.application",
                "polkit-gnome-authentication-agent-1", "pinentry", "pinentry-gnome3", "zenity"}
PASSWORD_PROMPT = re.compile(r"(\[sudo\]|password|contraseña|passphrase|frase de paso|clave|pin)\b[^\n]*:\s*$",
                             re.IGNORECASE)
IMMEDIATE = {"status", "pause", "log"}
INPUT_CMDS = {"move", "click", "drag", "scroll", "type", "key", "a11y_action", "a11y_set_text", "a11y_click",
              "a11y_focus", "launch", "focus_window"}


# What each command looks like in the app's list of sessions.
ACTIVITY = {"screenshot": "Looking at the screen", "series": "Watching the screen", "click": "Clicking",
            "move": "Moving the mouse", "drag": "Dragging", "scroll": "Scrolling", "type": "Typing",
            "key": "Pressing keys", "launch": "Opening an app", "focus_window": "Switching windows",
            "windows": "Looking at windows", "apps": "Looking for apps", "wait": "Waiting",
            "sudo_run": "Running a sudo command", "sudo_start": "Asking for sudo", "sudo_stop": "Ending sudo",
            "a11y_tree": "Reading an app", "a11y_find": "Reading an app", "a11y_get_text": "Reading an app",
            "a11y_action": "Clicking", "a11y_click": "Clicking", "a11y_set_text": "Typing", "a11y_focus": "Focusing"}


class PausedMidway(RuntimeError):
    """The user paused in the middle of an action."""


RESUMED_MSG = ("Resumed after the user paused: the screen may have changed in the meantime. "
               "This action was NOT executed. Take a new screenshot and decide again what to do.")


def log(msg):
    sys.stderr.write(f"[cdcd] {msg}\n")
    sys.stderr.flush()


class Daemon:
    def __init__(self):
        os.makedirs(CONFIG_DIR, mode=0o700, exist_ok=True)
        os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
        os.makedirs(RUN_DIR, mode=0o700, exist_ok=True)
        os.chmod(RUN_DIR, 0o700)
        self.cfg = self._load_config()
        self.paused = threading.Event()
        self.resumed = threading.Event()
        self.root = None
        self.root_lock = threading.Lock()
        self.root_io_lock = threading.Lock()
        self.root_next_id = 1
        self.mcp_clients = 0
        if self.cfg.get("paused"):
            self.paused.set()
        self.acting = False
        self.status_text = "Idle"
        self.acting_until = 0.0
        self.kbd = None
        self.ptr = None
        self.uinput_error = None
        self.pointer_pos = None
        self.a11y = a11y_mod.A11y()
        self.extension_present = False
        self.panel = None
        self.bus = None
        self.dbus_ctx = GLib.MainContext.new()
        self.main_loop = GLib.MainLoop()
        self.log_lock = threading.Lock()
        # Claude Code sessions connected through the MCP server (key -> info). Each one gets
        # its own "Claude's desktop" when the user picks that mode.
        self.sessions = {}
        self.sess_lock = threading.Lock()
        self.session_paused = set()
        self._sessions_json = "[]"
        self._reap_t = 0.0

    # ------------------------------------------------------------ configuration and logging

    def _load_config(self):
        cfg = {}
        if os.path.exists(CONFIG_FILE):
            with open(CONFIG_FILE) as f:
                cfg = json.load(f)
        if not cfg.get("token"):
            cfg["token"] = secrets.token_urlsafe(24)
            self._write_config(cfg)
        os.chmod(CONFIG_FILE, 0o600)
        return cfg

    @staticmethod
    def _write_config(cfg):
        tmp = CONFIG_FILE + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(cfg, f, indent=2)
            f.write("\n")
        os.replace(tmp, CONFIG_FILE)

    def audit(self, entry):
        entry = {"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **entry}
        line = json.dumps(entry, ensure_ascii=False)
        with self.log_lock:
            fd = os.open(LOG_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a") as f:
                f.write(line + "\n")

    # ------------------------------------------------------------ D-Bus (own thread)

    def _dbus_thread(self):
        self.dbus_ctx.push_thread_default()
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        node = Gio.DBusNodeInfo.new_for_xml(IFACE_XML)
        self.bus.register_object(OBJ_PATH, node.interfaces[0], self._on_method, self._on_get_property, None)
        Gio.bus_own_name_on_connection(self.bus, BUS_NAME, Gio.BusNameOwnerFlags.NONE, None,
                                       lambda *_: log(f"could not register {BUS_NAME} on D-Bus (another daemon?)"))
        Gio.bus_watch_name_on_connection(self.bus, SHELL_NAME, Gio.BusNameWatcherFlags.NONE,
                                         self._on_shell_appeared, self._on_shell_vanished)
        src = GLib.timeout_source_new(250)
        src.set_callback(self._tick)
        src.attach(self.dbus_ctx)
        loop = GLib.MainLoop.new(self.dbus_ctx, False)
        loop.run()

    def _sender_allowed_to_resume(self, sender):
        """Resume only from the visible UI: gnome-shell (extension) or our small window."""
        try:
            pid = self.bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                                     "GetConnectionUnixProcessID", GLib.Variant("(s)", (sender,)),
                                     GLib.VariantType("(u)"), 0, 2000, None).unpack()[0]
            with open(f"/proc/{pid}/comm") as f:
                comm = f.read().strip()
            if comm == "gnome-shell":
                return True
            return self.pid_is_control_app(pid)
        except Exception:
            return False

    def pid_is_control_app(self, pid):
        """The Claude Linux Desktop app (panel.py), even if the user opened it from the menu."""
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                argv = f.read().split(b"\0")
            script = argv[1].decode() if len(argv) > 1 else ""
            if script and not os.path.isabs(script):
                script = os.path.join(os.readlink(f"/proc/{pid}/cwd"), script)
            if script and os.path.realpath(script) == os.path.join(HERE, "panel.py"):
                return True
            return self.panel is not None and self.panel.poll() is None and pid == self.panel.pid
        except Exception:
            return False

    # ------------------------------------------------------------ the user's hands on Claude's desktop

    def cmd_user_input(self, events):
        """Mouse and keyboard from the user, through the app's big viewer. Not Claude: no pause,
        no password guard (the user may type theirs) and never logged key by key."""
        if not CLAUDE_DESKTOP:
            raise PermissionError("only Claude's own desktop takes the user's input from the viewer")
        import shellinput
        if any(ev.get("t") != "move" for ev in events):
            self.user_until = time.time() + 2.0
        for ev in events[:200]:
            t = ev.get("t")
            if t == "move":
                shellinput._call("Motion", "(dd)", float(ev["x"]), float(ev["y"]))
            elif t == "button" and ev.get("b") in shellinput.BUTTONS:
                shellinput._call("Button", "(ub)", shellinput.BUTTONS[ev["b"]], bool(ev["down"]))
            elif t == "scroll":
                shellinput._call("Scroll", "(ii)", int(ev.get("dx", 0)), int(ev.get("dy", 0)))
            elif t == "key" and 0 < int(ev["code"]) < 768:
                shellinput._call("Key", "(ub)", int(ev["code"]), bool(ev["down"]))
        if not getattr(self, "_user_logged", 0) or time.time() - self._user_logged > 60:
            self._user_logged = time.time()
            self.audit({"evento": "the user is using Claude's desktop from the viewer"})
        return {"ok": True}

    def wait_user_hands_off(self):
        """Claude waits while the user is clicking or typing on this desktop."""
        t0 = time.time()
        while time.time() < getattr(self, "user_until", 0):
            time.sleep(0.2)
        return round(time.time() - t0, 1)

    def _on_method(self, conn, sender, path, iface, method, params, invocation):
        try:
            if method == "StopRoot":
                # Anyone may ask to close sudo mode: it only removes permissions.
                threading.Thread(target=self.root_stop, args=("switch",), daemon=True).start()
                invocation.return_value(None)
                return
            if method == "GetMonitors":
                invocation.return_value(GLib.Variant("(s)", (json.dumps(screen.monitors()),)))
                return
            if method == "SetWhere":
                if not self._sender_allowed_to_resume(sender):
                    invocation.return_dbus_error("local.ClaudeDesktopControl.Error.NotAllowed",
                                                 "Only the app or the top bar can choose where Claude works")
                    return
                threading.Thread(target=self.set_where, args=(params.unpack()[0],), daemon=True).start()
                invocation.return_value(None)
                return
            if method == "SetSessionPaused":
                key, want = params.unpack()
                if not want and not self._sender_allowed_to_resume(sender):
                    invocation.return_dbus_error("local.ClaudeDesktopControl.Error.NotAllowed",
                                                 "Only the app can resume a session")
                    return
                self.set_session_paused(key, want)
                invocation.return_value(None)
                return
            if method == "SetScreens":
                # Choosing screens can widen access: only from the visible UI.
                if not self._sender_allowed_to_resume(sender):
                    invocation.return_dbus_error("local.ClaudeDesktopControl.Error.NotAllowed",
                                                 "Only the visible switch can choose the screens")
                    return
                self.set_screens(params.unpack()[0])
                invocation.return_value(None)
                return
            if method == "TogglePaused":
                want = not self.paused.is_set()
            else:
                want = params.unpack()[0]
            if not want and not self._sender_allowed_to_resume(sender):
                invocation.return_dbus_error("local.ClaudeDesktopControl.Error.NotAllowed",
                                             "Only the visible switch (top bar or window) can resume")
                return
            self.set_paused(want, source="switch")
            invocation.return_value(None)
        except Exception as e:
            invocation.return_dbus_error("local.ClaudeDesktopControl.Error.Failed", str(e))

    def _on_get_property(self, conn, sender, path, iface, prop):
        return {"Paused": GLib.Variant("b", self.paused.is_set()), "Acting": GLib.Variant("b", self.acting),
                "Status": GLib.Variant("s", self.status_text), "LogPath": GLib.Variant("s", LOG_FILE),
                "RootActive": GLib.Variant("b", self.root_active()),
                "Screens": GLib.Variant("s", self.cfg.get("screens", "all")),
                "Where": GLib.Variant("s", self.where()),
                "Sessions": GLib.Variant("s", self._sessions_json)}.get(prop)

    def _emit_props(self, **props):
        if not self.bus:
            return
        changed = {}
        for k, v in props.items():
            changed[k] = GLib.Variant("b", v) if isinstance(v, bool) else GLib.Variant("s", v)
        try:
            self.bus.emit_signal(None, OBJ_PATH, "org.freedesktop.DBus.Properties", "PropertiesChanged",
                                 GLib.Variant("(sa{sv}as)", ("local.ClaudeDesktopControl", changed, [])))
        except Exception as e:
            log(f"could not emit the state change: {e}")

    def set_paused(self, value, source):
        if value == self.paused.is_set():
            return
        if value:
            self.paused.set()
            # Release any key or button left pressed.
            for dev in (self.kbd, self.ptr):
                try:
                    dev and dev.release_all()
                except Exception:
                    pass
        else:
            self.paused.clear()
            self.resumed.set()
            self.resumed.clear()
        self.cfg["paused"] = value
        self._write_config(self.cfg)
        self.status_text = "Paused" if value else "Idle"
        self.audit({"evento": "pause" if value else "resume", "origen": source})
        self._emit_props(Paused=value, Status=self.status_text)

    # ------------------------------------------------------------ where Claude works

    @staticmethod
    def desk_unit(key):
        return f"claude-desktop-control-escritorio@{key}.service"

    @staticmethod
    def desk_run(key):
        return os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"),
                            f"claude-desktop-control-escritorio-{key}")

    @staticmethod
    def desk_config(key):
        return os.path.join(HOME, ".config", "claude-desktop-control", "escritorio", key, "config.json")
    # Not forwarded: status, pause and sudo mode always belong to this daemon.
    LOCAL_CMDS = {"status", "pause", "log", "frame", "sudo_start", "sudo_run", "sudo_stop"}

    def where(self):
        return "claude" if (not CLAUDE_DESKTOP and self.cfg.get("where") == "claude") else "usuario"

    def set_where(self, where):
        where = "claude" if where == "claude" else "usuario"
        self.cfg["where"] = where
        self._write_config(self.cfg)
        self.audit({"evento": "where", "valor": where})
        self._emit_props(Where=where)
        if where == "usuario":
            # Each session's desktop opens on demand (first command). Going back to the user's desktop
            # closes them, but only after a minute: flipping back and forth keeps them (and the live view).
            def later():
                time.sleep(60)
                if self.where() == "usuario":
                    subprocess.run(["systemctl", "--user", "--no-block", "stop",
                                    "claude-desktop-control-escritorio@*.service"])
            threading.Thread(target=later, daemon=True).start()
        self.publish_sessions()

    def forward(self, req, client, key):
        """Sends the command to this session's own desktop (starting it if needed)."""
        sock_path = os.path.join(self.desk_run(key), "cdcd.sock")
        deadline = time.time() + 60
        started = False
        while True:
            try:
                with open(self.desk_config(key)) as f:
                    token = json.load(f)["token"]
                s = socket.socket(socket.AF_UNIX)
                s.connect(sock_path)
                break
            except (OSError, ValueError, KeyError):
                if not started:
                    subprocess.run(["systemctl", "--user", "start", "--no-block", self.desk_unit(key)])
                    started = True
                if time.time() > deadline:
                    return {"ok": False, "error": "Claude's own desktop did not start in time"}
                time.sleep(0.5)
        try:
            f = s.makefile("rw")
            sess = self.sessions.get(key) or {}
            title = sess.get("title") or self.session_title(sess.get("info"))
            f.write(json.dumps({"id": 1, "token": token, "cmd": req.get("cmd"), "args": req.get("args") or {},
                                "client": f"{client} (via main desktop)", "session_title": title}) + "\n")
            f.flush()
            line = f.readline()
        finally:
            s.close()
        if not line:
            return {"ok": False, "error": "Claude's own desktop closed in the middle of the command"}
        resp = json.loads(line)
        resp.pop("id", None)
        return resp

    # ------------------------------------------------------------ Claude sessions

    @staticmethod
    def session_key(info):
        if not isinstance(info, dict):
            return "default"
        for raw in (info.get("host_id"), info.get("id")):
            raw = re.sub(r"[^a-f0-9]", "", str(raw or "").lower().removeprefix("local_"))
            if len(raw) >= 8:
                return raw[:8]
        return "default"

    @staticmethod
    def session_title(info):
        """The title the user sees for that session in the Claude app, else the project folder."""
        host = re.sub(r"[^A-Za-z0-9_-]", "", str((info or {}).get("host_id") or ""))
        if host:
            for path in glob.glob(os.path.join(HOME, ".config", "Claude", "claude-code-sessions", "*", "*",
                                               host + ".json")):
                try:
                    with open(path) as f:
                        title = json.load(f).get("title")
                    if title:
                        return str(title)[:80]
                except (OSError, ValueError):
                    pass
        cwd = str((info or {}).get("cwd") or "")
        if cwd and "scratch-workspaces" not in cwd:
            return os.path.basename(cwd.rstrip("/")) or "Claude Code"
        if not info:
            return "Older Claude sessions"
        return "Claude Code"

    def session_connected(self, key, info, delta):
        with self.sess_lock:
            s = self.sessions.get(key)
            if s is None:
                s = self.sessions[key] = {"key": key, "info": info, "conns": 0, "title": "", "title_t": 0,
                                          "status": "Connected", "last": time.time(), "gone": 0.0}
            s["conns"] += delta
            if delta > 0:
                s["info"] = info or s["info"]
                s["gone"] = 0.0
            elif s["conns"] <= 0:
                s["gone"] = time.time()
        self.publish_sessions()

    def session_activity(self, key, text):
        with self.sess_lock:
            s = self.sessions.get(key)
            if not s:
                return
            s["status"] = text
            s["last"] = time.time()
        self.publish_sessions()

    def sessions_list(self):
        now = time.time()
        out = []
        with self.sess_lock:
            for s in self.sessions.values():
                if s.get("fixed_title"):
                    s["title"] = s["fixed_title"]
                elif now - s["title_t"] > 20:
                    s["title"] = self.session_title(s["info"])
                    s["title_t"] = now
                out.append({"key": s["key"], "title": s["title"], "connected": s["conns"] > 0,
                            "desktop": "own" if self.where() == "claude" else "user",
                            "paused": s["key"] in self.session_paused,
                            "status": s["status"] if now - s["last"] < 8 or s["key"] in self.session_paused
                            else "Idle", "last": round(s["last"], 1)})
        out.sort(key=lambda x: -x["last"])
        return out

    def publish_sessions(self):
        data = json.dumps(self.sessions_list(), ensure_ascii=False)
        if data != self._sessions_json:
            self._sessions_json = data
            self._emit_props(Sessions=data)

    def _reap_sessions(self):
        """A session that closed: forget it and close its desktop after 2 minutes."""
        now = time.time()
        if now - self._reap_t < 3:
            return
        self._reap_t = now
        self.publish_sessions()  # e.g. "Clicking" turns into "Idle"
        gone = []
        with self.sess_lock:
            for k, s in list(self.sessions.items()):
                if s["conns"] <= 0 and s["gone"] and now - s["gone"] > 120:
                    gone.append(k)
                    del self.sessions[k]
                    self.session_paused.discard(k)
        for k in gone:
            subprocess.run(["systemctl", "--user", "--no-block", "stop", self.desk_unit(k)])
            self.audit({"evento": "session closed", "sesion": k})
        if gone:
            self.publish_sessions()

    def set_session_paused(self, key, value):
        with self.sess_lock:
            if key not in self.sessions:
                return
            (self.session_paused.add if value else self.session_paused.discard)(key)
        self.audit({"evento": "session pause" if value else "session resume", "sesion": key})
        self.publish_sessions()

    def wait_session_resume(self, key):
        t0 = time.time()
        self.session_activity(key, "Paused by you: waiting")
        while key in self.session_paused:
            time.sleep(0.3)
        return round(time.time() - t0, 1)

    # ------------------------------------------------------------ allowed screens

    def set_screens(self, connector):
        connector = connector or "all"
        if connector != "all" and connector not in [m["connector"] for m in screen.monitors()]:
            raise ValueError(f"there is no screen {connector}")
        self.cfg["screens"] = connector
        self._write_config(self.cfg)
        self.audit({"evento": "screens", "valor": connector})
        self._emit_props(Screens=connector)

    def allowed_monitor(self):
        """None if Claude may use all screens; otherwise the monitor chosen by the user."""
        sel = self.cfg.get("screens", "all")
        if sel == "all":
            return None
        for m in screen.monitors():
            if m["connector"] == sel:
                return m
        raise PermissionError(f"The screen the user chose for you ({sel}) is not connected. "
                              "Ask them to choose another one in the switch.")

    @staticmethod
    def _inside(m, x, y):
        return m["x"] <= x < m["x"] + m["width"] and m["y"] <= y < m["y"] + m["height"]

    def _limit_msg(self, m):
        return (f"The user only lets you use screen {m['connector']} (monitor {m['index']}: x {m['x']}–"
                f"{m['x'] + m['width'] - 1}, y {m['y']}–{m['y'] + m['height'] - 1}).")

    def check_point(self, x, y):
        m = self.allowed_monitor()
        if m and not self._inside(m, x, y):
            raise PermissionError(f"That point ({x},{y}) is outside your screen. " + self._limit_msg(m))

    def window_allowed(self, w):
        m = self.allowed_monitor()
        if not m or not w.get("frame_rect"):
            return True
        x, y, ww, hh = w["frame_rect"]
        return self._inside(m, x + ww // 2, y + hh // 2)

    def check_window(self, w, what="that window"):
        if not self.window_allowed(w):
            raise PermissionError(f"Refused: {what} is on another screen. " + self._limit_msg(self.allowed_monitor()))

    def check_focused_window(self):
        """Before typing: the focused window must be on the allowed screen."""
        if not self.allowed_monitor() or not self.extension_present:
            return
        focused = next((w for w in self.shell_call("ListWindows") if w.get("focused")), None)
        if focused:
            self.check_window(focused, f"the focused window (\"{focused.get('title')}\")")

    def check_ref_window(self, ref):
        if not self.allowed_monitor() or not self.extension_present:
            return
        w = self._window_of_ref(ref)
        if w:
            self.check_window(w, "that element's window")

    def _window_of_ref(self, ref):
        acc = self.a11y.get(ref)
        top = self.a11y.toplevel_of(ref)
        title = top.get_name() or ""
        app = a11y_mod.app_of(acc)
        pid = app.get_process_id() if app else -1
        wins = self.shell_call("ListWindows")
        cand = [w for w in wins if w.get("pid") == pid] or wins
        return next((w for w in cand if title and w.get("title") == title), None) or \
            next((w for w in cand if w.get("focused")), None) or (cand[0] if len(cand) == 1 else None)

    def wait_resume(self, client):
        """Blocks (in the client thread) until the user resumes. Returns the seconds waited."""
        t0 = time.time()
        self.waiting_clients = getattr(self, "waiting_clients", 0) + 1
        self.status_text = "Paused: Claude is waiting for you to resume"
        self._emit_props(Status=self.status_text)
        try:
            while self.paused.is_set():
                self.resumed.wait(1.0)
        finally:
            self.waiting_clients -= 1
        return round(time.time() - t0, 1)

    def begin_action(self, desc):
        self.acting_until = time.time() + 3600
        self.status_text = f"Acting: {desc}"
        if not self.acting:
            self.acting = True
            self._emit_props(Acting=True, Status=self.status_text)
        else:
            self._emit_props(Status=self.status_text)
        self.ensure_panel()

    def end_action(self):
        self.acting_until = time.time() + 0.8  # keep the indicator visible for a moment

    def _mirror_main_pause(self):
        """The main switch (top bar, Pause key) also pauses Claude's own desktop."""
        now = time.time()
        if now - getattr(self, "_mirror_t", 0) < 1:
            return
        self._mirror_t = now
        try:
            with open(os.path.join(HOME, ".config", "claude-desktop-control", "config.json")) as f:
                main_paused = bool(json.load(f).get("paused"))
        except (OSError, ValueError):
            return
        # Claude's own desktop has no switch of its own that the user can reach: it always
        # follows the main one (also right after starting, when its saved state may be stale).
        if main_paused != self.paused.is_set():
            self.set_paused(main_paused, source="main switch")

    def _tick(self):
        if CLAUDE_DESKTOP:
            self._mirror_main_pause()
        else:
            self._reap_sessions()
        if self.acting and time.time() > self.acting_until:
            self.acting = False
            self.status_text = "Paused" if self.paused.is_set() else "Idle"
            self._emit_props(Acting=False, Status=self.status_text)
        return True

    def _on_shell_appeared(self, *_):
        self.extension_present = True
        log("GNOME Shell extension present: using its switch and its window list")
        # The Claude control app stays open if the user is using it.

    def _on_shell_vanished(self, *_):
        self.extension_present = False

    def ensure_panel(self):
        """Without the extension, shows the small window with the pause switch.
        On Claude's own desktop, the "panel" is the viewer the user sees on their own desktop."""
        if CLAUDE_DESKTOP:
            return  # the user's Claude control app already shows this desktop
        if False:
            env = dict(os.environ)
            env.pop("DBUS_SESSION_BUS_ADDRESS", None)
            env.pop("CDC_CLAUDE_DESKTOP", None)
            for k in ("WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "DISPLAY"):
                env.pop(k, None)
                if os.environ.get("CDC_REAL_" + k):
                    env[k] = os.environ["CDC_REAL_" + k]
            self.panel = subprocess.Popen([sys.executable, os.path.join(HERE, "panel.py")], env=env,
                                          stdin=subprocess.DEVNULL, start_new_session=True)
            return
        if self.extension_present or os.environ.get("CDC_NO_PANEL"):
            return
        if self.panel is not None and self.panel.poll() is None:
            return
        self.panel = subprocess.Popen([sys.executable, os.path.join(HERE, "panel.py")],
                                      stdin=subprocess.DEVNULL, start_new_session=True)

    # ------------------------------------------------------------ GNOME Shell extension

    def shell_call(self, method, args=None, sig=None):
        if not self.extension_present:
            return None
        bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        res = bus.call_sync(SHELL_NAME, SHELL_PATH, SHELL_IFACE, method, args, GLib.VariantType(sig or "(s)"),
                            0, 5000, None)
        return json.loads(res.unpack()[0])

    # ------------------------------------------------------------ devices

    def devices(self):
        if self.kbd is None and CLAUDE_DESKTOP:
            # Never uinput here: it would reach the user's desktop.
            if not self.extension_present:
                raise RuntimeError("Claude's own desktop is not ready yet (its extension is missing)")
            import shellinput
            self.kbd, self.ptr = shellinput.Keyboard(), shellinput.Pointer()
        if self.kbd is None:
            try:
                import uinput
                self.kbd = uinput.Keyboard()
                self.ptr = uinput.Pointer()
                time.sleep(0.4)  # GNOME takes a moment to pick up new devices
                self.uinput_error = None
            except PermissionError:
                self.uinput_error = ("no permission for /dev/uinput: run scripts/permiso-uinput.sh "
                                     "(asks for your password once) and try again")
                raise RuntimeError(self.uinput_error)
            except FileNotFoundError:
                self.uinput_error = "/dev/uinput does not exist: run scripts/permiso-uinput.sh"
                raise RuntimeError(self.uinput_error)
        return self.kbd, self.ptr

    # ------------------------------------------------------------ safety checks

    def check_sensitive(self, point=None):
        reason = self.a11y.sensitive_reason()
        if reason:
            raise PermissionError(f"Refused: {reason}. The user must do that.")
        if self.extension_present:
            try:
                st = self.shell_call("SensitiveState", GLib.Variant("(ii)", tuple(point)) if point else
                                     GLib.Variant("(ii)", (-1, -1)))
            except Exception:
                st = None
            if st:
                if st.get("dialogs"):
                    raise PermissionError("Refused: a system dialog is open (%s). The user must do "
                                          "that." % ", ".join(st["dialogs"]))
                if st.get("point_on_control_bar"):
                    raise PermissionError("Refused: that point is the user's control bar (pause/sudo).")
                for key in ("focus_wm_class", "point_wm_class"):
                    if (st.get(key) or "").lower() in SENSITIVE_WM:
                        raise PermissionError(f"Refused: the window is a permission dialog ({st[key]}).")

    def check_terminal_prompt(self):
        info = self.a11y.focused_info()
        if not info or info.get("stale") or info.get("role") != "terminal":
            return
        acc = self.a11y.focused
        try:
            t = acc.get_text_iface()
            n = a11y_mod.Atspi.Text.get_character_count(t)
            tail = a11y_mod.Atspi.Text.get_text(t, max(0, n - 300), n).rstrip(" ")
        except Exception:
            return
        if PASSWORD_PROMPT.search(tail.split("\n")[-1] if tail else ""):
            raise PermissionError("Refused: the terminal is asking for a password. The user must type it.")

    # ------------------------------------------------------------ input

    def _norm(self, x, y):
        sw, sh = screen.stage_size()
        if not (0 <= x < sw and 0 <= y < sh):
            raise ValueError(f"({x}, {y}) is outside the desktop ({sw}x{sh})")
        import math
        import uinput
        return (min(uinput.ABS_MAX, math.ceil(x * uinput.ABS_MAX / sw)),
                min(uinput.ABS_MAX, math.ceil(y * uinput.ABS_MAX / sh)))

    def move(self, x, y):
        self.check_point(x, y)
        _, ptr = self.devices()
        if CLAUDE_DESKTOP:
            ptr.move_to(x, y)
        else:
            ptr.move_abs(*self._norm(x, y))
        self.pointer_pos = (x, y)
        time.sleep(0.03)

    def _with_mods(self, mods, fn):
        kbd, _ = self.devices()
        codes = [keys.MODIFIERS[m.lower()] for m in (mods or [])]
        try:
            for c in codes:
                kbd.press(c)
            if codes:
                time.sleep(0.02)
            fn()
        finally:
            for c in reversed(codes):
                kbd.release(c)

    def cmd_move(self, x, y):
        self.check_sensitive((x, y))
        self.move(x, y)
        return {"pos": [x, y]}

    def cmd_click(self, x, y, button="left", count=1, modifiers=None):
        if button not in ("left", "right", "middle"):
            raise ValueError("button must be left, right or middle")
        self.check_sensitive((x, y))
        _, ptr = self.devices()
        self.move(x, y)
        time.sleep(0.05)

        def clicks():
            for i in range(max(1, min(int(count), 3))):
                ptr.button(button, True)
                time.sleep(0.03)
                ptr.button(button, False)
                time.sleep(0.06)
        self._with_mods(modifiers, clicks)
        return {"pos": [x, y], "button": button, "count": count}

    def cmd_drag(self, x1, y1, x2, y2, button="left", duration=0.5):
        self.check_sensitive((x1, y1))
        self.check_sensitive((x2, y2))
        _, ptr = self.devices()
        self.move(x1, y1)
        time.sleep(0.05)
        ptr.button(button, True)
        try:
            steps = max(8, int(float(duration) * 60))
            for i in range(1, steps + 1):
                if self.paused.is_set():
                    raise PausedMidway("you paused mid-drag (the button was released)")
                self.move(round(x1 + (x2 - x1) * i / steps), round(y1 + (y2 - y1) * i / steps))
                time.sleep(float(duration) / steps)
        finally:
            ptr.button(button, False)
        return {"from": [x1, y1], "to": [x2, y2]}

    def cmd_scroll(self, x, y, dx=0, dy=3):
        self.check_sensitive((x, y))
        _, ptr = self.devices()
        self.move(x, y)
        ptr.scroll(max(-50, min(50, int(dx))), max(-50, min(50, int(dy))))
        return {"pos": [x, y], "dx": dx, "dy": dy}

    def _tap(self, code, mods=()):
        kbd, _ = self.devices()
        for m in mods:
            kbd.press(m)
        kbd.press(code)
        time.sleep(0.008)
        kbd.release(code)
        for m in reversed(mods):
            kbd.release(m)
        time.sleep(0.012)

    def cmd_type(self, text, delay_ms=12):
        if len(text) > 20000:
            raise ValueError("text too long (max. 20000 characters)")
        self.check_sensitive()
        self.check_terminal_prompt()
        self.check_focused_window()
        km = keys.keymap()
        kbd, _ = self.devices()
        if CLAUDE_DESKTOP and any(km.for_char(ch) is None for ch in text):
            return self._type_by_paste(text, km)
        fallback = 0
        try:
            for i, ch in enumerate(text):
                if self.paused.is_set():
                    raise PausedMidway(f"you paused after {i} of {len(text)} characters were typed")
                if i and i % 200 == 0:
                    self.check_sensitive()
                k = km.for_char(ch)
                if k:
                    self._tap(k[0], k[1])
                else:
                    # Unicode via Ctrl+Shift+U (GTK/IBus): works in GTK apps and most apps with IBus.
                    fallback += 1
                    # Slowly: if the app just opened, its input method is slow to react.
                    self._tap(km.for_char("u")[0], [keys.KEY_LEFTCTRL, keys.KEY_LEFTSHIFT])
                    time.sleep(0.06)
                    for hx in format(ord(ch), "x"):
                        c = km.for_char(hx)
                        self._tap(c[0], c[1])
                        time.sleep(0.025)
                    self._tap(keys.NAMED["space"])
                    time.sleep(0.06)
                if delay_ms:
                    time.sleep(delay_ms / 1000)
        finally:
            kbd.release_all()
        return {"typed": len(text), "unicode_fallback": fallback, "layout": km.layout}

    def _type_by_paste(self, text, km):
        """Claude's own desktop: text with characters not in the keyboard layout is pasted from
        its own clipboard (separate from the user's), which is more reliable than Ctrl+Shift+U."""
        import shellinput
        shellinput.set_clipboard(text)
        time.sleep(0.1)
        focused = next((w for w in (self.shell_call("ListWindows") or []) if w.get("focused")), {})
        cls = (focused.get("wm_class") or "").lower()
        terminal = any(t in cls for t in ("terminal", "ptyxis", "console", "kitty", "alacritty", "tilix"))
        combo = "ctrl+shift+v" if terminal else "ctrl+v"
        mods, code = keys.parse_combo(combo)
        self._tap(code, mods)
        time.sleep(0.15)
        return {"typed": len(text), "method": f"pasted ({combo}) from the clipboard of Claude's own desktop",
                "layout": km.layout}

    def cmd_key(self, keys_combo, repeat=1):
        self.check_sensitive()
        self.check_focused_window()
        mods, code = keys.parse_combo(keys_combo)
        if code == 119 or (code == keys.keymap().for_char("p")[0] and keys.KEY_LEFTCTRL in mods and
                           keys.KEY_LEFTALT in mods):
            raise PermissionError("Refused: that key is the user's pause shortcut.")
        if code == keys.NAMED["enter"] or len(mods) == 0:
            self.check_terminal_prompt()
        kbd, _ = self.devices()
        try:
            for _ in range(max(1, min(int(repeat), 50))):
                if self.paused.is_set():
                    raise PausedMidway("you paused in the middle of the key presses")
                self._tap(code, mods)
                time.sleep(0.03)
        finally:
            kbd.release_all()
        return {"keys": keys_combo, "repeat": repeat}

    # ------------------------------------------------------------ windows and apps

    def cmd_windows(self):
        if self.extension_present:
            try:
                wins = self.shell_call("ListWindows")
                m = self.allowed_monitor()
                if m:
                    return {"source": "extension", "note": self._limit_msg(m) + " Only its windows are listed.",
                            "windows": [w for w in wins if self.window_allowed(w)]}
                return {"source": "extension", "windows": wins}
            except Exception as e:
                log(f"the extension failed in ListWindows: {e}")
        return {"source": "accessibility (no positions; install the extension to get them)",
                "windows": self.a11y.windows()}

    def cmd_focus_window(self, id=None, title=None, ref=None):
        if self.extension_present and (id is not None or title):
            wins = self.shell_call("ListWindows")
            target = None
            for w in wins:
                if id is not None and str(w["id"]) == str(id):
                    target = w
                elif title and title.lower() in (w.get("title") or "").lower():
                    target = target or w
            if not target:
                raise ValueError("window not found")
            if (target.get("wm_class") or "").lower() in SENSITIVE_WM:
                raise PermissionError("Refused: it is a permission dialog")
            self.check_window(target)
            ok = self.shell_call("FocusWindow", GLib.Variant("(t)", (int(target["id"]),)))
            time.sleep(0.3)
            return {"focused": ok, "window": target}
        # Without the extension: reactivate the app (GNOME presents its window) from the accessibility tree.
        wins = self.a11y.windows()
        target = None
        for w in wins:
            if (ref and w["ref"] == ref) or (title and title.lower() in w["title"].lower()):
                target = w
                break
        if not target:
            raise ValueError("window not found (without the extension I can only search by title or ref)")
        if target["app"] in a11y_mod.SENSITIVE_APPS:
            raise PermissionError("Refused: it is a permission dialog")
        info = apps.resolve(target["app"])
        ok = self._activate_via_overview(info, target["app"])
        return {"focused": ok, "method": "Activities search (Super + name + Enter); without the extension "
                "GNOME brings up that app's most recent window", "app": info.get_id(), "window": target}

    def _activate_via_overview(self, info, a11y_app):
        """Without the extension, GNOME does not let a service focus windows, but it does obey the keyboard:
        Super opens Activities, the app name is typed and Enter activates its window."""
        self.check_sensitive()
        km = keys.keymap()
        self._tap(keys.KEY_LEFTMETA)
        time.sleep(0.7)
        for ch in info.get_name():
            k = km.for_char(ch)
            if k:
                self._tap(k[0], k[1])
        time.sleep(0.9)
        self._tap(keys.NAMED["enter"])
        for _ in range(15):
            time.sleep(0.2)
            w = self.a11y.active_window()
            if w is not None and a11y_mod._app_name(w) == a11y_app:
                return True
        return False

    def cmd_launch(self, app, files=None):
        info = apps.resolve(app)
        if info.get_id().removesuffix(".desktop").lower() in SENSITIVE_WM:
            raise PermissionError("Refused to open that application")
        return {"launched": apps.launch(app, files)}

    # ------------------------------------------------------------ accessibility

    def cmd_a11y_click(self, ref, button="left", count=1):
        """Physical click at the center of an element (needs the extension to know the position)."""
        if not self.extension_present:
            raise RuntimeError("I need the GNOME Shell extension to know where the window is; "
                               "use a11y_action, or take a screenshot and click with coordinates")
        acc = self.a11y.get(ref)
        ext = self.a11y.extents(acc)
        if not ext:
            raise ValueError(f"{ref} has no on-screen position")
        match = self._window_of_ref(ref)
        if not match:
            raise RuntimeError("could not match the element to a window")
        # GTK4 gives positions relative to the visible frame (without shadow).
        bx, by = match["frame_rect"][:2]
        x = bx + ext[0] + ext[2] // 2
        y = by + ext[1] + ext[3] // 2
        res = self.cmd_click(x, y, button, count)
        res["element"] = self.a11y.describe(acc, with_ref=False)
        return res

    # ------------------------------------------------------------ sudo mode (root helper)

    def root_active(self):
        return self.root is not None and self.root.poll() is None

    def root_start(self):
        """Starts rootd with pkexec: GNOME shows its dialog and the user types the password."""
        with self.root_lock:
            if self.root_active():
                return {"active": True, "already": True}
            p = subprocess.Popen(["pkexec", sys.executable, os.path.join(HERE, "rootd.py")],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True, bufsize=1, start_new_session=True)
            self.status_text = "Waiting for your administrator password (GNOME dialog)"
            self._emit_props(Status=self.status_text)
            line = p.stdout.readline()  # blocks until the user authenticates or cancels
            try:
                ready = json.loads(line).get("ready") if line else False
            except ValueError:
                ready = False
            if not ready:
                err = (p.stderr.read() or "").strip()
                p.wait(timeout=5)
                self.audit({"evento": "sudo_rejected", "rc": p.returncode})
                raise PermissionError("Sudo mode was not enabled: the user cancelled or the password failed "
                                      f"(pkexec rc={p.returncode}{', ' + err[:200] if err else ''}).")
            self.root = p
            self.audit({"evento": "sudo_active", "pid": p.pid})
            self._emit_props(RootActive=True)
            return {"active": True}

    def root_stop(self, source):
        with self.root_lock:
            p, self.root = self.root, None
            if p is None:
                return {"active": False}
            try:
                p.stdin.close()  # rootd exits when its stdin is closed
                p.wait(timeout=10)
            except Exception:
                pass
            self.audit({"evento": "sudo_closed", "origen": source})
            self._emit_props(RootActive=False)
            return {"active": False}

    def root_run(self, command, timeout=600):
        if not self.root_active():
            raise PermissionError("Sudo mode is not active: use sudo_start (the user types their password).")
        with self.root_io_lock:
            rid = self.root_next_id
            self.root_next_id += 1
            self.root.stdin.write(json.dumps({"id": rid, "command": command, "timeout": timeout}) + "\n")
            self.root.stdin.flush()
            line = self.root.stdout.readline()
        if not line:
            self.root_stop("helper exited")
            raise RuntimeError("the root helper exited unexpectedly")
        return json.loads(line)

    def mcp_connected(self, delta):
        self.mcp_clients += delta
        if self.mcp_clients <= 0 and self.root_active():
            # "Lasts until the app closes": with no Claude connected, sudo mode closes.
            def later():
                time.sleep(15)
                if self.mcp_clients <= 0:
                    self.root_stop("the Claude app was closed")
            threading.Thread(target=later, daemon=True).start()

    # ------------------------------------------------------------ screenshots

    def _shell_shot_fn(self):
        if not self.extension_present:
            return None

        def shot(path):
            bus = Gio.bus_get_sync(Gio.BusType.SESSION)
            bus.call_sync(SHELL_NAME, SHELL_PATH, SHELL_IFACE, "Screenshot", GLib.Variant("(sb)", (path, False)),
                          GLib.VariantType("(s)"), 0, 15000, None)
        return shot

    def cmd_frame(self):
        shot = self._shell_shot_fn()
        if not shot:
            raise RuntimeError("Claude's own desktop is not ready yet")
        path = os.path.join(SHOTS_DIR, "visor.png")
        shot(path)
        return {"path": path, "paused": self.paused.is_set(), "acting": self.acting, "status": self.status_text}

    def cmd_series(self, mon, a, shot):
        frames = max(2, min(12, int(a.get("frames", 6))))
        interval = max(200, min(5000, int(a.get("interval_ms", 500))))
        mode = a.get("mode", "grid")
        max_size = int(a.get("max_size") or 1568)
        shots, box, label, method, _mons = series.take(SHOTS_DIR, frames, interval, mon, a.get("region"), shot,
                                                       should_stop=self.paused.is_set)
        if len(shots) < 2:
            raise PausedMidway("you paused during the comic strip")
        info = {"label": label, "method": method, "frames": len(shots), "interval_ms": interval,
                "times": [round(t, 2) for t, _ in shots], "origin": [box[0], box[1]],
                "screen_size": [box[2] - box[0], box[3] - box[1]], "mode": mode}
        if mode == "cambios":
            parts = series.changes(shots, box, max_size)
            info["parts"] = [{k: v for k, v in p.items() if k != "image"} |
                             ({"png_base64": screen.png_b64(p["image"])} if p.get("image") is not None else {})
                             for p in parts]
        else:
            sheet, k = series.grid(shots, max_size)
            info["png_base64"] = screen.png_b64(sheet)
            info["image_size"] = list(sheet.size)
            info["tile_scale"] = 1 / k
        return info

    # ------------------------------------------------------------ dispatch

    def status(self, key=None):
        try:
            mons = screen.monitors()
        except Exception as e:
            mons = str(e)
        try:
            layout = keys.current_layout()
        except Exception:
            layout = None
        return {"version": VERSION, "paused": self.paused.is_set(), "acting": self.acting,
                "extension": self.extension_present, "monitors": mons,
                "stage": screen.stage_size(mons) if isinstance(mons, list) else None,
                "uinput": "ok" if self.kbd else (self.uinput_error or "created on first use"),
                "uinput_access": os.access("/dev/uinput", os.W_OK),
                "keyboard_layout": layout, "sudo_active": self.root_active(),
                "screens": self.cfg.get("screens", "all"),
                "where": "Claude's own desktop (separate; the user keeps working on theirs)" if self.where() == "claude"
                else "the user's desktop", "pointer": self.pointer_pos, "log": LOG_FILE,
                "screenshots_dir": SHOTS_DIR, **self._session_status(key)}

    def _session_status(self, key):
        if CLAUDE_DESKTOP:
            return {}
        lst = self.sessions_list()
        me = next((x for x in lst if x["key"] == key), None)
        others = [{"title": x["title"], "status": x["status"]} for x in lst if x["key"] != key and x["connected"]]
        note = ("You have your own desktop; other sessions have theirs." if self.where() == "claude"
                else "Other sessions share the user's desktop, mouse and keyboard with you: avoid acting at the same time."
                if others else "")
        return {"session": {"key": key, "title": me["title"] if me else None,
                            "paused_by_user": bool(me and me["paused"])},
                "other_sessions": others, "sessions_note": note}

    def run_command(self, cmd, a):
        if cmd in ("screenshot", "series"):
            mon = a.get("monitor")
            allowed = self.allowed_monitor()
            if allowed:
                if mon not in (None, "all") and int(mon) != allowed["index"]:
                    raise PermissionError("That monitor is not yours. " + self._limit_msg(allowed))
                r = a.get("region")
                if r:
                    if not (self._inside(allowed, r["x"], r["y"]) and
                            self._inside(allowed, r["x"] + r["width"] - 1, r["y"] + r["height"] - 1)):
                        raise PermissionError("That region goes outside your screen. " + self._limit_msg(allowed))
                else:
                    mon = allowed["index"]
            elif mon is None and not a.get("region") and self.pointer_pos:
                for m in screen.monitors():
                    if m["x"] <= self.pointer_pos[0] < m["x"] + m["width"] and \
                            m["y"] <= self.pointer_pos[1] < m["y"] + m["height"]:
                        mon = m["index"]
            shot = self._shell_shot_fn()
            if cmd == "screenshot":
                return screen.capture(SHOTS_DIR, mon, a.get("region"), int(a.get("max_size") or 1568), shell_shot=shot)
            return self.cmd_series(mon, a, shot)
        if cmd == "move":
            return self.cmd_move(int(a["x"]), int(a["y"]))
        if cmd == "click":
            return self.cmd_click(int(a["x"]), int(a["y"]), a.get("button", "left"), a.get("count", 1),
                                  a.get("modifiers"))
        if cmd == "drag":
            return self.cmd_drag(int(a["x1"]), int(a["y1"]), int(a["x2"]), int(a["y2"]), a.get("button", "left"),
                                 a.get("duration", 0.5))
        if cmd == "scroll":
            return self.cmd_scroll(int(a["x"]), int(a["y"]), a.get("dx", 0), a.get("dy", 3))
        if cmd == "type":
            return self.cmd_type(a["text"], a.get("delay_ms", 12))
        if cmd == "key":
            return self.cmd_key(a["keys"], a.get("repeat", 1))
        if cmd == "windows":
            return self.cmd_windows()
        if cmd == "focus_window":
            return self.cmd_focus_window(a.get("id"), a.get("title"), a.get("ref"))
        if cmd == "apps_search":
            return {"apps": apps.search(a["query"])}
        if cmd == "launch":
            return self.cmd_launch(a["app"], a.get("files"))
        if cmd == "a11y_tree":
            return {"tree": self.a11y.tree(a.get("app"), a.get("window"), a.get("ref"), int(a.get("max_depth", 25)),
                                           bool(a.get("interactive_only")), int(a.get("max_nodes", 400)))}
        if cmd == "a11y_find":
            return {"results": self.a11y.find(a.get("query"), a.get("role"), a.get("app"), a.get("window"),
                                              int(a.get("max_results", 30)))}
        if cmd in ("a11y_action", "a11y_focus", "a11y_set_text", "a11y_get_text"):
            self.check_ref_window(a["ref"])
        if cmd == "a11y_action":
            self.check_sensitive()
            if a11y_mod.is_password(self.a11y.get(a["ref"])) and a.get("action") not in (None, "focus"):
                raise PermissionError("Refused: it is a password field")
            return self.a11y.do_action(a["ref"], a.get("action"))
        if cmd == "a11y_focus":
            self.check_sensitive()
            return {"focused": self.a11y.focus(a["ref"])}
        if cmd == "a11y_click":
            return self.cmd_a11y_click(a["ref"], a.get("button", "left"), a.get("count", 1))
        if cmd == "a11y_get_text":
            return self.a11y.get_text(a["ref"])
        if cmd == "a11y_set_text":
            self.check_sensitive()
            if self.a11y.element_app(a["ref"]) in a11y_mod.SENSITIVE_APPS:
                raise PermissionError("Refused: it is a permission dialog")
            return {"ok": self.a11y.set_text(a["ref"], a["text"])}
        if cmd in ("sudo_start", "sudo_run", "sudo_stop") and CLAUDE_DESKTOP:
            raise PermissionError("Sudo mode is not available on Claude's own desktop: use the desktop-control server.")
        if cmd == "sudo_start":
            return self.root_start()
        if cmd == "sudo_run":
            return self.root_run(a["command"], int(a.get("timeout", 600)))
        if cmd == "sudo_stop":
            return self.root_stop("Claude")
        if cmd == "focused":
            return {"focused": self.a11y.focused_info()}
        raise ValueError(f"unknown command: {cmd}")

    def handle(self, req, client):
        cmd = req.get("cmd")
        a = req.get("args") or {}
        t0 = time.time()
        summary = {k: (v[:200] + "…" if isinstance(v, str) and len(v) > 200 else v) for k, v in a.items()}
        entry = {"cliente": client, "orden": cmd, "args": summary}
        key = req.get("_session_key")
        if CLAUDE_DESKTOP and req.get("session_title"):
            # One of Claude's own desktops: it serves a single session, whose name the main daemon sends.
            key = os.environ.get("CDC_INSTANCE") or "default"
            if key not in self.sessions:
                self.session_connected(key, {}, +1)
            self.sessions[key]["fixed_title"] = str(req["session_title"])[:80]
        if key:
            entry["sesion"] = key
        if cmd == "user_input":
            # Only the Claude Linux Desktop app may send the user's own clicks and keys.
            try:
                if not self.pid_is_control_app(req.get("_peer_pid") or -1):
                    raise PermissionError("only the Claude Linux Desktop app can send the user's input")
                return {"ok": True, "result": self._in_main(lambda: self.cmd_user_input(a.get("events") or []))}
            except Exception as e:
                return {"ok": False, "error": str(e)}
        try:
            if cmd == "status":
                return {"ok": True, "result": self.status(key)}
            if cmd == "pause":
                self.set_paused(True, source=f"client {client}")
                return {"ok": True, "result": {"paused": True}}
            if cmd == "frame":
                # Image for the viewer of Claude's own desktop: not counted as an action and not logged.
                return {"ok": True, "result": self.cmd_frame()}
            if cmd == "log":
                n = int(a.get("lines", 30))
                with open(LOG_FILE) as f:
                    return {"ok": True, "result": {"lines": f.read().splitlines()[-n:]}}
            if self.paused.is_set():
                # While paused, don't fail: wait for the user to resume.
                waited = self.wait_resume(client)
                entry["espera_pausa_s"] = waited
                if cmd in INPUT_CMDS or cmd in ("sudo_run", "sudo_start"):
                    raise PermissionError(RESUMED_MSG)
            if key and key in self.session_paused:
                # The user paused only this session from the app.
                entry["espera_pausa_s"] = self.wait_session_resume(key)
                if cmd in INPUT_CMDS or cmd in ("sudo_run", "sudo_start"):
                    raise PermissionError(RESUMED_MSG)
            if key:
                self.session_activity(key, ACTIVITY.get(cmd, "Working"))
            if self.where() == "claude" and cmd not in self.LOCAL_CMDS:
                # The user chose to have Claude work on its own desktop: one per session.
                resp = self.forward(req, client, key or "default")
                entry.update(ok=resp.get("ok"), destino=f"Claude's own desktop ({key or 'default'})",
                             ms=int((time.time() - t0) * 1000))
                if not resp.get("ok"):
                    entry["error"] = resp.get("error")
                return resp
            if CLAUDE_DESKTOP and cmd in INPUT_CMDS:
                waited = self.wait_user_hands_off()
                if waited:
                    entry["espera_usuario_s"] = waited
                    raise PermissionError("The user was using this desktop, so this action was NOT executed. "
                                          "Take a new screenshot: the screen may have changed.")
            self.begin_action(f"{cmd} {json.dumps(summary, ensure_ascii=False)[:80]}")
            try:
                if cmd in ("screenshot", "series", "sudo_start", "sudo_run", "sudo_stop"):
                    # Off the main thread: the portal response arrives through the main loop.
                    result = self.run_command(cmd, a)
                else:
                    result = self._in_main(lambda: self.run_command(cmd, a))
            finally:
                self.end_action()
            entry.update(ok=True, ms=int((time.time() - t0) * 1000))
            if cmd == "screenshot":
                entry["archivo"] = result.get("path")
            return {"ok": True, "result": result}
        except PausedMidway as e:
            waited = self.wait_resume(client)
            msg = (f"Interrupted: {e}. Resumed after {waited} s of pause; the screen may have changed. "
                   "Take a new screenshot before continuing.")
            entry.update(ok=False, error=msg, ms=int((time.time() - t0) * 1000))
            return {"ok": False, "error": msg}
        except Exception as e:
            entry.update(ok=False, error=str(e), ms=int((time.time() - t0) * 1000))
            if not isinstance(e, (PermissionError, ValueError, RuntimeError)):
                traceback.print_exc()
            return {"ok": False, "error": str(e)}
        finally:
            if cmd not in ("status", "log", "frame"):
                self.audit(entry)

    def _in_main(self, fn, timeout=180):
        """Runs fn on the main thread (AT-SPI is not thread-safe), one at a time."""
        done = threading.Event()
        box = {}

        def run():
            try:
                box["r"] = fn()
            except BaseException as e:  # noqa: BLE001
                box["e"] = e
            done.set()
            return False
        GLib.idle_add(run)
        if not done.wait(timeout):
            raise RuntimeError("the action took too long")
        if "e" in box:
            raise box["e"]
        return box["r"]

    # ------------------------------------------------------------ server

    def serve(self):
        if os.path.exists(SOCK_PATH):
            try:
                s = socket.socket(socket.AF_UNIX)
                s.connect(SOCK_PATH)
                s.close()
                log("a daemon is already listening; exiting")
                sys.exit(0)
            except OSError:
                os.unlink(SOCK_PATH)
        daemon = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                creds = self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
                pid, uid, _gid = struct.unpack("3i", creds)
                if uid != os.getuid():
                    return
                is_mcp = False
                sess_key = None
                try:
                    for line in self.rfile:
                        try:
                            req = json.loads(line)
                        except ValueError:
                            break
                        ok_token = hmac.compare_digest(str(req.get("token", "")), daemon.cfg["token"])
                        if ok_token and not is_mcp and str(req.get("client", "")).startswith("mcp"):
                            # Count connected Claude clients: sudo mode closes when none remain.
                            is_mcp = True
                            daemon.mcp_connected(+1)
                            if not CLAUDE_DESKTOP:
                                sess_info = req.get("session") if isinstance(req.get("session"), dict) else {}
                                sess_key = daemon.session_key(sess_info)
                                daemon.session_connected(sess_key, sess_info, +1)
                        if sess_key:
                            req["_session_key"] = sess_key
                        if not ok_token:
                            resp = {"ok": False, "error": "wrong token"}
                        else:
                            req["_peer_pid"] = pid
                            resp = daemon.handle(req, req.get("client") or f"pid {pid}")
                        resp["id"] = req.get("id")
                        self.wfile.write((json.dumps(resp, ensure_ascii=False) + "\n").encode())
                        self.wfile.flush()
                finally:
                    if is_mcp:
                        daemon.mcp_connected(-1)
                    if sess_key:
                        daemon.session_connected(sess_key, None, -1)

        class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        old = os.umask(0o177)
        try:
            srv = Server(SOCK_PATH, Handler)
        finally:
            os.umask(old)
        os.chmod(SOCK_PATH, 0o600)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        threading.Thread(target=self._dbus_thread, daemon=True).start()
        if a11y_mod.bus_available():
            self.a11y.start_focus_tracking()
        else:
            log("no accessibility bus: a11y features disabled until it returns")
        self.audit({"evento": "start", "version": VERSION, "pid": os.getpid()})
        log(f"listening on {SOCK_PATH}")

        def stop(*_):
            self.audit({"evento": "stop"})
            for dev in (self.kbd, self.ptr):
                try:
                    dev and dev.release_all()
                    dev and dev.close()
                except Exception:
                    pass
            if self.panel and self.panel.poll() is None:
                self.panel.terminate()
            self.root_stop("daemon stopping")
            try:
                os.unlink(SOCK_PATH)
            except OSError:
                pass
            self.main_loop.quit()
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, stop)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, stop)
        GLib.timeout_add_seconds(3, lambda: (self.ensure_panel(), False)[1])
        self.main_loop.run()


if __name__ == "__main__":
    Daemon().serve()
