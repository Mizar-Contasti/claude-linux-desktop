#!/usr/bin/env python3
""""Claude Linux Desktop" app: the essentials, in one window.

1. A switch: on (Claude can use the computer) or off (it can't do anything).
2. Where Claude works: on the user's desktop or on its own separate desktop
   (with its own mouse and keyboard). In the latter case you watch it live here.

Everything else (allowed screens, action log) is in the ☰ menu. "End sudo mode" only shows
while sudo mode is active. Single instance: opening it again brings it to the front.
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
    """Asks Claude's desktop for the image to display (view only)."""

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
            raise ConnectionError("starting…")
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

        # Title bar with the menu for secondary options.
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

        # 1. On / off
        row = Gtk.Box(spacing=12)
        self.big = Gtk.Label(label="Off", xalign=0)
        self.big.get_style_context().add_class("cdc-big")
        row.pack_start(self.big, True, True, 0)
        self.switch = Gtk.Switch(valign=Gtk.Align.CENTER)
        self.switch.connect("state-set", self.on_switch)
        row.pack_end(self.switch, False, False, 0)
        box.pack_start(row, False, False, 0)
        self.status = Gtk.Label(label="Connecting…", xalign=0.5)
        self.status.set_line_wrap(True)
        self.status.set_max_width_chars(42)
        self.status.get_style_context().add_class("cdc-status")
        box.pack_start(self.status, False, False, 0)

        # 2. Where it works
        q = Gtk.Label(label="Where does Claude work?", xalign=0)
        q.get_style_context().add_class("cdc-q")
        box.pack_start(q, False, False, 6)
        self.r_mine = Gtk.RadioButton.new_with_label(None, "Your desktop (your mouse and screens)")
        self.r_own = Gtk.RadioButton.new_with_label_from_widget(
            self.r_mine, "Its own desktop (you keep working)")
        for r in (self.r_mine, self.r_own):
            r.connect("toggled", self.on_where)
            box.pack_start(r, False, False, 0)

        self.sudo_btn = Gtk.Button(label="End sudo mode (root active)")
        self.sudo_btn.get_style_context().add_class("destructive-action")
        self.sudo_btn.connect("clicked", self.on_stop_root)
        self.sudo_btn.set_no_show_all(True)
        box.pack_end(self.sudo_btn, False, False, 0)

        # Live view of Claude's desktop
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
        mbox.pack_start(Gtk.Label(label="Screens it can use on your desktop:", xalign=0), False, False, 0)
        self.screens = Gtk.ComboBoxText()
        self.screens.connect("changed", self.on_screens)
        mbox.pack_start(self.screens, False, False, 0)
        log = Gtk.ModelButton(text="View action log")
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
        self.big.set_label("On" if on else "Off")

    def refresh(self):
        if not self.running():
            self.set_switch(False)
            self.status.set_text("Off: Claude can't use your computer")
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
            self.status.set_text("Claude can't see or touch anything")
        else:
            if acting and where != "claude":
                sctx.add_class("cdc-acting")
                self.status.set_text("● Claude is using your computer")
            else:
                self.status.set_text("Claude can use " + ("its own desktop" if where == "claude"
                                                          else "your computer"))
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
                self.status.set_text("Turning on…")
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
        self.screens.append("all", "Both" if len(mons) == 2 else "All")
        for i, m in enumerate(sorted(mons, key=lambda m: (m["x"], m["y"]))):
            where = ("the left one" if i == 0 else "the right one") if len(mons) == 2 else f"no. {i + 1}"
            self.screens.append(m["connector"], f"Only {where}")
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

    # ---------------------------------------------------------------- live view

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
                GLib.idle_add(self.status.set_text, "Opening its desktop… (takes a few seconds)")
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
            self.status.set_text("● Claude is working on its desktop" if r["acting"]
                                 else "Claude can use its own desktop")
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
