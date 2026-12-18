#!/usr/bin/env python3
"""App «Claude Linux Desktop»: lo mínimo, en una ventana.

1. Un interruptor: encendido (Claude puede usar la computadora) o apagado (no puede hacer nada).
2. Dónde trabaja Claude: en el escritorio del usuario o en su propio escritorio aparte
   (con su propio ratón y teclado). En el segundo caso se ve aquí en directo lo que hace.

Lo demás (pantallas permitidas, registro de acciones) va en el menú ☰. «Cerrar sudo» aparece solo
mientras el modo sudo está activo. Una sola instancia: abrirla otra vez la trae al frente.
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, Gio, GLib, Gtk  # noqa: E402

APP_ID = "local.ClaudeDesktopControl.App"
BUS_NAME = "local.ClaudeDesktopControl"
OBJ_PATH = "/local/ClaudeDesktopControl"
IFACE = "local.ClaudeDesktopControl"
MAIN_UNIT = "claude-desktop-control.service"
DESK_UNIT = "claude-desktop-control-escritorio.service"
DESK_RUN = os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"),
                        "claude-desktop-control-escritorio")
DESK_CONFIG = os.path.expanduser("~/.config/claude-desktop-control/escritorio/config.json")
FRAME_INTERVAL = 0.35

CSS = b"""
.cdc-big { font-size: 15pt; font-weight: bold; }
.cdc-status { color: alpha(currentColor, 0.75); }
.cdc-acting { color: #c01c28; font-weight: bold; }
.cdc-view { background-color: #1e1e1e; border-radius: 8px; }
.cdc-q { font-weight: bold; }
"""


class DeskClient:
    """Pide al escritorio de Claude la imagen para mostrarla (solo mirar)."""

    def __init__(self):
        self.sock = None

    def frame(self):
        if self.sock is None:
            self.token = json.load(open(DESK_CONFIG))["token"]
            self.sock = socket.socket(socket.AF_UNIX)
            self.sock.settimeout(10)
            self.sock.connect(os.path.join(DESK_RUN, "cdcd.sock"))
            self.f = self.sock.makefile("rw")
        try:
            self.f.write(json.dumps({"id": 1, "token": self.token, "cmd": "frame", "client": "app"}) + "\n")
            self.f.flush()
            line = self.f.readline()
        except OSError:
            line = ""
        if not line:
            self.close()
            raise ConnectionError("arrancando…")
        r = json.loads(line)
        if not r.get("ok"):
            raise RuntimeError(r.get("error"))
        return r["result"]

    def close(self):
        try:
            self.sock and self.sock.close()
        except OSError:
            pass
        self.sock = None


class Window(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Claude Linux Desktop")
        self.set_default_size(380, -1)
        self.set_icon_name(APP_ID)
        prov = Gtk.CssProvider()
        prov.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(self.get_screen(), prov, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        # Barra de título con el menú de lo secundario.
        bar = Gtk.HeaderBar(show_close_button=True, title="Claude Linux Desktop")
        self.set_titlebar(bar)
        self.menu_btn = Gtk.MenuButton()
        self.menu_btn.add(Gtk.Image.new_from_icon_name("open-menu-symbolic", Gtk.IconSize.BUTTON))
        bar.pack_end(self.menu_btn)
        self._build_menu()

        outer = Gtk.Box(spacing=14, border_width=14)
        self.add(outer)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_size_request(340, -1)
        outer.pack_start(box, False, False, 0)

        # 1. Encendido / apagado
        row = Gtk.Box(spacing=12)
        self.big = Gtk.Label(label="Apagado", xalign=0)
        self.big.get_style_context().add_class("cdc-big")
        row.pack_start(self.big, True, True, 0)
        self.switch = Gtk.Switch(valign=Gtk.Align.CENTER)
        self.switch.connect("state-set", self.on_switch)
        row.pack_end(self.switch, False, False, 0)
        box.pack_start(row, False, False, 0)
        self.status = Gtk.Label(label="Conectando…", xalign=0.5)
        self.status.set_line_wrap(True)
        self.status.set_max_width_chars(42)
        self.status.get_style_context().add_class("cdc-status")
        box.pack_start(self.status, False, False, 0)

        # 2. Dónde trabaja
        q = Gtk.Label(label="¿Dónde trabaja Claude?", xalign=0)
        q.get_style_context().add_class("cdc-q")
        box.pack_start(q, False, False, 6)
        self.r_mine = Gtk.RadioButton.new_with_label(None, "En mi escritorio (usa mi ratón y mis pantallas)")
        self.r_own = Gtk.RadioButton.new_with_label_from_widget(
            self.r_mine, "En su propio escritorio (yo sigo con lo mío)")
        for r in (self.r_mine, self.r_own):
            r.connect("toggled", self.on_where)
            box.pack_start(r, False, False, 0)

        self.sudo_btn = Gtk.Button(label="Cerrar modo sudo (root activo)")
        self.sudo_btn.get_style_context().add_class("destructive-action")
        self.sudo_btn.connect("clicked", self.on_stop_root)
        self.sudo_btn.set_no_show_all(True)
        box.pack_end(self.sudo_btn, False, False, 0)

        # Vista en directo del escritorio de Claude
        self.view = Gtk.Image()
        self.view_box = Gtk.EventBox()
        self.view_box.get_style_context().add_class("cdc-view")
        self.view_box.add(self.view)
        self.view_box.set_size_request(760, 428)
        self.view_box.set_no_show_all(True)
        self.view.show()
        outer.pack_start(self.view_box, True, True, 0)

        self.updating = False
        self.proxy = None
        self.alive = True
        self.show_view = False
        self.desk = DeskClient()
        Gio.DBusProxy.new_for_bus(Gio.BusType.SESSION, Gio.DBusProxyFlags.DO_NOT_AUTO_START, None,
                                  BUS_NAME, OBJ_PATH, IFACE, None, self.on_proxy)
        self.connect("destroy", lambda *_: setattr(self, "alive", False))
        threading.Thread(target=self.frames, daemon=True).start()

    def _build_menu(self):
        pop = Gtk.Popover()
        mbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, border_width=12)
        mbox.pack_start(Gtk.Label(label="Pantallas que puede usar en mi escritorio:", xalign=0), False, False, 0)
        self.screens = Gtk.ComboBoxText()
        self.screens.connect("changed", self.on_screens)
        mbox.pack_start(self.screens, False, False, 0)
        log = Gtk.ModelButton(text="Ver registro de acciones")
        log.connect("clicked", self.on_log)
        mbox.pack_start(log, False, False, 0)
        mbox.show_all()
        pop.add(mbox)
        self.menu_btn.set_popover(pop)

    # ---------------------------------------------------------------- daemon

    def on_proxy(self, _src, res):
        self.proxy = Gio.DBusProxy.new_for_bus_finish(res)
        self.proxy.connect("g-properties-changed", lambda *_: self.refresh())
        self.proxy.connect("notify::g-name-owner", lambda *_: self.refresh())
        self.refresh()

    def running(self):
        return bool(self.proxy and self.proxy.get_name_owner())

    def prop(self, name, default=None):
        v = self.proxy.get_cached_property(name) if self.proxy else None
        return v.unpack() if v is not None else default

    def call(self, method, args=None, timeout=5000):
        try:
            return self.proxy.call_sync(method, args, 0, timeout, None)
        except GLib.Error as e:
            self.status.set_text(f"Error: {e.message}")
            return None

    def set_switch(self, on):
        self.updating = True
        self.switch.set_active(on)
        self.switch.set_state(on)
        self.updating = False
        self.big.set_label("Encendido" if on else "Apagado")

    def refresh(self):
        if not self.running():
            self.set_switch(False)
            self.status.set_text("Apagado: Claude no puede usar la computadora")
            self.set_view(False)
            return
        paused = self.prop("Paused", False)
        acting = self.prop("Acting", False)
        where = self.prop("Where", "usuario") or "usuario"
        self.updating = True
        (self.r_own if where == "claude" else self.r_mine).set_active(True)
        self.fill_screens()
        self.updating = False
        self.sudo_btn.set_visible(bool(self.prop("RootActive", False)))
        sctx = self.status.get_style_context()
        sctx.remove_class("cdc-acting")
        self.set_switch(not paused)
        if paused:
            self.status.set_text("Claude no puede ver ni tocar nada")
        else:
            if acting and where != "claude":
                sctx.add_class("cdc-acting")
                self.status.set_text("● Claude está usando tu computadora")
            else:
                self.status.set_text("Claude puede usar " + ("su propio escritorio" if where == "claude"
                                                             else "tu computadora"))
        self.set_view(where == "claude")

    def set_view(self, on):
        if on == self.show_view:
            return
        self.show_view = on
        self.view_box.set_visible(on)
        if not on:
            self.view.clear()
            self.desk.close()
            self.resize(380, 1)

    def on_switch(self, _sw, on):
        if self.updating:
            return False
        if not self.running():
            if on:
                subprocess.Popen(["systemctl", "--user", "start", MAIN_UNIT])
                self.status.set_text("Encendiendo…")
            return True
        self.call("SetPaused", GLib.Variant("(b)", (not on,)))
        self.refresh()
        return True

    def on_where(self, radio):
        if self.updating or not radio.get_active() or not self.running():
            return
        self.call("SetWhere", GLib.Variant("(s)", ("claude" if radio is self.r_own else "usuario",)))

    def fill_screens(self):
        res = self.call("GetMonitors")
        if not res:
            return
        mons = json.loads(res.unpack()[0])
        self.screens.remove_all()
        self.screens.append("all", "Las dos" if len(mons) == 2 else "Todas")
        for i, m in enumerate(sorted(mons, key=lambda m: (m["x"], m["y"]))):
            where = ("izquierda" if i == 0 else "derecha") if len(mons) == 2 else f"n.º {i + 1}"
            self.screens.append(m["connector"], f"Solo la de la {where}")
        self.screens.set_active_id(self.prop("Screens", "all") or "all")

    def on_screens(self, combo):
        if self.updating or not self.running() or combo.get_active_id() is None:
            return
        self.call("SetScreens", GLib.Variant("(s)", (combo.get_active_id(),)))

    def on_stop_root(self, _b):
        self.call("StopRoot", timeout=15000)

    def on_log(self, _b):
        path = self.prop("LogPath", os.path.expanduser("~/.local/state/claude-desktop-control/acciones.log"))
        subprocess.Popen(["gnome-text-editor", "--new-window", path], start_new_session=True)

    # ---------------------------------------------------------------- vista en directo

    def frames(self):
        while self.alive:
            t0 = time.time()
            if not self.show_view:
                time.sleep(0.4)
                continue
            try:
                r = self.desk.frame()
                GLib.idle_add(self.show_frame, r)
            except Exception:
                GLib.idle_add(self.status.set_text, "Abriendo su escritorio… (tarda unos segundos)")
                time.sleep(1)
            time.sleep(max(0.05, FRAME_INTERVAL - (time.time() - t0)))

    def show_frame(self, r):
        if not self.show_view:
            return False
        alloc = self.view_box.get_allocation()
        try:
            pix = GdkPixbuf.Pixbuf.new_from_file_at_scale(r["path"], max(100, alloc.width),
                                                          max(80, alloc.height), True)
            self.view.set_from_pixbuf(pix)
        except GLib.Error:
            pass
        if not r["paused"]:
            self.status.set_text("● Claude está trabajando en su escritorio" if r["acting"]
                                 else "Claude puede usar su propio escritorio")
        return False


class App(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.win = None

    def do_activate(self):
        if self.win is None:
            self.win = Window(self)
            self.win.show_all()
        self.win.present()


if __name__ == "__main__":
    sys.exit(App().run([sys.argv[0]]))
