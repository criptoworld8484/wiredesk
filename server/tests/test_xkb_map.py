"""Unit tests for XKB keysym to evdev keystroke mapping."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from wiredesk_server.xkb_map import (
    KEY_LEFTSHIFT,
    KEY_RIGHTALT,
    KEY_SPACE,
    KeyStroke,
    XkbConfig,
    XkbKeymap,
    detect_xkb_config,
)


class DetectXkbConfigTest(unittest.TestCase):
    def test_override_layout_and_variant(self) -> None:
        cfg = detect_xkb_config("es:winkeys")
        self.assertEqual(cfg, XkbConfig(layout="es", variant="winkeys"))

        cfg2 = detect_xkb_config("us")
        self.assertEqual(cfg2, XkbConfig(layout="us", variant=""))

    def test_parse_cosmic_ron_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cosmic = Path(tmp) / "xkb_config"
            cosmic.write_text(
                '(\n    rules: "",\n    model: "pc105",\n    layout: "es,us",\n'
                '    variant: "winkeys,",\n    options: Some("compose:ralt"),\n)\n',
                encoding="utf-8",
            )
            cfg = detect_xkb_config(cosmic_path=cosmic, keyboard_path=Path(tmp) / "missing")
            self.assertEqual(
                cfg,
                XkbConfig(layout="es", variant="winkeys", model="pc105", options="compose:ralt"),
            )

    def test_parse_debian_keyboard_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kbd = Path(tmp) / "keyboard"
            kbd.write_text(
                '# comment\nXKBLAYOUT="es,gb"\nXKBVARIANT="winkeys,"\nXKBMODEL="pc105"\nXKBOPTIONS=""\n',
                encoding="utf-8",
            )
            cfg = detect_xkb_config(cosmic_path=Path(tmp) / "missing", keyboard_path=kbd)
            self.assertEqual(cfg, XkbConfig(layout="es", variant="winkeys", model="pc105", options=""))

    def test_fallback_to_env_then_us(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing"
            with mock.patch.dict(os.environ, {"XKB_DEFAULT_LAYOUT": "fr", "XKB_DEFAULT_VARIANT": "oss"}, clear=False):
                cfg = detect_xkb_config(cosmic_path=missing, keyboard_path=missing)
                self.assertEqual(cfg, XkbConfig(layout="fr", variant="oss"))

            with mock.patch.dict(os.environ, {"XKB_DEFAULT_LAYOUT": "", "XKB_DEFAULT_VARIANT": ""}, clear=False):
                cfg = detect_xkb_config(cosmic_path=missing, keyboard_path=missing)
                self.assertEqual(cfg, XkbConfig(layout="us"))


class XkbKeymapTest(unittest.TestCase):
    def test_es_winkeys_mapping(self) -> None:
        km = XkbKeymap(XkbConfig(layout="es", variant="winkeys"))
        self.assertEqual(km.lookup(ord("a")), (KeyStroke(30, ()),))
        self.assertEqual(km.lookup(ord("A")), (KeyStroke(30, (KEY_LEFTSHIFT,)),))
        self.assertEqual(km.lookup(ord("@")), (KeyStroke(3, (KEY_RIGHTALT,)),))
        self.assertEqual(km.lookup(ord("#")), (KeyStroke(4, (KEY_RIGHTALT,)),))
        self.assertEqual(km.lookup(ord("-")), (KeyStroke(53, ()),))
        self.assertEqual(km.lookup(ord("_")), (KeyStroke(53, (KEY_LEFTSHIFT,)),))
        self.assertEqual(km.lookup(ord("ñ")), (KeyStroke(39, ()),))
        self.assertEqual(km.lookup(ord("Ñ")), (KeyStroke(39, (KEY_LEFTSHIFT,)),))
        # Must pick KEY_102ND (86), not Shift+AltGr+Z
        self.assertEqual(km.lookup(ord("<")), (KeyStroke(86, ()),))
        self.assertEqual(km.lookup(ord(">")), (KeyStroke(86, (KEY_LEFTSHIFT,)),))
        # Must pick keycode 13, not Shift+AltGr+1/2
        self.assertEqual(km.lookup(ord("¡")), (KeyStroke(13, ()),))
        self.assertEqual(km.lookup(ord("¿")), (KeyStroke(13, (KEY_LEFTSHIFT,)),))
        # Special & modifier keys
        self.assertEqual(km.lookup(0xFF0D), (KeyStroke(28, ()),))
        self.assertEqual(km.lookup(0xFF08), (KeyStroke(14, ()),))
        self.assertEqual(km.lookup(0xFFE3), (KeyStroke(29, ()),))
        self.assertTrue(km.is_modifier_keysym(0xFFE3))
        self.assertFalse(km.is_modifier_keysym(ord("a")))

    def test_es_winkeys_dead_key_compositions(self) -> None:
        km = XkbKeymap(XkbConfig(layout="es", variant="winkeys"))
        aacute = km.lookup(ord("á"))
        self.assertIsNotNone(aacute)
        assert aacute is not None
        self.assertEqual(len(aacute), 2)
        self.assertEqual(aacute[0], KeyStroke(40, ()))  # dead_acute
        self.assertEqual(aacute[1], KeyStroke(30, ()))  # a

        caret = km.lookup(ord("^"))
        self.assertIsNotNone(caret)
        assert caret is not None
        self.assertEqual(len(caret), 2)
        self.assertEqual(caret[0], KeyStroke(26, (KEY_LEFTSHIFT,)))  # dead_circumflex
        self.assertEqual(caret[1], KeyStroke(KEY_SPACE, ()))

    def test_us_layout_mapping(self) -> None:
        km = XkbKeymap(XkbConfig(layout="us"))
        self.assertEqual(km.lookup(ord("@")), (KeyStroke(3, (KEY_LEFTSHIFT,)),))
        self.assertEqual(km.lookup(ord("/")), (KeyStroke(53, ()),))
        self.assertEqual(km.lookup(ord("?")), (KeyStroke(53, (KEY_LEFTSHIFT,)),))

    def test_us_fallback_without_libxkbcommon(self) -> None:
        km = XkbKeymap(XkbConfig(layout="us"), use_libxkbcommon=False)
        self.assertEqual(km.lookup(ord("a")), (KeyStroke(30, ()),))
        self.assertEqual(km.lookup(ord("A")), (KeyStroke(30, (KEY_LEFTSHIFT,)),))
        self.assertEqual(km.lookup(ord("@")), (KeyStroke(3, (KEY_LEFTSHIFT,)),))


if __name__ == "__main__":
    unittest.main()
