"""Command-line entry point for WireDesk server."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import subprocess
import sys

from . import __version__
from .backend import DesktopBackend
from .config import load_or_create_config
from .protocol import (
    MAX_FPS,
    MAX_MAX_WIDTH,
    MAX_QUALITY,
    MIN_FPS,
    MIN_MAX_WIDTH,
    MIN_QUALITY,
    clamp_int,
)
from .server import WireDeskServer


def _detect_local_ips() -> list[str]:
    try:
        out = subprocess.check_output(["ip", "-brief", "addr"], text=True, timeout=2.0)
    except Exception:
        return []
    ips: list[str] = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 3 or parts[0] == "lo":
            continue
        for token in parts[2:]:
            if "/" in token and ":" not in token:
                ips.append(f"{parts[0]}: {token.split('/', 1)[0]}")
    return ips


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wiredesk-server",
        description="Lightweight Wayland/COSMIC remote desktop server for WireGuard VPN.",
    )
    parser.add_argument("--version", action="version", version=f"wiredesk-server {__version__}")
    parser.add_argument("--host", help="Bind address (default: from config or 0.0.0.0)")
    parser.add_argument("--port", type=int, help="TCP port (default: from config or 5909)")
    parser.add_argument("--fps", type=int, help=f"Target FPS ({MIN_FPS}..{MAX_FPS})")
    parser.add_argument("--quality", type=int, help=f"JPEG quality ({MIN_QUALITY}..{MAX_QUALITY})")
    parser.add_argument(
        "--max-width",
        type=int,
        help=f"Maximum encoded frame width ({MIN_MAX_WIDTH}..{MAX_MAX_WIDTH})",
    )
    parser.add_argument(
        "--input-backend",
        choices=["auto", "uinput", "portal"],
        help="Input injection backend (default: auto; tries /dev/uinput for lock-screen support)",
    )
    parser.add_argument(
        "--xkb-layout",
        help="Override keyboard layout for /dev/uinput (e.g. 'es' or 'es:winkeys')",
    )
    parser.add_argument("--token", help="Override auth token for this run (not persisted)")
    parser.add_argument("--show-token", action="store_true", help="Print the saved auth token and exit")
    parser.add_argument(
        "--reset-token",
        action="store_true",
        help="Generate and save a new auth token",
    )
    parser.add_argument(
        "--tray",
        action="store_true",
        help="Run with a StatusNotifierItem system tray icon in the status bar",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Use synthetic JPEG backend instead of XDG Desktop Portal (testing only)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    return parser


async def _run_server(server: WireDeskServer) -> None:
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    await server.start()
    print(f"WireDesk server v{__version__} is running.")
    print(f"  Bind:   ws://{server.config.host}:{server.bound_port}/ws")
    print(f"  Token:  {server.config.token}")
    print(f"  Config: {server.config.config_path}")
    print(f"  Stream: {server.config.fps} fps, quality {server.config.quality}, max_width {server.config.max_width}")
    ips = _detect_local_ips()
    if ips:
        print("  Interfaces:")
        for entry in ips:
            print(f"    - {entry}")
    print("Press Ctrl+C to stop.", flush=True)

    serve_task = asyncio.create_task(server.serve_forever())
    await stop_event.wait()
    serve_task.cancel()
    try:
        await serve_task
    except asyncio.CancelledError:
        pass
    await server.stop()


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    cfg = load_or_create_config(reset_token=args.reset_token)
    if args.show_token:
        print(cfg.token)
        return 0

    if args.host:
        cfg.host = args.host
    if args.port is not None:
        cfg.port = args.port
    if args.fps is not None:
        cfg.fps = clamp_int(args.fps, MIN_FPS, MAX_FPS)
    if args.quality is not None:
        cfg.quality = clamp_int(args.quality, MIN_QUALITY, MAX_QUALITY)
    if args.max_width is not None:
        cfg.max_width = clamp_int(args.max_width, MIN_MAX_WIDTH, MAX_MAX_WIDTH)
    if args.input_backend:
        cfg.input_backend = args.input_backend
    if args.xkb_layout:
        cfg.xkb_layout = args.xkb_layout
    if args.token:
        cfg.token = args.token

    if args.tray:
        from .tray import TrayApp

        return TrayApp(cfg, use_mock=args.mock).run()

    backend: DesktopBackend
    if args.mock:
        from .mock_backend import MockBackend

        backend = MockBackend(cfg)
    else:
        from .portal import PortalBackend

        backend = PortalBackend(cfg)

    server = WireDeskServer(cfg, backend)
    try:
        asyncio.run(_run_server(server))
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        logging.getLogger("wiredesk").error("Server exited with error: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
