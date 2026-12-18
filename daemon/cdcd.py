#!/usr/bin/env python3
"""claude-desktop-control: daemon local que da «computer use» a Claude Code en GNOME Wayland.

- Escucha SOLO en un socket Unix ($XDG_RUNTIME_DIR/claude-desktop-control/cdcd.sock, carpeta 0700),
  comprueba que quien conecta es el mismo usuario (SO_PEERCRED) y exige el token de
  ~/.config/claude-desktop-control/config.json (0600). No abre ningún puerto de red.
- Publica su estado en el bus de sesión (local.ClaudeDesktopControl) para el interruptor de pausa:
  la extensión de GNOME Shell (barra superior) o, si no está activa, una ventanita propia.
- Registra cada acción en ~/.local/state/claude-desktop-control/acciones.log.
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

import a11y as a11y_mod  # noqa: E402
import apps  # noqa: E402
import keys  # noqa: E402
import screen  # noqa: E402
import series  # noqa: E402

VERSION = "0.1.0"
HOME = os.path.expanduser("~")
CONFIG_DIR = os.environ.get("CDC_CONFIG_DIR", os.path.join(HOME, ".config", "claude-desktop-control"))
STATE_DIR = os.environ.get("CDC_STATE_DIR", os.path.join(HOME, ".local", "state", "claude-desktop-control"))
RUN_DIR = os.environ.get("CDC_RUN_DIR") or os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"),
                                                      "claude-desktop-control")
SOCK_PATH = os.path.join(RUN_DIR, "cdcd.sock")
# «Escritorio de Claude»: este daemon corre dentro de un gnome-shell aparte (sin tocar el del usuario).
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
  </interface>
</node>"""

# Apps y ventanas en las que Claude nunca teclea ni hace clic (permisos y contraseñas del sistema).
SENSITIVE_WM = {"xdg-desktop-portal-gnome", "xdg-desktop-portal-gtk", "gcr-prompter", "org.gnome.seahorse.application",
                "polkit-gnome-authentication-agent-1", "pinentry", "pinentry-gnome3", "zenity"}
PASSWORD_PROMPT = re.compile(r"(\[sudo\]|password|contraseña|passphrase|frase de paso|clave|pin)\b[^\n]*:\s*$",
                             re.IGNORECASE)
IMMEDIATE = {"status", "pause", "log"}
INPUT_CMDS = {"move", "click", "drag", "scroll", "type", "key", "a11y_action", "a11y_set_text", "a11y_click",
              "a11y_focus", "launch", "focus_window"}


class PausedMidway(RuntimeError):
    """El usuario pausó en mitad de una acción."""


