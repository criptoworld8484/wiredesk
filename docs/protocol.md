# WireDesk Wire Protocol (v1)

Transport: single RFC 6455 WebSocket endpoint at `ws://<host>:<port>/ws` (also accepts `/`).
Designed to run inside a WireGuard VPN tunnel, protected by token authentication and IP rate limiting.

## 1. Authentication Handshake

The client MUST send an `auth` JSON text frame as its first message within **5 seconds** of connecting.
Failed authentication attempts are rate-limited to **5 failures per IP per 60 seconds**.

### Client -> Server (Text JSON)
```json
{"type": "auth", "token": "<secret>"}
```

### Server -> Client (Text JSON)
- Success:
```json
{
  "type": "auth_ok",
  "width": 1920,
  "height": 1080,
  "fps": 20,
  "quality": 70,
  "max_width": 1280
}
```
- Failure (server then closes WebSocket with code `4001`):
```json
{"type": "auth_error", "reason": "invalid token"}
```

Immediately after `auth_ok`, the server sends the most recently cached video frame (if available).

## 2. Video Frames (Server -> Client, Binary WebSocket Frame)

Each binary WebSocket frame contains a **9-byte big-endian header** (`!BHHI`) followed by raw JPEG bytes:

| Offset | Size | Type | Description |
| :--- | :--- | :--- | :--- |
| `0` | 1 | `uint8` | Magic byte: `0x01` (JPEG video frame) |
| `1` | 2 | `uint16` | Encoded frame width in pixels |
| `3` | 2 | `uint16` | Encoded frame height in pixels |
| `5` | 4 | `uint32` | Monotonically increasing sequence number |
| `9` | N | `bytes` | Raw JPEG payload |

## 3. Input & Control Messages (Client -> Server, Text JSON)

Maximum incoming WebSocket message size: **64 KB**.

### Pointer (Absolute)
```json
{"type": "mouse_move_abs", "x": 0.5, "y": 0.5}
```
- `x`, `y`: normalized float coordinates clamped to `[0.0, 1.0]`.

### Pointer (Relative — Touchpad Mode)
```json
{"type": "mouse_move_rel", "dx": 12.5, "dy": -4.0}
```
- `dx`, `dy`: logical pixel deltas (finite floats, clamped to `[-2000.0, 2000.0]`).

### Pointer Button
```json
{"type": "mouse_button", "button": "left", "down": true}
```
- `button`: `"left"` (`272`), `"right"` (`273`), or `"middle"` (`274`).
- `down`: boolean.

### Pointer Scroll (Discrete)
```json
{"type": "mouse_scroll", "dx": 0, "dy": -1}
```
- `dx`, `dy`: integer discrete scroll steps (clamped to `[-50, 50]`).

### Keyboard Key (X11 Keysym)
```json
{"type": "key", "keysym": 65293, "down": true}
```
- `keysym`: unsigned 32-bit X11 keysym (e.g., `0xff0d` Return, `0xff08` BackSpace, `0xff1b` Escape, `0xffe3` Control_L).
- `down`: boolean.

### Keyboard Text (UTF-8 String)
```json
{"type": "text", "text": "Hola ñ!"}
```
- Maximum length per message: `512` characters.
- Server translates each character to an X11 keysym and emits press + release:
  - `\n` -> `0xff0d` (Return)
  - `\t` -> `0xff09` (Tab)
  - `\b` -> `0xff08` (BackSpace)
  - Printable ASCII `0x20..0x7E` -> codepoint directly
  - Latin-1 `0xA0..0xFF` -> codepoint directly
  - Unicode `>= 0x0100` -> `0x01000000 | codepoint`

### Stream Settings
```json
{"type": "settings", "fps": 20, "quality": 70, "max_width": 1280}
```
All fields are optional and clamped server-side:
- `fps`: `5..30`
- `quality`: `20..95`
- `max_width`: `480..2560`

### Keepalive / Latency Ping
Client sends:
```json
{"type": "ping", "ts": 1700000000000}
```
Server responds:
```json
{"type": "pong", "ts": 1700000000000}
```

### Video Flow Control (`frame_ack`)
After receiving and decoding each binary video frame, the client SHOULD send:
```json
{"type": "frame_ack", "seq": 42}
```
- `seq`: unsigned 32-bit sequence number from the binary frame header.
- The server caps unacknowledged in-flight frames to `2` per client (`MAX_IN_FLIGHT_FRAMES = 2`), always keeping only the newest unsent frame (drop-oldest), to eliminate TCP/VPN bufferbloat latency. If no `frame_ack` arrives within `1.0s`, the window resets automatically so legacy clients never stall.
