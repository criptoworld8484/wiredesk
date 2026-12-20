"""Unit tests for WireDesk system tray helpers and client-count callbacks."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from wiredesk_server.config import ServerConfig
from wiredesk_server.mock_backend import MockBackend
from wiredesk_server.server import WireDeskServer
from wiredesk_server.tray import (
    ICON_CONNECTED,
    ICON_PAUSED,
    ICON_READY,
    ICONS_DIR,
    MENU_ID_COPY_TOKEN,
    MENU_ID_TOGGLE_SERVER,
    TrayState,
    acquire_instance_lock,
    build_dbusmenu_node,
    build_menu_items,
    build_sni_properties,
    png_to_sni_pixmap,
)
from wiredesk_server.ws import OPCODE_TEXT

from test_ws import _client_frame, _client_handshake, _read_server_frame


class TrayHelpersTest(unittest.TestCase):
    def test_png_to_sni_pixmap_converts_rgba_to_argb_network_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            png_path = Path(tmp) / "pixel.png"
            img = Image.new("RGBA", (2, 1), (0x11, 0x22, 0x33, 0xFF))
            img.putpixel((1, 0), (0xAA, 0xBB, 0xCC, 0x80))
            img.save(png_path, format="PNG")

            w, h, argb = png_to_sni_pixmap(png_path)
            self.assertEqual((w, h), (2, 1))
            self.assertEqual(argb, bytes([0xFF, 0x11, 0x22, 0x33, 0x80, 0xAA, 0xBB, 0xCC]))

    def test_png_to_sni_pixmap_loads_bundled_tray_icon(self) -> None:
        icon_path = ICONS_DIR / "wiredesk-tray-48.png"
        self.assertTrue(icon_path.exists())
        w, h, argb = png_to_sni_pixmap(icon_path)
        self.assertEqual((w, h), (48, 48))
        self.assertEqual(len(argb), 48 * 48 * 4)

    def test_build_menu_items_reflects_state(self) -> None:
        stopped = TrayState(running=False, client_count=0, port=5909, ips=["wg0: 10.0.0.2"])
        self.assertEqual(stopped.icon_name, ICON_PAUSED)
        items = build_menu_items(stopped)
        toggle = next(i for i in items if i.item_id == MENU_ID_TOGGLE_SERVER)
        self.assertEqual(toggle.label, "Start Server")
        self.assertEqual(items[0].label, "WireDesk · Stopped")
        self.assertEqual(items[1].label, "Port 5909 · 10.0.0.2")

        running_idle = TrayState(running=True, client_count=0, port=5909, ips=[])
        self.assertEqual(running_idle.icon_name, ICON_READY)
        items = build_menu_items(running_idle)
        toggle = next(i for i in items if i.item_id == MENU_ID_TOGGLE_SERVER)
        self.assertEqual(toggle.label, "Stop Server")
        self.assertEqual(items[0].label, "WireDesk · Running (0 clients)")
        self.assertEqual(items[1].label, "Port 5909")

        connected = TrayState(running=True, client_count=2, port=5909, ips=["wg0: 10.0.0.2"])
        self.assertEqual(connected.icon_name, ICON_CONNECTED)
        self.assertEqual(connected.status_label, "WireDesk · Connected (2 clients)")

    def test_acquire_instance_lock_prevents_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "wiredesk.lock"
            first = acquire_instance_lock(lock_path)
            self.assertIsNotNone(first)
            second = acquire_instance_lock(lock_path)
            self.assertIsNone(second)
            assert first is not None
            first.close()
            third = acquire_instance_lock(lock_path)
            self.assertIsNotNone(third)
            assert third is not None
            third.close()

    def test_dbusmenu_node_marshals_over_wire(self) -> None:
        import dbus
        import dbus.lowlevel

        state = TrayState(running=True, client_count=0, port=5909, ips=["wg0: 10.0.0.2"])
        root = build_dbusmenu_node(state, parent_id=0)
        msg = dbus.lowlevel.SignalMessage("/MenuBar", "com.canonical.dbusmenu", "TestLayout")
        msg.append(dbus.UInt32(1), root, signature="u(ia{sv}av)")
        revision, node = msg.get_args_list()
        self.assertEqual(int(revision), 1)
        self.assertEqual(int(node[0]), 0)
        self.assertEqual(str(node[1]["children-display"]), "submenu")
        labels = [str(child[1]["label"]) for child in node[2] if "label" in child[1]]
        self.assertIn("Copy Auth Token", labels)
        self.assertIn("Stop Server", labels)
        self.assertIn("Quit", labels)

        # Single child node lookup
        item_node = build_dbusmenu_node(state, parent_id=MENU_ID_COPY_TOKEN)
        msg2 = dbus.lowlevel.SignalMessage("/MenuBar", "com.canonical.dbusmenu", "TestItem")
        msg2.append(dbus.UInt32(1), item_node, signature="u(ia{sv}av)")
        _, unpacked_item = msg2.get_args_list()
        self.assertEqual(int(unpacked_item[0]), MENU_ID_COPY_TOKEN)
        self.assertEqual(str(unpacked_item[1]["label"]), "Copy Auth Token")

    def test_sni_properties_marshal_over_wire(self) -> None:
        import dbus
        import dbus.lowlevel

        state = TrayState(running=True, client_count=1, port=5909, ips=["wg0: 10.0.0.2"])
        pix = [png_to_sni_pixmap(ICONS_DIR / "wiredesk-tray-connected-22.png")]
        props = dbus.Dictionary(build_sni_properties(state, pix), signature="sv")
        msg = dbus.lowlevel.SignalMessage("/StatusNotifierItem", "org.kde.StatusNotifierItem", "TestProps")
        msg.append(props, signature="a{sv}")
        (unpacked,) = msg.get_args_list()
        self.assertEqual(str(unpacked["Id"]), "wiredesk")
        self.assertEqual(str(unpacked["Menu"]), "/MenuBar")
        self.assertTrue(bool(unpacked["ItemIsMenu"]))
        self.assertEqual(len(unpacked["IconPixmap"]), 1)
        self.assertEqual(str(unpacked["ToolTip"][2]), "WireDesk")


class ServerClientsCallbackTest(unittest.IsolatedAsyncioTestCase):
    async def test_on_clients_changed_fires_on_auth_and_disconnect(self) -> None:
        counts: list[int] = []
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ServerConfig(
                host="127.0.0.1",
                port=0,
                token="tray-test-token",
                fps=10,
                quality=60,
                max_width=640,
                config_dir=Path(tmp),
            )
            server = WireDeskServer(cfg, MockBackend(cfg), on_clients_changed=counts.append)
            await server.start()
            serve_task = asyncio.create_task(server.serve_forever())
            try:
                reader, writer, _ = await _client_handshake(server.bound_port)
                writer.write(
                    _client_frame(
                        OPCODE_TEXT,
                        json.dumps({"type": "auth", "token": cfg.token}).encode(),
                    )
                )
                await writer.drain()
                op, payload = await _read_server_frame(reader)
                self.assertEqual(op, OPCODE_TEXT)
                self.assertEqual(json.loads(payload.decode())["type"], "auth_ok")
                writer.close()
                await writer.wait_closed()
                await asyncio.sleep(0.05)
            finally:
                serve_task.cancel()
                try:
                    await serve_task
                except asyncio.CancelledError:
                    pass
                await server.stop()

        self.assertEqual(counts, [1, 0])


if __name__ == "__main__":
    unittest.main()
