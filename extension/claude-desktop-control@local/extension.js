// Claude Linux Desktop — GNOME Shell extension.
//
// 1. Top-bar switch to pause or allow Claude to control the desktop, with a red indicator
//    while it acts. Talks to the daemon over D-Bus (local.ClaudeDesktopControl).
// 2. Exposes on the session bus (local.ClaudeDesktopControl.Shell) the window list with
//    positions, focusing a window, and whether a system dialog is open (passwords, permissions).
//    It never runs arbitrary code or moves anything on its own.

import GObject from 'gi://GObject';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import St from 'gi://St';
import Clutter from 'gi://Clutter';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';

import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';

const DAEMON_NAME = 'local.ClaudeDesktopControl';
const DAEMON_PATH = '/local/ClaudeDesktopControl';
const SHELL_NAME = 'local.ClaudeDesktopControl.Shell';
const SHELL_PATH = '/local/ClaudeDesktopControl/Shell';

const DaemonIface = `<node>
  <interface name="local.ClaudeDesktopControl">
    <method name="SetPaused"><arg type="b" name="paused" direction="in"/></method>
    <method name="StopRoot"/>
    <method name="SetScreens"><arg type="s" name="connector" direction="in"/></method>
    <method name="SetWhere"><arg type="s" name="where" direction="in"/></method>
    <property name="Where" type="s" access="read"/>
    <method name="GetMonitors"><arg type="s" name="json" direction="out"/></method>
    <property name="Screens" type="s" access="read"/>
    <property name="Paused" type="b" access="read"/>
    <property name="RootActive" type="b" access="read"/>
    <property name="Acting" type="b" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="LogPath" type="s" access="read"/>
    <property name="Sessions" type="s" access="read"/>
  </interface>
</node>`;
const DaemonProxy = Gio.DBusProxy.makeProxyWrapper(DaemonIface);

// Index (in Main.layoutManager) of the monitor chosen for Claude, or -1 if it may use all of them.
function allowedMonitorIndex(connector) {
    if (!connector || connector === 'all')
        return -1;
    try {
        return global.backend.get_monitor_manager().get_monitor_for_connector(connector);
    } catch {
        return -1;
    }
}

const CAPTURE_STATUSES = ['Looking at the screen', 'Watching the screen'];

// The session that acted most recently (the daemon sorts them by last activity).
function activeSession(sessions) {
    const live = sessions.filter(x => x.connected);
    return live.find(x => x.status && x.status !== 'Idle') ?? live[0] ?? null;
}

function playSound(name, description) {
    try {
        global.display.get_sound_player().play_from_theme(name, description, null);
    } catch (e) {
        console.warn(`[claude-desktop-control] no sound: ${e}`);
    }
}

const ShellIface = `<node>
  <interface name="local.ClaudeDesktopControl.Shell">
    <method name="ListWindows"><arg type="s" name="json" direction="out"/></method>
    <method name="FocusWindow">
      <arg type="t" name="id" direction="in"/>
      <arg type="s" name="json" direction="out"/>
    </method>
    <method name="Screenshot">
      <arg type="s" name="path" direction="in"/>
      <arg type="b" name="include_cursor" direction="in"/>
      <arg type="s" name="json" direction="out"/>
    </method>
    <method name="SensitiveState">
      <arg type="i" name="x" direction="in"/>
      <arg type="i" name="y" direction="in"/>
      <arg type="s" name="json" direction="out"/>
    </method>
  </interface>
</node>`;

function rect(r) {
    return [r.x, r.y, r.width, r.height];
}

function windowInfo(w) {
    const app = Shell.WindowTracker.get_default().get_window_app(w);
    const ws = w.get_workspace();
    return {
        id: Number(w.get_id()),
        title: w.get_title() ?? '',
        wm_class: w.get_wm_class() ?? '',
        app_id: app ? app.get_id() : '',
        app_name: app ? app.get_name() : '',
        pid: w.get_pid(),
        frame_rect: rect(w.get_frame_rect()),
        buffer_rect: rect(w.get_buffer_rect()),
        focused: w.has_focus(),
        minimized: w.minimized,
        maximized: w.is_maximized(),
        fullscreen: w.is_fullscreen(),
        monitor: w.get_monitor(),
        workspace: ws ? ws.index() : -1,
        type: w.get_window_type(),
    };
}

// Inside one of Claude's own desktops (one per Claude session) screenshots go to that desktop's folder.
const CDC_INSTANCE = (GLib.getenv('CDC_INSTANCE') || '').replace(/[^a-zA-Z0-9_-]/g, '');
const CAPTURE_DIR = GLib.getenv('CDC_CLAUDE_DESKTOP') === '1' && CDC_INSTANCE
    ? GLib.build_filenamev([GLib.get_home_dir(), '.local', 'state', 'claude-desktop-control', 'escritorio', CDC_INSTANCE, 'capturas'])
    : GLib.build_filenamev([GLib.get_home_dir(), '.local', 'state', 'claude-desktop-control', 'capturas']);

