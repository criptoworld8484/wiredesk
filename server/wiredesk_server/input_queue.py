"""Non-blocking coalescing input dispatcher for keeping asyncio responsive."""

from __future__ import annotations

import logging
import threading
from collections import deque
from collections.abc import Callable
from typing import Any

LOG = logging.getLogger("wiredesk.input_queue")


class InputDispatcher:
    """Runs input injection on a dedicated worker thread with motion coalescing.

    Consecutive relative pointer moves are summed; consecutive absolute moves
    keep only the latest coordinates. Button, scroll, and keyboard events act
    as ordering barriers so clicks and keystrokes execute at the exact position.
    """

    def __init__(
        self,
        *,
        on_rel: Callable[[float, float], None],
        on_abs: Callable[[float, float], None],
        on_button: Callable[[int, bool], None],
        on_scroll: Callable[[int, int], None],
        on_key: Callable[[int, bool], None],
    ) -> None:
        self._on_rel = on_rel
        self._on_abs = on_abs
        self._on_button = on_button
        self._on_scroll = on_scroll
        self._on_key = on_key

        self._cond = threading.Condition()
        self._queue: deque[tuple[Any, ...]] = deque()
        self._stop = False
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        with self._cond:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop = False
            self._thread = threading.Thread(target=self._run, name="wiredesk-input", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        with self._cond:
            self._stop = True
            self._queue.clear()
            self._cond.notify_all()
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        with self._cond:
            self._thread = None

    def flush(self, timeout: float = 1.0) -> bool:
        ev = threading.Event()
        with self._cond:
            if self._stop or self._thread is None or not self._thread.is_alive():
                return False
            self._queue.append(("flush", ev))
            self._cond.notify()
        return ev.wait(timeout=timeout)

    def submit_rel(self, dx: float, dy: float) -> None:
        with self._cond:
            if self._stop:
                return
            if self._queue and self._queue[-1][0] == "rel":
                _, prev_dx, prev_dy = self._queue[-1]
                self._queue[-1] = ("rel", prev_dx + dx, prev_dy + dy)
            else:
                self._queue.append(("rel", dx, dy))
            self._cond.notify()

    def submit_abs(self, nx: float, ny: float) -> None:
        with self._cond:
            if self._stop:
                return
            if self._queue and self._queue[-1][0] == "abs":
                self._queue[-1] = ("abs", nx, ny)
            else:
                self._queue.append(("abs", nx, ny))
            self._cond.notify()

    def submit_button(self, button_code: int, pressed: bool) -> None:
        with self._cond:
            if self._stop:
                return
            self._queue.append(("button", button_code, pressed))
            self._cond.notify()

    def submit_scroll(self, dx: int, dy: int) -> None:
        with self._cond:
            if self._stop:
                return
            self._queue.append(("scroll", dx, dy))
            self._cond.notify()

    def submit_key(self, keysym: int, pressed: bool) -> None:
        with self._cond:
            if self._stop:
                return
            self._queue.append(("key", keysym, pressed))
            self._cond.notify()

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._stop:
                    self._cond.wait()
                if self._stop:
                    return
                item = self._queue.popleft()

            kind = item[0]
            try:
                if kind == "rel":
                    self._on_rel(item[1], item[2])
                elif kind == "abs":
                    self._on_abs(item[1], item[2])
                elif kind == "button":
                    self._on_button(item[1], item[2])
                elif kind == "scroll":
                    self._on_scroll(item[1], item[2])
                elif kind == "key":
                    self._on_key(item[1], item[2])
                elif kind == "flush":
                    item[1].set()
            except Exception as exc:
                LOG.warning("Input dispatch error for %s: %s", kind, exc)
                if kind == "flush":
                    item[1].set()
