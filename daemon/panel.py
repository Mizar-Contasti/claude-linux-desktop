#!/usr/bin/env python3
""""Claude Linux Desktop" window (GTK 4 + libadwaita, native GNOME look).

Normally everything lives in the top-bar menu (GNOME extension). This window is the fallback
and the place to watch Claude's own desktop live.

- Main switch: on (Claude can use the computer) or off (it can't do anything).
- Where Claude works: on the user's desktop or on its own separate desktop (one per Claude session).
- The Claude sessions that are connected, what each one is doing, and a pause per session.
- Screens (only for the user's desktop) and the action log.
- A banner while sudo mode is active, with a button to end it.
Single instance: opening it again brings it to the front.
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Adw, Gdk, GdkPixbuf, Gio, GLib, Gtk  # noqa: E402

APP_ID = "local.ClaudeDesktopControl.App"
BUS_NAME = "local.ClaudeDesktopControl"
OBJ_PATH = "/local/ClaudeDesktopControl"
IFACE = "local.ClaudeDesktopControl"
MAIN_UNIT = "claude-desktop-control.service"


def desk_run(key):
    return os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"),
                        f"claude-desktop-control-escritorio-{key}")


def desk_config(key):
    return os.path.expanduser(f"~/.config/claude-desktop-control/escritorio/{key}/config.json")


FRAME_INTERVAL = 0.35

# Claude's accent on top of the system style (libadwaita 1.6+ CSS variables).
CSS = """
:root {
  --accent-bg-color: #d97757;
  --accent-fg-color: #ffffff;
  --accent-color: #c4613f;
}
:root.dark, .dark-accent { --accent-color: #e8957a; }
.hero-title { font-size: 15pt; font-weight: 800; }
.state-pill {
  border-radius: 99px; padding: 3px 12px; font-weight: 700; font-size: 9pt;
  background-color: alpha(currentColor, 0.10);
}
.state-pill.on { background-color: alpha(#d97757, 0.18); color: var(--accent-color); }
.state-pill.acting { background-color: #d97757; color: #ffffff; }
.live-view {
  border-radius: 10px; background-color: #1d1d20;
  box-shadow: 0 0 0 1px alpha(currentColor, 0.12);
}
.live-tile { padding: 0; margin: 0; min-width: 0; min-height: 0; border-radius: 10px; }
.enlarge-badge {
  margin: 5px; padding: 3px; border-radius: 6px; color: #ffffff;
  background-color: rgba(0, 0, 0, 0.55); -gtk-icon-size: 12px;
}
"""


class DeskClient:
    """Asks one session's own desktop for the image to display (view only)."""

    def __init__(self):
        self.sock = None
        self.key = None

    def frame(self, key):
        if key != self.key:
            self.close()
            self.key = key
        if self.sock is None:
            self.token = json.load(open(desk_config(key)))["token"]
            self.sock = socket.socket(socket.AF_UNIX)
            self.sock.settimeout(4)
            self.sock.connect(os.path.join(desk_run(key), "cdcd.sock"))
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


class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Claude Linux Desktop")
        self.set_default_size(460, 660)
        self.set_icon_name(APP_ID)

        self.updating = False
        self.proxy = None
        self.alive = True
        self.show_view = False
        self.desk = DeskClient()
        self.sessions = []
        self.sessions_raw = None
        self.view_key = None
        self.view_ok = False

        header = Adw.HeaderBar(show_title=False)
        log_btn = Gtk.Button(icon_name="document-open-recent-symbolic", tooltip_text="Action log")
        log_btn.connect("clicked", self.on_log)
        header.pack_end(log_btn)

        # Sudo banner: only visible while root mode is active.
        self.banner = Adw.Banner(title="Sudo mode is on: Claude can run commands as root",
                                 button_label="End sudo")
        self.banner.connect("button-clicked", self.on_stop_root)

        page = Adw.PreferencesPage()

        # Hero: a fixed 144x81 tile (app icon, or Claude's desktop live), name and state.
        self.tile = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE,
                              width_request=144, height_request=81, valign=Gtk.Align.CENTER)
        self.tile.set_hhomogeneous(True)
        self.tile.set_vhomogeneous(True)
        self.tile.add_named(Gtk.Image(icon_name=APP_ID, pixel_size=84, halign=Gtk.Align.CENTER), "icon")
        self.picture = Gtk.Picture(content_fit=Gtk.ContentFit.COVER, can_shrink=True,
                                   css_classes=["live-view"], width_request=144, height_request=81,
                                   hexpand=False, vexpand=False)
        self.picture.set_overflow(Gtk.Overflow.HIDDEN)
        over = Gtk.Overlay(child=self.picture)
        over.add_overlay(Gtk.Image(icon_name="view-fullscreen-symbolic", css_classes=["enlarge-badge"],
                                   halign=Gtk.Align.END, valign=Gtk.Align.END))
        live_btn = Gtk.Button(child=over, css_classes=["flat", "live-tile"],
                              tooltip_text="Enlarge Claude's desktop")
        live_btn.connect("clicked", self.open_big)
        self.tile.add_named(live_btn, "live")
        hero = Gtk.Box(spacing=16)
        hero.append(self.tile)
        texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, valign=Gtk.Align.CENTER)
        texts.append(Gtk.Label(label="Claude Linux Desktop", css_classes=["hero-title"], xalign=0))
        self.pill = Gtk.Label(label="Connecting…", css_classes=["state-pill"], halign=Gtk.Align.START,
                              ellipsize=3)
        texts.append(self.pill)
        hero.append(texts)
        hero_group = Adw.PreferencesGroup()
        hero_group.add(hero)
        page.add(hero_group)

        # Main switch.
        main = Adw.PreferencesGroup()
        self.switch = Adw.SwitchRow(title="Let Claude use the computer",
                                    subtitle="Pause key or Ctrl+Alt+P turns it off at any time")
        self.switch.connect("notify::active", self.on_switch)
        main.add(self.switch)
        page.add(main)

        # Where it works: one compact segmented toggle; Screens only for the user's desktop.
        where = Adw.PreferencesGroup()
        self.where_toggle = Adw.ToggleGroup(valign=Gtk.Align.CENTER, css_classes=["round"])
        self.where_toggle.add(Adw.Toggle(name="usuario", label="Your desktop",
                                         tooltip="Uses your mouse, keyboard and screens"))
        self.where_toggle.add(Adw.Toggle(name="claude", label="Its own",
                                         tooltip="A separate desktop with its own mouse; you keep working"))
        self.where_toggle.connect("notify::active-name", self.on_where)
        works = Adw.ActionRow(title="Works on")
        works.add_suffix(self.where_toggle)
        where.add(works)
        self.screens = Adw.ComboRow(title="Screens")
        self.screens_ids = []
        self.screens.connect("notify::selected", self.on_screens)
        where.add(self.screens)
        page.add(where)

        # Connected Claude sessions: name, desktop, what it is doing, and a pause for each one.
        self.sess_group = Adw.PreferencesGroup(title="Claude sessions")
        self.sess_rows = []
        page.add(self.sess_group)
        self.big = None
        self.big_picture = None

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(header)
        toolbar.add_top_bar(self.banner)
        toolbar.set_content(page)
        self.set_content(toolbar)

        Gio.DBusProxy.new_for_bus(Gio.BusType.SESSION, Gio.DBusProxyFlags.DO_NOT_AUTO_START, None,
                                  BUS_NAME, OBJ_PATH, IFACE, None, self.on_proxy)
        self.connect("close-request", self.on_close)
        threading.Thread(target=self.frames, daemon=True).start()

    def on_close(self, *_):
        self.alive = False
        return False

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
            self.set_pill(f"Error: {e.message}")
            return None

    def set_pill(self, text, kind=None):
        self.pill.set_label(text)
        for c in ("on", "acting"):
            self.pill.remove_css_class(c)
        if kind:
            self.pill.add_css_class(kind)

    def set_switch(self, on):
        self.updating = True
        self.switch.set_active(on)
        self.updating = False

    def refresh(self):
        if not self.running():
            self.set_switch(False)
            self.set_pill("Off · service not running")
            self.banner.set_revealed(False)
            self.set_view(False)
            return
        paused = self.prop("Paused", False)
        acting = self.prop("Acting", False)
        where = self.prop("Where", "usuario") or "usuario"
        self.updating = True
        self.where_toggle.set_active_name(where)
        self.fill_screens()
        self.updating = False
        self.screens.set_visible(where != "claude")
        self.banner.set_revealed(bool(self.prop("RootActive", False)))
        self.set_switch(not paused)
        if paused:
            self.set_pill("Off · Claude can't see or touch anything")
        elif acting and where != "claude":
            self.set_pill("● Using your computer", "acting")
        else:
            self.set_pill("On · " + ("its own desktop" if where == "claude" else "your desktop"), "on")
        self.fill_sessions(where)
        if where == "claude" and not paused:
            n = sum(1 for x in self.sessions if x["connected"])
            if n > 1:
                self.set_pill(f"On · {n} sessions, each on its own desktop", "on")
        self.set_view(where == "claude" and self.view_key is not None)

    # ---------------------------------------------------------------- sessions

    def fill_sessions(self, where):
        raw = self.prop("Sessions", "[]") or "[]"
        try:
            self.sessions = json.loads(raw)
        except ValueError:
            self.sessions = []
        keys = [x["key"] for x in self.sessions]
        if self.view_key not in keys:
            self.view_key = keys[0] if keys else None
            self.view_ok = False
        state = (raw, where, self.view_key)
        if state == self.sessions_raw:
            return
        self.sessions_raw = state
        for r in self.sess_rows:
            self.sess_group.remove(r)
        self.sess_rows = []
        self.sess_group.set_visible(bool(self.sessions))
        self.sess_group.set_description("Click one to watch its desktop" if where == "claude" and
                                        len(self.sessions) > 1 else None)
        for x in self.sessions:
            desk = "Its own desktop" if where == "claude" else "Your desktop"
            if not x["connected"]:
                what = "Closed"
            elif x["paused"]:
                what = "Paused by you"
            else:
                what = x["status"] or "Idle"
            row = Adw.ActionRow(title=GLib.markup_escape_text(x["title"] or "Claude Code"),
                                subtitle=GLib.markup_escape_text(f"{desk} · {what}"),
                                subtitle_lines=1, title_lines=1)
            if where == "claude":
                watching = x["key"] == self.view_key
                row.add_prefix(Gtk.Image(icon_name="view-reveal-symbolic" if watching else "computer-symbolic",
                                         css_classes=["accent"] if watching else ["dim-label"]))
                row.set_activatable(True)
                row.connect("activated", self.on_session_row, x["key"])
            if x["connected"]:
                btn = Gtk.Button(icon_name="media-playback-start-symbolic" if x["paused"]
                                 else "media-playback-pause-symbolic",
                                 tooltip_text="Let this session continue" if x["paused"] else "Pause only this session",
                                 valign=Gtk.Align.CENTER, css_classes=["flat", "circular"])
                btn.connect("clicked", self.on_session_pause, x["key"], not x["paused"])
                row.add_suffix(btn)
            self.sess_group.add(row)
            self.sess_rows.append(row)

    def on_session_row(self, _row, key):
        if key != self.view_key:
            self.view_key = key
            self.view_ok = False
            self.picture.set_paintable(None)
            self.sessions_raw = None
            self.refresh()

    def on_session_pause(self, _btn, key, want):
        self.call("SetSessionPaused", GLib.Variant("(sb)", (key, want)))

    def session_title(self, key):
        return next((x["title"] for x in self.sessions if x["key"] == key), None) or "Claude"

    def set_view(self, on):
        if on == self.show_view:
            return
        self.show_view = on
        self.tile.set_visible_child_name("live" if on and self.view_ok else "icon")
        if not on:
            self.picture.set_paintable(None)
            self.desk.close()
            if self.big:
                self.big.close()

    def on_switch(self, row, _pspec):
        if self.updating:
            return
        on = row.get_active()
        if not self.running():
            if on:
                subprocess.Popen(["systemctl", "--user", "start", MAIN_UNIT])
                self.set_pill("Turning on…")
            return
        # Only act when the switch differs from the daemon's real state: GTK can re-emit
        # notify::active for changes the app made itself, which caused a pause/resume loop.
        if (not on) == bool(self.prop("Paused", False)):
            return
        if self.call("SetPaused", GLib.Variant("(b)", (not on,))) is not None:
            self.proxy.set_cached_property("Paused", GLib.Variant("b", not on))
        self.refresh()

    def on_where(self, group, _pspec):
        if self.updating or not self.running():
            return
        name = group.get_active_name()
        if name in ("usuario", "claude") and name != (self.prop("Where", "usuario") or "usuario"):
            if self.call("SetWhere", GLib.Variant("(s)", (name,))) is not None:
                self.proxy.set_cached_property("Where", GLib.Variant("s", name))
            self.refresh()

    def fill_screens(self):
        res = self.call("GetMonitors")
        if not res:
            return
        mons = json.loads(res.unpack()[0])
        ids, labels = ["all"], ["Both" if len(mons) == 2 else "All"]
        for i, m in enumerate(sorted(mons, key=lambda m: (m["x"], m["y"]))):
            name = ("Left" if i == 0 else "Right") if len(mons) == 2 else f"Screen {i + 1}"
            ids.append(m["connector"])
            labels.append(f"Only the {name.lower()} one" if len(mons) == 2 else f"Only {name}")
        if ids != self.screens_ids:
            self.screens_ids = ids
            self.screens.set_model(Gtk.StringList.new(labels))
        cur = self.prop("Screens", "all") or "all"
        self.screens.set_selected(ids.index(cur) if cur in ids else 0)

    def on_screens(self, row, _pspec):
        i = row.get_selected()
        if self.updating or not self.running() or i >= len(self.screens_ids):
            return
        if self.screens_ids[i] == (self.prop("Screens", "all") or "all"):
            return
        self.call("SetScreens", GLib.Variant("(s)", (self.screens_ids[i],)))

    def open_big(self, *_):
        if self.big:
            self.big.present()
            return
        self.big = Adw.Window(title=f"Claude's desktop · {self.session_title(self.view_key)}", transient_for=self, default_width=1120,
                              default_height=690)
        tb = Adw.ToolbarView()
        tb.add_top_bar(Adw.HeaderBar())
        self.big_picture = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN, can_shrink=True,
                                       css_classes=["live-view"], margin_start=12, margin_end=12,
                                       margin_bottom=12)
        self.big_picture.set_overflow(Gtk.Overflow.HIDDEN)
        if getattr(self, "last_frame", None):
            self.big_picture.set_paintable(Gdk.Texture.new_from_filename(self.last_frame))
        tb.set_content(self.big_picture)
        self.big.set_content(tb)

        def closed(*_):
            self.big = self.big_picture = None
            return False
        self.big.connect("close-request", closed)
        self.big.present()

    def on_stop_root(self, *_):
        self.call("StopRoot", timeout=15000)

    def on_log(self, *_):
        path = self.prop("LogPath", os.path.expanduser("~/.local/state/claude-desktop-control/acciones.log"))
        subprocess.Popen(["gnome-text-editor", "--new-window", path], start_new_session=True)

    # ---------------------------------------------------------------- live view

    def frames(self):
        while self.alive:
            t0 = time.time()
            if not self.show_view:
                time.sleep(0.4)
                continue
            key = self.view_key
            try:
                r = self.desk.frame(key)
                GLib.idle_add(self.show_frame, r, key)
            except Exception:
                # Not open yet (it opens when that session first acts) or restarted: retry fresh.
                self.desk.close()
                GLib.idle_add(self.no_frame, key)
                time.sleep(1)
            time.sleep(max(0.05, FRAME_INTERVAL - (time.time() - t0)))

    def no_frame(self, key):
        if key != self.view_key:
            return False
        if self.view_ok:
            self.view_ok = False
            self.tile.set_visible_child_name("icon")
        if self.show_view and not bool(self.prop("Paused", False)):
            self.set_pill("On · its desktop opens when Claude acts", "on")
        return False

    def show_frame(self, r, key):
        if not self.show_view or key != self.view_key:
            return False
        if not self.view_ok:
            self.view_ok = True
            self.tile.set_visible_child_name("live")
        try:
            self.last_frame = r["path"]
            thumb = GdkPixbuf.Pixbuf.new_from_file_at_scale(r["path"], 144, 81, False)
            self.picture.set_paintable(Gdk.Texture.new_for_pixbuf(thumb))
            if self.big_picture:
                self.big_picture.set_paintable(Gdk.Texture.new_from_filename(r["path"]))
        except GLib.Error:
            pass
        if not r["paused"]:
            title = self.session_title(key)
            if r["acting"]:
                self.set_pill(f"● {title}", "acting")
            elif sum(1 for x in self.sessions if x["connected"]) <= 1:
                self.set_pill("On · its own desktop", "on")
        return False


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.win = None

    def do_startup(self):
        Adw.Application.do_startup(self)
        prov = Gtk.CssProvider()
        prov.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), prov,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def do_activate(self):
        if self.win is None:
            self.win = Window(self)
        self.win.present()


if __name__ == "__main__":
    sys.exit(App().run([sys.argv[0]]))
