"""XDG Desktop Portal + PipeWire + GStreamer backend with optional /dev/uinput input."""

from __future__ import annotations

import logging
import os
import secrets
import threading
import time
from typing import Any

from .backend import DesktopBackend, FrameCallback
from .config import ServerConfig
from .input_queue import InputDispatcher
from .uinput_driver import UInputDriver
from .xkb_map import XkbKeymap, detect_xkb_config

LOG = logging.getLogger("wiredesk.portal")

PORTAL_BUS_NAME = "org.freedesktop.portal.Desktop"
PORTAL_OBJ_PATH = "/org/freedesktop/portal/desktop"
REQUEST_IFACE = "org.freedesktop.portal.Request"
SESSION_IFACE = "org.freedesktop.portal.Session"
SCREENCAST_IFACE = "org.freedesktop.portal.ScreenCast"
REMOTEDESKTOP_IFACE = "org.freedesktop.portal.RemoteDesktop"

# Portal bitmasks / enums
DEVICE_KEYBOARD = 1
DEVICE_POINTER = 2
SOURCE_MONITOR = 1
CURSOR_MODE_EMBEDDED = 2
PERSIST_MODE_PERSISTENT = 2

RECOVERY_BACKOFF_SECONDS = (1.0, 2.0, 4.0, 8.0, 15.0)
RD_WARN_INTERVAL_SECONDS = 5.0


def sanitize_sender_name(unique_name: str) -> str:
    """Convert a D-Bus unique bus name like ':1.42' into portal path segment '1_42'."""
    return unique_name.lstrip(":").replace(".", "_")


def compute_scaled_size(src_w: int, src_h: int, max_width: int) -> tuple[int, int]:
    """Compute even aspect-preserving target dimensions bounded by max_width."""
    if src_w <= 0 or src_h <= 0:
        return (0, 0)
    if max_width <= 0 or src_w <= max_width:
        return (src_w, src_h)
    scale = max_width / float(src_w)
    out_w = max(2, int(round(src_w * scale)) & ~1)
    out_h = max(2, int(round(src_h * scale)) & ~1)
    return (out_w, out_h)


def build_select_devices_options(
    handle_token: str,
    *,
    persist: bool = True,
    restore_token: str | None = None,
) -> dict[str, Any]:
    """Build plain options dict for RemoteDesktop.SelectDevices."""
    opts: dict[str, Any] = {
        "handle_token": handle_token,
        "types": DEVICE_KEYBOARD | DEVICE_POINTER,
    }
    if persist:
        opts["persist_mode"] = PERSIST_MODE_PERSISTENT
        if restore_token:
            opts["restore_token"] = restore_token
    return opts


def build_select_sources_options(handle_token: str) -> dict[str, Any]:
    """Build plain options dict for ScreenCast.SelectSources on a RemoteDesktop session.

    NOTE: xdg-desktop-portal forbids persist_mode/restore_token on ScreenCast.SelectSources
    when the session is a RemoteDesktop session (raises InvalidArgument: "Remote desktop
    sessions cannot persist"). Persistence is configured only on RemoteDesktop.SelectDevices.
    """
    return {
        "handle_token": handle_token,
        "types": SOURCE_MONITOR,
        "multiple": False,
        "cursor_mode": CURSOR_MODE_EMBEDDED,
    }


def build_pipeline_description(
    pw_fd: int,
    node_id: int,
    fps: int,
    quality: int,
    initial_drop: bool = True,
) -> str:
    """Build a low-latency GStreamer pipeline with idle valve and pre-encode rate limiting."""
    drop_str = "true" if initial_drop else "false"
    target_fps = max(1, int(fps))
    target_quality = int(quality)
    return (
        f"pipewiresrc fd={pw_fd} path={node_id} do-timestamp=true keepalive-time=300 ! "
        f"valve name=capture_valve drop={drop_str} ! "
        f"videorate name=rate drop-only=true max-rate={target_fps} ! "
        "queue max-size-buffers=1 leaky=downstream ! "
        "videoconvert ! "
        "videoscale add-borders=false ! "
        "capsfilter name=scale_caps ! "
        f"jpegenc name=enc quality={target_quality} ! "
        "appsink name=sink emit-signals=true max-buffers=1 drop=true sync=false"
    )


