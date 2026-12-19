# WireDesk — Simple Wayland Remote Desktop Server + Android Client

Simple, practical remote desktop server for Debian/Pop!_OS Wayland (COSMIC) paired with a native Android Kotlin client, designed to run over a WireGuard VPN.

## Specs

- **S1**: "conectarme remotamente a mi equipo via VPN, estando mediante una conexion wireguard a mi red, y acceder a mi equipo, pudiendolo administrar como si estuviera delante del mismo."
- **S2**: "un servidor simple, eficiente y practico, donde pueda escribir, mover el raton y usar el equipo como se hace RealVNC."
- **S3**: "Necesito el servidor y el cliente movil, para android."
- **S4**: "El proyecto seria usable en Linux Debian, concretamente, en esta maquina. Desarrollalo en una lenguaje que aplique a la simpleza, practicidad y eficiencia. No quiero nada complejo solo util."
- **S5**: Android client approach selected by user: "Opcion 1." (native Android app in Kotlin, installable APK).

## Tasks

- [x] **T1** (S1, S2, S4) — Inline — Initialize repo, `.gitignore`, and `docs/protocol.md` (`4b96dc4`)
- [x] **T2** (S1, S2, S4) — Inline — Implement zero-dependency Python 3 Wayland/COSMIC server (`server/`) and `unittest` suite (`server/tests/`) (`ccee000`)
- [x] **T3** (S3, S5) — Inline — Implement native Android Kotlin client (`android/`) and JVM protocol unit tests, build and verify debug APK (`4d73499`)
- [x] **T4** (S1-S5) — Inline — Write `README.md`, run final verification checks, and commit work units

## Log

- **L1**: User requested a simple, efficient, practical remote desktop server and Android client for use over WireGuard on Debian/Linux (specifically this machine running Pop!_OS 24.04 LTS Wayland + COSMIC).
- **L2**: User selected Option 1 — native Android app in Kotlin (APK).
- **L3**: Fixed `ws.py` socket close leak (`self.writer.close()` skipped when `self.closed` was already set on EOF); all 17 server tests pass in 0.13s.
- **L4**: Fixed `MaterialButton` styling in `RemoteDesktopActivity.kt` (removed missing `materialButtonTonalStyle` attr) and aligned `WebSocketListener` parameter names; Gradle `testDebugUnitTest assembleDebug` succeeded in 4s (`app-debug.apk`, 6.0 MB).
