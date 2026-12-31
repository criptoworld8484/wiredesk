"""Linux /dev/uinput virtual keyboard, relative mouse, and absolute pointer driver."""

from __future__ import annotations

import fcntl
import logging
import os
import struct
import threading
import time
from collections.abc import Callable
from typing import Any

from .xkb_map import MODIFIER_KEYSYMS, XkbKeymap

LOG = logging.getLogger("wiredesk.uinput")

UINPUT_PATH = "/dev/uinput"

# Linux uinput ioctl numbers (verified against /usr/include/linux/uinput.h)
UI_DEV_CREATE = 0x5501
UI_DEV_DESTROY = 0x5502
UI_DEV_SETUP = 0x405C5503
UI_ABS_SETUP = 0x401C5504
UI_SET_EVBIT = 0x40045564
UI_SET_KEYBIT = 0x40045565
UI_SET_RELBIT = 0x40045566
UI_SET_ABSBIT = 0x40045567

# Bus & event constants
BUS_VIRTUAL = 0x06
EV_SYN = 0x00
EV_KEY = 0x01
EV_REL = 0x02
EV_ABS = 0x03
SYN_REPORT = 0x00

REL_X = 0x00
REL_Y = 0x01
REL_HWHEEL = 0x06
REL_WHEEL = 0x08

ABS_X = 0x00
ABS_Y = 0x01
ABS_MAX = 32767

BTN_LEFT = 0x110
BTN_RIGHT = 0x111
BTN_MIDDLE = 0x112
BTN_SIDE = 0x113
BTN_EXTRA = 0x114

_MOUSE_BUTTONS = (BTN_LEFT, BTN_RIGHT, BTN_MIDDLE, BTN_SIDE, BTN_EXTRA)
_ABS_BUTTONS = (BTN_LEFT, BTN_RIGHT, BTN_MIDDLE)

_INPUT_EVENT_STRUCT = struct.Struct("llHHi")
_UINPUT_SETUP_STRUCT = struct.Struct("=HHHH80sI")
_UINPUT_ABS_SETUP_STRUCT = struct.Struct("=Hxx6i")

OpenFn = Callable[[str, int], int]
IoctlFn = Callable[..., Any]
WriteFn = Callable[[int, bytes], int]
CloseFn = Callable[[int], None]
SleepFn = Callable[[float], None]


def pack_input_event(ev_type: int, code: int, value: int) -> bytes:
    """Pack a single Linux struct input_event."""
    return _INPUT_EVENT_STRUCT.pack(0, 0, ev_type, code, int(value))


def pack_uinput_setup(name: str, vendor: int = 0x1D6B, product: int = 0x0104, version: int = 1) -> bytes:
    """Pack a 92-byte struct uinput_setup."""
    raw_name = name.encode("utf-8")[:79]
    return _UINPUT_SETUP_STRUCT.pack(BUS_VIRTUAL, vendor, product, version, raw_name, 0)


def pack_abs_setup(code: int, min_val: int = 0, max_val: int = ABS_MAX) -> bytes:
    """Pack a 28-byte struct uinput_abs_setup."""
    return _UINPUT_ABS_SETUP_STRUCT.pack(code, 0, min_val, max_val, 0, 0, 0)


