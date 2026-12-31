"""Tests for PortalBackend helpers and config persistence."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path

from wiredesk_server.config import load_or_create_config
from wiredesk_server.portal import (
    CURSOR_MODE_EMBEDDED,
    DEVICE_KEYBOARD,
    DEVICE_POINTER,
    PERSIST_MODE_PERSISTENT,
    PortalBackend,
    SOURCE_MONITOR,
    build_pipeline_description,
    build_select_devices_options,
    build_select_sources_options,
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

    def test_select_sources_omits_persistence(self) -> None:
        opts = build_select_sources_options("src_abc")
        self.assertEqual(opts["handle_token"], "src_abc")
        self.assertEqual(opts["types"], SOURCE_MONITOR)
        self.assertIs(opts["multiple"], False)
        self.assertEqual(opts["cursor_mode"], CURSOR_MODE_EMBEDDED)
        self.assertNotIn("persist_mode", opts)
        self.assertNotIn("restore_token", opts)

    def test_select_devices_persistence_flag(self) -> None:
        no_persist = build_select_devices_options("dev_1", persist=False, restore_token="tok")
        self.assertEqual(no_persist["types"], DEVICE_KEYBOARD | DEVICE_POINTER)
        self.assertNotIn("persist_mode", no_persist)
        self.assertNotIn("restore_token", no_persist)

        with_persist = build_select_devices_options("dev_2", persist=True, restore_token="tok")
        self.assertEqual(with_persist["persist_mode"], PERSIST_MODE_PERSISTENT)
        self.assertEqual(with_persist["restore_token"], "tok")

        persist_no_tok = build_select_devices_options("dev_3", persist=True, restore_token=None)
        self.assertEqual(persist_no_tok["persist_mode"], PERSIST_MODE_PERSISTENT)
        self.assertNotIn("restore_token", persist_no_tok)

    def test_portal_deps_import_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_or_create_config(Path(tmp))
            backend = PortalBackend(cfg)
            backend._import_deps()
            self.assertIsNotNone(backend._gst)
            self.assertIsNotNone(backend._dbus)
            self.assertIsNotNone(backend._glib)

    def test_build_pipeline_description_includes_valve_and_leaky_queue(self) -> None:
        desc = build_pipeline_description(pw_fd=7, node_id=42, fps=20, quality=70, initial_drop=True)
        self.assertIn("pipewiresrc fd=7 path=42 do-timestamp=true keepalive-time=100", desc)
        self.assertIn("valve name=capture_valve drop=true", desc)
        self.assertNotIn("videorate", desc)
        self.assertIn("queue max-size-buffers=1 max-size-time=0 max-size-bytes=0 leaky=downstream", desc)
        self.assertIn("jpegenc name=enc quality=70", desc)

        active_desc = build_pipeline_description(pw_fd=7, node_id=42, fps=30, quality=80, initial_drop=False)
        self.assertIn("valve name=capture_valve drop=false", active_desc)

    def test_rate_probe_limits_fps_and_resets_on_activation(self) -> None:
        class _FakePadProbeReturn:
            DROP = 0
            OK = 1

        class _FakeGst:
            PadProbeReturn = _FakePadProbeReturn

        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_or_create_config(Path(tmp))
            backend = PortalBackend(cfg, use_external_glib_loop=True)
            backend._gst = _FakeGst
            backend.fps = 20  # 50ms interval
            backend._last_capture_ts = 0.0

            self.assertEqual(backend._on_rate_probe(None, None), _FakePadProbeReturn.OK)
            # Immediate second frame must be dropped before videoconvert/jpegenc
            self.assertEqual(backend._on_rate_probe(None, None), _FakePadProbeReturn.DROP)
            # Reactivating stream resets timestamp so the first frame after reconnect passes immediately
            backend.set_streaming_active(True)
            self.assertEqual(backend._last_capture_ts, 0.0)
            self.assertEqual(backend._on_rate_probe(None, None), _FakePadProbeReturn.OK)

    def test_external_glib_loop_skips_thread_and_valve_toggles(self) -> None:
        class _FakeValve:
            def __init__(self) -> None:
                self.props: dict[str, object] = {}

            def set_property(self, name: str, value: object) -> None:
                self.props[name] = value

        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_or_create_config(Path(tmp))
            backend = PortalBackend(cfg, use_external_glib_loop=True)
            backend._start_glib_loop()
            self.assertIsNone(backend._loop_thread)
            self.assertIsNone(backend._loop)

            fake_valve = _FakeValve()
            backend._valve = fake_valve
            backend.set_streaming_active(True)
            self.assertIs(fake_valve.props["drop"], False)
            backend.set_streaming_active(False)
            self.assertIs(fake_valve.props["drop"], True)

    def test_config_persists_input_backend_and_xkb_layout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_or_create_config(Path(tmp))
            self.assertEqual(cfg.input_backend, "auto")
            self.assertEqual(cfg.xkb_layout, "")
            cfg.input_backend = "uinput"
            cfg.xkb_layout = "es:winkeys"
            cfg.save()
            reloaded = load_or_create_config(Path(tmp))
            self.assertEqual(reloaded.input_backend, "uinput")
            self.assertEqual(reloaded.xkb_layout, "es:winkeys")

    def test_start_pipeline_resyncs_valve_if_client_connects_mid_setup(self) -> None:
        class _FakeEl:
            def __init__(self) -> None:
                self.props: dict[str, object] = {}

            def set_property(self, name: str, value: object) -> None:
                self.props[name] = value

            def connect(self, _sig: str, _cb: object) -> None:
                pass

        class _FakeBus:
            def add_signal_watch(self) -> None:
                pass

            def connect(self, _sig: str, _cb: object) -> None:
                pass

        class _FakePipeline:
            def __init__(self, backend_ref: PortalBackend) -> None:
                self.valve = _FakeEl()
                self._backend_ref = backend_ref

            def get_by_name(self, name: str) -> _FakeEl:
                if name == "capture_valve":
                    # Simulate client authenticating while Gst.parse_launch is still building pipeline
                    self._backend_ref.set_streaming_active(True)
                    return self.valve
                return _FakeEl()

            def get_bus(self) -> _FakeBus:
                return _FakeBus()

            def set_state(self, _state: object) -> int:
                return 1

        class _FakeGst:
            class State:
                PLAYING = 4
                NULL = 1

            class StateChangeReturn:
                FAILURE = 0

            def __init__(self, backend_ref: PortalBackend) -> None:
                self._backend_ref = backend_ref
                self.last_pipeline: _FakePipeline | None = None

            def parse_launch(self, _desc: str) -> _FakePipeline:
                self.last_pipeline = _FakePipeline(self._backend_ref)
                return self.last_pipeline

        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_or_create_config(Path(tmp))
            backend = PortalBackend(cfg, use_external_glib_loop=True)
            fake_gst = _FakeGst(backend)
            backend._gst = fake_gst
            backend._start_pipeline(pw_fd=9, node_id=1)
            assert fake_gst.last_pipeline is not None
            self.assertIs(fake_gst.last_pipeline.valve.props["drop"], False)

    def test_open_capture_session_aborts_cleanly_when_stopped(self) -> None:
        closed_sessions: list[bool] = []
        pipeline_started: list[bool] = []

        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_or_create_config(Path(tmp))
            backend = PortalBackend(cfg, use_external_glib_loop=True)

            def _fake_establish(use_restore_token: bool) -> tuple[int, int, int]:
                backend._stopped.set()
                return (42, 1280, 720)

            backend._establish_portal_session = _fake_establish  # type: ignore[method-assign]
            backend._close_portal_session = lambda: closed_sessions.append(True)  # type: ignore[method-assign]
            backend._start_pipeline = lambda *_a, **_kw: pipeline_started.append(True)  # type: ignore[method-assign]

            result = backend._open_capture_session()
            self.assertEqual(result, (0, 0))
            self.assertEqual(closed_sessions, [True])
            self.assertEqual(pipeline_started, [])


if __name__ == "__main__":
    unittest.main()
