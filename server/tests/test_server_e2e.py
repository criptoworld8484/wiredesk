"""End-to-end tests for WireDeskServer with MockBackend."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from wiredesk_server.config import ServerConfig
from wiredesk_server.mock_backend import MockBackend
from wiredesk_server.protocol import BTN_LEFT, decode_video_frame
from wiredesk_server.server import AUTH_MAX_FAILURES, WireDeskServer
from wiredesk_server.ws import OPCODE_BINARY, OPCODE_CLOSE, OPCODE_TEXT

from test_ws import _client_frame, _client_handshake, _read_server_frame


class ServerE2ETest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.cfg = ServerConfig(
            host="127.0.0.1",
            port=0,
            token="super-secret-token",
            fps=15,
            quality=60,
            max_width=640,
            config_dir=Path(self._tmpdir.name),
        )
        self.backend = MockBackend(self.cfg)
        self.server = WireDeskServer(self.cfg, self.backend)
        await self.server.start()
        self.serve_task = asyncio.create_task(self.server.serve_forever())

    async def asyncTearDown(self) -> None:
        self.serve_task.cancel()
        try:
            await self.serve_task
        except asyncio.CancelledError:
            pass
        await self.server.stop()
        self._tmpdir.cleanup()

    async def test_wrong_token_and_rate_limit(self) -> None:
        port = self.server.bound_port
        for _ in range(AUTH_MAX_FAILURES):
            reader, writer, _ = await _client_handshake(port)
            writer.write(_client_frame(OPCODE_TEXT, json.dumps({"type": "auth", "token": "wrong"}).encode()))
            await writer.drain()
            op, payload = await _read_server_frame(reader)
            self.assertEqual(op, OPCODE_TEXT)
            data = json.loads(payload.decode())
            self.assertEqual(data["type"], "auth_error")
            self.assertIn("invalid", data["reason"])
            op, close_payload = await _read_server_frame(reader)
            self.assertEqual(op, OPCODE_CLOSE)
            writer.close()
            await writer.wait_closed()

        # Next attempt must be rate-limited even with valid token
        reader, writer, _ = await _client_handshake(port)
        writer.write(_client_frame(OPCODE_TEXT, json.dumps({"type": "auth", "token": self.cfg.token}).encode()))
        await writer.drain()
        op, payload = await _read_server_frame(reader)
        self.assertEqual(op, OPCODE_TEXT)
        data = json.loads(payload.decode())
        self.assertEqual(data["type"], "auth_error")
        self.assertIn("too many", data["reason"])
        writer.close()
        await writer.wait_closed()

    async def test_auth_video_and_input_routing(self) -> None:
        port = self.server.bound_port
        reader, writer, _ = await _client_handshake(port)

        # Authenticate
        writer.write(_client_frame(OPCODE_TEXT, json.dumps({"type": "auth", "token": self.cfg.token}).encode()))
        await writer.drain()

        op, payload = await _read_server_frame(reader)
        self.assertEqual(op, OPCODE_TEXT)
        auth_ok = json.loads(payload.decode())
        self.assertEqual(auth_ok["type"], "auth_ok")
        self.assertEqual(auth_ok["max_width"], 640)

        # Receive a valid JPEG video frame
        op, frame_bytes = await _read_server_frame(reader)
        self.assertEqual(op, OPCODE_BINARY)
        w, h, seq, jpeg = decode_video_frame(frame_bytes)
        self.assertEqual((w, h), (640, 360))
        self.assertGreaterEqual(seq, 1)
        self.assertTrue(jpeg.startswith(b"\xff\xd8"))
        self.assertTrue(jpeg.endswith(b"\xff\xd9"))

        # Send input events
        messages = [
            {"type": "mouse_move_abs", "x": 0.25, "y": 0.75},
            {"type": "mouse_move_rel", "dx": 10.5, "dy": -5.0},
            {"type": "mouse_button", "button": "left", "down": True},
            {"type": "mouse_button", "button": "left", "down": False},
            {"type": "mouse_scroll", "dx": 0, "dy": -2},
            {"type": "key", "keysym": 0xFF0D, "down": True},
            {"type": "key", "keysym": 0xFF0D, "down": False},
            {"type": "text", "text": "Hola ñ!"},
            {"type": "settings", "fps": 10, "quality": 80, "max_width": 800},
            {"type": "ping", "ts": 123456789},
        ]
        for msg in messages:
            writer.write(_client_frame(OPCODE_TEXT, json.dumps(msg).encode()))
        await writer.drain()

        # Wait for pong (skip any interleaved video frames)
        pong = None
        for _ in range(20):
            op, data = await asyncio.wait_for(_read_server_frame(reader), timeout=2.0)
            if op == OPCODE_TEXT:
                parsed = json.loads(data.decode())
                if parsed.get("type") == "pong":
                    pong = parsed
                    break
        self.assertIsNotNone(pong)
        assert pong is not None
        self.assertEqual(pong["ts"], 123456789)

        writer.close()
        await writer.wait_closed()

        events = self.backend.events
        self.assertIn(("mouse_move_abs", 0.25, 0.75), events)
        self.assertIn(("mouse_move_rel", 10.5, -5.0), events)
        self.assertIn(("mouse_button", BTN_LEFT, True), events)
        self.assertIn(("mouse_button", BTN_LEFT, False), events)
        self.assertIn(("mouse_scroll", 0, -2), events)
        self.assertIn(("key", 0xFF0D, True), events)
        self.assertIn(("key", 0xFF0D, False), events)
        self.assertIn(("key", ord("ñ"), True), events)
        self.assertIn(("key", ord("ñ"), False), events)
        self.assertIn(("settings", 10, 80, 800), events)

    async def test_streaming_active_toggles_with_clients(self) -> None:
        toggles: list[bool] = []
        orig = self.backend.set_streaming_active

        def _spy(active: bool) -> None:
            toggles.append(active)
            orig(active)

        self.backend.set_streaming_active = _spy  # type: ignore[method-assign]
        port = self.server.bound_port
        reader, writer, _ = await _client_handshake(port)
        writer.write(_client_frame(OPCODE_TEXT, json.dumps({"type": "auth", "token": self.cfg.token}).encode()))
        await writer.drain()
        op, payload = await _read_server_frame(reader)
        self.assertEqual(op, OPCODE_TEXT)
        self.assertEqual(json.loads(payload.decode())["type"], "auth_ok")
        self.assertEqual(toggles, [True])

        writer.close()
        await writer.wait_closed()
        for _ in range(20):
            if len(toggles) >= 2:
                break
            await asyncio.sleep(0.02)
        self.assertEqual(toggles, [True, False])
        self.assertIsNone(self.server._latest_frame)


if __name__ == "__main__":
    unittest.main()
