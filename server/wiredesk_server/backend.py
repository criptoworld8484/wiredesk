"""Abstract desktop capture and input injection backend."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable

FrameCallback = Callable[[int, int, bytes], None]


class DesktopBackend(ABC):
    """Interface implemented by the XDG Portal backend and test MockBackend."""

    @abstractmethod
    def start(self, on_frame: FrameCallback) -> tuple[int, int]:
        """Start capturing frames and accepting input. Returns initial (width, height)."""

    @abstractmethod
    def stop(self) -> None:
        """Stop capturing and release OS/portal resources."""

    @abstractmethod
    def update_settings(
        self,
        fps: int | None = None,
        quality: int | None = None,
        max_width: int | None = None,
    ) -> None:
        """Dynamically adjust stream frame rate, JPEG quality, or max width."""

    @abstractmethod
    def pointer_motion_abs(self, nx: float, ny: float) -> None:
        """Move pointer to normalized screen coordinates (0.0..1.0)."""

    @abstractmethod
    def pointer_motion_rel(self, dx: float, dy: float) -> None:
        """Move pointer by relative logical pixel deltas."""

    @abstractmethod
    def pointer_button(self, button_code: int, pressed: bool) -> None:
        """Press or release an evdev mouse button code."""

    @abstractmethod
    def pointer_scroll(self, dx: int, dy: int) -> None:
        """Emit discrete pointer scroll steps."""

    def set_streaming_active(self, active: bool) -> None:
        """Pause or resume heavy frame encoding when client count toggles."""

    @abstractmethod
    def keyboard_keysym(self, keysym: int, pressed: bool) -> None:
        """Press or release an X11 keysym."""