class UInputDriver:
    """Creates 3 isolated virtual input devices (keyboard, relative mouse, absolute pointer)."""

    def __init__(
        self,
        keymap: XkbKeymap | None = None,
        *,
        device_path: str = UINPUT_PATH,
        open_fn: OpenFn | None = None,
        ioctl_fn: IoctlFn | None = None,
        write_fn: WriteFn | None = None,
        close_fn: CloseFn | None = None,
        sleep_fn: SleepFn | None = None,
    ) -> None:
        self._keymap = keymap if keymap is not None else XkbKeymap()
        self._device_path = device_path
        self._open = open_fn if open_fn is not None else os.open
        self._ioctl = ioctl_fn if ioctl_fn is not None else fcntl.ioctl
        self._write = write_fn if write_fn is not None else os.write
        self._close = close_fn if close_fn is not None else os.close
        self._sleep = sleep_fn if sleep_fn is not None else time.sleep

        self._lock = threading.Lock()
        self._kbd_fd: int | None = None
        self._mouse_fd: int | None = None
        self._abs_fd: int | None = None

        self._rem_x = 0.0
        self._rem_y = 0.0
        self._last_pointer_abs = False
        self._held_user_mods: set[int] = set()
        self._active_keysyms: dict[int, tuple[int, tuple[int, ...]]] = {}
        self._pressed_buttons: dict[int, int] = {}

    @property
    def is_open(self) -> bool:
        return self._kbd_fd is not None and self._mouse_fd is not None and self._abs_fd is not None

    @property
    def keymap(self) -> XkbKeymap:
        return self._keymap

    def _emit_events(self, fd: int | None, events: list[tuple[int, int, int]]) -> None:
        if fd is None or not events:
            return
        buf = bytearray()
        for ev_type, code, value in events:
            buf.extend(pack_input_event(ev_type, code, value))
        buf.extend(pack_input_event(EV_SYN, SYN_REPORT, 0))
        self._write(fd, bytes(buf))

    def _create_keyboard(self) -> int:
        fd = self._open(self._device_path, os.O_WRONLY | os.O_NONBLOCK)
        try:
            self._ioctl(fd, UI_SET_EVBIT, EV_SYN)
            self._ioctl(fd, UI_SET_EVBIT, EV_KEY)
            for code in range(1, 249):
                self._ioctl(fd, UI_SET_KEYBIT, code)
            self._ioctl(fd, UI_DEV_SETUP, pack_uinput_setup("WireDesk Virtual Keyboard", product=0x0101))
            self._ioctl(fd, UI_DEV_CREATE)
            return fd
        except Exception:
            self._safe_destroy_and_close(fd, destroy=False)
            raise

    def _create_mouse(self) -> int:
        fd = self._open(self._device_path, os.O_WRONLY | os.O_NONBLOCK)
        try:
            self._ioctl(fd, UI_SET_EVBIT, EV_SYN)
            self._ioctl(fd, UI_SET_EVBIT, EV_KEY)
            for btn in _MOUSE_BUTTONS:
                self._ioctl(fd, UI_SET_KEYBIT, btn)
            self._ioctl(fd, UI_SET_EVBIT, EV_REL)
            for axis in (REL_X, REL_Y, REL_WHEEL, REL_HWHEEL):
                self._ioctl(fd, UI_SET_RELBIT, axis)
            self._ioctl(fd, UI_DEV_SETUP, pack_uinput_setup("WireDesk Virtual Mouse", product=0x0102))
            self._ioctl(fd, UI_DEV_CREATE)
            return fd
        except Exception:
            self._safe_destroy_and_close(fd, destroy=False)
            raise

    def _create_abs_pointer(self) -> int:
        fd = self._open(self._device_path, os.O_WRONLY | os.O_NONBLOCK)
        try:
            self._ioctl(fd, UI_SET_EVBIT, EV_SYN)
            self._ioctl(fd, UI_SET_EVBIT, EV_KEY)
            for btn in _ABS_BUTTONS:
                self._ioctl(fd, UI_SET_KEYBIT, btn)
            self._ioctl(fd, UI_SET_EVBIT, EV_ABS)
            self._ioctl(fd, UI_SET_ABSBIT, ABS_X)
            self._ioctl(fd, UI_SET_ABSBIT, ABS_Y)
            self._ioctl(fd, UI_ABS_SETUP, pack_abs_setup(ABS_X, 0, ABS_MAX))
            self._ioctl(fd, UI_ABS_SETUP, pack_abs_setup(ABS_Y, 0, ABS_MAX))
            self._ioctl(fd, UI_DEV_SETUP, pack_uinput_setup("WireDesk Virtual Pointer", product=0x0103))
            self._ioctl(fd, UI_DEV_CREATE)
            return fd
        except Exception:
            self._safe_destroy_and_close(fd, destroy=False)
            raise

    def _safe_destroy_and_close(self, fd: int, *, destroy: bool = True) -> None:
        if destroy:
            try:
                self._ioctl(fd, UI_DEV_DESTROY)
            except Exception:
                pass
        try:
            self._close(fd)
        except Exception:
            pass

    def open(self) -> None:
        with self._lock:
            if self.is_open:
                return
            kbd_fd: int | None = None
            mouse_fd: int | None = None
            abs_fd: int | None = None
            try:
                kbd_fd = self._create_keyboard()
                mouse_fd = self._create_mouse()
                abs_fd = self._create_abs_pointer()
            except Exception:
                if abs_fd is not None:
                    self._safe_destroy_and_close(abs_fd)
                if mouse_fd is not None:
                    self._safe_destroy_and_close(mouse_fd)
                if kbd_fd is not None:
                    self._safe_destroy_and_close(kbd_fd)
                raise

            self._kbd_fd = kbd_fd
            self._mouse_fd = mouse_fd
            self._abs_fd = abs_fd
            self._sleep(0.05)
            LOG.info(
                "Opened /dev/uinput virtual devices (layout=%s variant=%s)",
                self._keymap.config.layout,
                self._keymap.config.variant or "default",
            )

    def _release_all_locked(self) -> None:
        # Release active non-modifier keys and their synthetic modifiers
        if self._kbd_fd is not None:
            for _sym, (keycode, synth_mods) in list(self._active_keysyms.items()):
                try:
                    self._emit_events(self._kbd_fd, [(EV_KEY, keycode, 0)])
                    for mod in reversed(synth_mods):
                        if mod not in self._held_user_mods:
                            self._emit_events(self._kbd_fd, [(EV_KEY, mod, 0)])
                except Exception:
                    pass
            for mod in list(self._held_user_mods):
                try:
                    self._emit_events(self._kbd_fd, [(EV_KEY, mod, 0)])
                except Exception:
                    pass
        self._active_keysyms.clear()
        self._held_user_mods.clear()

        for btn, btn_fd in list(self._pressed_buttons.items()):
            try:
                self._emit_events(btn_fd, [(EV_KEY, btn, 0)])
            except Exception:
                pass
        self._pressed_buttons.clear()

    def close(self) -> None:
        with self._lock:
            self._release_all_locked()
            for attr in ("_kbd_fd", "_mouse_fd", "_abs_fd"):
                fd = getattr(self, attr)
                if fd is not None:
                    self._safe_destroy_and_close(fd)
                    setattr(self, attr, None)
            self._rem_x = 0.0
            self._rem_y = 0.0
            self._last_pointer_abs = False

    def pointer_motion_rel(self, dx: float, dy: float) -> None:
        with self._lock:
            if self._mouse_fd is None:
                return
            self._last_pointer_abs = False
            total_x = float(dx) + self._rem_x
            total_y = float(dy) + self._rem_y
            step_x = int(round(total_x))
            step_y = int(round(total_y))
            self._rem_x = total_x - step_x
            self._rem_y = total_y - step_y

            events: list[tuple[int, int, int]] = []
            if step_x != 0:
                events.append((EV_REL, REL_X, step_x))
            if step_y != 0:
                events.append((EV_REL, REL_Y, step_y))
            if events:
                self._emit_events(self._mouse_fd, events)

    def pointer_motion_abs(self, nx: float, ny: float) -> None:
        with self._lock:
            if self._abs_fd is None:
                return
            self._last_pointer_abs = True
            cx = max(0.0, min(1.0, float(nx)))
            cy = max(0.0, min(1.0, float(ny)))
            ax = int(round(cx * ABS_MAX))
            ay = int(round(cy * ABS_MAX))
            self._emit_events(self._abs_fd, [(EV_ABS, ABS_X, ax), (EV_ABS, ABS_Y, ay)])

    def pointer_button(self, button_code: int, pressed: bool) -> None:
        with self._lock:
            code = int(button_code)
            val = 1 if pressed else 0
            if pressed:
                if self._last_pointer_abs and code in _ABS_BUTTONS and self._abs_fd is not None:
                    target_fd = self._abs_fd
                else:
                    target_fd = self._mouse_fd
                if target_fd is None:
                    return
                self._emit_events(target_fd, [(EV_KEY, code, val)])
                self._pressed_buttons[code] = target_fd
            else:
                default_fd = (
                    self._abs_fd
                    if (self._last_pointer_abs and code in _ABS_BUTTONS and self._abs_fd is not None)
                    else self._mouse_fd
                )
                target_fd = self._pressed_buttons.pop(code, default_fd)
                if target_fd is None:
                    return
                self._emit_events(target_fd, [(EV_KEY, code, val)])

    def pointer_scroll(self, dx: int, dy: int) -> None:
        with self._lock:
            if self._mouse_fd is None:
                return
            events: list[tuple[int, int, int]] = []
            if dy != 0:
                # Portal/Wayland positive dy means scroll down; evdev REL_WHEEL negative is scroll down.
                events.append((EV_REL, REL_WHEEL, -int(dy)))
            if dx != 0:
                events.append((EV_REL, REL_HWHEEL, int(dx)))
            if events:
                self._emit_events(self._mouse_fd, events)

    def keyboard_keysym(self, keysym: int, pressed: bool) -> bool:
        """Emit a keyboard keysym via uinput. Returns False if unmapped."""
        with self._lock:
            if self._kbd_fd is None:
                return False

            mod_code = MODIFIER_KEYSYMS.get(keysym)
            if mod_code is not None:
                if pressed:
                    self._held_user_mods.add(mod_code)
                    self._emit_events(self._kbd_fd, [(EV_KEY, mod_code, 1)])
                else:
                    self._held_user_mods.discard(mod_code)
                    self._emit_events(self._kbd_fd, [(EV_KEY, mod_code, 0)])
                return True

            if pressed:
                strokes = self._keymap.lookup(keysym)
                if not strokes:
                    return False

                # Tap prefix dead-key strokes first
                for prefix in strokes[:-1]:
                    p_mods = tuple(m for m in prefix.modifiers if m not in self._held_user_mods)
                    if p_mods:
                        for m in p_mods:
                            self._emit_events(self._kbd_fd, [(EV_KEY, m, 1)])
                    self._emit_events(self._kbd_fd, [(EV_KEY, prefix.keycode, 1)])
                    self._emit_events(self._kbd_fd, [(EV_KEY, prefix.keycode, 0)])
                    if p_mods:
                        for m in reversed(p_mods):
                            self._emit_events(self._kbd_fd, [(EV_KEY, m, 0)])
                    self._sleep(0.002)

                final = strokes[-1]
                # Defensive release if same keysym is pressed again without release
                prev = self._active_keysyms.pop(keysym, None)
                if prev is not None:
                    prev_code, prev_mods = prev
                    self._emit_events(self._kbd_fd, [(EV_KEY, prev_code, 0)])
                    for m in reversed(prev_mods):
                        if m not in self._held_user_mods:
                            self._emit_events(self._kbd_fd, [(EV_KEY, m, 0)])

                synth_mods = tuple(m for m in final.modifiers if m not in self._held_user_mods)
                for m in synth_mods:
                    self._emit_events(self._kbd_fd, [(EV_KEY, m, 1)])
                self._emit_events(self._kbd_fd, [(EV_KEY, final.keycode, 1)])
                self._active_keysyms[keysym] = (final.keycode, synth_mods)
                return True

            active = self._active_keysyms.pop(keysym, None)
            if active is not None:
                keycode, synth_mods = active
                self._emit_events(self._kbd_fd, [(EV_KEY, keycode, 0)])
                for m in reversed(synth_mods):
                    if m not in self._held_user_mods:
                        self._emit_events(self._kbd_fd, [(EV_KEY, m, 0)])
                return True

            strokes = self._keymap.lookup(keysym)
            if not strokes:
                return False
            self._emit_events(self._kbd_fd, [(EV_KEY, strokes[-1].keycode, 0)])
            return True