function sleepMs(ms) {
    return new Promise(resolve => GLib.timeout_add(GLib.PRIORITY_DEFAULT, ms, () => {
        resolve();
        return GLib.SOURCE_REMOVE;
    }));
}

// Only on "Claude's desktop" (a separate gnome-shell started with CDC_CLAUDE_DESKTOP=1):
// that desktop's own virtual mouse and keyboard, which never touch the user's pointer.
const IS_CLAUDE_DESKTOP = GLib.getenv('CDC_CLAUDE_DESKTOP') === '1';
const INPUT_PATH = '/local/ClaudeDesktopControl/Input';
const InputIface = `<node>
  <interface name="local.ClaudeDesktopControl.Input">
    <method name="Motion"><arg type="d" direction="in"/><arg type="d" direction="in"/></method>
    <method name="Button"><arg type="u" direction="in"/><arg type="b" direction="in"/></method>
    <method name="Key"><arg type="u" direction="in"/><arg type="b" direction="in"/></method>
    <method name="Scroll"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="SetClipboard"><arg type="s" direction="in"/></method>
  </interface>
</node>`;

class InputService {
    constructor(ext) {
        this._ext = ext;
        const seat = Clutter.get_default_backend().get_default_seat();
        this._ptr = seat.create_virtual_device(Clutter.InputDeviceType.POINTER_DEVICE);
        this._kbd = seat.create_virtual_device(Clutter.InputDeviceType.KEYBOARD_DEVICE);
    }

    _check(invocation) {
        const owner = this._ext.daemonOwner();
        if (!owner || owner !== invocation.get_sender())
            throw new Error('only the daemon may use the mouse and keyboard of Claude\'s desktop');
    }

    _wrap(invocation, fn) {
        try {
            this._check(invocation);
            fn(GLib.get_monotonic_time());
            invocation.return_value(null);
        } catch (e) {
            invocation.return_dbus_error('local.ClaudeDesktopControl.Error.Failed', String(e.message ?? e));
        }
    }

    MotionAsync([x, y], invocation) {
        this._wrap(invocation, t => this._ptr.notify_absolute_motion(t, x, y));
    }

    ButtonAsync([code, down], invocation) {
        this._wrap(invocation, t => this._ptr.notify_button(t, code,
            down ? Clutter.ButtonState.PRESSED : Clutter.ButtonState.RELEASED));
    }

    KeyAsync([code, down], invocation) {
        this._wrap(invocation, t => this._kbd.notify_key(t, code,
            down ? Clutter.KeyState.PRESSED : Clutter.KeyState.RELEASED));
    }

    // Clipboard of Claude's desktop (not the user's): used to paste text with accents.
    SetClipboardAsync([text], invocation) {
        this._wrap(invocation, () => St.Clipboard.get_default().set_text(St.ClipboardType.CLIPBOARD, text));
    }

    ScrollAsync([dx, dy], invocation) {
        this._wrap(invocation, t => {
            const steps = (n, neg, pos) => {
                for (let i = 0; i < Math.abs(n); i++)
                    this._ptr.notify_discrete_scroll(t + i, n < 0 ? neg : pos, Clutter.ScrollSource.WHEEL);
            };
            steps(dy, Clutter.ScrollDirection.UP, Clutter.ScrollDirection.DOWN);
            steps(dx, Clutter.ScrollDirection.LEFT, Clutter.ScrollDirection.RIGHT);
        });
    }
}

class ShellService {
    constructor(ext) {
        this._ext = ext;
    }

    // Silent full-desktop screenshot (no flash, no sound). Only accepted from the daemon
    // (owner of local.ClaudeDesktopControl) and only written to its capture folder.
    async ScreenshotAsync(params, invocation) {
        const [path, includeCursor] = params;
        try {
            const owner = this._ext.daemonOwner();
            if (!owner || owner !== invocation.get_sender())
                throw new Error('only the Claude Linux Desktop daemon may request screenshots');
            const file = Gio.File.new_for_path(path);
            const parent = file.get_parent();
            if (!parent || parent.get_path() !== CAPTURE_DIR || !path.endsWith('.png') || path.includes('/../'))
                throw new Error('screenshot path not allowed');
            // The border and the "Claude is using your computer" label are left out of the screenshot.
            // The app's live view (visor.png) shows everything, border and flash included.
            const forViewer = file.get_basename() === 'visor.png';
            const hidden = forViewer ? false : this._ext.overlayHideForCapture();
            if (hidden)
                await sleepMs(60);
            let stream;
            try {
                stream = file.replace(null, false, Gio.FileCreateFlags.PRIVATE | Gio.FileCreateFlags.REPLACE_DESTINATION, null);
                await new Shell.Screenshot().screenshot(includeCursor, stream);
            } finally {
                stream?.close(null);
                if (hidden)
                    this._ext.overlayRestoreAfterCapture();
            }
            invocation.return_value(new GLib.Variant('(s)', [JSON.stringify({path})]));
            // The app's live view of this desktop (visor.png) is not a screenshot by Claude.
            if (!forViewer)
                this._ext.captureFeedback();
        } catch (e) {
            invocation.return_dbus_error('local.ClaudeDesktopControl.Error.Failed', String(e.message ?? e));
        }
    }

