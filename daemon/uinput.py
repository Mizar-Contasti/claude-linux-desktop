"""Dispositivos virtuales de teclado y puntero mediante /dev/uinput (sin dependencias).

El puntero es *absoluto* (como la tableta de una máquina virtual): GNOME lo mapea a
todo el escritorio, así que basta con convertir coordenadas de pantalla al rango 0..65535.
"""
import fcntl
import os
import struct
import time

# ioctl de linux/uinput.h
UI_DEV_CREATE = 0x5501
UI_DEV_DESTROY = 0x5502
UI_DEV_SETUP = 0x405C5503
UI_ABS_SETUP = 0x401C5504
UI_SET_EVBIT = 0x40045564
UI_SET_KEYBIT = 0x40045565
UI_SET_RELBIT = 0x40045566
UI_SET_ABSBIT = 0x40045567

EV_SYN, EV_KEY, EV_REL, EV_ABS = 0, 1, 2, 3
SYN_REPORT = 0
ABS_X, ABS_Y = 0, 1
REL_HWHEEL, REL_WHEEL = 6, 8
REL_WHEEL_HI_RES, REL_HWHEEL_HI_RES = 0x0B, 0x0C
BTN_LEFT, BTN_RIGHT, BTN_MIDDLE = 0x110, 0x111, 0x112
BUTTONS = {"left": BTN_LEFT, "right": BTN_RIGHT, "middle": BTN_MIDDLE}
BUS_VIRTUAL = 0x06
ABS_MAX = 65535

KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_LEFTALT, KEY_LEFTMETA, KEY_RIGHTALT = 29, 42, 56, 125, 100

_EVENT = struct.Struct("llHHi")  # struct input_event en 64 bits


class _Device:
    def __init__(self, name, setup):
        self.fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            setup(self.fd)
            # struct uinput_setup { input_id {bus, vendor, product, version}; char name[80]; u32 ff }
            data = struct.pack("HHHH80sI", BUS_VIRTUAL, 0x1209, 0xCDC0 + len(name) % 16, 1, name.encode()[:79], 0)
            fcntl.ioctl(self.fd, UI_DEV_SETUP, data)
            fcntl.ioctl(self.fd, UI_DEV_CREATE)
        except Exception:
            os.close(self.fd)
            raise

    def emit(self, etype, code, value, sync=True):
        os.write(self.fd, _EVENT.pack(0, 0, etype, code, value))
        if sync:
            os.write(self.fd, _EVENT.pack(0, 0, EV_SYN, SYN_REPORT, 0))

    def close(self):
        if self.fd is not None:
            try:
                fcntl.ioctl(self.fd, UI_DEV_DESTROY)
            finally:
                os.close(self.fd)
                self.fd = None


class Keyboard(_Device):
    def __init__(self):
        def setup(fd):
            fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
            for code in range(1, 249):
                fcntl.ioctl(fd, UI_SET_KEYBIT, code)

        super().__init__("Claude Desktop Control teclado", setup)
        self.down = set()

    def press(self, code):
        self.emit(EV_KEY, code, 1)
        self.down.add(code)

    def release(self, code):
        self.emit(EV_KEY, code, 0)
        self.down.discard(code)

    def release_all(self):
        for code in list(self.down):
            self.release(code)


class Pointer(_Device):
    def __init__(self):
        def setup(fd):
            fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
            for b in BUTTONS.values():
                fcntl.ioctl(fd, UI_SET_KEYBIT, b)
            fcntl.ioctl(fd, UI_SET_EVBIT, EV_REL)
            for r in (REL_WHEEL, REL_HWHEEL, REL_WHEEL_HI_RES, REL_HWHEEL_HI_RES):
                fcntl.ioctl(fd, UI_SET_RELBIT, r)
            fcntl.ioctl(fd, UI_SET_EVBIT, EV_ABS)
            for axis in (ABS_X, ABS_Y):
                fcntl.ioctl(fd, UI_SET_ABSBIT, axis)
                # struct uinput_abs_setup { u16 code; (pad); input_absinfo {value,min,max,fuzz,flat,res} }
                fcntl.ioctl(fd, UI_ABS_SETUP, struct.pack("Hxxiiiiii", axis, 0, 0, ABS_MAX, 0, 0, 0))

        super().__init__("Claude Desktop Control puntero", setup)
        self.buttons_down = set()

    def move_abs(self, nx, ny):
        """nx, ny en 0..ABS_MAX."""
        self.emit(EV_ABS, ABS_X, int(nx), sync=False)
        self.emit(EV_ABS, ABS_Y, int(ny))

    def button(self, name, down):
        code = BUTTONS[name]
        self.emit(EV_KEY, code, 1 if down else 0)
        (self.buttons_down.add if down else self.buttons_down.discard)(code)

    def scroll(self, dx, dy):
        # dy > 0 = hacia abajo (convención de pantalla); el kernel usa positivo = arriba.
        for _ in range(abs(int(dy))):
            v = -1 if dy > 0 else 1
            self.emit(EV_REL, REL_WHEEL, v, sync=False)
            self.emit(EV_REL, REL_WHEEL_HI_RES, v * 120)
            time.sleep(0.03)
        for _ in range(abs(int(dx))):
            v = 1 if dx > 0 else -1
            self.emit(EV_REL, REL_HWHEEL, v, sync=False)
            self.emit(EV_REL, REL_HWHEEL_HI_RES, v * 120)
            time.sleep(0.03)

    def release_all(self):
        for name, code in BUTTONS.items():
            if code in self.buttons_down:
                self.button(name, False)
