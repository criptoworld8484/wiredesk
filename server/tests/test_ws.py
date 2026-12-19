"""Unit tests for the zero-dependency RFC 6455 WebSocket implementation."""

from __future__ import annotations

import asyncio
import base64
import os
import struct
import unittest

from wiredesk_server.ws import (
    OPCODE_BINARY,
    OPCODE_CLOSE,
    OPCODE_CONT,
    OPCODE_PING,
    OPCODE_PONG,
    OPCODE_TEXT,
    WebSocketConnection,
    WebSocketError,
    _apply_mask,
    compute_accept_key,
)


def _client_frame(opcode: int, payload: bytes, *, fin: bool = True, mask: bytes | None = None) -> bytes:
    mask_bytes = mask if mask is not None else os.urandom(4)
    header = bytearray([(0x80 if fin else 0x00) | (opcode & 0x0F)])
    n = len(payload)
    if n < 126:
        header.append(0x80 | n)
    elif n <= 0xFFFF:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", n))
    header.extend(mask_bytes)
    return bytes(header) + _apply_mask(payload, mask_bytes)


async def _read_server_frame(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    b0, b1 = await reader.readexactly(2)
    opcode = b0 & 0x0F
    length = b1 & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", await reader.readexactly(2))
    elif length == 127:
        (length,) = struct.unpack("!Q", await reader.readexactly(8))
    payload = await reader.readexactly(length) if length else b""
    return opcode, payload


async def _client_handshake(port: int, path: str = "/ws") -> tuple[asyncio.StreamReader, asyncio.StreamWriter, dict[str, str]]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    req = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    ).encode("ascii")
    writer.write(req)
    await writer.drain()
    raw = await reader.readuntil(b"\r\n\r\n")
    lines = raw[:-4].decode("latin-1").split("\r\n")
    if not lines[0].startswith("HTTP/1.1 101"):
        raise AssertionError(f"Handshake failed: {lines[0]}")
    headers: dict[str, str] = {}
    for line in lines[1:]:
        k, v = line.split(":", 1)
        headers[k.strip().lower()] = v.strip()
    if headers.get("sec-websocket-accept") != compute_accept_key(key):
        raise AssertionError("Bad Sec-WebSocket-Accept")
    return reader, writer, headers


class WebSocketTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.received: list[tuple[int, bytes]] = []
        self.errors: list[Exception] = []
        self.large_server_payload = os.urandom(70_000)

        async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                ws = await WebSocketConnection.accept(reader, writer, max_message_size=1024)
            except Exception as exc:
                self.errors.append(exc)
                writer.close()
                await writer.wait_closed()
                return
            try:
                while not ws.closed:
                    msg = await ws.recv()
                    if msg is None:
                        break
                    self.received.append((msg.opcode, msg.data))
                    if msg.opcode == OPCODE_TEXT and msg.text == "send-big":
                        await ws.send_binary(self.large_server_payload)
                    elif msg.opcode == OPCODE_TEXT:
                        await ws.send_text("echo:" + msg.text)
            except Exception as exc:
                self.errors.append(exc)
            finally:
                await ws.close()

        self.server = await asyncio.start_server(handler, "127.0.0.1", 0)
        self.port = int(self.server.sockets[0].getsockname()[1])

    async def asyncTearDown(self) -> None:
        self.server.close()
        await self.server.wait_closed()

    async def test_handshake_fragmentation_ping_and_large_binary(self) -> None:
        reader, writer, _ = await _client_handshake(self.port)
        # Fragmented text message
        writer.write(_client_frame(OPCODE_TEXT, b"hel", fin=False))
        writer.write(_client_frame(OPCODE_CONT, b"lo", fin=True))
        await writer.drain()
        op, body = await _read_server_frame(reader)
        self.assertEqual((op, body), (OPCODE_TEXT, b"echo:hello"))

        # Ping -> auto Pong
        writer.write(_client_frame(OPCODE_PING, b"pingdata"))
        await writer.drain()
        op, body = await _read_server_frame(reader)
        self.assertEqual((op, body), (OPCODE_PONG, b"pingdata"))

        # Large >64KB binary payload from server
        writer.write(_client_frame(OPCODE_TEXT, b"send-big"))
        await writer.drain()
        op, body = await _read_server_frame(reader)
        self.assertEqual(op, OPCODE_BINARY)
        self.assertEqual(body, self.large_server_payload)

        # Clean close
        writer.write(_client_frame(OPCODE_CLOSE, struct.pack("!H", 1000)))
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async def test_oversized_incoming_message_rejected(self) -> None:
        reader, writer, _ = await _client_handshake(self.port)
        writer.write(_client_frame(OPCODE_TEXT, b"a" * 2048))
        await writer.drain()
        op, body = await _read_server_frame(reader)
        self.assertEqual(op, OPCODE_CLOSE)
        (code,) = struct.unpack("!H", body[:2])
        self.assertEqual(code, 1009)
        writer.close()
        await writer.wait_closed()
        await asyncio.sleep(0.05)
        self.assertTrue(any(isinstance(e, WebSocketError) for e in self.errors))

    async def test_invalid_path_returns_404(self) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET /nope HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n\r\n"
        ).encode("ascii")
        writer.write(req)
        await writer.drain()
        status = await reader.readline()
        self.assertIn(b"404", status)
        writer.close()
        await writer.wait_closed()


if __name__ == "__main__":
    unittest.main()