RESUMED_MSG = ("Se reanudó después de una pausa del usuario: la pantalla pudo cambiar mientras tanto. "
               "Esta acción NO se ejecutó. Toma una captura nueva (screenshot) y vuelve a decidir qué hacer.")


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
        self.status_text = "En espera"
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

    # ------------------------------------------------------------ configuración y registro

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

    # ------------------------------------------------------------ D-Bus (hilo propio)

    def _dbus_thread(self):
        self.dbus_ctx.push_thread_default()
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        node = Gio.DBusNodeInfo.new_for_xml(IFACE_XML)
        self.bus.register_object(OBJ_PATH, node.interfaces[0], self._on_method, self._on_get_property, None)
        Gio.bus_own_name_on_connection(self.bus, BUS_NAME, Gio.BusNameOwnerFlags.NONE, None,
                                       lambda *_: log(f"no pude registrar {BUS_NAME} en D-Bus (¿otro daemon?)"))
        Gio.bus_watch_name_on_connection(self.bus, SHELL_NAME, Gio.BusNameWatcherFlags.NONE,
                                         self._on_shell_appeared, self._on_shell_vanished)
        src = GLib.timeout_source_new(250)
        src.set_callback(self._tick)
        src.attach(self.dbus_ctx)
        loop = GLib.MainLoop.new(self.dbus_ctx, False)
        loop.run()

    def _sender_allowed_to_resume(self, sender):
        """Reanudar solo desde la interfaz visible: gnome-shell (extensión) o nuestra ventanita."""
        try:
            pid = self.bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                                     "GetConnectionUnixProcessID", GLib.Variant("(s)", (sender,)),
                                     GLib.VariantType("(u)"), 0, 2000, None).unpack()[0]
            with open(f"/proc/{pid}/comm") as f:
                comm = f.read().strip()
            if comm == "gnome-shell":
                return True
            # La app «Control de Claude» (panel.py), aunque la haya abierto el usuario desde el menú.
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

    def _on_method(self, conn, sender, path, iface, method, params, invocation):
        try:
            if method == "StopRoot":
                # Cerrar el modo sudo lo puede pedir cualquiera: solo quita permisos.
                threading.Thread(target=self.root_stop, args=("interruptor",), daemon=True).start()
                invocation.return_value(None)
                return
            if method == "GetMonitors":
                invocation.return_value(GLib.Variant("(s)", (json.dumps(screen.monitors()),)))
                return
            if method == "SetWhere":
                if not self._sender_allowed_to_resume(sender):
                    invocation.return_dbus_error("local.ClaudeDesktopControl.Error.NotAllowed",
                                                 "Solo la app o la barra superior pueden elegir dónde trabaja Claude")
                    return
                threading.Thread(target=self.set_where, args=(params.unpack()[0],), daemon=True).start()
                invocation.return_value(None)
                return
            if method == "SetScreens":
                # Elegir pantallas puede ampliar el acceso: solo desde la interfaz visible.
                if not self._sender_allowed_to_resume(sender):
                    invocation.return_dbus_error("local.ClaudeDesktopControl.Error.NotAllowed",
                                                 "Solo el interruptor visible puede elegir las pantallas")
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
                                             "Solo el interruptor visible (barra superior o ventana) puede reanudar")
                return
            self.set_paused(want, source="interruptor")
            invocation.return_value(None)
        except Exception as e:
            invocation.return_dbus_error("local.ClaudeDesktopControl.Error.Failed", str(e))

    def _on_get_property(self, conn, sender, path, iface, prop):
        return {"Paused": GLib.Variant("b", self.paused.is_set()), "Acting": GLib.Variant("b", self.acting),
                "Status": GLib.Variant("s", self.status_text), "LogPath": GLib.Variant("s", LOG_FILE),
                "RootActive": GLib.Variant("b", self.root_active()),
                "Screens": GLib.Variant("s", self.cfg.get("screens", "all")),
                "Where": GLib.Variant("s", self.where())}.get(prop)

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
            log(f"no pude emitir el cambio de estado: {e}")

    def set_paused(self, value, source):
        if value == self.paused.is_set():
            return
        if value:
            self.paused.set()
            # Suelta cualquier tecla o botón que hubiera quedado pulsado.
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
        self.status_text = "En pausa" if value else "En espera"
        self.audit({"evento": "pausa" if value else "reanudar", "origen": source})
        self._emit_props(Paused=value, Status=self.status_text)

    # ------------------------------------------------------------ dónde trabaja Claude

    DESK_UNIT = "claude-desktop-control-escritorio.service"
    DESK_RUN = os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"),
                            "claude-desktop-control-escritorio")
    DESK_CONFIG = os.path.join(HOME, ".config", "claude-desktop-control", "escritorio", "config.json")
    # Lo que no se reenvía: el estado, la pausa y el modo sudo son siempre de este daemon.
    LOCAL_CMDS = {"status", "pause", "log", "frame", "sudo_start", "sudo_run", "sudo_stop"}

    def where(self):
        return "claude" if (not CLAUDE_DESKTOP and self.cfg.get("where") == "claude") else "usuario"

    def set_where(self, where):
        where = "claude" if where == "claude" else "usuario"
        self.cfg["where"] = where
        self._write_config(self.cfg)
        self.audit({"evento": "dónde", "valor": where})
        self._emit_props(Where=where)
        verb = "start" if where == "claude" else "stop"
        subprocess.run(["systemctl", "--user", "--no-block", verb, self.DESK_UNIT])

    def forward(self, req, client):
        """Manda la orden al daemon del escritorio de Claude (lo arranca si hace falta)."""
        sock_path = os.path.join(self.DESK_RUN, "cdcd.sock")
        deadline = time.time() + 60
        started = False
        while True:
            try:
                with open(self.DESK_CONFIG) as f:
                    token = json.load(f)["token"]
                s = socket.socket(socket.AF_UNIX)
                s.connect(sock_path)
                break
            except (OSError, ValueError, KeyError):
                if not started:
                    subprocess.run(["systemctl", "--user", "start", "--no-block", self.DESK_UNIT])
                    started = True
                if time.time() > deadline:
                    return {"ok": False, "error": "el escritorio de Claude no arrancó a tiempo"}
                time.sleep(0.5)
        try:
            f = s.makefile("rw")
            f.write(json.dumps({"id": 1, "token": token, "cmd": req.get("cmd"), "args": req.get("args") or {},
                                "client": f"{client} (vía escritorio principal)"}) + "\n")
            f.flush()
            line = f.readline()
        finally:
            s.close()
        if not line:
            return {"ok": False, "error": "el escritorio de Claude se cerró a mitad de la orden"}
        resp = json.loads(line)
        resp.pop("id", None)
        return resp

    # ------------------------------------------------------------ pantallas permitidas

    def set_screens(self, connector):
        connector = connector or "all"
        if connector != "all" and connector not in [m["connector"] for m in screen.monitors()]:
            raise ValueError(f"no hay ninguna pantalla {connector}")
        self.cfg["screens"] = connector
        self._write_config(self.cfg)
        self.audit({"evento": "pantallas", "valor": connector})
        self._emit_props(Screens=connector)

    def allowed_monitor(self):
        """None si Claude puede usar todas las pantallas; si no, el monitor elegido por el usuario."""
        sel = self.cfg.get("screens", "all")
        if sel == "all":
            return None
        for m in screen.monitors():
            if m["connector"] == sel:
                return m
        raise PermissionError(f"La pantalla que el usuario eligió para ti ({sel}) no está conectada. "
                              "Pídele que elija otra en el interruptor.")

    @staticmethod
    def _inside(m, x, y):
        return m["x"] <= x < m["x"] + m["width"] and m["y"] <= y < m["y"] + m["height"]

    def _limit_msg(self, m):
        return (f"El usuario solo te deja usar la pantalla {m['connector']} (monitor {m['index']}: x {m['x']}–"
                f"{m['x'] + m['width'] - 1}, y {m['y']}–{m['y'] + m['height'] - 1}).")

    def check_point(self, x, y):
        m = self.allowed_monitor()
        if m and not self._inside(m, x, y):
            raise PermissionError(f"Ese punto ({x},{y}) está fuera de tu pantalla. " + self._limit_msg(m))

    def window_allowed(self, w):
        m = self.allowed_monitor()
        if not m or not w.get("frame_rect"):
            return True
        x, y, ww, hh = w["frame_rect"]
        return self._inside(m, x + ww // 2, y + hh // 2)

    def check_window(self, w, what="esa ventana"):
        if not self.window_allowed(w):
            raise PermissionError(f"Me niego: {what} está en otra pantalla. " + self._limit_msg(self.allowed_monitor()))

    def check_focused_window(self):
        """Antes de teclear: la ventana con el foco tiene que estar en la pantalla permitida."""
        if not self.allowed_monitor() or not self.extension_present:
            return
        focused = next((w for w in self.shell_call("ListWindows") if w.get("focused")), None)
        if focused:
            self.check_window(focused, f"la ventana con el foco («{focused.get('title')}»)")

    def check_ref_window(self, ref):
        if not self.allowed_monitor() or not self.extension_present:
            return
        w = self._window_of_ref(ref)
        if w:
            self.check_window(w, "la ventana de ese elemento")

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
        """Bloquea (en el hilo del cliente) hasta que el usuario reanude. Devuelve los segundos esperados."""
        t0 = time.time()
        self.waiting_clients = getattr(self, "waiting_clients", 0) + 1
        self.status_text = "En pausa: Claude espera a que reanudes"
        self._emit_props(Status=self.status_text)
        try:
            while self.paused.is_set():
                self.resumed.wait(1.0)
        finally:
            self.waiting_clients -= 1
        return round(time.time() - t0, 1)

    def begin_action(self, desc):
        self.acting_until = time.time() + 3600
        self.status_text = f"Actuando: {desc}"
        if not self.acting:
            self.acting = True
            self._emit_props(Acting=True, Status=self.status_text)
        else:
            self._emit_props(Status=self.status_text)
        self.ensure_panel()

    def end_action(self):
        self.acting_until = time.time() + 0.8  # deja la señal visible un momento

    def _mirror_main_pause(self):
        """El interruptor principal (barra superior, tecla Pausa) también pausa el escritorio de Claude."""
        now = time.time()
        if now - getattr(self, "_mirror_t", 0) < 1:
            return
        self._mirror_t = now
        try:
            with open(os.path.join(HOME, ".config", "claude-desktop-control", "config.json")) as f:
                main_paused = bool(json.load(f).get("paused"))
        except (OSError, ValueError):
            return
        if main_paused and not self.paused.is_set():
            self._mirrored = True
            self.set_paused(True, source="interruptor principal")
        elif not main_paused and getattr(self, "_mirrored", False) and self.paused.is_set():
            self._mirrored = False
            self.set_paused(False, source="interruptor principal")

    def _tick(self):
        if CLAUDE_DESKTOP:
            self._mirror_main_pause()
        if self.acting and time.time() > self.acting_until:
            self.acting = False
            self.status_text = "En pausa" if self.paused.is_set() else "En espera"
            self._emit_props(Acting=False, Status=self.status_text)
        return True

    def _on_shell_appeared(self, *_):
        self.extension_present = True
        log("extensión de GNOME Shell presente: uso su interruptor y su lista de ventanas")
        # La app «Control de Claude» sigue abierta si el usuario la está usando.

    def _on_shell_vanished(self, *_):
        self.extension_present = False

    def ensure_panel(self):
        """Sin extensión, muestra la ventanita con el interruptor de pausa.
        En el escritorio de Claude, el «panel» es el visor que el usuario ve en su propio escritorio."""
        if CLAUDE_DESKTOP:
            return  # la app «Control de Claude» del usuario ya muestra este escritorio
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

    # ------------------------------------------------------------ extensión de GNOME Shell

    def shell_call(self, method, args=None, sig=None):
        if not self.extension_present:
            return None
        bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        res = bus.call_sync(SHELL_NAME, SHELL_PATH, SHELL_IFACE, method, args, GLib.VariantType(sig or "(s)"),
                            0, 5000, None)
        return json.loads(res.unpack()[0])

    # ------------------------------------------------------------ dispositivos

    def devices(self):
        if self.kbd is None and CLAUDE_DESKTOP:
            # Nunca uinput aquí: llegaría al escritorio del usuario.
            if not self.extension_present:
                raise RuntimeError("el escritorio de Claude aún no está listo (falta su extensión)")
            import shellinput
            self.kbd, self.ptr = shellinput.Keyboard(), shellinput.Pointer()
        if self.kbd is None:
            try:
                import uinput
                self.kbd = uinput.Keyboard()
                self.ptr = uinput.Pointer()
                time.sleep(0.4)  # GNOME tarda un poco en adoptar los dispositivos nuevos
                self.uinput_error = None
            except PermissionError:
                self.uinput_error = ("sin permiso para /dev/uinput: ejecuta scripts/permiso-uinput.sh "
                                     "(pide tu contraseña una vez) y vuelve a intentarlo")
                raise RuntimeError(self.uinput_error)
            except FileNotFoundError:
                self.uinput_error = "no existe /dev/uinput: ejecuta scripts/permiso-uinput.sh"
                raise RuntimeError(self.uinput_error)
        return self.kbd, self.ptr

    # ------------------------------------------------------------ comprobaciones de seguridad

    def check_sensitive(self, point=None):
        reason = self.a11y.sensitive_reason()
        if reason:
            raise PermissionError(f"Me niego: {reason}. Eso debe hacerlo el usuario.")
        if self.extension_present:
            try:
                st = self.shell_call("SensitiveState", GLib.Variant("(ii)", tuple(point)) if point else
                                     GLib.Variant("(ii)", (-1, -1)))
            except Exception:
                st = None
            if st:
                if st.get("dialogs"):
                    raise PermissionError("Me niego: hay un diálogo del sistema abierto (%s). Eso debe hacerlo el "
                                          "usuario." % ", ".join(st["dialogs"]))
                if st.get("point_on_control_bar"):
                    raise PermissionError("Me niego: ese punto es la barra de control del usuario (pausa/sudo).")
                for key in ("focus_wm_class", "point_wm_class"):
                    if (st.get(key) or "").lower() in SENSITIVE_WM:
                        raise PermissionError(f"Me niego: la ventana es un diálogo de permisos ({st[key]}).")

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
            raise PermissionError("Me niego: la terminal está pidiendo una contraseña. Debe escribirla el usuario.")

    # ------------------------------------------------------------ entrada

    def _norm(self, x, y):
        sw, sh = screen.stage_size()
        if not (0 <= x < sw and 0 <= y < sh):
            raise ValueError(f"({x}, {y}) está fuera del escritorio ({sw}x{sh})")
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
            raise ValueError("button debe ser left, right o middle")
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
                    raise PausedMidway("pausaste a mitad del arrastre (el botón se soltó)")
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
            raise ValueError("texto demasiado largo (máx. 20000 caracteres)")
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
                    raise PausedMidway(f"pausaste cuando había escrito {i} de {len(text)} caracteres")
                if i and i % 200 == 0:
                    self.check_sensitive()
                k = km.for_char(ch)
                if k:
                    self._tap(k[0], k[1])
                else:
                    # Unicode por Ctrl+Shift+U (GTK/IBus): funciona en apps GTK y en la mayoría con IBus.
                    fallback += 1
                    # Despacio: si la app acaba de abrirse, su método de entrada tarda en reaccionar.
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
        """Escritorio de Claude: el texto con caracteres que no están en la distribución se pega desde
        su propio portapapeles (aparte del del usuario), que es más fiable que Ctrl+Shift+U."""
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
        return {"typed": len(text), "method": f"pegado ({combo}) desde el portapapeles del escritorio de Claude",
                "layout": km.layout}

    def cmd_key(self, keys_combo, repeat=1):
        self.check_sensitive()
        self.check_focused_window()
        mods, code = keys.parse_combo(keys_combo)
        if code == 119 or (code == keys.keymap().for_char("p")[0] and keys.KEY_LEFTCTRL in mods and
                           keys.KEY_LEFTALT in mods):
            raise PermissionError("Me niego: esa tecla es el atajo de pausa del usuario.")
        if code == keys.NAMED["enter"] or len(mods) == 0:
            self.check_terminal_prompt()
        kbd, _ = self.devices()
        try:
            for _ in range(max(1, min(int(repeat), 50))):
                if self.paused.is_set():
                    raise PausedMidway("pausaste a mitad de las pulsaciones")
                self._tap(code, mods)
                time.sleep(0.03)
        finally:
            kbd.release_all()
        return {"keys": keys_combo, "repeat": repeat}

    # ------------------------------------------------------------ ventanas y apps

    def cmd_windows(self):
        if self.extension_present:
            try:
                wins = self.shell_call("ListWindows")
                m = self.allowed_monitor()
                if m:
                    return {"source": "extensión", "note": self._limit_msg(m) + " Solo se listan sus ventanas.",
                            "windows": [w for w in wins if self.window_allowed(w)]}
                return {"source": "extensión", "windows": wins}
            except Exception as e:
                log(f"la extensión falló en ListWindows: {e}")
        return {"source": "accesibilidad (sin posiciones; instala la extensión para tenerlas)",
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
                raise ValueError("no encontré esa ventana")
            if (target.get("wm_class") or "").lower() in SENSITIVE_WM:
                raise PermissionError("Me niego: es un diálogo de permisos")
            self.check_window(target)
            ok = self.shell_call("FocusWindow", GLib.Variant("(t)", (int(target["id"]),)))
            time.sleep(0.3)
            return {"focused": ok, "window": target}
        # Sin extensión: reactivar la app (GNOME presenta su ventana) a partir del árbol de accesibilidad.
        wins = self.a11y.windows()
        target = None
        for w in wins:
            if (ref and w["ref"] == ref) or (title and title.lower() in w["title"].lower()):
                target = w
                break
        if not target:
            raise ValueError("no encontré esa ventana (sin extensión solo puedo buscar por title o ref)")
        if target["app"] in a11y_mod.SENSITIVE_APPS:
            raise PermissionError("Me niego: es un diálogo de permisos")
        info = apps.resolve(target["app"])
        ok = self._activate_via_overview(info, target["app"])
        return {"focused": ok, "method": "búsqueda de Actividades (Super + nombre + Enter); sin la extensión "
                "GNOME trae la ventana más reciente de esa app", "app": info.get_id(), "window": target}

    def _activate_via_overview(self, info, a11y_app):
        """Sin extensión, GNOME no deja que un servicio enfoque ventanas; pero sí obedece al teclado:
        Super abre Actividades, se escribe el nombre de la app y Enter activa su ventana."""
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
            raise PermissionError("Me niego a abrir esa aplicación")
        return {"launched": apps.launch(app, files)}

    # ------------------------------------------------------------ accesibilidad

    def cmd_a11y_click(self, ref, button="left", count=1):
        """Clic físico en el centro de un elemento (necesita la extensión para conocer la posición)."""
        if not self.extension_present:
            raise RuntimeError("necesito la extensión de GNOME Shell para saber dónde está la ventana; "
                               "usa a11y_action o haz una captura y click con coordenadas")
        acc = self.a11y.get(ref)
        ext = self.a11y.extents(acc)
        if not ext:
            raise ValueError(f"{ref} no tiene posición en pantalla")
        match = self._window_of_ref(ref)
        if not match:
            raise RuntimeError("no pude relacionar el elemento con una ventana")
        # GTK4 da las posiciones relativas al marco visible (sin sombra).
        bx, by = match["frame_rect"][:2]
        x = bx + ext[0] + ext[2] // 2
        y = by + ext[1] + ext[3] // 2
        res = self.cmd_click(x, y, button, count)
        res["element"] = self.a11y.describe(acc, with_ref=False)
        return res

    # ------------------------------------------------------------ modo sudo (ayudante root)

    def root_active(self):
        return self.root is not None and self.root.poll() is None

    def root_start(self):
        """Arranca rootd con pkexec: GNOME muestra su diálogo y el usuario escribe la contraseña."""
        with self.root_lock:
            if self.root_active():
                return {"active": True, "already": True}
            p = subprocess.Popen(["pkexec", sys.executable, os.path.join(HERE, "rootd.py")],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True, bufsize=1, start_new_session=True)
            self.status_text = "Esperando tu contraseña de administrador (diálogo de GNOME)"
            self._emit_props(Status=self.status_text)
            line = p.stdout.readline()  # bloquea hasta que el usuario autentica o cancela
            try:
                ready = json.loads(line).get("ready") if line else False
            except ValueError:
                ready = False
            if not ready:
                err = (p.stderr.read() or "").strip()
                p.wait(timeout=5)
                self.audit({"evento": "sudo_rechazado", "rc": p.returncode})
                raise PermissionError("No se activó el modo sudo: el usuario canceló o falló la contraseña "
                                      f"(pkexec rc={p.returncode}{', ' + err[:200] if err else ''}).")
            self.root = p
            self.audit({"evento": "sudo_activo", "pid": p.pid})
            self._emit_props(RootActive=True)
            return {"active": True}

    def root_stop(self, source):
        with self.root_lock:
            p, self.root = self.root, None
            if p is None:
                return {"active": False}
            try:
                p.stdin.close()  # rootd termina al cerrarse su entrada
                p.wait(timeout=10)
            except Exception:
                pass
            self.audit({"evento": "sudo_cerrado", "origen": source})
            self._emit_props(RootActive=False)
            return {"active": False}

    def root_run(self, command, timeout=600):
        if not self.root_active():
            raise PermissionError("El modo sudo no está activo: usa sudo_start (el usuario escribe su contraseña).")
        with self.root_io_lock:
            rid = self.root_next_id
            self.root_next_id += 1
            self.root.stdin.write(json.dumps({"id": rid, "command": command, "timeout": timeout}) + "\n")
            self.root.stdin.flush()
            line = self.root.stdout.readline()
        if not line:
            self.root_stop("ayudante terminado")
            raise RuntimeError("el ayudante de root terminó inesperadamente")
        return json.loads(line)

    def mcp_connected(self, delta):
        self.mcp_clients += delta
        if self.mcp_clients <= 0 and self.root_active():
            # «Dura hasta que la app se cierra»: sin ningún Claude conectado, el modo sudo se cierra.
            def later():
                time.sleep(15)
                if self.mcp_clients <= 0:
                    self.root_stop("se cerró la app de Claude")
            threading.Thread(target=later, daemon=True).start()

    # ------------------------------------------------------------ capturas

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
            raise RuntimeError("el escritorio de Claude aún no está listo")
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
            raise PausedMidway("pausaste durante la tira de cómic")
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

    # ------------------------------------------------------------ despacho

    def status(self):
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
                "uinput": "ok" if self.kbd else (self.uinput_error or "se crea al primer uso"),
                "uinput_access": os.access("/dev/uinput", os.W_OK),
                "keyboard_layout": layout, "sudo_active": self.root_active(),
                "screens": self.cfg.get("screens", "all"),
                "where": "su propio escritorio (aparte; el usuario sigue en el suyo)" if self.where() == "claude"
                else "el escritorio del usuario", "pointer": self.pointer_pos, "log": LOG_FILE,
                "screenshots_dir": SHOTS_DIR}

    def run_command(self, cmd, a):
        if cmd in ("screenshot", "series"):
            mon = a.get("monitor")
            allowed = self.allowed_monitor()
            if allowed:
                if mon not in (None, "all") and int(mon) != allowed["index"]:
                    raise PermissionError("Ese monitor no es tuyo. " + self._limit_msg(allowed))
                r = a.get("region")
                if r:
                    if not (self._inside(allowed, r["x"], r["y"]) and
                            self._inside(allowed, r["x"] + r["width"] - 1, r["y"] + r["height"] - 1)):
                        raise PermissionError("Esa región sale de tu pantalla. " + self._limit_msg(allowed))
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
                raise PermissionError("Me niego: es un campo de contraseña")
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
                raise PermissionError("Me niego: es un diálogo de permisos")
            return {"ok": self.a11y.set_text(a["ref"], a["text"])}
        if cmd in ("sudo_start", "sudo_run", "sudo_stop") and CLAUDE_DESKTOP:
            raise PermissionError("El modo sudo no está en el escritorio de Claude: usa el servidor desktop-control.")
        if cmd == "sudo_start":
            return self.root_start()
        if cmd == "sudo_run":
            return self.root_run(a["command"], int(a.get("timeout", 600)))
        if cmd == "sudo_stop":
            return self.root_stop("Claude")
        if cmd == "focused":
            return {"focused": self.a11y.focused_info()}
        raise ValueError(f"orden desconocida: {cmd}")

    def handle(self, req, client):
        cmd = req.get("cmd")
        a = req.get("args") or {}
        t0 = time.time()
        summary = {k: (v[:200] + "…" if isinstance(v, str) and len(v) > 200 else v) for k, v in a.items()}
        entry = {"cliente": client, "orden": cmd, "args": summary}
        try:
            if cmd == "status":
                return {"ok": True, "result": self.status()}
            if cmd == "pause":
                self.set_paused(True, source=f"cliente {client}")
                return {"ok": True, "result": {"paused": True}}
            if cmd == "frame":
                # Imagen para el visor del escritorio de Claude: no cuenta como acción ni se registra.
                return {"ok": True, "result": self.cmd_frame()}
            if cmd == "log":
                n = int(a.get("lines", 30))
                with open(LOG_FILE) as f:
                    return {"ok": True, "result": {"lines": f.read().splitlines()[-n:]}}
            if self.paused.is_set():
                # En pausa no se falla: se espera a que el usuario reanude.
                waited = self.wait_resume(client)
                entry["espera_pausa_s"] = waited
                if cmd in INPUT_CMDS or cmd in ("sudo_run", "sudo_start"):
                    raise PermissionError(RESUMED_MSG)
            if self.where() == "claude" and cmd not in self.LOCAL_CMDS:
                # El usuario eligió que Claude trabaje en su propio escritorio.
                resp = self.forward(req, client)
                entry.update(ok=resp.get("ok"), destino="escritorio de Claude", ms=int((time.time() - t0) * 1000))
                if not resp.get("ok"):
                    entry["error"] = resp.get("error")
                return resp
            self.begin_action(f"{cmd} {json.dumps(summary, ensure_ascii=False)[:80]}")
            try:
                if cmd in ("screenshot", "series", "sudo_start", "sudo_run", "sudo_stop"):
                    # Fuera del hilo principal: la respuesta del portal llega por el bucle principal.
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
            msg = (f"Interrumpido: {e}. Se reanudó tras {waited} s de pausa; la pantalla pudo cambiar. "
                   "Toma una captura nueva antes de seguir.")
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
        """Ejecuta fn en el hilo principal (AT-SPI no es seguro entre hilos), de una en una."""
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
            raise RuntimeError("la acción tardó demasiado")
        if "e" in box:
            raise box["e"]
        return box["r"]

    # ------------------------------------------------------------ servidor

    def serve(self):
        if os.path.exists(SOCK_PATH):
            try:
                s = socket.socket(socket.AF_UNIX)
                s.connect(SOCK_PATH)
                s.close()
                log("ya hay un daemon escuchando; salgo")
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
                try:
                    for line in self.rfile:
                        try:
                            req = json.loads(line)
                        except ValueError:
                            break
                        ok_token = hmac.compare_digest(str(req.get("token", "")), daemon.cfg["token"])
                        if ok_token and not is_mcp and str(req.get("client", "")).startswith("mcp"):
                            # Cuenta los Claude conectados: el modo sudo se cierra cuando no queda ninguno.
                            is_mcp = True
                            daemon.mcp_connected(+1)
                        if not ok_token:
                            resp = {"ok": False, "error": "token incorrecto"}
                        else:
                            req["_peer_pid"] = pid
                            resp = daemon.handle(req, req.get("client") or f"pid {pid}")
                        resp["id"] = req.get("id")
                        self.wfile.write((json.dumps(resp, ensure_ascii=False) + "\n").encode())
                        self.wfile.flush()
                finally:
                    if is_mcp:
                        daemon.mcp_connected(-1)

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
            log("no hay bus de accesibilidad: funciones a11y desactivadas hasta que vuelva")
        self.audit({"evento": "inicio", "version": VERSION, "pid": os.getpid()})
        log(f"escuchando en {SOCK_PATH}")

        def stop(*_):
            self.audit({"evento": "fin"})
            for dev in (self.kbd, self.ptr):
                try:
                    dev and dev.release_all()
                    dev and dev.close()
                except Exception:
                    pass
            if self.panel and self.panel.poll() is None:
                self.panel.terminate()
            self.root_stop("fin del daemon")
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
