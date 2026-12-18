"""Mouse and keyboard for "Claude's desktop": instead of uinput (which reaches the user's desktop),
events go to the extension in the separate gnome-shell, which injects them only into that desktop."""
from gi.repository import Gio, GLib

NAME = "local.ClaudeDesktopControl.Shell"
PATH = "/local/ClaudeDesktopControl/Input"
IFACE = "local.ClaudeDesktopControl.Input"
# Mutter maps Clutter button numbers (1 left, 2 middle, 3 right) to evdev.
BUTTONS = {"left": 1, "middle": 2, "right": 3}


def _call(method, sig, *args):
    bus = Gio.bus_get_sync(Gio.BusType.SESSION)
    bus.call_sync(NAME, PATH, IFACE, method, GLib.Variant(sig, args), None, 0, 5000, None)


class Keyboard:
    def __init__(self):
        self.down = set()

    def press(self, code):
        _call("Key", "(ub)", code, True)
        self.down.add(code)

    def release(self, code):
        _call("Key", "(ub)", code, False)
        self.down.discard(code)

    def release_all(self):
        for c in list(self.down):
            self.release(c)


class Pointer:
    """Direct coordinates in logical pixels of Claude's desktop."""

    def __init__(self):
        self.down = set()

    def move_to(self, x, y):
        _call("Motion", "(dd)", float(x), float(y))

    def button(self, name, down):
        code = BUTTONS[name]
        _call("Button", "(ub)", code, bool(down))
        (self.down.add if down else self.down.discard)(code)

    def scroll(self, dx, dy):
        _call("Scroll", "(ii)", int(dx), int(dy))

    def release_all(self):
        for c in list(self.down):
            _call("Button", "(ub)", c, False)
        self.down.clear()


def set_clipboard(text):
    _call("SetClipboard", "(s)", text)
