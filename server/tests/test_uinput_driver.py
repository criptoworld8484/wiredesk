"""Unit tests for UInputDriver using injected fake OS calls (never opens /dev/uinput)."""

from __future__ import annotations

import struct
import unittest
from typing import Any

from wiredesk_server.uinput_driver import (
    ABS_MAX,
    ABS_X,
    ABS_Y,
    BTN_LEFT,
    EV_ABS,
    EV_KEY,
    EV_REL,
    EV_SYN,
    REL_HWHEEL,
    REL_WHEEL,
    REL_X,
    REL_Y,
    SYN_REPORT,
    UI_ABS_SETUP,
    UI_DEV_CREATE,
    UI_DEV_DESTROY,
    UI_DEV_SETUP,
    UI_SET_ABSBIT,
    UI_SET_EVBIT,
    UI_SET_RELBIT,
    UInputDriver,
    pack_abs_setup,
    pack_uinput_setup,
)
from wiredesk_server.xkb_map import KEY_LEFTSHIFT, XkbConfig, XkbKeymap


class _FakeUInput:
    def __init__(self) -> None:
        self.next_fd = 10
        self.open_paths: list[str] = []
        self.ioctls: list[tuple[int, int, Any]] = []
        self.writes: list[tuple[int, list[tuple[int, int, int]]]] = []
        self.closed_fds: list[int] = []
        self.sleeps: list[float] = []
        self._ev_struct = struct.Struct("llHHi")

    def open_fn(self, path: str, _flags: int) -> int:
        fd = self.next_fd
        self.next_fd += 1
        self.open_paths.append(path)
        return fd

    def ioctl_fn(self, fd: int, req: int, arg: Any = 0) -> int:
        self.ioctls.append((fd, req, arg))
        return 0

    def write_fn(self, fd: int, data: bytes) -> int:
        events: list[tuple[int, int, int]] = []
        sz = self._ev_struct.size
        for off in range(0, len(data), sz):
            _sec, _usec, ev_type, code, val = self._ev_struct.unpack_from(data, off)
            events.append((ev_type, code, val))
        self.writes.append((fd, events))
        return len(data)

    def close_fn(self, fd: int) -> None:
        self.closed_fds.append(fd)

    def sleep_fn(self, secs: float) -> None:
        self.sleeps.append(secs)


