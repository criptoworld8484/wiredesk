#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="0.1.2"
PKG_NAME="wiredesk"
ARCH="all"
DIST_DIR="${ROOT_DIR}/dist"
OUT_DEB="${DIST_DIR}/${PKG_NAME}_${VERSION}_${ARCH}.deb"

# 1. Ensure PNG icons are rendered from SVG sources
python3 "${ROOT_DIR}/scripts/render_icons.py"

# 2. Stage package tree in a temporary directory
STAGE_DIR="$(mktemp -d)"
trap 'rm -rf "${STAGE_DIR}"' EXIT
chmod 0755 "${STAGE_DIR}"

install -d "${STAGE_DIR}/DEBIAN"
install -d "${STAGE_DIR}/usr/bin"
install -d "${STAGE_DIR}/usr/lib/wiredesk"
install -d "${STAGE_DIR}/etc/xdg/autostart"
install -d "${STAGE_DIR}/usr/share/applications"
install -d "${STAGE_DIR}/usr/share/icons/hicolor/scalable/apps"
install -d "${STAGE_DIR}/usr/share/icons/hicolor/scalable/status"
install -d "${STAGE_DIR}/lib/udev/rules.d"

# Python server package (excluding __pycache__ / *.pyc)
cp -r "${ROOT_DIR}/server/wiredesk_server" "${STAGE_DIR}/usr/lib/wiredesk/wiredesk_server"
find "${STAGE_DIR}/usr/lib/wiredesk" -name "__pycache__" -type d -exec rm -rf {} +
find "${STAGE_DIR}/usr/lib/wiredesk" -name "*.py[cod]" -delete
find "${STAGE_DIR}/usr/lib/wiredesk" -type d -exec chmod 0755 {} +
find "${STAGE_DIR}/usr/lib/wiredesk" -type f -exec chmod 0644 {} +

# Launchers
install -m 0755 "${ROOT_DIR}/packaging/deb/wiredesk-bin" "${STAGE_DIR}/usr/bin/wiredesk"
install -m 0755 "${ROOT_DIR}/packaging/deb/wiredesk-server-bin" "${STAGE_DIR}/usr/bin/wiredesk-server"

# Desktop & autostart entries
install -m 0644 "${ROOT_DIR}/packaging/deb/wiredesk.desktop" "${STAGE_DIR}/usr/share/applications/wiredesk.desktop"
install -m 0644 "${ROOT_DIR}/packaging/deb/wiredesk-autostart.desktop" "${STAGE_DIR}/etc/xdg/autostart/wiredesk.desktop"

# Scalable SVG icons
install -m 0644 "${ROOT_DIR}/assets/icons/wiredesk.svg" "${STAGE_DIR}/usr/share/icons/hicolor/scalable/apps/wiredesk.svg"
for name in wiredesk-tray wiredesk-tray-connected wiredesk-tray-paused; do
    install -m 0644 "${ROOT_DIR}/assets/icons/${name}.svg" \
        "${STAGE_DIR}/usr/share/icons/hicolor/scalable/status/${name}.svg"
done

# Pre-rendered PNG icons
ICON_SRC="${ROOT_DIR}/server/wiredesk_server/icons"
for size in 48 128 256; do
    install -d "${STAGE_DIR}/usr/share/icons/hicolor/${size}x${size}/apps"
    install -m 0644 "${ICON_SRC}/wiredesk-${size}.png" \
        "${STAGE_DIR}/usr/share/icons/hicolor/${size}x${size}/apps/wiredesk.png"
done

for size in 22 32 48; do
    install -d "${STAGE_DIR}/usr/share/icons/hicolor/${size}x${size}/status"
    for name in wiredesk-tray wiredesk-tray-connected wiredesk-tray-paused; do
        install -m 0644 "${ICON_SRC}/${name}-${size}.png" \
            "${STAGE_DIR}/usr/share/icons/hicolor/${size}x${size}/status/${name}.png"
    done
done

# Maintainer scripts and udev rule
install -m 0644 "${ROOT_DIR}/packaging/deb/99-wiredesk-uinput.rules" "${STAGE_DIR}/lib/udev/rules.d/99-wiredesk-uinput.rules"
install -m 0755 "${ROOT_DIR}/packaging/deb/postinst" "${STAGE_DIR}/DEBIAN/postinst"
install -m 0755 "${ROOT_DIR}/packaging/deb/postrm" "${STAGE_DIR}/DEBIAN/postrm"

# Compute installed size (KiB)
INSTALLED_SIZE="$(du -sk "${STAGE_DIR}" | awk '{print $1}')"

cat > "${STAGE_DIR}/DEBIAN/control" <<EOF
Package: ${PKG_NAME}
Version: ${VERSION}
Section: net
Priority: optional
Architecture: ${ARCH}
Installed-Size: ${INSTALLED_SIZE}
Depends: python3 (>= 3.10), python3-dbus, python3-gi, python3-pil, gir1.2-gtk-3.0, gir1.2-gstreamer-1.0, gstreamer1.0-pipewire, gstreamer1.0-plugins-base, gstreamer1.0-plugins-good, libxkbcommon0, xdg-desktop-portal
Maintainer: WireDesk <wiredesk@localhost>
Description: Lightweight Wayland/COSMIC remote desktop server with tray icon
 WireDesk provides a simple, fast, zero-pip-dependency remote desktop server
 designed for use over a WireGuard VPN on Debian and Pop!_OS Wayland desktops.
 Automatically starts in the status bar at login via StatusNotifierItem.
EOF

mkdir -p "${DIST_DIR}"
dpkg-deb --root-owner-group --build "${STAGE_DIR}" "${OUT_DEB}"
ls -lh "${OUT_DEB}"
