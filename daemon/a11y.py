"""Árbol de accesibilidad (AT-SPI) de las aplicaciones.

Regla de seguridad: los campos con rol «password text» nunca se leen ni se escriben.
Su contenido se muestra como «[campo de contraseña]» y cualquier acción de escritura se rechaza.
"""
import os
import threading

import gi

gi.require_version("Atspi", "2.0")
from gi.repository import Atspi  # noqa: E402

Atspi.set_timeout(3000, 15000)

PASSWORD = Atspi.Role.PASSWORD_TEXT
INTERACTIVE_ROLES = {
    "push button", "toggle button", "check box", "radio button", "menu item", "check menu item",
    "radio menu item", "menu", "combo box", "entry", "text", "password text", "link", "page tab",
    "slider", "spin button", "list item", "tree item", "table cell", "button", "switch", "toggle switch",
    "terminal", "document text", "editbar", "search entry"}
# Apps cuyos diálogos son de permisos o contraseñas del sistema: Claude no los maneja.
SENSITIVE_APPS = {"xdg-desktop-portal-gnome", "xdg-desktop-portal-gtk", "gcr-prompter", "gcr-prompter-4",
                  "polkit-gnome-authentication-agent-1", "pinentry", "pinentry-gnome3", "pinentry-gtk-2",
                  "seahorse", "gnome-keyring-daemon", "ssh-askpass", "zenity-password"}


def _states(acc):
    try:
        ss = acc.get_state_set()
        return {s.value_nick for s in ss.get_states()}
    except Exception:
        return set()


def _role(acc):
    try:
        return acc.get_role_name() or ""
    except Exception:
        return "?"


def is_password(acc):
    try:
        return acc.get_role() == PASSWORD
    except Exception:
        return False


def _ancestors(acc, limit=60):
    cur = acc
    for _ in range(limit):
        try:
            cur = cur.get_parent()
        except Exception:
            return
        if cur is None:
            return
        yield cur


def app_of(acc):
    try:
        return acc.get_application()
    except Exception:
        return None


def _app_name(acc):
    app = app_of(acc)
    try:
        return app.get_name() if app else ""
    except Exception:
        return ""


def bus_available():
    """¿Existe el bus de accesibilidad? Si no, libatspi aborta el proceso al usarlo."""
    try:
        from gi.repository import Gio
        bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        addr = bus.call_sync("org.a11y.Bus", "/org/a11y/bus", "org.a11y.Bus", "GetAddress", None,
                             None, 0, 3000, None).unpack()[0]
    except Exception:
        return False
    for part in addr.split(";"):
        if part.startswith("unix:path="):
            path = part[len("unix:path="):].split(",")[0]
            return os.path.exists(path)
    return True