    ListWindows() {
        const wins = global.display.get_tab_list(Meta.TabList.NORMAL_ALL, null);
        return JSON.stringify(wins.map(windowInfo));
    }

    FocusWindow(id) {
        const w = global.get_window_actors().map(a => a.meta_window)
            .find(mw => Number(mw.get_id()) === Number(id));
        if (!w)
            return JSON.stringify(false);
        Main.activateWindow(w);
        return JSON.stringify(true);
    }

    SensitiveState(x, y) {
        // GNOME Shell's own modal dialogs: admin password (polkit), keyring,
        // network passwords, log out, snap permissions...
        const dialogs = Main.layoutManager.modalDialogGroup.get_children()
            .filter(a => a.visible)
            .map(a => a.constructor?.name ?? 'dialog');
        const focus = global.display.get_focus_window();
        let point = null;
        if (x >= 0 && y >= 0) {
            const ws = global.workspace_manager.get_active_workspace();
            const actors = global.get_window_actors();
            for (let i = actors.length - 1; i >= 0; i--) {
                const w = actors[i].meta_window;
                if (w.minimized || !w.located_on_workspace(ws) || !actors[i].visible)
                    continue;
                const r = w.get_frame_rect();
                if (x >= r.x && y >= r.y && x < r.x + r.width && y < r.y + r.height) {
                    point = w;
                    break;
                }
            }
        }
        return JSON.stringify({
            dialogs,
            overview: Main.overview.visible,
            focus_wm_class: focus ? focus.get_wm_class() ?? '' : '',
            focus_title: focus ? focus.get_title() ?? '' : '',
            point_wm_class: point ? point.get_wm_class() ?? '' : '',
            point_title: point ? point.get_title() ?? '' : '',
            point_on_control_bar: x >= 0 && y >= 0 ? this._ext.pointOnControlBar(x, y) : false,
        });
    }
}

// Colored border around each monitor and a "Claude is using your computer" label
// while Claude acts. Not reactive: clicks go through to the windows below.
class Overlay {
    constructor() {
        this._actors = [];
        this._banners = [];
        this._flashes = new Set();
        this._visible = false;
        this._suspended = false;
        this._only = -1;
        this._monitorsId = Main.layoutManager.connect('monitors-changed', () => this._rebuild());
        this._rebuild();
    }

    _add(actor) {
        Main.layoutManager.addTopChrome(actor, {affectsStruts: false, trackFullscreen: false});
        this._actors.push(actor);
    }

    _rebuild() {
        this._clear();
        for (const m of Main.layoutManager.monitors) {
            if (this._only >= 0 && m.index !== this._only)
                continue;
            this._add(new St.Widget({
                style_class: 'cdc-glow', reactive: false,
                x: m.x, y: m.y, width: m.width, height: m.height,
            }));
            const banner = new St.Label({text: this._text ?? (IS_CLAUDE_DESKTOP ? 'Claude is working here' : 'Claude is using your computer'), style_class: 'cdc-banner', reactive: false});
            this._add(banner);
            this._banners.push(banner);
            const top = m.index === Main.layoutManager.primaryIndex ? Main.panel.height : 0;
            const place = () => banner.set_position(m.x + Math.floor((m.width - banner.width) / 2), m.y + top + 12);
            banner.connect('notify::width', place);
            place();
        }
        this._apply();
    }

    _clear() {
        for (const a of this._actors) {
            Main.layoutManager.removeChrome(a);
            a.destroy();
        }
        this._actors = [];
        this._banners = [];
    }

    setText(text) {
        if (text === this._text)
            return;
        this._text = text;
        for (const b of this._banners)
            b.text = text;
    }

    // Right after a screenshot: an orange flash on the screens that were captured.
    flash() {
        for (const m of Main.layoutManager.monitors) {
            if (this._only >= 0 && m.index !== this._only)
                continue;
            const w = new St.Widget({style_class: 'cdc-shot', reactive: false, x: m.x, y: m.y,
                width: m.width, height: m.height, opacity: 255});
            Main.layoutManager.addTopChrome(w, {affectsStruts: false, trackFullscreen: false});
            this._flashes.add(w);
            w.ease({opacity: 0, duration: 650, mode: Clutter.AnimationMode.EASE_OUT_QUAD,
                onComplete: () => this._dropFlash(w)});
        }
    }

