"""Unit tests for the non-blocking coalescing InputDispatcher."""

from __future__ import annotations

import threading
import unittest
from typing import Any

from wiredesk_server.input_queue import InputDispatcher


class InputDispatcherTest(unittest.TestCase):
    def test_coalesces_consecutive_rel_and_abs_with_barriers(self) -> None:
        events: list[tuple[Any, ...]] = []
        gate = threading.Event()
        started = threading.Event()

        def on_rel(dx: float, dy: float) -> None:
            if not started.is_set():
                started.set()
                gate.wait(timeout=2.0)
            events.append(("rel", dx, dy))

        disp = InputDispatcher(
            on_rel=on_rel,
            on_abs=lambda x, y: events.append(("abs", x, y)),
            on_button=lambda c, p: events.append(("button", c, p)),
            on_scroll=lambda dx, dy: events.append(("scroll", dx, dy)),
            on_key=lambda k, p: events.append(("key", k, p)),
        )
        disp.start()
        try:
            # First rel blocks the worker so subsequent items queue deterministically
            disp.submit_rel(1.0, 2.0)
            self.assertTrue(started.wait(timeout=1.0))

            disp.submit_rel(3.0, 4.0)
            disp.submit_rel(5.0, -1.0)
            disp.submit_button(0x110, True)
            disp.submit_abs(0.1, 0.2)
            disp.submit_abs(0.8, 0.9)
            disp.submit_key(0xFF0D, True)
            disp.submit_rel(2.0, 2.0)
            disp.submit_scroll(0, -1)

            gate.set()
            self.assertTrue(disp.flush(timeout=2.0))
        finally:
            disp.stop()

        self.assertEqual(
            events,
            [
                ("rel", 1.0, 2.0),
                ("rel", 8.0, 3.0),
                ("button", 0x110, True),
                ("abs", 0.8, 0.9),
                ("key", 0xFF0D, True),
                ("rel", 2.0, 2.0),
                ("scroll", 0, -1),
            ],
        )


if __name__ == "__main__":
    unittest.main()
