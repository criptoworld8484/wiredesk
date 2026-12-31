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
from wiredesk_server.server import AUTH_MAX_FAILURES, WireDeskServer, _ClientSession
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

    async def test_frame_ack_flow_control_caps_in_flight_window(self) -> None:
        port = self.server.bound_port
        reader, writer, _ = await _client_handshake(port)
        writer.write(_client_frame(OPCODE_TEXT, json.dumps({"type": "auth", "token": self.cfg.token}).encode()))
        await writer.drain()

        op, payload = await _read_server_frame(reader)
        self.assertEqual(op, OPCODE_TEXT)
        self.assertEqual(json.loads(payload.decode())["type"], "auth_ok")

        # Read the first 2 frames (MAX_IN_FLIGHT_FRAMES = 2)
        seqs: list[int] = []
        for _ in range(2):
            op, frame = await asyncio.wait_for(_read_server_frame(reader), timeout=1.0)
            self.assertEqual(op, OPCODE_BINARY)
            seqs.append(decode_video_frame(frame)[2])

        # Without frame_ack, a 3rd frame MUST NOT arrive immediately
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(_read_server_frame(reader), timeout=0.25)

        # Sending frame_ack for the newest received seq immediately unlocks the next frame
        writer.write(_client_frame(OPCODE_TEXT, json.dumps({"type": "frame_ack", "seq": seqs[-1]}).encode()))
        await writer.drain()
        op, frame3 = await asyncio.wait_for(_read_server_frame(reader), timeout=0.5)
        self.assertEqual(op, OPCODE_BINARY)
        seq3 = decode_video_frame(frame3)[2]
        self.assertGreater(seq3, seqs[-1])

        writer.close()
        await writer.wait_closed()

    async def test_client_session_tracks_sent_seqs_across_gaps_and_early_ack(self) -> None:
        sent: list[int] = []
        ack_triggered = False

        class _FakeWS:
            closed = False

            async def send_binary(self, payload: bytes) -> None:
                nonlocal ack_triggered
                seq = int.from_bytes(payload, "big")
                sent.append(seq)
                # Simulate ack arriving while send_binary is still suspended
                if not ack_triggered and seq == 10:
                    ack_triggered = True
                    session.ack_frame(10)

            async def close(self) -> None:
                self.closed = True

        session = _ClientSession(_FakeWS())  # type: ignore[arg-type]
        session.start()
        try:
            # Send 10 (early acked during send) and 14 (gap of 4 global seqs)
            session.offer_frame(10, (10).to_bytes(4, "big"))
            await asyncio.sleep(0.02)
            session.offer_frame(14, (14).to_bytes(4, "big"))
            await asyncio.sleep(0.02)
            self.assertEqual(len(session._in_flight_seqs), 1)
            self.assertEqual(list(session._in_flight_seqs), [14])

            # Frame 18 MUST send immediately because only 1 frame (14) is in flight
            session.offer_frame(18, (18).to_bytes(4, "big"))
            await asyncio.sleep(0.02)
            self.assertEqual(sent, [10, 14, 18])
            self.assertEqual(list(session._in_flight_seqs), [14, 18])

            # Acking stale seq 10 after 14/18 are sent MUST NOT inflate or break window
            session.ack_frame(10)
            self.assertEqual(list(session._in_flight_seqs), [14, 18])

            # Acking 14 frees one slot; frame 22 sends cleanly
            session.ack_frame(14)
            session.offer_frame(22, (22).to_bytes(4, "big"))
            await asyncio.sleep(0.02)
            self.assertEqual(sent, [10, 14, 18, 22])
            self.assertEqual(list(session._in_flight_seqs), [18, 22])
        finally:
            await session.close()


if __name__ == "__main__":
    unittest.main()
