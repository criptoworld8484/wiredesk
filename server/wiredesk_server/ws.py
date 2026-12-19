"""Minimal zero-dependency RFC 6455 WebSocket server connection over asyncio."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import struct
from dataclasses import dataclass

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OPCODE_CONT = 0x0
OPCODE_TEXT = 0x1
OPCODE_BINARY = 0x2
OPCODE_CLOSE = 0x8
OPCODE_PING = 0x9
OPCODE_PONG = 0xA

MAX_HEADER_BYTES = 16 * 1024
MAX_INCOMING_MESSAGE_BYTES = 64 * 1024  # 64 KB DoS guard
ALLOWED_PATHS = {"/", "/ws"}


class WebSocketError(Exception):
    """Protocol or handshake error on a WebSocket connection."""


@dataclass(frozen=True)
class WSMessage:
    opcode: int
    data: bytes

    @property
    def text(self) -> str:
        return self.data.decode("utf-8")


def compute_accept_key(client_key: str) -> str:
    digest = hashlib.sha1((client_key.strip() + WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def _apply_mask(data: bytes, mask: bytes) -> bytes:
    if not data:
        return b""
    # Fast XOR via int arithmetic avoids per-byte Python loop overhead.
    n = len(data)
    full_mask = (mask * ((n + 3) // 4))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(full_mask, "big")).to_bytes(n, "big")


def _encode_frame(opcode: int, payload: bytes) -> bytes:
    header = bytearray([0x80 | (opcode & 0x0F)])
    length = len(payload)
    if length < 126:
        header.append(length)
    elif length <= 0xFFFF:
        header.append(126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", length))
    return bytes(header) + payload


async def _send_http_error(writer: asyncio.StreamWriter, status: str, body: str) -> None:
    payload = body.encode("utf-8")
    resp = (
        f"HTTP/1.1 {status}\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n"
        f"Content-Length: {len(payload)}\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii") + payload
    writer.write(resp)
    await writer.drain()


class WebSocketConnection:
    """Server-side RFC 6455 WebSocket connection."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        path: str,
        *,
        max_message_size: int = MAX_INCOMING_MESSAGE_BYTES,
    ) -> None:
        self.reader = reader
        self.writer = writer
        self.path = path
        self.max_message_size = max_message_size
        self.closed = False
        self._write_lock = asyncio.Lock()

        peer = writer.get_extra_info("peername")
        self.peer_ip: str = str(peer[0]) if isinstance(peer, tuple) and peer else "unknown"

    @classmethod
    async def accept(
        cls,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        allowed_paths: set[str] | None = None,
        max_message_size: int = MAX_INCOMING_MESSAGE_BYTES,
    ) -> "WebSocketConnection":
        """Perform the HTTP/1.1 WebSocket Upgrade handshake."""
        raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
        if len(raw) > MAX_HEADER_BYTES:
            await _send_http_error(writer, "431 Request Header Fields Too Large", "Headers too large\n")
            raise WebSocketError("HTTP headers too large")

        lines = raw[:-4].decode("latin-1").split("\r\n")
        if not lines:
            await _send_http_error(writer, "400 Bad Request", "Empty request\n")
            raise WebSocketError("Empty HTTP request")

        parts = lines[0].split(" ")
        if len(parts) < 3 or parts[0] != "GET":
            await _send_http_error(writer, "400 Bad Request", "Expected GET request\n")
            raise WebSocketError(f"Invalid request line: {lines[0]!r}")

        path = parts[1].split("?", 1)[0]
        valid_paths = ALLOWED_PATHS if allowed_paths is None else allowed_paths
        if path not in valid_paths:
            await _send_http_error(writer, "404 Not Found", "WebSocket endpoint is /ws\n")
            raise WebSocketError(f"Invalid WebSocket path: {path!r}")

        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                key, value = line.split(":", 1)
                headers[key.strip().lower()] = value.strip()

        ws_key = headers.get("sec-websocket-key")
        upgrade = headers.get("upgrade", "").lower()
        connection = headers.get("connection", "").lower()
        if not ws_key or upgrade != "websocket" or "upgrade" not in connection:
            await _send_http_error(writer, "400 Bad Request", "Invalid WebSocket upgrade headers\n")
            raise WebSocketError("Missing or invalid WebSocket upgrade headers")

        accept_key = compute_accept_key(ws_key)
        response = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept_key}\r\n\r\n"
        ).encode("ascii")
        writer.write(response)
        await writer.drain()

        return cls(reader, writer, path, max_message_size=max_message_size)

    async def _send_raw_frame(self, opcode: int, payload: bytes) -> None:
        if self.closed:
            return
        frame = _encode_frame(opcode, payload)
        async with self._write_lock:
            if self.closed:
                return
            self.writer.write(frame)
            await self.writer.drain()

    async def send_text(self, text: str) -> None:
        await self._send_raw_frame(OPCODE_TEXT, text.encode("utf-8"))

    async def send_binary(self, data: bytes) -> None:
        await self._send_raw_frame(OPCODE_BINARY, data)

    async def send_pong(self, data: bytes = b"") -> None:
        await self._send_raw_frame(OPCODE_PONG, data[:125])

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if not self.closed:
            payload = struct.pack("!H", code) + reason.encode("utf-8")[:123]
            try:
                await self._send_raw_frame(OPCODE_CLOSE, payload)
            except (OSError, ConnectionError):
                pass
            self.closed = True
        if not self.writer.is_closing():
            self.writer.close()
        try:
            await self.writer.wait_closed()
        except (OSError, ConnectionError):
            pass

    async def recv(self) -> WSMessage | None:
        """Receive the next complete data message (text or binary), or None on close."""
        frag_opcode: int | None = None
        frag_chunks: list[bytes] = []
        frag_total = 0

        while not self.closed:
            try:
                head = await self.reader.readexactly(2)
            except (asyncio.IncompleteReadError, ConnectionError, OSError):
                self.closed = True
                return None

            b0, b1 = head[0], head[1]
            fin = bool(b0 & 0x80)
            rsv = b0 & 0x70
            if rsv != 0:
                await self.close(1002, "RSV bits not supported")
                raise WebSocketError("Non-zero RSV bits received")

            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            if not masked:
                await self.close(1002, "Client frames must be masked")
                raise WebSocketError("Received unmasked frame from client")

            length = b1 & 0x7F
            try:
                if length == 126:
                    (length,) = struct.unpack("!H", await self.reader.readexactly(2))
                elif length == 127:
                    (length,) = struct.unpack("!Q", await self.reader.readexactly(8))
            except (asyncio.IncompleteReadError, ConnectionError, OSError):
                self.closed = True
                return None

            if opcode >= 0x8 and (not fin or length > 125):
                await self.close(1002, "Invalid control frame")
                raise WebSocketError("Invalid control frame")

            if opcode < 0x8 and frag_total + length > self.max_message_size:
                await self.close(1009, "Message too big")
                raise WebSocketError(f"Incoming message exceeds {self.max_message_size} bytes")

            try:
                mask = await self.reader.readexactly(4)
                raw_payload = await self.reader.readexactly(length) if length else b""
            except (asyncio.IncompleteReadError, ConnectionError, OSError):
                self.closed = True
                return None

            payload = _apply_mask(raw_payload, mask)

            if opcode == OPCODE_CLOSE:
                close_code = 1000
                if len(payload) >= 2:
                    (close_code,) = struct.unpack("!H", payload[:2])
                await self.close(close_code)
                return None

            if opcode == OPCODE_PING:
                await self.send_pong(payload)
                continue

            if opcode == OPCODE_PONG:
                continue

            if opcode == OPCODE_CONT:
                if frag_opcode is None:
                    await self.close(1002, "Unexpected continuation frame")
                    raise WebSocketError("Unexpected continuation frame")
                frag_chunks.append(payload)
                frag_total += len(payload)
                if fin:
                    msg = WSMessage(opcode=frag_opcode, data=b"".join(frag_chunks))
                    frag_opcode = None
                    frag_chunks.clear()
                    frag_total = 0
                    return msg
                continue

            if opcode in (OPCODE_TEXT, OPCODE_BINARY):
                if frag_opcode is not None:
                    await self.close(1002, "Expected continuation frame")
                    raise WebSocketError("New data frame started before fragmentation finished")
                if fin:
                    return WSMessage(opcode=opcode, data=payload)
                frag_opcode = opcode
                frag_chunks = [payload]
                frag_total = len(payload)
                continue

            await self.close(1002, f"Unsupported opcode {opcode}")
            raise WebSocketError(f"Unsupported WebSocket opcode: {opcode}")

        return None
