"""Synthetic desktop backend for testing and --mock dry runs."""

from __future__ import annotations

import io
import threading
import time
from typing import Any

from PIL import Image, ImageDraw

from .backend import DesktopBackend, FrameCallback
from .config import ServerConfig
from .portal import compute_scaled_size


class MockBackend(DesktopBackend):
    """Generates valid JPEG frames and records every input event."""

    def __init__(self, config: ServerConfig, base_width: int = 1280, base_height: int = 720) -> None:
        self.config = config
        self.base_width = base_width
        self.base_height = base_height
        self.fps = config.fps
        self.quality = config.quality
        self.max_width = config.max_width

        self.cursor_x = base_width / 2.0
        self.cursor_y = base_height / 2.0
        self.events: list[tuple[Any, ...]] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._on_frame: FrameCallback | None = None
        self._frame_count = 0

    def start(self, on_frame: FrameCallback) -> tuple[int, int]:
        self._on_frame = on_frame
        self._stop.clear()
        self._emit_frame()
        self._thread = threading.Thread(target=self._run_loop, name="wiredesk-mock", daemon=True)
        self._thread.start()
        return (self.base_width, self.base_height)

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            interval = 1.0 / max(1, self.fps)
            self._emit_frame()
            self._stop.wait(interval)

    def _emit_frame(self) -> None:
        cb = self._on_frame
        if cb is None:
            return
        with self._lock:
            self._frame_count += 1
            count = self._frame_count
            cx, cy = int(self.cursor_x), int(self.cursor_y)
            quality = self.quality
            max_w = self.max_width

        out_w, out_h = compute_scaled_size(self.base_width, self.base_height, max_w)
        img = Image.new("RGB", (out_w, out_h), (20, 26, 36))
        draw = ImageDraw.Draw(img)
        draw.rectangle((24, 24, out_w - 24, out_h - 24), outline=(72, 148, 255), width=2)
        draw.text((40, 40), f"WireDesk Mock {out_w}x{out_h} frame #{count}", fill=(235, 240, 248))

        sx = int(cx * (out_w / self.base_width))
        sy = int(cy * (out_h / self.base_height))
        draw.ellipse((sx - 8, sy - 8, sx + 8, sy + 8), fill=(255, 196, 61))

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality)
        cb(out_w, out_h, buf.getvalue())

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def update_settings(
        self,
        fps: int | None = None,
        quality: int | None = None,
        max_width: int | None = None,
    ) -> None:
        with self._lock:
            if fps is not None:
                self.fps = fps
            if quality is not None:
                self.quality = quality
            if max_width is not None:
                self.max_width = max_width
            self.events.append(("settings", fps, quality, max_width))

    def pointer_motion_abs(self, nx: float, ny: float) -> None:
        with self._lock:
            self.cursor_x = nx * self.base_width
            self.cursor_y = ny * self.base_height
            self.events.append(("mouse_move_abs", round(nx, 4), round(ny, 4)))

    def pointer_motion_rel(self, dx: float, dy: float) -> None:
        with self._lock:
            self.cursor_x = max(0.0, min(self.base_width, self.cursor_x + dx))
            self.cursor_y = max(0.0, min(self.base_height, self.cursor_y + dy))
            self.events.append(("mouse_move_rel", dx, dy))

    def pointer_button(self, button_code: int, pressed: bool) -> None:
        with self._lock:
            self.events.append(("mouse_button", button_code, pressed))

    def pointer_scroll(self, dx: int, dy: int) -> None:
        with self._lock:
            self.events.append(("mouse_scroll", dx, dy))

    def keyboard_keysym(self, keysym: int, pressed: bool) -> None:
        with self._lock:
            self.events.append(("key", keysym, pressed))
