"""Monitors (Mutter DisplayConfig) and screenshots (xdg-desktop-portal Screenshot portal)."""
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
    """List of logical monitors: [{index, x, y, width, height, scale, primary, connector}]."""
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
    """Request a non-interactive screenshot from the portal. Returns the path of the PNG GNOME creates."""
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
        # The signal arrives via the GLib main loop (running in another thread).
        if not done.wait(timeout):
            raise RuntimeError("the screenshot portal did not respond")
    finally:
        bus.signal_unsubscribe(sub)
    code, data = result["r"]
    if code != 0:
        raise RuntimeError("the portal rejected the screenshot (code %d)" % code)
    return urllib.parse.unquote(urllib.parse.urlparse(data["uri"]).path)


def grab(save_dir, shell_shot=None, keep=10):
    """Capture the whole desktop. Returns (PIL image, path, method)."""
    t0 = time.time()
    os.makedirs(save_dir, mode=0o700, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    full_path = os.path.join(save_dir, f"captura-{stamp}-{int(t0 * 1000) % 1000:03d}.png")
    method = "portal"
    if shell_shot:
        # GNOME Shell extension: no flash or sound.
        try:
            shell_shot(full_path)
            method = "extension (silent)"
        except Exception as e:  # noqa: BLE001
            method = f"portal (extension failed: {e})"
    if not method.startswith("extension"):
        # Screenshot portal: GNOME flashes the screen. It saves to ~/Pictures; we move it here.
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
    """Box (x1, y1, x2, y2) in screen px and its description."""
    sw, sh = stage_size(mons)
    if region:
        return (region["x"], region["y"], region["x"] + region["width"], region["y"] + region["height"]), "region"
    if monitor == "all":
        return (0, 0, sw, sh), "whole desktop"
    if monitor is None:
        m = next((m for m in mons if m["primary"]), mons[0])
    else:
        if not (0 <= int(monitor) < len(mons)):
            raise ValueError(f"monitor {monitor} does not exist (there are {len(mons)})")
        m = mons[int(monitor)]
    return (m["x"], m["y"], m["x"] + m["width"], m["y"] + m["height"]), f"monitor {m['index']} ({m['connector']})"


def crop_screen(img, box, mons):
    """Crop a box in screen px from the full screenshot (accounts for scaling)."""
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
    """Take a screenshot and crop/scale it.

    monitor: index, "all" or None (= primary). region: dict x,y,width,height in screen px.
    Returns a dict with png_base64, path, origin (screen x,y), scale (screen px per image px).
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
    """Keep only the last `keep` screenshots and none older than an hour (they may contain private data)."""
    files = sorted(f for f in os.listdir(folder) if f.startswith("captura-"))
    now = time.time()
    old = [f for f in files if now - os.path.getmtime(os.path.join(folder, f)) > max_age]
    for f in set(files[:-keep] + old):
        try:
            os.remove(os.path.join(folder, f))
        except OSError:
            pass