    _dropFlash(w) {
        if (!this._flashes.delete(w))
            return;
        w.remove_all_transitions();
        Main.layoutManager.removeChrome(w);
        w.destroy();
    }

    _dropFlashes() {
        for (const w of [...this._flashes])
            this._dropFlash(w);
    }

    _apply() {
        const show = this._visible && !this._suspended;
        for (const a of this._actors)
            a.visible = show;
    }

    setVisible(v) {
        this._visible = v;
        this._apply();
    }

    setOnlyMonitor(index) {
        if (index === this._only)
            return;
        this._only = index;
        this._rebuild();
    }

    hideForCapture() {
        this._dropFlashes();  // a flash from the previous screenshot must not end up in this one
        if (!this._visible || this._suspended)
            return false;
        this._suspended = true;
        this._apply();
        return true;
    }

    restore() {
        this._suspended = false;
        this._apply();
    }

    destroy() {
        Main.layoutManager.disconnect(this._monitorsId);
        this._dropFlashes();
        this._clear();
    }
}

// Control bar at the bottom center: status, Pause/Resume and "End sudo".
// Claude can't click it (the daemon rejects clicks on it).
const ControlBar = GObject.registerClass(
class ControlBar extends St.BoxLayout {
    _init(ext) {
        super._init({style_class: 'cdc-bar', reactive: true, vertical: false, visible: false});
        this._ext = ext;
        this._label = new St.Label({text: '', style_class: 'cdc-bar-label', y_align: Clutter.ActorAlign.CENTER});
        this._pause = new St.Button({label: 'Pause', style_class: 'cdc-bar-button', can_focus: false});
        this._pause.connect('clicked', () => ext.togglePaused());
        this._sudo = new St.Button({label: 'End sudo', style_class: 'cdc-bar-button cdc-bar-sudo', can_focus: false});
        this._sudo.connect('clicked', () => ext.stopRoot());
        this._hint = new St.Label({text: 'Pause key / Ctrl+Alt+P', style_class: 'cdc-bar-hint', y_align: Clutter.ActorAlign.CENTER});
        for (const c of [this._label, this._pause, this._sudo, this._hint])
            this.add_child(c);
        Main.layoutManager.addTopChrome(this, {affectsStruts: false, trackFullscreen: false});
        this.connect('notify::width', () => this._place());
        this._monitorsId = Main.layoutManager.connect('monitors-changed', () => this._place());
    }

    _place() {
        const lm = Main.layoutManager;
        const m = lm.monitors[this._monitor ?? -1] ?? lm.primaryMonitor;
        if (!m)
            return;
        this.set_position(m.x + Math.floor((m.width - this.width) / 2), m.y + m.height - this.height - 18);
    }

    update(state, show) {
        this._monitor = allowedMonitorIndex(state.screens);
        this.visible = show;
        if (!show)
            return;
        if (state.paused) {
            this._label.text = '⏸  Paused: Claude is waiting for you to resume';
            this._pause.label = 'Resume';
            this.add_style_class_name('cdc-bar-paused');
        } else {
            const who = state.title ? `Claude · ${state.title}` : 'Claude';
            this._label.text = IS_CLAUDE_DESKTOP ? `●  ${who} is working here` : `●  ${who} is using your computer`;
            this._pause.label = 'Pause';
            this.remove_style_class_name('cdc-bar-paused');
        }
        this._sudo.visible = state.root;
        this._place();
    }

    contains(x, y) {
        if (!this.visible)
            return false;
        const [ax, ay] = this.get_transformed_position();
        const [w, h] = this.get_transformed_size();
        return x >= ax - 8 && y >= ay - 8 && x < ax + w + 8 && y < ay + h + 8;
    }

    destroy() {
        Main.layoutManager.disconnect(this._monitorsId);
        Main.layoutManager.removeChrome(this);
        super.destroy();
    }
});

// While Claude drives the desktop, its own window shrinks to the bottom-right corner;
// when it finishes (15 s without actions) or is paused, the window gets its size and position back.
class ClaudeWindowShrinker {
    constructor() {
        this._saved = new Map();
    }

    _claudeWindows() {
        const tracker = Shell.WindowTracker.get_default();
        return global.display.get_tab_list(Meta.TabList.NORMAL_ALL, null).filter(w => {
            const cls = (w.get_wm_class() ?? '').toLowerCase();
            const app = tracker.get_window_app(w)?.get_id()?.toLowerCase() ?? '';
            return (cls.includes('claude') || app.includes('claude')) && !cls.includes('panel.py');
        });
    }

