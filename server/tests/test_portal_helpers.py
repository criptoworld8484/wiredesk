"""Tests for PortalBackend helpers and config persistence."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path

from wiredesk_server.config import load_or_create_config
from wiredesk_server.portal import (
    PortalBackend,
    compute_scaled_size,
    sanitize_sender_name,
)


class PortalHelpersTest(unittest.TestCase):
    def test_sanitize_sender_name(self) -> None:
        self.assertEqual(sanitize_sender_name(":1.42"), "1_42")
        self.assertEqual(sanitize_sender_name(":1.1234"), "1_1234")

    def test_compute_scaled_size(self) -> None:
        self.assertEqual(compute_scaled_size(1920, 1080, 1280), (1280, 720))
        self.assertEqual(compute_scaled_size(1280, 720, 1920), (1280, 720))
        self.assertEqual(compute_scaled_size(0, 0, 1280), (0, 0))
        w, h = compute_scaled_size(2560, 1440, 1001)
        self.assertEqual(w % 2, 0)
        self.assertEqual(h % 2, 0)

    def test_config_and_restore_token_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_or_create_config(Path(tmp))
            self.assertTrue(len(cfg.token) >= 12)
            mode = stat.S_IMODE(os.stat(cfg.config_path).st_mode)
            self.assertEqual(mode, 0o600)

            self.assertIsNone(cfg.load_restore_token())
            cfg.save_restore_token("abc-restore-123")
            self.assertEqual(cfg.load_restore_token(), "abc-restore-123")
            rt_mode = stat.S_IMODE(os.stat(cfg.restore_token_path).st_mode)
            self.assertEqual(rt_mode, 0o600)

            cfg.clear_restore_token()
            self.assertIsNone(cfg.load_restore_token())

            reloaded = load_or_create_config(Path(tmp))
            self.assertEqual(reloaded.token, cfg.token)

            reset = load_or_create_config(Path(tmp), reset_token=True)
            self.assertNotEqual(reset.token, cfg.token)

    def test_portal_deps_import_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_or_create_config(Path(tmp))
            backend = PortalBackend(cfg)
            backend._import_deps()
            self.assertIsNotNone(backend._gst)
            self.assertIsNotNone(backend._dbus)
            self.assertIsNotNone(backend._glib)


if __name__ == "__main__":
    unittest.main()
