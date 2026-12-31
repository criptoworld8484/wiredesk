# WireDesk

Simple, fast, zero-dependency remote desktop server for Debian / Pop!_OS **Wayland (COSMIC)** paired with a native **Android Kotlin** client, built for use over a **WireGuard VPN**.

## Why this stack?

- **Server (`server/`)**: Python 3 (`asyncio` + stdlib RFC 6455 WebSocket) talking directly to `xdg-desktop-portal` (`RemoteDesktop` + `ScreenCast`), **PipeWire**, and **GStreamer** (`pipewiresrc ! videoscale ! jpegenc ! appsink`). Heavy frame capture and JPEG compression run in native C inside PipeWire/GStreamer with **zero `pip` dependencies**.
- **Client (`android/`)**: Native Kotlin Android app (Material 3 dark UI, OkHttp3 WebSocket, background JPEG decoder) with full-screen canvas, pinch-to-zoom, Touchpad & Direct Touch modes, soft keyboard IME bridge (supports Spanish accented characters and `ñ`), and sticky modifier keys (`Ctrl`, `Alt`, `Super`).
- **Protocol**: See [docs/protocol.md](docs/protocol.md).

---

## 1. Install & Run the Linux Server

### Option A: Install the `.deb` package (recommended — autostart + status bar icon)
```bash
sudo apt install ./dist/wiredesk_0.1.3_all.deb
```
Once installed:
- WireDesk starts automatically at login (`/etc/xdg/autostart/wiredesk.desktop`) and shows a minimalist icon in the status bar near the clock (`StatusNotifierItem` + `DBusMenu`):
  - **Sky-blue dot**: server running, waiting for a connection.
  - **Emerald dot**: remote Android client connected.
  - **Muted / slashed icon**: server stopped.
- Click the tray icon to **Copy Auth Token**, **Show Connection Info**, **Reset Auth Token**, **Stop / Start Server**, or **Quit**.
- Launch manually from the app menu or run `wiredesk` (tray mode) / `wiredesk-server` (headless CLI).
- To rebuild the `.deb` package from source:
  ```bash
  ./scripts/build-deb.sh
  ```

### Option B: Run directly from source
```bash
./server/run.sh          # Headless CLI
./server/run.sh --tray   # With status bar tray icon
```
On startup, the server:
1. Creates `~/.config/wiredesk/config.json` (`0600`) with a randomly generated auth token.
2. Prints your bind address, token, and detected network interfaces.
3. Opens the COSMIC/Wayland **Remote Desktop / ScreenCast** permission prompt — approve it once. WireDesk saves the portal `restore_token` in `~/.config/wiredesk/restore_token` (`0600`) so future restarts skip the prompt when supported by your portal.

### Useful CLI flags
```bash
./server/run.sh --show-token                 # Print current token
./server/run.sh --reset-token                # Rotate auth token
./server/run.sh --port 5909 --fps 20 --quality 70 --max-width 1280
./server/run.sh --input-backend auto         # auto | uinput | portal (default: auto)
./server/run.sh --xkb-layout es:winkeys      # Override keyboard layout for /dev/uinput
./server/run.sh --mock                       # Synthetic test frames (no portal required)
```

### Lock-screen password input (`/dev/uinput`)
On Wayland/COSMIC, the lock screen (`cosmic-greeter` / `ext-session-lock-v1`) blocks keyboard injection from the user-session `RemoteDesktop` portal. WireDesk therefore prefers `/dev/uinput` (in `auto` mode) so the compositor treats remote input as a real keyboard/mouse and lets you type your password to unlock the session.

The `.deb` package installs the udev rule automatically. If you run directly from source, install the rule once and reload udev:
```bash
sudo install -m 0644 packaging/deb/99-wiredesk-uinput.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules && sudo udevadm trigger --name-match=uinput
sudo usermod -aG input "$USER"   # log out/in once if /dev/uinput is not yet writable
```
You can also pass `--input-backend portal` to disable `/dev/uinput` (lock-screen typing will not work), or `--xkb-layout` (for example `es:winkeys` or `us`) if auto-detection from COSMIC / `/etc/default/keyboard` does not match your layout.

### Restrict firewall access to WireGuard only
WireDesk uses plaintext WebSocket (`ws://`) because WireGuard already encrypts the tunnel. Do **not** expose port `5909` to the public internet:
```bash
sudo ufw allow in on wg0 to any port 5909 proto tcp
```
*(Replace `wg0` with your WireGuard interface name.)*

### Optional: run automatically on login (`systemd --user`)
```bash
mkdir -p ~/.config/systemd/user
cp server/wiredesk.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now wiredesk.service
```
Check logs with:
```bash
journalctl --user -u wiredesk.service -f
```

---

## 2. Install & Run the Windows Server (`server-win/`)

The Windows server is a native, single-binary **Rust** executable speaking the exact same WireDesk v1 protocol (`docs/protocol.md`) — your existing **Android APK** connects to both Linux and Windows PCs without changes.