    shrink() {
        for (const w of this._claudeWindows()) {
            if (this._saved.has(w) || w.minimized)
                continue;
            const r = w.get_frame_rect();
            const maximized = w.is_maximized();
            this._saved.set(w, {x: r.x, y: r.y, width: r.width, height: r.height, maximized});
            if (maximized)
                w.unmaximize();
            const wa = w.get_work_area_current_monitor();
            const W = 420, H = 300, margin = 16;
            w.move_resize_frame(true, wa.x + wa.width - W - margin, wa.y + wa.height - H - margin - 70, W, H);
        }
    }

    restore() {
        for (const [w, s] of this._saved) {
            try {
                w.move_resize_frame(true, s.x, s.y, s.width, s.height);
                if (s.maximized)
                    w.maximize();
            } catch {
                // the window was closed in the meantime
            }
        }
        this._saved.clear();
    }
}

const Indicator = GObject.registerClass(
class Indicator extends PanelMenu.Button {
    _init(ext) {
        super._init(0.0, 'Claude Linux Desktop');
        this._ext = ext;
        this._icon = new St.Icon({icon_name: 'input-mouse-symbolic', style_class: 'system-status-icon'});
        this.add_child(this._icon);
        this.add_style_class_name('cdc-indicator');

        this._switch = new PopupMenu.PopupSwitchMenuItem('Claude Linux Desktop', true);
        this._switch.connect('toggled', (_item, state) => ext.setPaused(!state));
        this.menu.addMenuItem(this._switch);
        this._status = new PopupMenu.PopupMenuItem('…', {reactive: false});
        this.menu.addMenuItem(this._status);
        // Where does Claude work? On your desktop or on its own (not shown inside that desktop).
        this._whereMenu = new PopupMenu.PopupSubMenuMenuItem('Claude works on: your desktop');
        this._whereItems = {};
        for (const [value, label] of [['usuario', 'Your desktop (your mouse and screens)'],
            ['claude', 'Its own desktop (you keep working)']]) {
            const item = new PopupMenu.PopupMenuItem(label);
            item.connect('activate', () => ext.setWhere(value));
            this._whereMenu.menu.addMenuItem(item);
            this._whereItems[value] = item;
        }
        this._viewItem = new PopupMenu.PopupMenuItem('Watch its desktop');
        this._viewItem.connect('activate', () => ext.openApp());
        if (!IS_CLAUDE_DESKTOP) {
            this.menu.addMenuItem(this._whereMenu);
            this.menu.addMenuItem(this._viewItem);
        }
        this._screensMenu = new PopupMenu.PopupSubMenuMenuItem("Claude's screens: both");
        this.menu.addMenuItem(this._screensMenu);
        // Connected Claude sessions (read only; the app has a pause for each one).
        this._sessMenu = new PopupMenu.PopupSubMenuMenuItem('Claude sessions');
        this._sessMenu.visible = false;
        if (!IS_CLAUDE_DESKTOP)
            this.menu.addMenuItem(this._sessMenu);
        this.menu.connect('open-state-changed', (_m, open) => {
            if (open)
                this._fillScreens();
        });
        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        this._sudoItem = new PopupMenu.PopupMenuItem('End sudo mode (root)');
        this._sudoItem.connect('activate', () => ext.stopRoot());
        this.menu.addMenuItem(this._sudoItem);
        const log = new PopupMenu.PopupMenuItem('View action log');
        log.connect('activate', () => ext.openLog());
        this.menu.addMenuItem(log);
    }

    _fillScreens() {
        const sub = this._screensMenu.menu;
        sub.removeAll();
        this._ext.getMonitors(mons => {
            const current = this._screens ?? 'all';
            const add = (label, value) => {
                const item = new PopupMenu.PopupMenuItem(label);
                item.setOrnament(value === current ? PopupMenu.Ornament.CHECK : PopupMenu.Ornament.NONE);
                item.connect('activate', () => this._ext.setScreens(value));
                sub.addMenuItem(item);
            };
            add(mons.length > 1 ? (mons.length === 2 ? 'Both' : `All ${mons.length}`) : 'All', 'all');
            const sorted = [...mons].sort((a, b) => a.x - b.x || a.y - b.y);
            sorted.forEach((m, i) => {
                const where = mons.length === 2 ? (i === 0 ? 'the left one' : 'the right one') : `no. ${i + 1}`;
                add(`Only ${where} (${m.connector})`, m.connector);
            });
        });
    }

    _updateSessions(state) {
        const list = state.sessions.filter(x => x.connected);
        this._sessMenu.visible = state.running && list.length > 0;
        this._sessMenu.label.text = list.length === 1 ? 'Claude sessions: 1' : `Claude sessions: ${list.length}`;
        const key = JSON.stringify([list, state.where]);
        if (key === this._sessKey)
            return;
        this._sessKey = key;
        const sub = this._sessMenu.menu;
        sub.removeAll();
        const desk = state.where === 'claude' ? 'its own desktop' : 'your desktop';
        for (const x of list) {
            const what = x.paused ? 'paused by you' : (x.status || 'idle').toLowerCase();
            sub.addMenuItem(new PopupMenu.PopupMenuItem(`${x.title || 'Claude Code'} · ${desk} · ${what}`,
                {reactive: false}));
        }
    }

    _screensLabel(value) {
        if (!value || value === 'all')
            return "Claude's screens: all";
        return `Claude's screens: only ${value}`;
    }

    update(state) {
        const own = state.where === 'claude';
        this._whereMenu.label.text = own ? 'Claude works on: its own desktop' : 'Claude works on: your desktop';
        for (const [value, item] of Object.entries(this._whereItems))
            item.setOrnament(value === state.where ? PopupMenu.Ornament.CHECK : PopupMenu.Ornament.NONE);
        this._viewItem.visible = own && state.running;
        this._screensMenu.visible = !own;
        this._screens = state.screens;
        this._screensMenu.label.text = this._screensLabel(state.screens);
        this._sudoItem.visible = !!state.root;
        this._updateSessions(state);
        for (const c of ['cdc-off', 'cdc-paused', 'cdc-acting', 'cdc-idle'])
            this.remove_style_class_name(c);
        if (!state.running) {
            this.add_style_class_name('cdc-off');
            this._icon.icon_name = 'input-mouse-symbolic';
            this._status.label.text = "Claude's service isn't running";
            this._switch.setSensitive(false);
            return;
        }
        this._switch.setSensitive(true);
        this._switch.setToggleState(!state.paused);
        if (state.paused) {
            this.add_style_class_name('cdc-paused');
            this._icon.icon_name = 'media-playback-pause-symbolic';
            this._status.label.text = "Paused: Claude can't see or touch anything";
        } else if (state.acting) {
            this.add_style_class_name('cdc-acting');
            this._icon.icon_name = 'input-mouse-symbolic';
            this._status.label.text = state.status || 'Working';
        } else {
            this.add_style_class_name('cdc-idle');
            this._icon.icon_name = 'input-mouse-symbolic';
            this._status.label.text = 'On, waiting';
        }
    }
});