class UInputDriverTest(unittest.TestCase):
    def _make_driver(self) -> tuple[UInputDriver, _FakeUInput]:
        fake = _FakeUInput()
        km = XkbKeymap(XkbConfig(layout="es", variant="winkeys"))
        drv = UInputDriver(
            km,
            open_fn=fake.open_fn,
            ioctl_fn=fake.ioctl_fn,
            write_fn=fake.write_fn,
            close_fn=fake.close_fn,
            sleep_fn=fake.sleep_fn,
        )
        return drv, fake

    def test_struct_sizes_match_kernel_ioctls(self) -> None:
        self.assertEqual(len(pack_uinput_setup("WireDesk Test")), 92)
        self.assertEqual(len(pack_abs_setup(ABS_X, 0, ABS_MAX)), 28)

    def test_open_creates_three_isolated_devices(self) -> None:
        drv, fake = self._make_driver()
        drv.open()
        self.assertTrue(drv.is_open)
        self.assertEqual(len(fake.open_paths), 3)

        # Keyboard fd=10, Mouse fd=11 (EV_REL only), Abs Pointer fd=12 (EV_ABS only)
        mouse_evs = [arg for fd, req, arg in fake.ioctls if fd == 11 and req == UI_SET_EVBIT]
        abs_evs = [arg for fd, req, arg in fake.ioctls if fd == 12 and req == UI_SET_EVBIT]
        self.assertIn(EV_REL, mouse_evs)
        self.assertNotIn(EV_ABS, mouse_evs)
        self.assertIn(EV_ABS, abs_evs)
        self.assertNotIn(EV_REL, abs_evs)

        self.assertEqual(sum(1 for _, req, _ in fake.ioctls if req == UI_DEV_SETUP), 3)
        self.assertEqual(sum(1 for _, req, _ in fake.ioctls if req == UI_DEV_CREATE), 3)
        self.assertEqual(sum(1 for fd, req, _ in fake.ioctls if fd == 12 and req == UI_SET_ABSBIT), 2)
        self.assertEqual(sum(1 for fd, req, _ in fake.ioctls if fd == 12 and req == UI_ABS_SETUP), 2)
        self.assertTrue(sum(1 for fd, req, _ in fake.ioctls if fd == 11 and req == UI_SET_RELBIT) >= 4)

        drv.close()
        self.assertFalse(drv.is_open)
        self.assertEqual(sum(1 for _, req, _ in fake.ioctls if req == UI_DEV_DESTROY), 3)
        self.assertEqual(sorted(fake.closed_fds), [10, 11, 12])

    def test_relative_motion_subpixel_accumulation(self) -> None:
        drv, fake = self._make_driver()
        drv.open()
        drv.pointer_motion_rel(0.4, 0.0)
        drv.pointer_motion_rel(0.4, 0.0)
        self.assertEqual(len(fake.writes), 1)
        self.assertEqual(fake.writes[0], (11, [(EV_REL, REL_X, 1), (EV_SYN, SYN_REPORT, 0)]))
        drv.pointer_motion_rel(0.4, 0.0)
        # 0.4 + 0.4 = 0.8 -> step 1, rem -0.2; -0.2 + 0.4 = 0.2 -> no emit
        self.assertEqual(len(fake.writes), 1)
        drv.pointer_motion_rel(0.4, 0.0)
        # 0.2 + 0.4 = 0.6 -> step 1, rem -0.4
        self.assertEqual(len(fake.writes), 2)
        self.assertEqual(fake.writes[1], (11, [(EV_REL, REL_X, 1), (EV_SYN, SYN_REPORT, 0)]))
        drv.close()

    def test_abs_motion_clamps_and_scales(self) -> None:
        drv, fake = self._make_driver()
        drv.open()
        drv.pointer_motion_abs(-0.5, 1.5)
        self.assertEqual(
            fake.writes[0],
            (12, [(EV_ABS, ABS_X, 0), (EV_ABS, ABS_Y, ABS_MAX), (EV_SYN, SYN_REPORT, 0)]),
        )
        drv.pointer_motion_abs(0.5, 0.5)
        self.assertEqual(
            fake.writes[1],
            (12, [(EV_ABS, ABS_X, 16384), (EV_ABS, ABS_Y, 16384), (EV_SYN, SYN_REPORT, 0)]),
        )
        drv.close()

    def test_scroll_inverts_vertical_axis(self) -> None:
        drv, fake = self._make_driver()
        drv.open()
        drv.pointer_scroll(1, 2)
        self.assertEqual(
            fake.writes[0],
            (11, [(EV_REL, REL_WHEEL, -2), (EV_REL, REL_HWHEEL, 1), (EV_SYN, SYN_REPORT, 0)]),
        )
        drv.close()

    def test_keyboard_modifier_ordering_and_dead_keys(self) -> None:
        drv, fake = self._make_driver()
        drv.open()
        # 'A' requires synthetic Shift (42) + key A (30) with separate SYN_REPORTs
        self.assertTrue(drv.keyboard_keysym(ord("A"), True))
        self.assertTrue(drv.keyboard_keysym(ord("A"), False))
        self.assertEqual(
            fake.writes,
            [
                (10, [(EV_KEY, KEY_LEFTSHIFT, 1), (EV_SYN, SYN_REPORT, 0)]),
                (10, [(EV_KEY, 30, 1), (EV_SYN, SYN_REPORT, 0)]),
                (10, [(EV_KEY, 30, 0), (EV_SYN, SYN_REPORT, 0)]),
                (10, [(EV_KEY, KEY_LEFTSHIFT, 0), (EV_SYN, SYN_REPORT, 0)]),
            ],
        )

        # Dead key composition 'á' -> tap dead_acute (40), then press 'a' (30)
        fake.writes.clear()
        self.assertTrue(drv.keyboard_keysym(ord("á"), True))
        self.assertTrue(drv.keyboard_keysym(ord("á"), False))
        self.assertEqual(
            fake.writes,
            [
                (10, [(EV_KEY, 40, 1), (EV_SYN, SYN_REPORT, 0)]),
                (10, [(EV_KEY, 40, 0), (EV_SYN, SYN_REPORT, 0)]),
                (10, [(EV_KEY, 30, 1), (EV_SYN, SYN_REPORT, 0)]),
                (10, [(EV_KEY, 30, 0), (EV_SYN, SYN_REPORT, 0)]),
            ],
        )

        # Unmapped exotic keysym returns False so caller can fall back to portal
        self.assertFalse(drv.keyboard_keysym(0x0101F600, True))
        drv.close()

    def test_close_releases_stuck_keys_and_buttons(self) -> None:
        drv, fake = self._make_driver()
        drv.open()
        drv.keyboard_keysym(ord("A"), True)
        drv.pointer_button(BTN_LEFT, True)
        fake.writes.clear()
        drv.close()
        self.assertEqual(
            fake.writes,
            [
                (10, [(EV_KEY, 30, 0), (EV_SYN, SYN_REPORT, 0)]),
                (10, [(EV_KEY, KEY_LEFTSHIFT, 0), (EV_SYN, SYN_REPORT, 0)]),
                (11, [(EV_KEY, BTN_LEFT, 0), (EV_SYN, SYN_REPORT, 0)]),
            ],
        )

    def test_button_routes_to_last_pointer_device_and_releases_on_matching_fd(self) -> None:
        drv, fake = self._make_driver()
        drv.open()

        # After pointer_motion_abs, BTN_LEFT goes to abs fd (12)
        drv.pointer_motion_abs(0.5, 0.5)
        fake.writes.clear()
        drv.pointer_button(BTN_LEFT, True)
        # Switch pointer mode while holding button; release MUST still go to fd 12
        drv.pointer_motion_rel(5.0, 0.0)
        drv.pointer_button(BTN_LEFT, False)
        self.assertEqual(fake.writes[0], (12, [(EV_KEY, BTN_LEFT, 1), (EV_SYN, SYN_REPORT, 0)]))
        self.assertEqual(fake.writes[-1], (12, [(EV_KEY, BTN_LEFT, 0), (EV_SYN, SYN_REPORT, 0)]))

        # After close() with stuck abs button, release MUST go to fd 12
        drv.pointer_motion_abs(0.2, 0.3)
        drv.pointer_button(BTN_LEFT, True)
        fake.writes.clear()
        drv.close()
        self.assertEqual(fake.writes, [(12, [(EV_KEY, BTN_LEFT, 0), (EV_SYN, SYN_REPORT, 0)])])


if __name__ == "__main__":
    unittest.main()
