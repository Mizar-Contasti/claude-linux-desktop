// Claude Desktop Control — extensión de GNOME Shell.
//
// 1. Interruptor en la barra superior para pausar o permitir que Claude controle el escritorio,
//    con un indicador rojo mientras actúa. Habla con el daemon por D-Bus (local.ClaudeDesktopControl).
// 2. Expone en el bus de sesión (local.ClaudeDesktopControl.Shell) la lista de ventanas con su
//    posición, enfocar una ventana y si hay un diálogo del sistema abierto (contraseñas, permisos).
//    No ejecuta código arbitrario ni mueve nada por su cuenta.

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
  </interface>
</node>`;
const DaemonProxy = Gio.DBusProxy.makeProxyWrapper(DaemonIface);

// Índice (de Main.layoutManager) del monitor elegido para Claude, o -1 si puede usar todos.
function allowedMonitorIndex(connector) {
    if (!connector || connector === 'all')
        return -1;
    try {
        return global.backend.get_monitor_manager().get_monitor_for_connector(connector);
    } catch {
        return -1;
    }
}

function playSound(name, description) {
    try {
        global.display.get_sound_player().play_from_theme(name, description, null);
    } catch (e) {
        console.warn(`[claude-desktop-control] sin sonido: ${e}`);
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

const CAPTURE_DIR = GLib.build_filenamev([GLib.get_home_dir(), '.local', 'state', 'claude-desktop-control', 'capturas']);

function sleepMs(ms) {
    return new Promise(resolve => GLib.timeout_add(GLib.PRIORITY_DEFAULT, ms, () => {
        resolve();
        return GLib.SOURCE_REMOVE;
    }));
}

// Solo en el «escritorio de Claude» (un gnome-shell aparte arrancado con CDC_CLAUDE_DESKTOP=1):
// ratón y teclado virtuales propios de ese escritorio, que no tocan el puntero del usuario.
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
            throw new Error('solo el daemon puede usar el ratón y el teclado del escritorio de Claude');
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

    // Portapapeles del escritorio de Claude (no es el del usuario): para pegar texto con acentos.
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

    // Captura silenciosa (sin destello ni sonido) del escritorio completo. Solo la acepta del
    // daemon (dueño de local.ClaudeDesktopControl) y solo escribe en su carpeta de capturas.
    async ScreenshotAsync(params, invocation) {
        const [path, includeCursor] = params;
        try {
            const owner = this._ext.daemonOwner();
            if (!owner || owner !== invocation.get_sender())
                throw new Error('solo el daemon de Claude Desktop Control puede pedir capturas');
            const file = Gio.File.new_for_path(path);
            const parent = file.get_parent();
            if (!parent || parent.get_path() !== CAPTURE_DIR || !path.endsWith('.png') || path.includes('/../'))
                throw new Error('ruta de captura no permitida');
            // El borde y la etiqueta de «Claude está usando tu computadora» no salen en la captura.
            const hidden = this._ext.overlayHideForCapture();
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
        // Diálogos modales del propio GNOME Shell: contraseña de administrador (polkit), llavero,
        // contraseñas de red, cerrar sesión, permisos de snaps…
        const dialogs = Main.layoutManager.modalDialogGroup.get_children()
            .filter(a => a.visible)
            .map(a => a.constructor?.name ?? 'diálogo');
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

// Borde de color alrededor de cada monitor y etiqueta «Claude está usando tu computadora»
// mientras Claude actúa. No es reactiva: los clics pasan a las ventanas de debajo.
class Overlay {
    constructor() {
        this._actors = [];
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
            const banner = new St.Label({text: 'Claude está usando tu computadora', style_class: 'cdc-banner', reactive: false});
            this._add(banner);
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
        this._clear();
    }
}

// Barra de control abajo en el centro: estado, Pausa/Reanudar y «Cerrar sudo».
// Claude no puede pulsarla (el daemon rechaza clics sobre ella).
const ControlBar = GObject.registerClass(
class ControlBar extends St.BoxLayout {
    _init(ext) {
        super._init({style_class: 'cdc-bar', reactive: true, vertical: false, visible: false});
        this._ext = ext;
        this._label = new St.Label({text: '', style_class: 'cdc-bar-label', y_align: Clutter.ActorAlign.CENTER});
        this._pause = new St.Button({label: 'Pausar', style_class: 'cdc-bar-button', can_focus: false});
        this._pause.connect('clicked', () => ext.togglePaused());
        this._sudo = new St.Button({label: 'Cerrar sudo', style_class: 'cdc-bar-button cdc-bar-sudo', can_focus: false});
        this._sudo.connect('clicked', () => ext.stopRoot());
        this._hint = new St.Label({text: 'Pausa / Ctrl+Alt+P', style_class: 'cdc-bar-hint', y_align: Clutter.ActorAlign.CENTER});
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
            this._label.text = '⏸  En pausa: Claude espera a que reanudes';
            this._pause.label = 'Reanudar';
            this.add_style_class_name('cdc-bar-paused');
        } else {
            this._label.text = '●  Claude está usando tu computadora';
            this._pause.label = 'Pausar';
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

// Mientras Claude maneja el escritorio, su propia ventana se hace pequeña en la esquina inferior derecha;
// al terminar (15 s sin acciones) o al pausar recupera su tamaño y posición.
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
                // la ventana se cerró mientras tanto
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
        // ¿Dónde trabaja Claude? En tu escritorio o en el suyo propio (no aplica dentro de ese escritorio).
        this._whereMenu = new PopupMenu.PopupSubMenuMenuItem('Claude trabaja en: tu escritorio');
        this._whereItems = {};
        for (const [value, label] of [['usuario', 'Tu escritorio (tu ratón y tus pantallas)'],
            ['claude', 'Su propio escritorio (tú sigues con lo tuyo)']]) {
            const item = new PopupMenu.PopupMenuItem(label);
            item.connect('activate', () => ext.setWhere(value));
            this._whereMenu.menu.addMenuItem(item);
            this._whereItems[value] = item;
        }
        this._viewItem = new PopupMenu.PopupMenuItem('Ver lo que hace en su escritorio');
        this._viewItem.connect('activate', () => ext.openApp());
        if (!IS_CLAUDE_DESKTOP) {
            this.menu.addMenuItem(this._whereMenu);
            this.menu.addMenuItem(this._viewItem);
        }
        this._screensMenu = new PopupMenu.PopupSubMenuMenuItem('Pantallas de Claude: las dos');
        this.menu.addMenuItem(this._screensMenu);
        this.menu.connect('open-state-changed', (_m, open) => {
            if (open)
                this._fillScreens();
        });
        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        this._sudoItem = new PopupMenu.PopupMenuItem('Cerrar modo sudo (root)');
        this._sudoItem.connect('activate', () => ext.stopRoot());
        this.menu.addMenuItem(this._sudoItem);
        const log = new PopupMenu.PopupMenuItem('Ver registro de acciones');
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
            add(mons.length > 1 ? `Las ${mons.length === 2 ? 'dos' : mons.length}` : 'Todas', 'all');
            const sorted = [...mons].sort((a, b) => a.x - b.x || a.y - b.y);
            sorted.forEach((m, i) => {
                const where = mons.length === 2 ? (i === 0 ? 'izquierda' : 'derecha') : `n.º ${i + 1}`;
                add(`Solo la de la ${where} (${m.connector})`, m.connector);
            });
        });
    }

    _screensLabel(value) {
        if (!value || value === 'all')
            return 'Pantallas de Claude: todas';
        return `Pantallas de Claude: solo ${value}`;
    }

    update(state) {
        const own = state.where === 'claude';
        this._whereMenu.label.text = own ? 'Claude trabaja en: su propio escritorio' : 'Claude trabaja en: tu escritorio';
        for (const [value, item] of Object.entries(this._whereItems))
            item.setOrnament(value === state.where ? PopupMenu.Ornament.CHECK : PopupMenu.Ornament.NONE);
        this._viewItem.visible = own && state.running;
        this._screensMenu.visible = !own;
        this._screens = state.screens;
        this._screensMenu.label.text = this._screensLabel(state.screens);
        this._sudoItem.visible = !!state.root;
        for (const c of ['cdc-off', 'cdc-paused', 'cdc-acting', 'cdc-idle'])
            this.remove_style_class_name(c);
        if (!state.running) {
            this.add_style_class_name('cdc-off');
            this._icon.icon_name = 'input-mouse-symbolic';
            this._status.label.text = 'El servicio de Claude no está en marcha';
            this._switch.setSensitive(false);
            return;
        }
        this._switch.setSensitive(true);
        this._switch.setToggleState(!state.paused);
        if (state.paused) {
            this.add_style_class_name('cdc-paused');
            this._icon.icon_name = 'media-playback-pause-symbolic';
            this._status.label.text = 'En pausa: Claude no puede ver ni tocar nada';
        } else if (state.acting) {
            this.add_style_class_name('cdc-acting');
            this._icon.icon_name = 'input-mouse-symbolic';
            this._status.label.text = state.status || 'Actuando';
        } else {
            this.add_style_class_name('cdc-idle');
            this._icon.icon_name = 'input-mouse-symbolic';
            this._status.label.text = 'Activo, en espera';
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
        };
        this._overlay?.setOnlyMonitor(allowedMonitorIndex(state.screens));
        this._indicator.update(state);
        this._updateOverlay(state);
        this._updateSession(state);
    }

    // «Sesión» de computer use: empieza con la primera acción y termina tras 15 s sin acciones.
    _updateSession(state) {
        if (this._sessionTimer && (state.acting || state.paused || !state.running)) {
            GLib.source_remove(this._sessionTimer);
            this._sessionTimer = 0;
        }
        if (state.running && state.acting && !state.paused) {
            if (!this._inSession) {
                this._inSession = true;
                playSound('device-added', 'Claude empieza a usar la computadora');
                this._shrinker.shrink();
            }
        } else if (!state.running) {
            this._endSession();
        } else if (state.paused) {
            // En pausa te devolvemos tu ventana de Claude, pero la barra sigue para reanudar.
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
            playSound('complete', 'Claude terminó de usar la computadora');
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
                Main.notify('Claude Linux Desktop', `No pude cambiarlo: ${error.message}`);
            this._refresh();
        });
    }

    // Ventana con la vista en directo del escritorio de Claude.
    openApp() {
        try {
            Gio.DesktopAppInfo.new('local.ClaudeDesktopControl.App.desktop')?.launch([], null);
        } catch (e) {
            Main.notify('Claude Linux Desktop', `No pude abrir la vista: ${e.message}`);
        }
    }

    setScreens(value) {
        this._proxy?.SetScreensRemote(value, (_res, error) => {
            if (error)
                Main.notify('Claude Linux Desktop', `No pude cambiar las pantallas: ${error.message}`);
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
                Main.notify('Claude Linux Desktop', `No pude cerrar el modo sudo: ${error.message}`);
        });
    }

    // Atajos globales para pausar/reanudar: tecla Pausa y Ctrl+Alt+P.
    _grabHotkeys() {
        this._accels = [];
        for (const accel of ['Pause', '<Control><Alt>p']) {
            const id = global.display.grab_accelerator(accel, Meta.KeyBindingFlags.NONE);
            if (id === Meta.KeyBindingAction.NONE) {
                console.warn(`[claude-desktop-control] no pude reservar el atajo ${accel}`);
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
            // Entre una acción y la siguiente no parpadea: se oculta tras 2,5 s sin actividad.
            this._hideTimer = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 2500, () => {
                this._hideTimer = 0;
                this._overlay?.setVisible(false);
                return GLib.SOURCE_REMOVE;
            });
        }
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
                Main.notify('Claude Linux Desktop', `No pude cambiar el interruptor: ${error.message}`);
            this._refresh();
        });
    }

    openLog() {
        const path = this._proxy?.LogPath ||
            GLib.build_filenamev([GLib.get_home_dir(), '.local', 'state', 'claude-desktop-control', 'acciones.log']);
        try {
            Gio.AppInfo.launch_default_for_uri(Gio.File.new_for_path(path).get_uri(), null);
        } catch (e) {
            Main.notify('Claude Linux Desktop', `No pude abrir el registro: ${e.message}`);
        }
    }
}
