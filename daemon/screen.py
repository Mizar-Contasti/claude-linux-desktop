"""Monitores (Mutter DisplayConfig) y capturas (portal Screenshot de xdg-desktop-portal)."""
import base64
import io
import os
import shutil
import threading
import time
import urllib.parse

from gi.repository import Gio, GLib
from PIL import Image

PORTAL = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"


def monitors():
    """Lista de monitores lógicos: [{index, x, y, width, height, scale, primary, connector}]."""
    bus = Gio.bus_get_sync(Gio.BusType.SESSION)
    res = bus.call_sync("org.gnome.Mutter.DisplayConfig", "/org/gnome/Mutter/DisplayConfig",
                        "org.gnome.Mutter.DisplayConfig", "GetCurrentState", None, None, 0, 5000, None)
    _serial, mons, logical, _props = res.unpack()
    modes = {}
    for (connector, *_), mlist, _mprops in mons:
        for mode_id, w, h, *_rest in mlist:
            mprops = _rest[-1]
            if mprops.get("is-current"):
                modes[connector] = (w, h)
    out = []
    for x, y, scale, transform, primary, mon_specs, _p in logical:
        connector = mon_specs[0][0]
        w, h = modes.get(connector, (0, 0))
        if transform in (1, 3, 5, 7):
            w, h = h, w
        out.append({"x": x, "y": y, "width": round(w / scale), "height": round(h / scale),
                    "scale": scale, "primary": bool(primary), "connector": connector})
    out.sort(key=lambda m: (m["x"], m["y"]))
    for i, m in enumerate(out):
        m["index"] = i
    return out


def stage_size(mons=None):
    mons = mons or monitors()
    return (max(m["x"] + m["width"] for m in mons), max(m["y"] + m["height"] for m in mons))


def _portal_screenshot(timeout=20):
    """Pide una captura no interactiva al portal. Devuelve la ruta del PNG que crea GNOME."""
    bus = Gio.bus_get_sync(Gio.BusType.SESSION)
    sender = bus.get_unique_name()[1:].replace(".", "_")
    token = "cdc%d_%d" % (os.getpid(), int(time.time() * 1000))
    path = f"{PORTAL_PATH}/request/{sender}/{token}"
    done = threading.Event()
    result = {}

    def on_response(_c, _s, _p, _i, _sig, params, *_):
        result["r"] = params.unpack()
        done.set()

    sub = bus.signal_subscribe(PORTAL, "org.freedesktop.portal.Request", "Response", path, None, 0, on_response)
    try:
        bus.call_sync(PORTAL, PORTAL_PATH, "org.freedesktop.portal.Screenshot", "Screenshot",
                      GLib.Variant("(sa{sv})", ("", {"handle_token": GLib.Variant("s", token),
                                                     "interactive": GLib.Variant("b", False)})),
                      None, 0, timeout * 1000, None)
        # La señal llega por el bucle principal de GLib (que corre en otro hilo).
        if not done.wait(timeout):
            raise RuntimeError("el portal de capturas no respondió")
    finally:
        bus.signal_unsubscribe(sub)
    code, data = result["r"]
    if code != 0:
        raise RuntimeError("el portal rechazó la captura (código %d)" % code)
    return urllib.parse.unquote(urllib.parse.urlparse(data["uri"]).path)


def grab(save_dir, shell_shot=None, keep=10):
    """Captura todo el escritorio. Devuelve (imagen PIL, ruta, método)."""
    t0 = time.time()
    os.makedirs(save_dir, mode=0o700, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    full_path = os.path.join(save_dir, f"captura-{stamp}-{int(t0 * 1000) % 1000:03d}.png")
    method = "portal"
    if shell_shot:
        # Extensión de GNOME Shell: sin destello ni sonido.
        try:
            shell_shot(full_path)
            method = "extensión (silenciosa)"
        except Exception as e:  # noqa: BLE001
            method = f"portal (la extensión falló: {e})"
    if not method.startswith("extensión"):
        # Portal Screenshot: GNOME hace un destello. La guarda en ~/Imágenes; la movemos aquí.
        src = _portal_screenshot()
        if os.path.getmtime(src) >= t0 - 2:
            shutil.move(src, full_path)
        else:
            shutil.copy(src, full_path)
    os.chmod(full_path, 0o600)
    _prune(save_dir, keep)
    img = Image.open(full_path)
    img.load()
    return img, full_path, method


def target_box(mons, monitor=None, region=None):
    """Caja (x1, y1, x2, y2) en px de pantalla y su descripción."""
    sw, sh = stage_size(mons)
    if region:
        return (region["x"], region["y"], region["x"] + region["width"], region["y"] + region["height"]), "región"
    if monitor == "all":
        return (0, 0, sw, sh), "todo el escritorio"
    if monitor is None:
        m = next((m for m in mons if m["primary"]), mons[0])
    else:
        if not (0 <= int(monitor) < len(mons)):
            raise ValueError(f"monitor {monitor} no existe (hay {len(mons)})")
        m = mons[int(monitor)]
    return (m["x"], m["y"], m["x"] + m["width"], m["y"] + m["height"]), f"monitor {m['index']} ({m['connector']})"


def crop_screen(img, box, mons):
    """Recorta una caja en px de pantalla de la captura completa (tiene en cuenta el escalado)."""
    factor = img.width / stage_size(mons)[0]
    return img.crop(tuple(round(v * factor) for v in box))


def fit(img, max_size):
    w, h = img.size
    k = min(1.0, max_size / max(w, h))
    if k < 1.0:
        img = img.resize((max(1, round(w * k)), max(1, round(h * k))), Image.LANCZOS)
    return img


def png_b64(img):
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "PNG", optimize=False)
    return base64.b64encode(buf.getvalue()).decode()


def capture(save_dir, monitor=None, region=None, max_size=1568, keep=10, shell_shot=None):
    """Hace una captura y la recorta/escala.

    monitor: índice, "all" o None (= principal). region: dict x,y,width,height en px de pantalla.
    Devuelve dict con png_base64, path, origin (x,y de pantalla), scale (px de pantalla por px de imagen).
    """
    img, full_path, method = grab(save_dir, shell_shot, keep)
    mons = monitors()
    box, label = target_box(mons, monitor, region)
    crop = fit(crop_screen(img, box, mons), max_size)
    return {
        "png_base64": png_b64(crop),
        "path": full_path,
        "label": label,
        "method": method,
        "origin": [box[0], box[1]],
        "screen_size": [box[2] - box[0], box[3] - box[1]],
        "image_size": list(crop.size),
        "scale": (box[2] - box[0]) / crop.size[0],
        "monitors": mons,
    }


def _prune(folder, keep, max_age=3600):
    """Guarda solo las últimas `keep` capturas y ninguna de más de una hora (pueden tener datos privados)."""
    files = sorted(f for f in os.listdir(folder) if f.startswith("captura-"))
    now = time.time()
    old = [f for f in files if now - os.path.getmtime(os.path.join(folder, f)) > max_age]
    for f in set(files[:-keep] + old):
        try:
            os.remove(os.path.join(folder, f))
        except OSError:
            pass