export default class ClaudeDesktopControlExtension extends Extension {
    enable() {
        this._indicator = new Indicator(this);
        this._overlay = new Overlay();
        this._hideTimer = 0;
        this._bar = new ControlBar(this);
        this._shrinker = new ClaudeWindowShrinker();
        this._sessionTimer = 0;
        this._inSession = false;
        this._lastShotSound = 0;
        this._seenShots = {};
        this._away = null;
        this._grabHotkeys();
        Main.panel.addToStatusArea(this.uuid, this._indicator, 0, 'right');

        this._service = Gio.DBusExportedObject.wrapJSObject(ShellIface, new ShellService(this));
        this._service.export(Gio.DBus.session, SHELL_PATH);
        this._ownId = Gio.bus_own_name_on_connection(Gio.DBus.session, SHELL_NAME,
            Gio.BusNameOwnerFlags.NONE, null, null);
        if (IS_CLAUDE_DESKTOP) {
            this._input = Gio.DBusExportedObject.wrapJSObject(InputIface, new InputService(this));
            this._input.export(Gio.DBus.session, INPUT_PATH);
        }

        this._proxy = null;
        this._cancellable = new Gio.Cancellable();
        new DaemonProxy(Gio.DBus.session, DAEMON_NAME, DAEMON_PATH, (proxy, error) => {
            if (error) {
                console.error(`[claude-desktop-control] ${error}`);
                return;
            }
            this._proxy = proxy;
            this._propsId = proxy.connect('g-properties-changed', () => this._refresh());
            this._ownerId = proxy.connect('notify::g-name-owner', () => this._refresh());
            this._refresh();
        }, this._cancellable, Gio.DBusProxyFlags.DO_NOT_AUTO_START);
        this._refresh();
    }

    disable() {
        this._cancellable?.cancel();
        this._cancellable = null;
        if (this._proxy) {
            this._proxy.disconnect(this._propsId);
            this._proxy.disconnect(this._ownerId);
            this._proxy = null;
        }
        if (this._ownId) {
            Gio.bus_unown_name(this._ownId);
            this._ownId = 0;
        }
        this._service?.unexport();
        this._service = null;
        this._input?.unexport();
        this._input = null;
        if (this._hideTimer) {
            GLib.source_remove(this._hideTimer);
            this._hideTimer = 0;
        }
        this._ungrabHotkeys();
        if (this._sessionTimer) {
            GLib.source_remove(this._sessionTimer);
            this._sessionTimer = 0;
        }
        this._shrinker?.restore();
        this._shrinker = null;
        this._bar?.destroy();
        this._bar = null;
        if (this._away) {
            Main.layoutManager.removeChrome(this._away);
            this._away.destroy();
            this._away = null;
        }
        this._overlay?.destroy();
        this._overlay = null;
        this._indicator?.destroy();
        this._indicator = null;
    }

