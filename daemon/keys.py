"""Traduce texto y atajos a códigos de tecla evdev según la distribución activa de GNOME.

Usa libxkbcommon (ctypes) para saber qué tecla y qué modificadores producen cada carácter
en la distribución configurada (por ejemplo «us», «es», «latam»). Los caracteres que no
existen en la distribución se escriben con Ctrl+Shift+U + código hexadecimal (IBus/GTK).
"""
import ctypes
import ctypes.util
import subprocess

_xkb = ctypes.CDLL(ctypes.util.find_library("xkbcommon") or "libxkbcommon.so.0")


class _RuleNames(ctypes.Structure):
    _fields_ = [(n, ctypes.c_char_p) for n in ("rules", "model", "layout", "variant", "options")]


_xkb.xkb_context_new.restype = ctypes.c_void_p
_xkb.xkb_context_new.argtypes = [ctypes.c_int]
_xkb.xkb_keymap_new_from_names.restype = ctypes.c_void_p
_xkb.xkb_keymap_new_from_names.argtypes = [ctypes.c_void_p, ctypes.POINTER(_RuleNames), ctypes.c_int]
for _f in ("xkb_keymap_min_keycode", "xkb_keymap_max_keycode"):
    getattr(_xkb, _f).restype = ctypes.c_uint32
    getattr(_xkb, _f).argtypes = [ctypes.c_void_p]
_xkb.xkb_keymap_num_layouts_for_key.restype = ctypes.c_uint32
_xkb.xkb_keymap_num_layouts_for_key.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
_xkb.xkb_keymap_num_levels_for_key.restype = ctypes.c_uint32
_xkb.xkb_keymap_num_levels_for_key.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32]
_xkb.xkb_keymap_key_get_syms_by_level.restype = ctypes.c_int
_xkb.xkb_keymap_key_get_syms_by_level.argtypes = [
    ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.POINTER(ctypes.c_uint32))]
_xkb.xkb_keymap_key_get_mods_for_level.restype = ctypes.c_size_t
_xkb.xkb_keymap_key_get_mods_for_level.argtypes = [
    ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32), ctypes.c_size_t]
_xkb.xkb_keymap_mod_get_index.restype = ctypes.c_uint32
_xkb.xkb_keymap_mod_get_index.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
_xkb.xkb_utf32_to_keysym.restype = ctypes.c_uint32
_xkb.xkb_utf32_to_keysym.argtypes = [ctypes.c_uint32]
_xkb.xkb_keysym_from_name.restype = ctypes.c_uint32
_xkb.xkb_keysym_from_name.argtypes = [ctypes.c_char_p, ctypes.c_int]

KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT, KEY_LEFTMETA, KEY_RIGHTALT = 29, 42, 56, 125, 100

# Teclas con nombre (independientes de la distribución): código evdev.
NAMED = {
    "esc": 1, "escape": 1, "backspace": 14, "tab": 15, "enter": 28, "return": 28, "space": 57,
    "capslock": 58, "home": 102, "up": 103, "pageup": 104, "page_up": 104, "left": 105, "right": 106,
    "end": 107, "down": 108, "pagedown": 109, "page_down": 109, "insert": 110, "delete": 111, "del": 111,
    "menu": 127, "print": 99, "printscreen": 99,
    **{f"f{i}": 58 + i for i in range(1, 11)}, "f11": 87, "f12": 88,
}
MODIFIERS = {
    "ctrl": KEY_LEFTCTRL, "control": KEY_LEFTCTRL, "shift": KEY_LEFTSHIFT, "alt": KEY_LEFTALT,
    "super": KEY_LEFTMETA, "meta": KEY_LEFTMETA, "win": KEY_LEFTMETA, "cmd": KEY_LEFTMETA, "altgr": KEY_RIGHTALT,
}


def current_layout():
    """Primera fuente de entrada xkb de GNOME → (layout, variant)."""
    try:
        out = subprocess.run(["gsettings", "get", "org.gnome.desktop.input-sources", "sources"],
                             capture_output=True, text=True, timeout=3).stdout
        import ast
        for kind, name in ast.literal_eval(out.replace("@a(ss) ", "")):
            if kind == "xkb":
                layout, _, variant = name.partition("+")
                return layout, variant
    except Exception:
        pass
    return "us", ""


