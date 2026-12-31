"""WireDesk wire protocol encoding, decoding, and strict input validation."""

from __future__ import annotations

import json
import math
import struct
from typing import Any

FRAME_MAGIC_JPEG = 0x01
FRAME_HEADER_FMT = "!BHHI"
FRAME_HEADER_SIZE = struct.calcsize(FRAME_HEADER_FMT)  # 9 bytes

# Linux evdev button codes expected by org.freedesktop.portal.RemoteDesktop.NotifyPointerButton
BTN_LEFT = 272
BTN_RIGHT = 273
BTN_MIDDLE = 274

BUTTON_NAME_TO_CODE = {
    "left": BTN_LEFT,
    "right": BTN_RIGHT,
    "middle": BTN_MIDDLE,
}

# X11 keysyms for special control characters
XK_BACKSPACE = 0xFF08
XK_TAB = 0xFF09
XK_RETURN = 0xFF0D

MIN_FPS = 5
MAX_FPS = 30
MIN_QUALITY = 20
MAX_QUALITY = 95
MIN_MAX_WIDTH = 480
MAX_MAX_WIDTH = 2560
MAX_TEXT_LENGTH = 512
MAX_REL_DELTA = 2000.0
MAX_SCROLL_STEP = 50


def clamp_int(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def clamp_float(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def encode_video_frame(width: int, height: int, seq: int, jpeg_bytes: bytes) -> bytes:
    """Pack a 9-byte big-endian frame header followed by raw JPEG bytes."""
    if width < 0 or width > 0xFFFF or height < 0 or height > 0xFFFF:
        raise ValueError(f"Frame dimensions out of uint16 range: {width}x{height}")
    header = struct.pack(FRAME_HEADER_FMT, FRAME_MAGIC_JPEG, width, height, seq & 0xFFFFFFFF)
    return header + jpeg_bytes


def decode_video_frame(payload: bytes) -> tuple[int, int, int, bytes]:
    """Unpack a binary video frame into (width, height, seq, jpeg_bytes)."""
    if len(payload) < FRAME_HEADER_SIZE:
        raise ValueError(f"Frame too short: {len(payload)} bytes (expected >= {FRAME_HEADER_SIZE})")
    magic, width, height, seq = struct.unpack(FRAME_HEADER_FMT, payload[:FRAME_HEADER_SIZE])
    if magic != FRAME_MAGIC_JPEG:
        raise ValueError(f"Unknown frame magic: 0x{magic:02x}")
    return width, height, seq, payload[FRAME_HEADER_SIZE:]


def char_to_keysym(ch: str) -> int | None:
    """Map a single Unicode character to its X11 keysym, or None if unsupported."""
    if len(ch) != 1:
        raise ValueError("char_to_keysym expects a single character")
    if ch == "\n" or ch == "\r":
        return XK_RETURN
    if ch == "\t":
        return XK_TAB
    if ch == "\b":
        return XK_BACKSPACE
    cp = ord(ch)
    if 0x20 <= cp <= 0x7E:
        return cp
    if 0xA0 <= cp <= 0xFF:
        return cp
    if cp >= 0x0100:
        return 0x01000000 | cp
    return None


def _as_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Field '{name}' must be a number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"Field '{name}' must be finite")
    return result


def _as_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Field '{name}' must be an integer")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"Field '{name}' must be finite")
    return int(round(value))


def _as_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"Field '{name}' must be a boolean")
    return value


def parse_client_message(raw: str) -> dict[str, Any]:
    """Parse and validate a JSON client message into a normalized dict."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON: {exc.msg}") from exc

    if not isinstance(data, dict):
        raise ValueError("Client message must be a JSON object")

    msg_type = data.get("type")
    if not isinstance(msg_type, str):
        raise ValueError("Missing or invalid 'type' field")

    if msg_type == "auth":
        token = data.get("token")
        if not isinstance(token, str):
            raise ValueError("Field 'token' must be a string")
        return {"type": "auth", "token": token}

    if msg_type == "mouse_move_abs":
        x = clamp_float(_as_finite_float(data.get("x"), "x"), 0.0, 1.0)
        y = clamp_float(_as_finite_float(data.get("y"), "y"), 0.0, 1.0)
        return {"type": "mouse_move_abs", "x": x, "y": y}

    if msg_type == "mouse_move_rel":
        dx = clamp_float(_as_finite_float(data.get("dx"), "dx"), -MAX_REL_DELTA, MAX_REL_DELTA)
        dy = clamp_float(_as_finite_float(data.get("dy"), "dy"), -MAX_REL_DELTA, MAX_REL_DELTA)
        return {"type": "mouse_move_rel", "dx": dx, "dy": dy}

    if msg_type == "mouse_button":
        button = data.get("button")
        if not isinstance(button, str) or button not in BUTTON_NAME_TO_CODE:
            raise ValueError(f"Invalid button: {button!r}")
        down = _as_bool(data.get("down"), "down")
        return {
            "type": "mouse_button",
            "button": button,
            "code": BUTTON_NAME_TO_CODE[button],
            "down": down,
        }

    if msg_type == "mouse_scroll":
        dx = clamp_int(_as_int(data.get("dx", 0), "dx"), -MAX_SCROLL_STEP, MAX_SCROLL_STEP)
        dy = clamp_int(_as_int(data.get("dy", 0), "dy"), -MAX_SCROLL_STEP, MAX_SCROLL_STEP)
        return {"type": "mouse_scroll", "dx": dx, "dy": dy}

    if msg_type == "key":
        keysym = _as_int(data.get("keysym"), "keysym")
        if keysym < 0 or keysym > 0x1FFFFFFF:
            raise ValueError(f"keysym out of range: {keysym}")
        down = _as_bool(data.get("down"), "down")
        return {"type": "key", "keysym": keysym, "down": down}

    if msg_type == "text":
        text = data.get("text")
        if not isinstance(text, str):
            raise ValueError("Field 'text' must be a string")
        if len(text) > MAX_TEXT_LENGTH:
            raise ValueError(f"Text exceeds maximum length of {MAX_TEXT_LENGTH}")
        return {"type": "text", "text": text}

    if msg_type == "settings":
        out: dict[str, Any] = {"type": "settings"}
        if "fps" in data and data["fps"] is not None:
            out["fps"] = clamp_int(_as_int(data["fps"], "fps"), MIN_FPS, MAX_FPS)
        if "quality" in data and data["quality"] is not None:
            out["quality"] = clamp_int(_as_int(data["quality"], "quality"), MIN_QUALITY, MAX_QUALITY)
        if "max_width" in data and data["max_width"] is not None:
            out["max_width"] = clamp_int(_as_int(data["max_width"], "max_width"), MIN_MAX_WIDTH, MAX_MAX_WIDTH)
        return out

    if msg_type == "ping":
        ts = _as_int(data.get("ts", 0), "ts")
        return {"type": "ping", "ts": ts}

    if msg_type == "frame_ack":
        seq = _as_int(data.get("seq"), "seq")
        if seq < 0 or seq > 0xFFFFFFFF:
            raise ValueError(f"seq out of range: {seq}")
        return {"type": "frame_ack", "seq": seq}

    raise ValueError(f"Unknown message type: {msg_type!r}")
