"""Unit tests for WireDesk protocol encoding, decoding, and validation."""

from __future__ import annotations

import json
import unittest

from wiredesk_server.protocol import (
    BTN_LEFT,
    BTN_MIDDLE,
    BTN_RIGHT,
    FRAME_HEADER_SIZE,
    MAX_FPS,
    MAX_MAX_WIDTH,
    MAX_QUALITY,
    MIN_FPS,
    MIN_MAX_WIDTH,
    MIN_QUALITY,
    XK_BACKSPACE,
    XK_RETURN,
    XK_TAB,
    char_to_keysym,
    decode_video_frame,
    encode_video_frame,
    parse_client_message,
)


class ProtocolTest(unittest.TestCase):
    def test_video_frame_roundtrip(self) -> None:
        jpeg = b"\xff\xd8\xff\xe0dummy-jpeg-bytes\xff\xd9"
        encoded = encode_video_frame(1920, 1080, 42, jpeg)
        self.assertEqual(len(encoded), FRAME_HEADER_SIZE + len(jpeg))
        w, h, seq, body = decode_video_frame(encoded)
        self.assertEqual((w, h, seq, body), (1920, 1080, 42, jpeg))

    def test_video_frame_rejects_truncated_and_bad_magic(self) -> None:
        with self.assertRaises(ValueError):
            decode_video_frame(b"\x01\x00\x01")
        with self.assertRaises(ValueError):
            decode_video_frame(b"\x99" + b"\x00" * 16)

    def test_char_to_keysym_ascii_and_controls(self) -> None:
        self.assertEqual(char_to_keysym("A"), ord("A"))
        self.assertEqual(char_to_keysym(" "), 0x20)
        self.assertEqual(char_to_keysym("\n"), XK_RETURN)
        self.assertEqual(char_to_keysym("\t"), XK_TAB)
        self.assertEqual(char_to_keysym("\b"), XK_BACKSPACE)

    def test_char_to_keysym_spanish_and_unicode(self) -> None:
        for ch in "áéíóúÁÉÍÓÚñÑ¡¿":
            self.assertEqual(char_to_keysym(ch), ord(ch))
        euro = "€"
        self.assertEqual(char_to_keysym(euro), 0x01000000 | ord(euro))

    def test_parse_mouse_move_abs_clamps(self) -> None:
        msg = parse_client_message(json.dumps({"type": "mouse_move_abs", "x": -0.5, "y": 1.8}))
        self.assertEqual(msg, {"type": "mouse_move_abs", "x": 0.0, "y": 1.0})

    def test_parse_mouse_buttons(self) -> None:
        for name, code in [("left", BTN_LEFT), ("right", BTN_RIGHT), ("middle", BTN_MIDDLE)]:
            msg = parse_client_message(json.dumps({"type": "mouse_button", "button": name, "down": True}))
            self.assertEqual(msg["code"], code)
            self.assertTrue(msg["down"])

    def test_parse_settings_clamps(self) -> None:
        msg = parse_client_message(
            json.dumps({"type": "settings", "fps": 100, "quality": 1, "max_width": 9999})
        )
        self.assertEqual(msg["fps"], MAX_FPS)
        self.assertEqual(msg["quality"], MIN_QUALITY)
        self.assertEqual(msg["max_width"], MAX_MAX_WIDTH)

        msg_low = parse_client_message(
            json.dumps({"type": "settings", "fps": 1, "quality": 99, "max_width": 100})
        )
        self.assertEqual(msg_low["fps"], MIN_FPS)
        self.assertEqual(msg_low["quality"], MAX_QUALITY)
        self.assertEqual(msg_low["max_width"], MIN_MAX_WIDTH)

    def test_parse_frame_ack(self) -> None:
        msg = parse_client_message(json.dumps({"type": "frame_ack", "seq": 42}))
        self.assertEqual(msg, {"type": "frame_ack", "seq": 42})
        with self.assertRaises(ValueError):
            parse_client_message(json.dumps({"type": "frame_ack", "seq": -1}))
        with self.assertRaises(ValueError):
            parse_client_message(json.dumps({"type": "frame_ack", "seq": 0x100000000}))

    def test_parse_rejects_invalid_inputs(self) -> None:
        invalid_payloads = [
            "not json",
            "[]",
            json.dumps({}),
            json.dumps({"type": "unknown"}),
            json.dumps({"type": "mouse_move_abs", "x": "bad", "y": 0.5}),
            json.dumps({"type": "mouse_button", "button": "side", "down": True}),
            json.dumps({"type": "key", "keysym": -1, "down": True}),
            json.dumps({"type": "text", "text": "x" * 600}),
        ]
        for raw in invalid_payloads:
            with self.assertRaises(ValueError, msg=f"Should reject: {raw!r}"):
                parse_client_message(raw)


if __name__ == "__main__":
    unittest.main()
