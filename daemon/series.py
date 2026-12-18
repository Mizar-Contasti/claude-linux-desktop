"""«Tira de cómic»: varias capturas seguidas devueltas juntas para ver movimiento o animaciones.

Dos formatos:
- «grid»: todos los cuadros en UNA imagen (cuadrícula numerada con su tiempo). Cuesta como una captura.
- «cambios»: el primer cuadro reducido y, de cada cuadro siguiente, solo el recorte de la zona que cambió
  (a resolución real hasta cierto tamaño). Más detalle, más imágenes.
"""
import math
import time

from PIL import Image, ImageChops, ImageDraw, ImageFont

import screen


def _font(size):
    for path in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                 "/usr/share/fonts/truetype/ubuntu/Ubuntu-B.ttf"):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _label(img, text, size=18):
    d = ImageDraw.Draw(img)
    f = _font(size)
    l, t, r, b = d.textbbox((0, 0), text, font=f)
    d.rectangle((0, 0, r - l + 12, b - t + 10), fill=(217, 119, 87))
    d.text((6 - l, 5 - t), text, font=f, fill=(255, 255, 255))


def take(save_dir, frames=6, interval_ms=500, monitor=None, region=None, shell_shot=None, should_stop=None):
    """Toma los cuadros. Devuelve (lista de (t, imagen recortada), caja, etiqueta, método, monitores)."""
    mons = screen.monitors()
    box, label = screen.target_box(mons, monitor, region)
    shots = []
    t0 = time.time()
    method = ""
    for i in range(frames):
        if should_stop and should_stop():
            break
        target = t0 + i * interval_ms / 1000
        delay = target - time.time()
        if delay > 0:
            time.sleep(delay)
        t = time.time() - t0
        img, _path, method = screen.grab(save_dir, shell_shot, keep=10)
        shots.append((t, screen.crop_screen(img, box, mons)))
    return shots, box, label, method, mons


def grid(shots, max_size=1568):
    n = len(shots)
    cols = math.ceil(math.sqrt(n))
    rows = math.ceil(n / cols)
    w, h = shots[0][1].size
    gap = 6
    tile_w = (max_size - gap * (cols - 1)) // cols
    tile_h = round(tile_w * h / w)
    if rows * tile_h + gap * (rows - 1) > max_size:
        tile_h = (max_size - gap * (rows - 1)) // rows
        tile_w = round(tile_h * w / h)
    sheet = Image.new("RGB", (cols * tile_w + gap * (cols - 1), rows * tile_h + gap * (rows - 1)), (40, 40, 40))
    for i, (t, img) in enumerate(shots):
        tile = img.convert("RGB").resize((tile_w, tile_h), Image.LANCZOS)
        _label(tile, f"{i + 1}  +{t:.2f}s", size=max(12, tile_w // 28))
        sheet.paste(tile, ((i % cols) * (tile_w + gap), (i // cols) * (tile_h + gap)))
    return sheet, tile_w / w


def changes(shots, box, max_size=1568, crop_max=900, threshold=24, max_crops=8):
    """Primer cuadro completo (reducido) + recortes de lo que cambió entre cuadros consecutivos."""
    out = []
    first_t, first = shots[0]
    first_small = screen.fit(first.convert("RGB"), max_size)
    _label(first_small, f"1  +{first_t:.2f}s  (completo)")
    out.append({"frame": 1, "t": round(first_t, 2), "kind": "completo", "image": first_small,
                "zone": [box[0], box[1], box[2] - box[0], box[3] - box[1]],
                "scale": first.size[0] / first_small.size[0]})
    factor = 1.0  # px de imagen por px de pantalla (ya recortado)
    prev = first.convert("L")
    for i, (t, img) in enumerate(shots[1:], start=2):
        cur = img.convert("L")
        diff = ImageChops.difference(prev, cur).point(lambda v: 255 if v > threshold else 0)
        bbox = diff.getbbox()
        prev = cur
        if not bbox:
            out.append({"frame": i, "t": round(t, 2), "kind": "sin cambios"})
            continue
        pad = 16
        x1, y1, x2, y2 = (max(0, bbox[0] - pad), max(0, bbox[1] - pad),
                          min(img.width, bbox[2] + pad), min(img.height, bbox[3] + pad))
        crop = screen.fit(img.crop((x1, y1, x2, y2)).convert("RGB"), crop_max)
        _label(crop, f"{i}  +{t:.2f}s", size=14)
        zone = [box[0] + round(x1 / factor), box[1] + round(y1 / factor), round((x2 - x1) / factor),
                round((y2 - y1) / factor)]
        out.append({"frame": i, "t": round(t, 2), "kind": "cambio", "image": crop, "zone": zone,
                    "scale": (x2 - x1) / crop.size[0]})
    # Limita el número de imágenes (cada una cuesta tokens): se quedan las de mayor zona cambiada.
    imgs = [o for o in out if o.get("image") is not None and o["kind"] == "cambio"]
    if len(imgs) > max_crops:
        keep = sorted(imgs, key=lambda o: o["zone"][2] * o["zone"][3], reverse=True)[:max_crops]
        for o in imgs:
            if o not in keep:
                o.pop("image")
                o["kind"] = "cambio (recorte omitido por límite)"
    return out