    _refresh() {
        if (!this._indicator)
            return;
        const p = this._proxy;
        const running = !!(p && p.g_name_owner);
        const state = {
            running,
            paused: running ? !!p.Paused : false,
            acting: running ? !!p.Acting : false,
            status: running ? p.Status : '',
            root: running ? !!p.RootActive : false,
            screens: running ? p.Screens || 'all' : 'all',
            where: running ? p.Where || 'usuario' : 'usuario',
            sessions: [],
        };
        try {
            state.sessions = running ? JSON.parse(p.Sessions || '[]') : [];
        } catch {
            state.sessions = [];
        }
        state.title = activeSession(state.sessions)?.title ?? '';
        this._overlay?.setOnlyMonitor(allowedMonitorIndex(state.screens));
        this._overlay?.setText(state.title
            ? (IS_CLAUDE_DESKTOP ? `Claude · ${state.title} is working here` : `Claude · ${state.title} is using your computer`)
            : (IS_CLAUDE_DESKTOP ? 'Claude is working here' : 'Claude is using your computer'));
        this._updateAway(state);
        this._indicator.update(state);
        this._updateOverlay(state);
        this._updateSession(state);
    }

    // Computer-use "session": starts with the first action and ends after 15 s without actions.
    _updateSession(state) {
        if (this._sessionTimer && (state.acting || state.paused || !state.running)) {
            GLib.source_remove(this._sessionTimer);
            this._sessionTimer = 0;
        }
        if (state.running && state.acting && !state.paused) {
            if (!this._inSession) {
                this._inSession = true;
                playSound('device-added', 'Claude starts using the computer');
                this._shrinker.shrink();
            }
        } else if (!state.running) {
            this._endSession();
        } else if (state.paused) {
            // While paused, give back your Claude window, but keep the bar so you can resume.
            this._shrinker.restore();
        } else if (this._inSession && !this._sessionTimer) {
            this._sessionTimer = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, 15, () => {
                this._sessionTimer = 0;
                this._endSession();
                return GLib.SOURCE_REMOVE;
            });
        }
        this._lastState = state;
        this._bar.update(state, state.running && (state.paused || this._inSession || state.root));
    }

    _endSession() {
        if (this._inSession)
            playSound('complete', 'Claude finished using the computer');
        this._inSession = false;
        this._shrinker?.restore();
        if (this._bar && this._lastState)
            this._bar.update(this._lastState, this._lastState.running && (this._lastState.paused || this._lastState.root));
    }

    pointOnControlBar(x, y) {
        return this._bar?.contains(x, y) ?? false;
    }

    getMonitors(cb) {
        if (!this._proxy) {
            cb([]);
            return;
        }
        this._proxy.GetMonitorsRemote(([json], error) => {
            cb(error ? [] : JSON.parse(json));
        });
    }

    setWhere(value) {
        this._proxy?.SetWhereRemote(value, (_res, error) => {
            if (error)
                Main.notify('Claude Linux Desktop', `Couldn't change it: ${error.message}`);
            this._refresh();
        });
    }

    // Window with the live view of Claude's desktop.
    openApp() {
        try {
            Gio.DesktopAppInfo.new('local.ClaudeDesktopControl.App.desktop')?.launch([], null);
        } catch (e) {
            Main.notify('Claude Linux Desktop', `Couldn't open the view: ${e.message}`);
        }
    }

    setScreens(value) {
        this._proxy?.SetScreensRemote(value, (_res, error) => {
            if (error)
                Main.notify('Claude Linux Desktop', `Couldn't change the screens: ${error.message}`);
            this._refresh();
        });
    }

    togglePaused() {
        if (this._proxy)
            this.setPaused(!this._proxy.Paused);
    }

    stopRoot() {
        this._proxy?.StopRootRemote((_res, error) => {
            if (error)
                Main.notify('Claude Linux Desktop', `Couldn't end sudo mode: ${error.message}`);
        });
    }

    // Global shortcuts to pause/resume: Pause key and Ctrl+Alt+P.
    _grabHotkeys() {
        this._accels = [];
        for (const accel of ['Pause', '<Control><Alt>p']) {
            const id = global.display.grab_accelerator(accel, Meta.KeyBindingFlags.NONE);
            if (id === Meta.KeyBindingAction.NONE) {
                console.warn(`[claude-desktop-control] couldn't grab shortcut ${accel}`);
                continue;
            }
            Main.wm.allowKeybinding(Meta.external_binding_name_for_action(id), Shell.ActionMode.ALL);
            this._accels.push(id);
        }
        this._accelId = global.display.connect('accelerator-activated', (_d, action) => {
            if (this._accels.includes(action))
                this.togglePaused();
        });
    }

    _ungrabHotkeys() {
        if (this._accelId) {
            global.display.disconnect(this._accelId);
            this._accelId = 0;
        }
        for (const id of this._accels ?? []) {
            Main.wm.allowKeybinding(Meta.external_binding_name_for_action(id), Shell.ActionMode.NONE);
            global.display.ungrab_accelerator(id);
        }
        this._accels = [];
    }

    _updateOverlay(state) {
        if (!this._overlay)
            return;
        if (this._hideTimer) {
            GLib.source_remove(this._hideTimer);
            this._hideTimer = 0;
        }
        if (state.running && !state.paused && state.acting) {
            this._overlay.setVisible(true);
        } else if (!state.running || state.paused) {
            this._overlay.setVisible(false);
        } else {
            // No flicker between actions: hides after 2.5 s without activity.
            this._hideTimer = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 2500, () => {
                this._hideTimer = 0;
                this._overlay?.setVisible(false);
                return GLib.SOURCE_REMOVE;
            });
        }
    }

    // Screenshot taken: shutter sound (on your desktop) and an orange flash where it was taken.
    captureFeedback() {
        this._overlay?.flash();
        if (!IS_CLAUDE_DESKTOP)
            this._shutter();
    }

    _shutter() {
        const now = GLib.get_monotonic_time();
        if (now - this._lastShotSound < 1500000)
            return;
        this._lastShotSound = now;
        playSound('screen-capture', 'Claude took a screenshot');
    }

    // On your desktop, while Claude works on its own one: a small pill at the top saying which
    // session is working there; it flashes (and the shutter sounds) when that session takes a screenshot.
    _updateAway(state) {
        if (IS_CLAUDE_DESKTOP)
            return;
        const busy = state.running && !state.paused && state.where === 'claude'
            ? state.sessions.filter(x => x.connected && x.status && x.status !== 'Idle' && !x.paused) : [];
        for (const x of busy) {
            if (CAPTURE_STATUSES.includes(x.status) && this._seenShots[x.key] !== x.last) {
                this._seenShots[x.key] = x.last;
                this._shutter();
                this._pulseAway();
            }
        }
        if (!busy.length) {
            if (this._away)
                this._away.visible = false;
            return;
        }
        if (!this._away) {
            this._away = new St.Label({style_class: 'cdc-away', reactive: false});
            Main.layoutManager.addTopChrome(this._away, {affectsStruts: false, trackFullscreen: false});
            this._away.connect('notify::width', () => this._placeAway());
        }
        this._away.text = busy.length === 1
            ? `●  Claude · ${busy[0].title} · on its own desktop · ${busy[0].status}`
            : `●  ${busy.length} Claude sessions working, each on its own desktop`;
        this._away.visible = true;
        this._placeAway();
    }

    _placeAway() {
        const m = Main.layoutManager.primaryMonitor;
        if (!m || !this._away)
            return;
        this._away.set_position(m.x + Math.floor((m.width - this._away.width) / 2), m.y + Main.panel.height + 10);
    }

    _pulseAway() {
        const a = this._away;
        if (!a)
            return;
        a.add_style_class_name('cdc-away-shot');
        GLib.timeout_add(GLib.PRIORITY_DEFAULT, 450, () => {
            a.remove_style_class_name('cdc-away-shot');
            return GLib.SOURCE_REMOVE;
        });
    }

    daemonOwner() {
        return this._proxy?.g_name_owner ?? null;
    }

    overlayHideForCapture() {
        return this._overlay?.hideForCapture() ?? false;
    }

    overlayRestoreAfterCapture() {
        this._overlay?.restore();
    }

    setPaused(paused) {
        if (!this._proxy)
            return;
        this._proxy.SetPausedRemote(paused, (_res, error) => {
            if (error)
                Main.notify('Claude Linux Desktop', `Couldn't change the switch: ${error.message}`);
            this._refresh();
        });
    }

    openLog() {
        const path = this._proxy?.LogPath ||
            GLib.build_filenamev([GLib.get_home_dir(), '.local', 'state', 'claude-desktop-control', 'acciones.log']);
        try {
            Gio.AppInfo.launch_default_for_uri(Gio.File.new_for_path(path).get_uri(), null);
        } catch (e) {
            Main.notify('Claude Linux Desktop', `Couldn't open the log: ${e.message}`);
        }
    }
}
