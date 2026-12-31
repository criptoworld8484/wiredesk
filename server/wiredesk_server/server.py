"""Asyncio WebSocket server bridging clients and the DesktopBackend."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import socket
import time
from collections import defaultdict, deque
from collections.abc import Callable
from typing import Any

from .backend import DesktopBackend
from .config import ServerConfig
from .protocol import (
    char_to_keysym,
    encode_video_frame,
    parse_client_message,
)
from .ws import OPCODE_TEXT, WebSocketConnection, WebSocketError

LOG = logging.getLogger("wiredesk.server")

AUTH_TIMEOUT_SECONDS = 5.0
AUTH_MAX_FAILURES = 5
AUTH_WINDOW_SECONDS = 60.0
CLOSE_AUTH_FAILED = 4001
MAX_IN_FLIGHT_FRAMES = 2
FRAME_ACK_TIMEOUT_SECONDS = 1.0
SOCKET_SNDBUF_BYTES = 128 * 1024


class _ClientSession:
    """Holds one authenticated client with a drop-oldest pending frame and in-flight ack window."""

    def __init__(self, ws: WebSocketConnection) -> None:
        self.ws = ws
        self._pending_frame: tuple[int, bytes] | None = None
        self._wakeup = asyncio.Event()
        self._in_flight_seqs: deque[int] = deque()
        self._last_send_ts = 0.0
        self._sender_task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._sender_task = asyncio.create_task(self._sender_loop())

    def offer_frame(self, seq: int, payload: bytes) -> None:
        if self.ws.closed:
            return
        self._pending_frame = (seq, payload)
        self._wakeup.set()

    def ack_frame(self, seq: int) -> None:
        ack_seq = seq & 0xFFFFFFFF
        while (
            self._in_flight_seqs
            and ((ack_seq - self._in_flight_seqs[0]) & 0xFFFFFFFF) < 0x80000000
        ):
            self._in_flight_seqs.popleft()
        self._wakeup.set()

    async def _sender_loop(self) -> None:
        while not self.ws.closed:
            if self._pending_frame is None:
                self._wakeup.clear()
                if self._pending_frame is None:
                    await self._wakeup.wait()
                continue

            if len(self._in_flight_seqs) >= MAX_IN_FLIGHT_FRAMES:
                rem = FRAME_ACK_TIMEOUT_SECONDS - (time.monotonic() - self._last_send_ts)
                if rem > 0:
                    self._wakeup.clear()
                    if len(self._in_flight_seqs) >= MAX_IN_FLIGHT_FRAMES:
                        try:
                            await asyncio.wait_for(self._wakeup.wait(), timeout=rem)
                        except asyncio.TimeoutError:
                            self._in_flight_seqs.clear()
                    continue
                self._in_flight_seqs.clear()

            pending = self._pending_frame
            if pending is None:
                continue
            self._pending_frame = None
            seq, payload = pending
            if self.ws.closed:
                break
            # Record before send_binary so an ack arriving during drain() pops this seq cleanly.
            self._in_flight_seqs.append(seq & 0xFFFFFFFF)
            self._last_send_ts = time.monotonic()
            try:
                await self.ws.send_binary(payload)
            except (OSError, ConnectionError):
                break

    async def close(self) -> None:
        self._pending_frame = None
        self._in_flight_seqs.clear()
        self._wakeup.set()
        if self._sender_task is not None:
            self._sender_task.cancel()
            try:
                await self._sender_task
            except (asyncio.CancelledError, Exception):
                pass
            self._sender_task = None
        await self.ws.close()


class WireDeskServer:
    """Coordinates WebSocket clients, token auth, frame broadcast, and input routing."""

    def __init__(
        self,
        config: ServerConfig,
        backend: DesktopBackend,
        *,
        on_clients_changed: Callable[[int], None] | None = None,
    ) -> None:
        self.config = config
        self.backend = backend
        self._on_clients_changed = on_clients_changed
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: asyncio.AbstractServer | None = None
        self._clients: set[_ClientSession] = set()
        self._seq = 0
        self._latest_frame: tuple[int, bytes] | None = None
        self._screen_width = 0
        self._screen_height = 0
        self._auth_failures: dict[str, deque[float]] = defaultdict(deque)

    def _notify_clients_changed(self) -> None:
        cb = self._on_clients_changed
        if cb is None:
            return
        try:
            cb(len(self._clients))
        except Exception as exc:
            LOG.debug("Ignoring on_clients_changed callback error: %s", exc)

    @property
    def bound_port(self) -> int:
        if self._server is None or not self._server.sockets:
            return self.config.port
        return int(self._server.sockets[0].getsockname()[1])

    def _is_rate_limited(self, ip: str) -> bool:
        now = time.monotonic()
        bucket = self._auth_failures[ip]
        while bucket and now - bucket[0] > AUTH_WINDOW_SECONDS:
            bucket.popleft()
        return len(bucket) >= AUTH_MAX_FAILURES

    def _record_auth_failure(self, ip: str) -> None:
        self._auth_failures[ip].append(time.monotonic())

    def _on_backend_frame(self, width: int, height: int, jpeg_bytes: bytes) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(self._broadcast_frame, width, height, jpeg_bytes)

    def _broadcast_frame(self, width: int, height: int, jpeg_bytes: bytes) -> None:
        self._seq = (self._seq + 1) & 0xFFFFFFFF
        if width > 0 and height > 0:
            self._screen_width = width
            self._screen_height = height
        payload = encode_video_frame(width, height, self._seq, jpeg_bytes)
        self._latest_frame = (self._seq, payload)
        for client in list(self._clients):
            client.offer_frame(self._seq, payload)

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        width, height = self.backend.start(self._on_backend_frame)
        if width > 0 and height > 0:
            self._screen_width = width
            self._screen_height = height
        self._server = await asyncio.start_server(
            self._handle_connection,
            host=self.config.host,
            port=self.config.port,
        )
        LOG.info("WireDesk listening on ws://%s:%d/ws", self.config.host, self.bound_port)

    async def serve_forever(self) -> None:
        assert self._server is not None
        await self._server.serve_forever()

    async def stop(self) -> None:
        self.backend.stop()
        for client in list(self._clients):
            await client.close()
        self._clients.clear()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _send_json(self, ws: WebSocketConnection, obj: dict[str, Any]) -> None:
        await ws.send_text(json.dumps(obj))

    async def _authenticate(self, ws: WebSocketConnection) -> bool:
        ip = ws.peer_ip
        if self._is_rate_limited(ip):
            LOG.warning("Rate-limited auth attempt from %s", ip)
            await self._send_json(ws, {"type": "auth_error", "reason": "too many failed attempts"})
            await ws.close(CLOSE_AUTH_FAILED, "rate limited")
            return False

        try:
            msg = await asyncio.wait_for(ws.recv(), timeout=AUTH_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            await self._send_json(ws, {"type": "auth_error", "reason": "auth timeout"})
            await ws.close(CLOSE_AUTH_FAILED, "auth timeout")
            return False

        if msg is None or msg.opcode != OPCODE_TEXT:
            await self._send_json(ws, {"type": "auth_error", "reason": "expected auth message"})
            await ws.close(CLOSE_AUTH_FAILED, "invalid auth")
            return False

        try:
            parsed = parse_client_message(msg.text)
        except ValueError as exc:
            await self._send_json(ws, {"type": "auth_error", "reason": str(exc)})
            await ws.close(CLOSE_AUTH_FAILED, "invalid auth")
            return False

        if parsed["type"] != "auth":
            await self._send_json(ws, {"type": "auth_error", "reason": "auth required first"})
            await ws.close(CLOSE_AUTH_FAILED, "auth required")
            return False

        if not hmac.compare_digest(parsed["token"], self.config.token):
            self._record_auth_failure(ip)
            LOG.warning("Rejected invalid token from %s", ip)
            await self._send_json(ws, {"type": "auth_error", "reason": "invalid token"})
            await ws.close(CLOSE_AUTH_FAILED, "invalid token")
            return False

        self._auth_failures.pop(ip, None)
        return True

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        sock = writer.get_extra_info("socket")
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SOCKET_SNDBUF_BYTES)
            except OSError:
                pass

        try:
            ws = await WebSocketConnection.accept(reader, writer)
        except (WebSocketError, asyncio.TimeoutError, ConnectionError, OSError) as exc:
            LOG.debug("WebSocket handshake failed: %s", exc)
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass
            return

        session: _ClientSession | None = None
        try:
            if not await self._authenticate(ws):
                return

            await self._send_json(
                ws,
                {
                    "type": "auth_ok",
                    "width": self._screen_width,
                    "height": self._screen_height,
                    "fps": self.config.fps,
                    "quality": self.config.quality,
                    "max_width": self.config.max_width,
                },
            )

            session = _ClientSession(ws)
            was_empty = len(self._clients) == 0
            self._clients.add(session)
            session.start()
            if was_empty:
                self.backend.set_streaming_active(True)
            self._notify_clients_changed()
            if self._latest_frame is not None:
                latest_seq, latest_payload = self._latest_frame
                session.offer_frame(latest_seq, latest_payload)

            LOG.info("Client authenticated from %s (active=%d)", ws.peer_ip, len(self._clients))

            while not ws.closed:
                msg = await ws.recv()
                if msg is None:
                    break
                if msg.opcode != OPCODE_TEXT:
                    continue
                try:
                    parsed = parse_client_message(msg.text)
                except ValueError as exc:
                    LOG.debug("Ignoring invalid message from %s: %s", ws.peer_ip, exc)
                    continue
                await self._dispatch(ws, session, parsed)
        except (WebSocketError, ConnectionError, OSError) as exc:
            LOG.debug("Connection error from %s: %s", ws.peer_ip, exc)
        finally:
            if session is not None:
                self._clients.discard(session)
                await session.close()
                if not self._clients:
                    self._latest_frame = None
                    self.backend.set_streaming_active(False)
                self._notify_clients_changed()
                LOG.info("Client disconnected from %s (active=%d)", ws.peer_ip, len(self._clients))
            else:
                await ws.close()

    async def _dispatch(self, ws: WebSocketConnection, session: _ClientSession, msg: dict[str, Any]) -> None:
        mtype = msg["type"]
        if mtype == "frame_ack":
            session.ack_frame(msg["seq"])
        elif mtype == "mouse_move_abs":
            self.backend.pointer_motion_abs(msg["x"], msg["y"])
        elif mtype == "mouse_move_rel":
            self.backend.pointer_motion_rel(msg["dx"], msg["dy"])
        elif mtype == "mouse_button":
            self.backend.pointer_button(msg["code"], msg["down"])
        elif mtype == "mouse_scroll":
            self.backend.pointer_scroll(msg["dx"], msg["dy"])
        elif mtype == "key":
            self.backend.keyboard_keysym(msg["keysym"], msg["down"])
        elif mtype == "text":
            for ch in msg["text"]:
                sym = char_to_keysym(ch)
                if sym is not None:
                    self.backend.keyboard_keysym(sym, True)
                    self.backend.keyboard_keysym(sym, False)
        elif mtype == "settings":
            fps = msg.get("fps")
            quality = msg.get("quality")
            max_width = msg.get("max_width")
            if fps is not None:
                self.config.fps = fps
            if quality is not None:
                self.config.quality = quality
            if max_width is not None:
                self.config.max_width = max_width
            self.backend.update_settings(fps=fps, quality=quality, max_width=max_width)
        elif mtype == "ping":
            await self._send_json(ws, {"type": "pong", "ts": msg["ts"]})