### Features
- **DXGI Desktop Duplication** capture (GPU-accelerated, 0% idle CPU) with automatic **GDI `BitBlt`** fallback (including hardware cursor rendering).
- **Lock Screen (`Win+L`) and UAC support** via a `SYSTEM` Windows Service (`WireDesk`) that supervises a console-session helper using `OpenInputDesktop()` → `SetThreadDesktop()`.
- **`SendInput()`** input injection with `MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK` (1:1 with the Android local virtual cursor), `KEYEVENTF_UNICODE` for Spanish accented chars/`ñ`, and Win32 virtual keys for `Ctrl`/`Alt`/`Win` shortcuts.
- Native **Win32 notification tray** (`Shell_NotifyIconW`) with **Copy Auth Token**, **Show Connection Info**, and **Start / Stop Server**.

### Install via Setup Installer (recommended)
Download `WireDesk-Setup-0.1.4.exe` from the latest GitHub Release or `build-windows` Actions artifact (or build locally with Inno Setup 6) and run it as Administrator. It installs `wiredesk-server.exe`, registers and starts the `WireDesk` service (config stored in `%ProgramData%\WireDesk\config.json`), and adds the tray icon to Windows startup.

Restrict Windows Firewall so port `5909` is only reachable from your WireGuard interface/subnet (e.g., `10.0.0.0/24`):
```powershell
New-NetFirewallRule -DisplayName "WireDesk (WireGuard)" -Direction Inbound -Protocol TCP -LocalPort 5909 -RemoteAddress 10.0.0.0/24 -Action Allow
```

### Build & Run from Source (Windows)
```powershell
cargo test --manifest-path server-win/Cargo.toml
cargo build --manifest-path server-win/Cargo.toml --release

# Portable user mode (double-clicking wiredesk-server.exe also starts directly in the taskbar tray, no console window):
.\server-win\target\release\wiredesk-server.exe

# Explicit foreground CLI mode (for debugging):
.\server-win\target\release\wiredesk-server.exe --headless

# Service mode (run PowerShell as Administrator, enables Lock Screen & UAC):
.\server-win\target\release\wiredesk-server.exe --install-service
.\server-win\target\release\wiredesk-server.exe --show-token --config-dir C:\ProgramData\WireDesk
```

---

## 3. Install & Use the Android Client

### Install the APK
Build output path:
```text
android/app/build/outputs/apk/debug/app-debug.apk
```
Install over USB with ADB:
```bash
adb install -r android/app/build/outputs/apk/debug/app-debug.apk
```
Or copy `app-debug.apk` to your phone and open it to install.

### Connect
1. Enable your **WireGuard** tunnel on Android.
2. Open **WireDesk**.
3. Enter your PC's WireGuard IP (e.g., `10.0.0.2`), port (`5909`), and the auth token printed by `./server/run.sh --show-token`.
4. Tap **Connect** (the profile is saved locally for one-tap reconnection).

### Controls cheatsheet
In **Touchpad Mode**, the Android app renders a zero-latency **local virtual cursor** (RustDesk style) with density-independent tracking, a gentle precision speed curve, and zoom-scaled movement so aiming at small buttons and text fields stays accurate even over mobile/WireGuard links. Video frames use `frame_ack` backpressure (max 2 unacknowledged frames in flight) to prevent TCP bufferbloat lag.

| Action | Touchpad Mode (default) | Direct Mode |
| :--- | :--- | :--- |
| Move cursor | 1-finger drag | Tap target |
| Left click | 1-finger tap | 1-finger tap |
| Right click | 2-finger tap (or `R-Clk` button) | Long press (or `R-Clk` button) |
| Zoom viewport | 2-finger pinch (up to `5x`) | 2-finger pinch (up to `5x`) |
| Pan zoomed viewport | 2-finger drag (when zoomed) | 2-finger drag (when zoomed) |
| Scroll | 2-finger vertical drag (at `1x`) | — |
| Click & drag / select | Long press, then drag | — |

Toolbar controls:
- **Touchpad / Direct**: toggle input mode.
- **R-Clk**: send right click at current pointer position.
- **⌨**: open Android soft keyboard (supports accented chars, `ñ`, Enter, Backspace).
- **Fn**: toggle special keys bar (`Esc`, `Tab`, sticky `Ctrl`/`Alt`/`Super`, arrows, `Del`, `Home`, `End`, `PgUp`, `PgDn`, `Ctrl+C`, `Ctrl+V`, `Alt+Tab`).
- **Q**: switch stream quality (`Low`, `Balanced`, `High`) on the fly.
- **▲ / ☰**: collapse or expand the top bar for a full unobstructed screen.
- **Disconnect**: always-visible red button pinned to the right side of the top bar (and on the connecting/error overlay).

---

## 4. Running Tests

### Linux server tests (zero extra deps)
```bash
PYTHONPATH=server python3 -m unittest discover -s server/tests -v
```

### Windows server tests (cross-platform)
```bash
cargo test --manifest-path server-win/Cargo.toml
```

### Android unit tests & APK build
```bash
cd android
gradle testDebugUnitTest assembleDebug
```
