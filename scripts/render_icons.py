#!/usr/bin/env python3
"""Render WireDesk SVG icons to PNG and multi-resolution ICO assets."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SVG_DIR = ROOT / "assets" / "icons"
OUT_DIR = ROOT / "server" / "wiredesk_server" / "icons"
WIN_ASSETS_DIR = ROOT / "server-win" / "assets"
WIN_ICO_PATH = ROOT / "packaging" / "windows" / "wiredesk.ico"

APP_SIZES = (48, 128, 256)
ICO_SIZES = (16, 24, 32, 48, 64, 128, 256)
TRAY_SIZES = (22, 32, 48)
TRAY_NAMES = ("wiredesk-tray", "wiredesk-tray-connected", "wiredesk-tray-paused")
LIGHT_THEME_REPLACEMENTS = (
    ("#F1F5F9", "#1E293B"),
    ("#94A3B8", "#475569"),
)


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


def render_windows_ico(app_svg: Path, ico_path: Path) -> None:
    from PIL import Image

    ico_path.parent.mkdir(parents=True, exist_ok=True)
    images: list[Image.Image] = []
    with tempfile.TemporaryDirectory(prefix="wiredesk_ico_") as tmpdir:
        tmp = Path(tmpdir)
        for size in reversed(ICO_SIZES):
            frame_path = tmp / f"wiredesk-{size}.png"
            render_svg(app_svg, frame_path, size)
            with Image.open(frame_path) as img:
                images.append(img.convert("RGBA").copy())
    images[0].save(ico_path, format="ICO", append_images=images[1:])


def render_windows_tray_assets() -> None:
    WIN_ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    app_svg = SVG_DIR / "wiredesk.svg"
    app_png = WIN_ASSETS_DIR / "wiredesk-48.png"
    render_svg(app_svg, app_png, 48)
    print(f"Rendered {app_png.relative_to(ROOT)}")

    with tempfile.TemporaryDirectory(prefix="wiredesk_tray_light_") as tmpdir:
        tmp = Path(tmpdir)
        for name in TRAY_NAMES:
            svg = SVG_DIR / f"{name}.svg"
            dark_out = WIN_ASSETS_DIR / f"{name}-48.png"
            render_svg(svg, dark_out, 48)
            print(f"Rendered {dark_out.relative_to(ROOT)}")

            svg_text = svg.read_text(encoding="utf-8")
            for src_color, dst_color in LIGHT_THEME_REPLACEMENTS:
                svg_text = svg_text.replace(src_color, dst_color)
            light_svg = tmp / f"{name}-light.svg"
            light_svg.write_text(svg_text, encoding="utf-8")
            light_out = WIN_ASSETS_DIR / f"{name}-light-48.png"
            render_svg(light_svg, light_out, 48)
            print(f"Rendered {light_out.relative_to(ROOT)}")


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

    render_windows_ico(app_svg, WIN_ICO_PATH)
    print(f"Rendered {WIN_ICO_PATH.relative_to(ROOT)}")
    render_windows_tray_assets()
    return 0


if __name__ == "__main__":
    sys.exit(main())