class A11y:
    def __init__(self):
        self.refs = {}
        self.next_ref = 1
        self.lock = threading.RLock()
        self.focused = None
        self._listener = None

    # ------------------------------------------------------------ seguimiento del foco

    def start_focus_tracking(self):
        """Debe llamarse desde el hilo del bucle principal de GLib."""
        def on_event(event):
            if event.detail1 == 1:
                self.focused = event.source
        self._listener = Atspi.EventListener.new(on_event)
        self._listener.register("object:state-changed:focused")

    def _search_focused(self, limit=3000):
        """Busca el elemento con foco dentro de la ventana activa (si no llegó el evento)."""
        win = self.active_window()
        if win is None:
            return None
        stack, seen = [win], 0
        while stack and seen < limit:
            acc = stack.pop()
            seen += 1
            st = _states(acc)
            if "focused" in st:
                return acc
            if "showing" in st or acc is win:
                stack.extend(self._children(acc))
        return None

    def focused_info(self):
        acc = self.focused
        if acc is None or "focused" not in _states(acc):
            found = self._search_focused()
            if found is not None:
                self.focused = acc = found
        if acc is None:
            return None
        try:
            if "focused" not in _states(acc):
                return {"stale": True, "app": _app_name(acc), "role": _role(acc), "password": is_password(acc)}
            return {"app": _app_name(acc), "role": _role(acc), "name": acc.get_name() or "",
                    "password": is_password(acc)}
        except Exception:
            return None

    def sensitive_reason(self):
        """Motivo para negarse a enviar teclado/ratón, o None."""
        info = self.focused_info()
        if info and not info.get("stale"):
            if info["password"]:
                return "el foco está en un campo de contraseña"
            if info["app"] in SENSITIVE_APPS:
                return f"el foco está en un diálogo de permisos o contraseñas ({info['app']})"
        # ¿Hay una ventana activa de una app sensible (portal de permisos, polkit, llavero)?
        for app in self._apps():
            try:
                name = app.get_name()
            except Exception:
                continue
            if name not in SENSITIVE_APPS:
                continue
            for win in self._children(app):
                st = _states(win)
                if "active" in st or ("modal" in st and "showing" in st):
                    return f"hay un diálogo de permisos o contraseñas abierto ({name})"
        return None

    # ------------------------------------------------------------ utilidades

    def _apps(self):
        desk = Atspi.get_desktop(0)
        for i in range(desk.get_child_count()):
            try:
                a = desk.get_child_at_index(i)
            except Exception:
                continue
            if a is not None:
                yield a

    @staticmethod
    def _children(acc):
        try:
            n = acc.get_child_count()
        except Exception:
            return
        for i in range(min(n, 2000)):
            try:
                c = acc.get_child_at_index(i)
            except Exception:
                continue
            if c is not None:
                yield c

    def _ref(self, acc):
        with self.lock:
            for k, v in self.refs.items():
                if v is acc:
                    return k
            ref = f"ref_{self.next_ref}"
            self.next_ref += 1
            self.refs[ref] = acc
            if len(self.refs) > 5000:
                for k in list(self.refs)[:1000]:
                    del self.refs[k]
            return ref

    def get(self, ref):
        acc = self.refs.get(ref)
        if acc is None:
            raise ValueError(f"{ref} no existe o caducó; vuelve a pedir el árbol (a11y_tree / a11y_find)")
        return acc

    @staticmethod
    def extents(acc):
        try:
            comp = acc.get_component_iface()
            if comp is None:
                return None
            r = comp.get_extents(Atspi.CoordType.WINDOW)
            if r.width <= 0 or r.height <= 0:
                return None
            return [r.x, r.y, r.width, r.height]
        except Exception:
            return None

    def describe(self, acc, with_ref=True):
        role = _role(acc)
        try:
            name = acc.get_name() or ""
        except Exception:
            name = ""
        st = _states(acc)
        parts = []
        if with_ref:
            parts.append(self._ref(acc))
        parts.append(role)
        if name:
            parts.append(repr(name[:120]))
        if is_password(acc):
            parts.append("[campo de contraseña: contenido oculto, Claude no puede usarlo]")
        else:
            txt = self._text_preview(acc, role)
            if txt is not None:
                parts.append(f"texto={txt!r}")
        flags = [s for s in ("focused", "active", "checked", "pressed", "selected", "expanded", "editable")
                 if s in st]
        if "sensitive" not in st and role in INTERACTIVE_ROLES:
            flags.append("deshabilitado")
        if flags:
            parts.append("[" + ",".join(flags) + "]")
        try:
            ai = acc.get_action_iface()
            if ai is not None and ai.get_n_actions() > 0:
                parts.append("acciones=" + "/".join(ai.get_action_name(i) for i in range(ai.get_n_actions())))
        except Exception:
            pass
        ext = self.extents(acc)
        if ext:
            parts.append("ventana@%d,%d %dx%d" % tuple(ext))
        return " ".join(parts)

    @staticmethod
    def _text_preview(acc, role, limit=200):
        if role not in ("entry", "text", "document text", "terminal", "search entry", "spin button",
                        "combo box", "editbar", "paragraph", "label", "static"):
            return None
        try:
            t = acc.get_text_iface()
            if t is None:
                return None
            n = Atspi.Text.get_character_count(t)
            if role == "label":
                return None
            s = Atspi.Text.get_text(t, 0, min(n, limit))
            return s + ("…" if n > limit else "")
        except Exception:
            return None

    # ------------------------------------------------------------ consultas

    def windows(self):
        out = []
        for app in self._apps():
            try:
                aname = app.get_name()
                pid = app.get_process_id()
            except Exception:
                continue
            if aname in ("gnome-shell", "mutter-x11-frames"):
                continue
            for win in self._children(app):
                role = _role(win)
                if role not in ("frame", "window", "dialog", "alert", "file chooser"):
                    continue
                st = _states(win)
                if "showing" not in st and "visible" not in st and role != "frame":
                    continue
                try:
                    title = win.get_name() or ""
                except Exception:
                    title = ""
                out.append({"ref": self._ref(win), "app": aname, "pid": pid, "title": title, "role": role,
                            "active": "active" in st})
        return out

    def _find_root(self, app=None, window=None, ref=None):
        if ref:
            return [self.get(ref)]
        roots = []
        for a in self._apps():
            try:
                aname = a.get_name() or ""
            except Exception:
                continue
            if app and app.lower() not in aname.lower():
                continue
            if window:
                for w in self._children(a):
                    try:
                        if window.lower() in (w.get_name() or "").lower():
                            roots.append(w)
                    except Exception:
                        pass
            else:
                roots.append(a)
        return roots

    def active_window(self):
        for a in self._apps():
            for w in self._children(a):
                if "active" in _states(w):
                    return w
        return None

    def tree(self, app=None, window=None, ref=None, max_depth=25, interactive_only=False, max_nodes=400):
        if not (app or window or ref):
            w = self.active_window()
            if w is None:
                raise ValueError("no hay ventana activa visible por accesibilidad; indica app, window o ref")
            roots = [w]
        else:
            roots = self._find_root(app, window, ref)
        if not roots:
            raise ValueError("no encontré esa app o ventana en el árbol de accesibilidad")
        lines, count = [], [0]

        def walk(acc, depth):
            if count[0] >= max_nodes:
                return
            st = _states(acc)
            if depth > 0 and "showing" not in st and _role(acc) not in ("menu",):
                return
            role = _role(acc)
            show = not interactive_only or role in INTERACTIVE_ROLES or depth == 0
            if show:
                lines.append("  " * depth + self.describe(acc))
                count[0] += 1
            if depth >= max_depth or is_password(acc):
                return
            for c in self._children(acc):
                walk(c, depth + (1 if show else 0))

        for r in roots:
            walk(r, 0)
        if count[0] >= max_nodes:
            lines.append(f"… (cortado en {max_nodes} nodos; usa ref=… para bajar a una rama o interactive_only)")
        return "\n".join(lines)

    def find(self, query=None, role=None, app=None, window=None, max_results=30):
        roots = self._find_root(app, window) if (app or window) else (
            [self.active_window()] if self.active_window() else list(self._apps()))
        q = (query or "").lower()
        results = []
        visited = [0]

        def walk(acc, depth):
            if len(results) >= max_results or visited[0] > 20000 or depth > 40:
                return
            visited[0] += 1
            r = _role(acc)
            try:
                name = acc.get_name() or ""
            except Exception:
                name = ""
            if (not role or role.lower() == r) and (not q or q in name.lower()) and depth > 0:
                if "showing" in _states(acc) or r in ("menu", "menu item"):
                    results.append(self.describe(acc))
            if is_password(acc):
                return
            for c in self._children(acc):
                walk(c, depth + 1)

        for r in roots:
            if r is not None:
                walk(r, 0)
        return results

    # ------------------------------------------------------------ acciones

    def do_action(self, ref, action=None):
        acc = self.get(ref)
        ai = acc.get_action_iface()
        if ai is None or ai.get_n_actions() == 0:
            raise ValueError(f"{ref} no tiene acciones; usa click con coordenadas")
        names = [ai.get_action_name(i) for i in range(ai.get_n_actions())]
        if action:
            if action not in names:
                raise ValueError(f"{ref} no tiene la acción {action!r}; tiene {names}")
            idx = names.index(action)
        else:
            idx = next((names.index(n) for n in ("click", "press", "activate", "toggle", "jump", "open")
                        if n in names), 0)
        ok = ai.do_action(idx)
        return {"ok": bool(ok), "action": names[idx], "element": self.describe(acc, with_ref=False)}

    def focus(self, ref):
        acc = self.get(ref)
        if "focused" in _states(acc):
            return True
        comp = acc.get_component_iface()
        if comp is None:
            raise ValueError(f"{ref} no se puede enfocar")
        try:
            return bool(comp.grab_focus())
        except Exception:
            raise ValueError(f"esta app no deja enfocar {ref} por accesibilidad (GTK4 no lo admite); "
                             "haz click sobre el elemento")

    def get_text(self, ref, max_chars=20000):
        acc = self.get(ref)
        if is_password(acc):
            raise PermissionError("es un campo de contraseña: Claude no lee su contenido")
        t = acc.get_text_iface()
        if t is None:
            raise ValueError(f"{ref} no expone texto")
        n = Atspi.Text.get_character_count(t)
        return {"text": Atspi.Text.get_text(t, 0, min(n, max_chars)), "length": n}

    def set_text(self, ref, text):
        acc = self.get(ref)
        if is_password(acc):
            raise PermissionError("es un campo de contraseña: Claude no escribe en él")
        et = acc.get_editable_text_iface()
        if et is None:
            raise ValueError(f"{ref} no es un campo editable por accesibilidad; usa click + type_text")
        return bool(Atspi.EditableText.set_text_contents(et, text))

    def element_app(self, ref):
        acc = self.get(ref)
        return _app_name(acc)

    def toplevel_of(self, ref):
        acc = self.get(ref)
        top = acc
        for anc in _ancestors(acc):
            if _role(anc) == "application":
                break
            top = anc
        return top
