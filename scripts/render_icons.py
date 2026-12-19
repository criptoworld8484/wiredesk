#!/usr/bin/env python3
"""Render WireDesk SVG icons to PNG files for runtime IconPixmap and .deb packaging."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SVG_DIR = ROOT / "assets" / "icons"
OUT_DIR = ROOT / "server" / "wiredesk_server" / "icons"

APP_SIZES = (48, 128, 256)
TRAY_SIZES = (22, 32, 48)
TRAY_NAMES = ("wiredesk-tray", "wiredesk-tray-connected", "wiredesk-tray-paused")


def _render_with_gdk_pixbuf(svg_path: Path, png_path: Path, size: int) -> bool:
    try:
        import gi

        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf

        pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(svg_path), size, size, True)
        pixbuf.savev(str(png_path), "png", [], [])
        return True
    except Exception:
        return False


def _render_with_convert(svg_path: Path, png_path: Path, size: int) -> None:
    convert = shutil.which("convert")
    if not convert:
        raise RuntimeError("Neither GdkPixbuf SVG loader nor ImageMagick 'convert' is available")
    subprocess.run(
        [
            convert,
            "-background",
            "none",
            "-density",
            "384",
            str(svg_path),
            "-resize",
            f"{size}x{size}",
            str(png_path),
        ],
        check=True,
    )


def render_svg(svg_path: Path, png_path: Path, size: int) -> None:
    png_path.parent.mkdir(parents=True, exist_ok=True)
    if not _render_with_gdk_pixbuf(svg_path, png_path, size):
        _render_with_convert(svg_path, png_path, size)


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    app_svg = SVG_DIR / "wiredesk.svg"
    for size in APP_SIZES:
        out = OUT_DIR / f"wiredesk-{size}.png"
        render_svg(app_svg, out, size)
        print(f"Rendered {out.relative_to(ROOT)}")

    for name in TRAY_NAMES:
        svg = SVG_DIR / f"{name}.svg"
        for size in TRAY_SIZES:
            out = OUT_DIR / f"{name}-{size}.png"
            render_svg(svg, out, size)
            print(f"Rendered {out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
