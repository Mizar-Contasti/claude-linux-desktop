"""Find and launch installed applications (.desktop)."""
import os
import re
import secrets
import subprocess

from gi.repository import Gio


def _info(app_id):
    try:
        return Gio.DesktopAppInfo.new(app_id)
    except TypeError:
        return None


def describe(info):
    return {"id": info.get_id(), "name": info.get_name(), "description": info.get_description() or "",
            "exec": (info.get_executable() or "")}


def search(query, limit=15):
    out, seen = [], set()
    for group in Gio.DesktopAppInfo.search(query):
        for app_id in group:
            if app_id in seen:
                continue
            seen.add(app_id)
            info = _info(app_id)
            if info and not info.get_nodisplay():
                out.append(describe(info))
            if len(out) >= limit:
                return out
    return out


def resolve(app):
    """Accepts an id ("org.gnome.TextEditor.desktop"), an id without .desktop, or a name ("Text Editor")."""
    for cand in (app, app + ".desktop"):
        info = _info(cand)
        if info:
            return info
    hits = search(app, limit=1)
    if hits:
        return _info(hits[0]["id"])
    raise ValueError(f"no application matches {app!r}")


def launch(app, files=None):
    """Launch the app in its own systemd scope, independent of the daemon.

    That way, if the daemon stops or restarts, open apps keep running (and no orphaned
    processes are left hanging off Claude's session).
    """
    info = resolve(app)
    app_id = info.get_id()
    stem = re.sub(r"[^A-Za-z0-9_.-]", "_", app_id.removesuffix(".desktop"))[:60]
    unit = f"app-cdc-{stem}-{secrets.token_hex(3)}"
    args = [os.path.abspath(f) if not re.match(r"^[a-z]+://", f) else f for f in (files or [])]
    cmd = ["systemd-run", "--user", "--scope", "--collect", "--quiet", f"--unit={unit}",
           "gtk-launch", app_id.removesuffix(".desktop"), *args]
    subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    return describe(info)