class PortalError(RuntimeError):
    """Raised when the XDG Desktop Portal rejects or fails a session step."""


class PortalBackend(DesktopBackend):
    """Wayland remote desktop backend using xdg-desktop-portal, PipeWire, and optional uinput."""

    def __init__(self, config: ServerConfig, *, use_external_glib_loop: bool = False) -> None:
        self.config = config
        self.fps = config.fps
        self.quality = config.quality
        self.max_width = config.max_width
        self._use_external_glib_loop = use_external_glib_loop

        self._on_frame: FrameCallback | None = None
        self._last_frame_ts = 0.0
        self._src_width = 0
        self._src_height = 0
        self._logical_width = 0
        self._logical_height = 0
        self._node_id = 0
        self._pw_fd: int | None = None

        self._dbus: Any = None
        self._glib: Any = None
        self._gst: Any = None
        self._bus: Any = None
        self._portal: Any = None
        self._rd_iface: Any = None
        self._sc_iface: Any = None
        self._session_path: str | None = None
        self._session_closed_match: Any = None
        self._loop: Any = None
        self._loop_thread: threading.Thread | None = None
        self._pipeline: Any = None
        self._pipeline_bus: Any = None
        self._valve: Any = None
        self._videorate: Any = None
        self._encoder: Any = None
        self._scale_caps: Any = None
        self._current_caps_size: tuple[int, int] | None = None
        self._streaming_active = False

        self._uinput: UInputDriver | None = None
        self._input_dispatcher: InputDispatcher | None = None
        self._active_input_backend = "portal"
        self._last_rd_warn_ts = 0.0

        self._state_lock = threading.Lock()
        self._recovery_lock = threading.Lock()
        self._recovering = False
        self._recovery_thread: threading.Thread | None = None
        self._stopped = threading.Event()

    def _import_deps(self) -> None:
        import dbus
        from dbus.mainloop.glib import DBusGMainLoop, threads_init
        import gi

        gi.require_version("Gst", "1.0")
        from gi.repository import GLib, Gst

        threads_init()
        if not self._use_external_glib_loop:
            DBusGMainLoop(set_as_default=True)
        Gst.init(None)

        self._dbus = dbus
        self._glib = GLib
        self._gst = Gst

    def _make_handle_token(self, prefix: str = "wd") -> str:
        return f"{prefix}_{secrets.token_hex(6)}"

    def _request_path(self, handle_token: str) -> str:
        sender = sanitize_sender_name(self._bus.get_unique_name())
        return f"/org/freedesktop/portal/desktop/request/{sender}/{handle_token}"

    def _portal_call(self, invoke: Any, handle_token: str, timeout: float = 120.0) -> dict[str, Any]:
        """Subscribe to Request.Response before invoking the portal method to avoid races."""
        req_path = self._request_path(handle_token)
        done = threading.Event()
        outcome: dict[str, Any] = {}

        def _on_response(response_code: int, results: dict[str, Any]) -> None:
            outcome["code"] = int(response_code)
            outcome["results"] = results
            done.set()

        match = self._bus.add_signal_receiver(
            _on_response,
            signal_name="Response",
            dbus_interface=REQUEST_IFACE,
            bus_name=PORTAL_BUS_NAME,
            path=req_path,
        )
        try:
            invoke()
            if not done.wait(timeout=timeout):
                raise PortalError(f"Timed out waiting for portal response ({handle_token})")
        finally:
            try:
                match.remove()
            except Exception:
                pass

        code = outcome.get("code", 2)
        if code != 0:
            raise PortalError(f"Portal request cancelled or failed (code={code}, token={handle_token})")
        return outcome.get("results", {})

    def _start_glib_loop(self) -> None:
        if self._use_external_glib_loop:
            return
        self._loop = self._glib.MainLoop()
        ready = threading.Event()

        def _run() -> None:
            self._glib.idle_add(ready.set)
            self._loop.run()

        self._loop_thread = threading.Thread(target=_run, name="wiredesk-glib", daemon=True)
        self._loop_thread.start()
        ready.wait(timeout=5.0)

    def _to_dbus_dict(self, opts: dict[str, Any]) -> Any:
        dbus = self._dbus
        converted: dict[str, Any] = {}
        for key, value in opts.items():
            if isinstance(value, bool):
                converted[key] = dbus.Boolean(value)
            elif isinstance(value, int):
                converted[key] = dbus.UInt32(value)
            elif isinstance(value, str):
                converted[key] = dbus.String(value)
            else:
                converted[key] = value
        return dbus.Dictionary(converted, signature="sv")

    def _get_portal_version(self, iface_name: str) -> int:
        try:
            props = self._dbus.Interface(self._portal, "org.freedesktop.DBus.Properties")
            return int(props.Get(iface_name, "version"))
        except Exception as exc:
            LOG.debug("Could not read %s version: %s", iface_name, exc)
            return 1

    def _setup_input_backend(self) -> None:
        mode = (getattr(self.config, "input_backend", "auto") or "auto").strip().lower()
        xkb_override = getattr(self.config, "xkb_layout", "") or ""
        if mode == "portal":
            self._active_input_backend = "portal"
            LOG.info("Input backend set to portal")
            return

        keymap = XkbKeymap(detect_xkb_config(xkb_override))
        driver = UInputDriver(keymap)
        try:
            driver.open()
            self._uinput = driver
            self._active_input_backend = "uinput"
            LOG.info(
                "Input backend active: /dev/uinput (layout=%s variant=%s)",
                keymap.config.layout,
                keymap.config.variant or "default",
            )
        except OSError as exc:
            driver.close()
            if mode == "uinput":
                raise PortalError(
                    f"Failed to open /dev/uinput ({exc}). Install the udev rule "
                    "99-wiredesk-uinput.rules and add your user to the 'input' group."
                ) from exc
            LOG.warning(
                "Cannot open /dev/uinput (%s); falling back to XDG portal input "
                "(lock-screen typing may not work). Install 99-wiredesk-uinput.rules "
                "or run with --input-backend portal to silence this warning.",
                exc,
            )
            self._active_input_backend = "portal"

    def _start_input_dispatcher(self) -> None:
        if self._input_dispatcher is not None:
            return
        dispatcher = InputDispatcher(
            on_rel=self._exec_rel,
            on_abs=self._exec_abs,
            on_button=self._exec_button,
            on_scroll=self._exec_scroll,
            on_key=self._exec_key,
        )
        dispatcher.start()
        self._input_dispatcher = dispatcher

    def _subscribe_session_closed(self) -> None:
        self._remove_session_closed()
        if self._bus is None or not self._session_path:
            return
        path = self._session_path

        def _on_closed(_details: Any = None) -> None:
            if self._stopped.is_set():
                return
            with self._state_lock:
                if self._session_path != path:
                    return
            LOG.warning("XDG portal session closed (%s); scheduling recovery", path)
            self._schedule_recovery("portal Session.Closed")

        try:
            self._session_closed_match = self._bus.add_signal_receiver(
                _on_closed,
                signal_name="Closed",
                dbus_interface=SESSION_IFACE,
                bus_name=PORTAL_BUS_NAME,
                path=path,
            )
        except Exception as exc:
            LOG.warning("Failed to subscribe to Session.Closed: %s", exc)

    def _remove_session_closed(self) -> None:
        match = self._session_closed_match
        self._session_closed_match = None
        if match is not None:
            try:
                match.remove()
            except Exception:
                pass

    def _establish_portal_session(self, use_restore_token: bool) -> tuple[int, int, int]:
        dbus = self._dbus
        # 1. CreateSession
        req_tok = self._make_handle_token("create")
        sess_tok = self._make_handle_token("sess")
        res = self._portal_call(
            lambda: self._rd_iface.CreateSession(
                self._to_dbus_dict(
                    {
                        "handle_token": req_tok,
                        "session_handle_token": sess_tok,
                    }
                )
            ),
            req_tok,
        )
        with self._state_lock:
            self._session_path = str(res["session_handle"])

        # 2. SelectDevices (keyboard + pointer; persist_mode only on RemoteDesktop v2+)
        rd_version = self._get_portal_version(REMOTEDESKTOP_IFACE)
        persist = rd_version >= 2
        saved_token = self.config.load_restore_token() if (persist and use_restore_token) else None
        if saved_token:
            LOG.info("Reusing saved XDG portal restore token")

        req_tok = self._make_handle_token("dev")
        dev_opts = build_select_devices_options(
            req_tok,
            persist=persist,
            restore_token=saved_token,
        )
        try:
            self._portal_call(
                lambda: self._rd_iface.SelectDevices(
                    dbus.ObjectPath(self._session_path),
                    self._to_dbus_dict(dev_opts),
                ),
                req_tok,
            )
        except Exception as exc:
            if not persist or "InvalidArgument" not in str(exc):
                raise
            LOG.warning("RemoteDesktop SelectDevices rejected persist_mode (%s); retrying without persistence", exc)
            req_tok = self._make_handle_token("dev")
            dev_opts = build_select_devices_options(req_tok, persist=False)
            self._portal_call(
                lambda: self._rd_iface.SelectDevices(
                    dbus.ObjectPath(self._session_path),
                    self._to_dbus_dict(dev_opts),
                ),
                req_tok,
            )

        # 3. SelectSources (monitor, embedded cursor; NO persist_mode on RemoteDesktop sessions)
        req_tok = self._make_handle_token("src")
        src_opts = build_select_sources_options(req_tok)
        self._portal_call(
            lambda: self._sc_iface.SelectSources(
                dbus.ObjectPath(self._session_path),
                self._to_dbus_dict(src_opts),
            ),
            req_tok,
        )

        # 4. Start (may show COSMIC permission dialog on first run)
        LOG.info("Starting RemoteDesktop portal session (accept the desktop prompt if shown)...")
        req_tok = self._make_handle_token("start")
        start_res = self._portal_call(
            lambda: self._rd_iface.Start(
                dbus.ObjectPath(self._session_path),
                dbus.String(""),
                self._to_dbus_dict({"handle_token": req_tok}),
            ),
            req_tok,
            timeout=180.0,
        )

        if "restore_token" in start_res:
            new_token = str(start_res["restore_token"])
            if new_token:
                self.config.save_restore_token(new_token)
                LOG.info("Saved portal restore token to %s", self.config.restore_token_path)

        streams = start_res.get("streams")
        if not streams:
            raise PortalError("Portal returned no screen cast streams")
        node_id, props = streams[0]
        width, height = 0, 0
        if "size" in props and len(props["size"]) == 2:
            width = int(props["size"][0])
            height = int(props["size"][1])
        return int(node_id), width, height

    def _close_portal_session(self) -> None:
        self._remove_session_closed()
        with self._state_lock:
            sess_path = self._session_path
            self._session_path = None
        if sess_path and self._bus is not None:
            try:
                sess_obj = self._bus.get_object(PORTAL_BUS_NAME, sess_path)
                sess_obj.Close(dbus_interface=SESSION_IFACE)
            except Exception as exc:
                LOG.debug("Ignoring portal session close error: %s", exc)

    def _close_pw_fd(self) -> None:
        with self._state_lock:
            fd = self._pw_fd
            self._pw_fd = None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def _teardown_capture(self) -> None:
        with self._state_lock:
            pipeline = self._pipeline
            pipeline_bus = self._pipeline_bus
            self._pipeline = None
            self._pipeline_bus = None
            self._valve = None
            self._videorate = None
            self._encoder = None
            self._scale_caps = None
            self._current_caps_size = None

        if pipeline_bus is not None:
            try:
                pipeline_bus.remove_signal_watch()
            except Exception:
                pass

        if pipeline is not None and self._gst is not None:
            try:
                pipeline.set_state(self._gst.State.NULL)
            except Exception as exc:
                LOG.debug("Ignoring pipeline shutdown error: %s", exc)

        self._close_pw_fd()
        self._close_portal_session()

    def _open_capture_session(self) -> tuple[int, int]:
        had_saved = bool(self.config.load_restore_token())
        try:
            node_id, w, h = self._establish_portal_session(use_restore_token=True)
        except PortalError as exc:
            if not had_saved or self._stopped.is_set():
                raise
            LOG.warning("Saved restore token failed (%s); clearing and retrying once", exc)
            self._close_portal_session()
            self.config.clear_restore_token()
            node_id, w, h = self._establish_portal_session(use_restore_token=False)

        if self._stopped.is_set():
            self._close_portal_session()
            return (0, 0)

        self._subscribe_session_closed()

        with self._state_lock:
            self._node_id = node_id
            self._logical_width = w
            self._logical_height = h
            self._src_width = 0
            self._src_height = 0
            sess_path = self._session_path

        if self._stopped.is_set() or sess_path is None:
            self._close_portal_session()
            return (0, 0)

        unix_fd = self._sc_iface.OpenPipeWireRemote(
            self._dbus.ObjectPath(sess_path),
            self._dbus.Dictionary({}, signature="sv"),
        )
        pw_fd = int(unix_fd.take())
        if self._stopped.is_set():
            try:
                os.close(pw_fd)
            except OSError:
                pass
            self._close_portal_session()
            return (0, 0)

        with self._state_lock:
            self._pw_fd = pw_fd
        LOG.info("Opened PipeWire stream node_id=%d size=%dx%d", node_id, w, h)

        self._start_pipeline(pw_fd, node_id, w, h)
        if self._stopped.is_set():
            self._teardown_capture()
            return (0, 0)
        return (w or self.max_width, h or 720)

    def _schedule_recovery(self, reason: str) -> None:
        if self._stopped.is_set():
            return
        with self._recovery_lock:
            if self._recovering or self._stopped.is_set():
                return
            self._recovering = True
            thread = threading.Thread(
                target=self._recovery_worker,
                args=(reason,),
                name="wiredesk-recovery",
                daemon=True,
            )
            self._recovery_thread = thread
            thread.start()

    def _recovery_worker(self, reason: str) -> None:
        try:
            LOG.warning("Starting capture recovery due to: %s", reason)
            self._teardown_capture()
            for attempt, delay in enumerate(RECOVERY_BACKOFF_SECONDS, start=1):
                if self._stopped.wait(delay):
                    return
                try:
                    self._open_capture_session()
                    if self._stopped.is_set():
                        self._teardown_capture()
                        return
                    LOG.info("Capture session recovered on attempt %d", attempt)
                    return
                except Exception as exc:
                    LOG.warning("Capture recovery attempt %d failed: %s", attempt, exc)
            LOG.error("Capture recovery exhausted after %d attempts", len(RECOVERY_BACKOFF_SECONDS))
        finally:
            with self._recovery_lock:
                self._recovering = False

    def start(self, on_frame: FrameCallback) -> tuple[int, int]:
        self._stopped.clear()
        self._on_frame = on_frame
        self._import_deps()
        self._start_glib_loop()

        self._bus = self._dbus.SessionBus(private=True)
        self._portal = self._bus.get_object(PORTAL_BUS_NAME, PORTAL_OBJ_PATH)
        self._rd_iface = self._dbus.Interface(self._portal, REMOTEDESKTOP_IFACE)
        self._sc_iface = self._dbus.Interface(self._portal, SCREENCAST_IFACE)

        self._setup_input_backend()
        self._start_input_dispatcher()

        try:
            return self._open_capture_session()
        except Exception:
            self.stop()
            raise

    def _start_pipeline(self, pw_fd: int, node_id: int, hint_w: int = 0, hint_h: int = 0) -> None:
        Gst = self._gst
        with self._state_lock:
            initial_drop = not self._streaming_active
        desc = build_pipeline_description(
            pw_fd=pw_fd,
            node_id=node_id,
            fps=self.fps,
            quality=self.quality,
            initial_drop=initial_drop,
        )
        pipeline = Gst.parse_launch(desc)
        valve = pipeline.get_by_name("capture_valve")
        videorate = pipeline.get_by_name("rate")
        encoder = pipeline.get_by_name("enc")
        scale_caps = pipeline.get_by_name("scale_caps")
        sink = pipeline.get_by_name("sink")
        sink.connect("new-sample", self._on_new_sample)

        if self._stopped.is_set():
            try:
                pipeline.set_state(Gst.State.NULL)
            except Exception:
                pass
            return

        with self._state_lock:
            self._pipeline = pipeline
            self._valve = valve
            self._videorate = videorate
            self._encoder = encoder
            self._scale_caps = scale_caps
            if valve is not None:
                try:
                    valve.set_property("drop", not self._streaming_active)
                except Exception as exc:
                    LOG.debug("Failed to sync initial capture valve state: %s", exc)

        if hint_w > 0 and hint_h > 0:
            self._src_width = hint_w
            self._src_height = hint_h
            self._apply_scale_caps(hint_w, hint_h)

        bus = pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._on_gst_message)
        with self._state_lock:
            self._pipeline_bus = bus

        if self._stopped.is_set():
            self._teardown_capture()
            return

        state_ret = pipeline.set_state(Gst.State.PLAYING)
        if state_ret == Gst.StateChangeReturn.FAILURE:
            raise PortalError("Failed to transition GStreamer pipeline to PLAYING")

    def _apply_scale_caps(self, src_w: int, src_h: int) -> None:
        if self._scale_caps is None or src_w <= 0 or src_h <= 0:
            return
        target = compute_scaled_size(src_w, src_h, self.max_width)
        if target == self._current_caps_size:
            return
        if target[0] == src_w and target[1] == src_h:
            self._scale_caps.set_property("caps", None)
        else:
            caps = self._gst.Caps.from_string(f"video/x-raw,width={target[0]},height={target[1]}")
            self._scale_caps.set_property("caps", caps)
        self._current_caps_size = target
        LOG.info("Capture scaling set to %dx%d (source %dx%d)", target[0], target[1], src_w, src_h)

    def _on_gst_message(self, _bus: Any, message: Any) -> None:
        Gst = self._gst
        if message.type == Gst.MessageType.ERROR:
            err, debug = message.parse_error()
            LOG.error("GStreamer error: %s (%s)", err, debug)
            self._schedule_recovery(f"GStreamer error: {err}")
        elif message.type == Gst.MessageType.EOS:
            LOG.warning("GStreamer stream reached EOS")
            self._schedule_recovery("GStreamer EOS")

    def _on_new_sample(self, sink: Any) -> Any:
        Gst = self._gst
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK

        now = time.monotonic()
        # Safety floor only; videorate max-rate handles primary FPS capping before JPEG encoding.
        min_interval = 0.5 / max(1, self.fps)
        if now - self._last_frame_ts < min_interval:
            return Gst.FlowReturn.OK

        caps = sample.get_caps()
        struct = caps.get_structure(0) if caps and caps.get_size() > 0 else None
        width = int(struct.get_value("width")) if struct and struct.has_field("width") else 0
        height = int(struct.get_value("height")) if struct and struct.has_field("height") else 0

        if self._src_width == 0 and width > 0 and height > 0:
            self._src_width = width
            self._src_height = height
            if self._logical_width == 0 or self._logical_height == 0:
                self._logical_width = width
                self._logical_height = height
            self._apply_scale_caps(self._src_width, self._src_height)

        buf = sample.get_buffer()
        ok, map_info = buf.map(Gst.MapFlags.READ)
        if not ok:
            return Gst.FlowReturn.OK
        try:
            jpeg_bytes = bytes(map_info.data)
        finally:
            buf.unmap(map_info)

        self._last_frame_ts = now
        cb = self._on_frame
        if cb is not None and jpeg_bytes:
            cb(width, height, jpeg_bytes)
        return Gst.FlowReturn.OK

    def set_streaming_active(self, active: bool) -> None:
        with self._state_lock:
            self._streaming_active = bool(active)
            valve = self._valve
            if valve is not None:
                try:
                    valve.set_property("drop", not self._streaming_active)
                except Exception as exc:
                    LOG.debug("Failed to toggle capture valve: %s", exc)

    def update_settings(
        self,
        fps: int | None = None,
        quality: int | None = None,
        max_width: int | None = None,
    ) -> None:
        with self._state_lock:
            videorate = self._videorate
            encoder = self._encoder
        if fps is not None:
            self.fps = max(1, int(fps))
            if videorate is not None:
                try:
                    videorate.set_property("max-rate", self.fps)
                except Exception as exc:
                    LOG.debug("Failed to update videorate max-rate: %s", exc)
        if quality is not None:
            self.quality = quality
            if encoder is not None:
                try:
                    encoder.set_property("quality", int(quality))
                except Exception as exc:
                    LOG.debug("Failed to update jpegenc quality: %s", exc)
        if max_width is not None:
            self.max_width = max_width
            if self._src_width > 0 and self._src_height > 0:
                self._apply_scale_caps(self._src_width, self._src_height)

    def _warn_rate_limited(self, message: str, *args: Any) -> None:
        now = time.monotonic()
        if now - self._last_rd_warn_ts >= RD_WARN_INTERVAL_SECONDS:
            self._last_rd_warn_ts = now
            LOG.warning(message, *args)

    def _safe_rd_call(self, fn: Any) -> None:
        with self._state_lock:
            rd_iface = self._rd_iface
            sess_path = self._session_path
        if rd_iface is None or sess_path is None or self._stopped.is_set():
            return
        try:
            fn(rd_iface, sess_path)
        except Exception as exc:
            self._warn_rate_limited("RemoteDesktop input call failed: %s", exc)

    def _portal_keyboard_keysym(self, keysym: int, pressed: bool) -> None:
        dbus = self._dbus
        self._safe_rd_call(
            lambda rd, sp: rd.NotifyKeyboardKeysym(
                dbus.ObjectPath(sp),
                dbus.Dictionary({}, signature="sv"),
                dbus.Int32(keysym),
                dbus.UInt32(1 if pressed else 0),
            )
        )

    def _exec_abs(self, nx: float, ny: float) -> None:
        uinput = self._uinput
        if uinput is not None and uinput.is_open:
            try:
                uinput.pointer_motion_abs(nx, ny)
                return
            except OSError as exc:
                self._warn_rate_limited("uinput pointer_motion_abs failed: %s", exc)
        if self._logical_width <= 0 or self._logical_height <= 0:
            return
        x = float(nx) * self._logical_width
        y = float(ny) * self._logical_height
        dbus = self._dbus
        node_id = self._node_id
        self._safe_rd_call(
            lambda rd, sp: rd.NotifyPointerMotionAbsolute(
                dbus.ObjectPath(sp),
                dbus.Dictionary({}, signature="sv"),
                dbus.UInt32(node_id),
                dbus.Double(x),
                dbus.Double(y),
            )
        )

    def _exec_rel(self, dx: float, dy: float) -> None:
        uinput = self._uinput
        if uinput is not None and uinput.is_open:
            try:
                uinput.pointer_motion_rel(dx, dy)
                return
            except OSError as exc:
                self._warn_rate_limited("uinput pointer_motion_rel failed: %s", exc)
        dbus = self._dbus
        self._safe_rd_call(
            lambda rd, sp: rd.NotifyPointerMotion(
                dbus.ObjectPath(sp),
                dbus.Dictionary({}, signature="sv"),
                dbus.Double(dx),
                dbus.Double(dy),
            )
        )

    def _exec_button(self, button_code: int, pressed: bool) -> None:
        uinput = self._uinput
        if uinput is not None and uinput.is_open:
            try:
                uinput.pointer_button(button_code, pressed)
                return
            except OSError as exc:
                self._warn_rate_limited("uinput pointer_button failed: %s", exc)
        dbus = self._dbus
        self._safe_rd_call(
            lambda rd, sp: rd.NotifyPointerButton(
                dbus.ObjectPath(sp),
                dbus.Dictionary({}, signature="sv"),
                dbus.Int32(button_code),
                dbus.UInt32(1 if pressed else 0),
            )
        )

    def _exec_scroll(self, dx: int, dy: int) -> None:
        uinput = self._uinput
        if uinput is not None and uinput.is_open:
            try:
                uinput.pointer_scroll(dx, dy)
                return
            except OSError as exc:
                self._warn_rate_limited("uinput pointer_scroll failed: %s", exc)
        dbus = self._dbus
        if dy != 0:
            self._safe_rd_call(
                lambda rd, sp: rd.NotifyPointerAxisDiscrete(
                    dbus.ObjectPath(sp),
                    dbus.Dictionary({}, signature="sv"),
                    dbus.UInt32(0),  # vertical axis
                    dbus.Int32(dy),
                )
            )
        if dx != 0:
            self._safe_rd_call(
                lambda rd, sp: rd.NotifyPointerAxisDiscrete(
                    dbus.ObjectPath(sp),
                    dbus.Dictionary({}, signature="sv"),
                    dbus.UInt32(1),  # horizontal axis
                    dbus.Int32(dx),
                )
            )

    def _exec_key(self, keysym: int, pressed: bool) -> None:
        uinput = self._uinput
        if uinput is not None and uinput.is_open:
            try:
                if uinput.keyboard_keysym(keysym, pressed):
                    return
            except OSError as exc:
                self._warn_rate_limited("uinput keyboard_keysym failed: %s", exc)
        self._portal_keyboard_keysym(keysym, pressed)

    def pointer_motion_abs(self, nx: float, ny: float) -> None:
        disp = self._input_dispatcher
        if disp is not None:
            disp.submit_abs(nx, ny)
        else:
            self._exec_abs(nx, ny)

    def pointer_motion_rel(self, dx: float, dy: float) -> None:
        disp = self._input_dispatcher
        if disp is not None:
            disp.submit_rel(dx, dy)
        else:
            self._exec_rel(dx, dy)

    def pointer_button(self, button_code: int, pressed: bool) -> None:
        disp = self._input_dispatcher
        if disp is not None:
            disp.submit_button(button_code, pressed)
        else:
            self._exec_button(button_code, pressed)

    def pointer_scroll(self, dx: int, dy: int) -> None:
        disp = self._input_dispatcher
        if disp is not None:
            disp.submit_scroll(dx, dy)
        else:
            self._exec_scroll(dx, dy)

    def keyboard_keysym(self, keysym: int, pressed: bool) -> None:
        disp = self._input_dispatcher
        if disp is not None:
            disp.submit_key(keysym, pressed)
        else:
            self._exec_key(keysym, pressed)

    def stop(self) -> None:
        if self._stopped.is_set():
            return
        self._stopped.set()

        with self._recovery_lock:
            rec_thread = self._recovery_thread
        if rec_thread is not None and rec_thread.is_alive() and rec_thread is not threading.current_thread():
            rec_thread.join(timeout=2.0)

        if self._input_dispatcher is not None:
            self._input_dispatcher.stop()
            self._input_dispatcher = None

        if self._uinput is not None:
            self._uinput.close()
            self._uinput = None

        self._teardown_capture()

        bus = self._bus
        self._bus = None
        if bus is not None:
            try:
                bus.close()
            except Exception as exc:
                LOG.debug("Ignoring private D-Bus close error: %s", exc)

        if not self._use_external_glib_loop and self._loop is not None:
            try:
                self._loop.quit()
            except Exception:
                pass
            if self._loop_thread is not None:
                self._loop_thread.join(timeout=2.0)
                self._loop_thread = None
            self._loop = None