class Keymap:
    def __init__(self, layout="us", variant=""):
        self.layout, self.variant = layout, variant
        ctx = _xkb.xkb_context_new(0)
        names = _RuleNames(b"evdev", b"pc105", layout.encode(), variant.encode(), b"")
        km = _xkb.xkb_keymap_new_from_names(ctx, ctypes.byref(names), 0)
        if not km:
            raise RuntimeError(f"distribución de teclado desconocida: {layout} {variant}")
        idx = lambda n: _xkb.xkb_keymap_mod_get_index(km, n)
        shift, lvl3, mod5 = idx(b"Shift"), idx(b"LevelThree"), idx(b"Mod5")
        bit = lambda i: (1 << i) if i < 32 else 0
        mask_shift, mask_l3 = bit(shift), bit(lvl3) | bit(mod5)
        self.table = {}  # keysym -> (evdev_code, [modificadores evdev])
        for kc in range(_xkb.xkb_keymap_min_keycode(km), _xkb.xkb_keymap_max_keycode(km) + 1):
            if _xkb.xkb_keymap_num_layouts_for_key(km, kc) == 0:
                continue
            for level in range(_xkb.xkb_keymap_num_levels_for_key(km, kc, 0)):
                syms = ctypes.POINTER(ctypes.c_uint32)()
                n = _xkb.xkb_keymap_key_get_syms_by_level(km, kc, 0, level, ctypes.byref(syms))
                if n != 1:
                    continue
                masks = (ctypes.c_uint32 * 8)()
                nm = _xkb.xkb_keymap_key_get_mods_for_level(km, kc, 0, level, masks, 8)
                best = None
                for m in masks[:nm]:
                    if m & ~(mask_shift | mask_l3):
                        continue
                    mods = ([KEY_LEFTSHIFT] if m & mask_shift else []) + ([KEY_RIGHTALT] if m & mask_l3 else [])
                    if best is None or len(mods) < len(best):
                        best = mods
                if best is None:
                    continue
                sym = syms[0]
                old = self.table.get(sym)
                if old is None or len(best) < len(old[1]):
                    self.table[sym] = (kc - 8, best)

    def for_char(self, ch):
        if ch == "\n":
            return (28, [])
        if ch == "\t":
            return (15, [])
        return self.table.get(_xkb.xkb_utf32_to_keysym(ord(ch)))

    def for_name(self, name):
        """Tecla de un atajo: nombre conocido, carácter o nombre de keysym (p. ej. «plus»)."""
        low = name.lower()
        if low in NAMED:
            return (NAMED[low], [])
        if len(name) == 1:
            return self.for_char(name.lower()) or self.for_char(name)
        sym = _xkb.xkb_keysym_from_name(name.encode(), 1)
        return self.table.get(sym) if sym else None


_cache = {}


def keymap():
    lv = current_layout()
    if lv not in _cache:
        _cache.clear()
        _cache[lv] = Keymap(*lv)
    return _cache[lv]


def parse_combo(combo):
    """«ctrl+shift+t» → ([modificadores evdev], tecla evdev)."""
    parts = [p.strip() for p in combo.replace(" ", "").split("+")]
    # «ctrl++» → la tecla es «+»
    if combo.endswith("++"):
        parts = [p for p in parts if p] + ["+"]
    parts = [p for p in parts if p]
    if not parts:
        raise ValueError("atajo vacío")
    mods = []
    for p in parts[:-1]:
        if p.lower() not in MODIFIERS:
            raise ValueError(f"modificador desconocido: {p}")
        mods.append(MODIFIERS[p.lower()])
    last = parts[-1]
    if last.lower() in MODIFIERS:
        return mods, MODIFIERS[last.lower()]
    k = keymap().for_name(last)
    if not k:
        raise ValueError(f"tecla desconocida en la distribución actual: {last}")
    code, extra = k
    return mods + [m for m in extra if m not in mods], code
