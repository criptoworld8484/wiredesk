"""XDG Desktop Portal + PipeWire + GStreamer backend for Wayland/COSMIC."""

from __future__ import annotations

import logging
import os
import secrets
import threading
import time
from typing import Any

from .backend import DesktopBackend, FrameCallback
from .config import ServerConfig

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


class PortalError(RuntimeError):
    """Raised when the XDG Desktop Portal rejects or fails a session step."""


class PortalBackend(DesktopBackend):
    """Wayland remote desktop backend using xdg-desktop-portal and PipeWire."""

    def __init__(self, config: ServerConfig) -> None:
        self.config = config
        self.fps = config.fps
        self.quality = config.quality
        self.max_width = config.max_width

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
        self._loop: Any = None
        self._loop_thread: threading.Thread | None = None
        self._pipeline: Any = None
        self._encoder: Any = None
        self._scale_caps: Any = None
        self._current_caps_size: tuple[int, int] | None = None
        self._stopped = threading.Event()

    def _import_deps(self) -> None:
        import dbus
        from dbus.mainloop.glib import DBusGMainLoop
        import gi

        gi.require_version("Gst", "1.0")
        from gi.repository import GLib, Gst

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
            match.remove()

        code = outcome.get("code", 2)
        if code != 0:
            raise PortalError(f"Portal request cancelled or failed (code={code}, token={handle_token})")
        return outcome.get("results", {})

    def _start_glib_loop(self) -> None:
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
        if self._session_path and self._bus is not None:
            try:
                sess_obj = self._bus.get_object(PORTAL_BUS_NAME, self._session_path)
                sess_obj.Close(dbus_interface=SESSION_IFACE)
            except Exception as exc:
                LOG.debug("Ignoring portal session close error: %s", exc)
        self._session_path = None

    def start(self, on_frame: FrameCallback) -> tuple[int, int]:
        self._on_frame = on_frame
        self._import_deps()
        self._start_glib_loop()

        self._bus = self._dbus.SessionBus()
        self._portal = self._bus.get_object(PORTAL_BUS_NAME, PORTAL_OBJ_PATH)
        self._rd_iface = self._dbus.Interface(self._portal, REMOTEDESKTOP_IFACE)
        self._sc_iface = self._dbus.Interface(self._portal, SCREENCAST_IFACE)

        had_saved = bool(self.config.load_restore_token())
        try:
            node_id, w, h = self._establish_portal_session(use_restore_token=True)
        except PortalError as exc:
            if not had_saved:
                self.stop()
                raise
            LOG.warning("Saved restore token failed (%s); clearing and retrying once", exc)
            self._close_portal_session()
            self.config.clear_restore_token()
            node_id, w, h = self._establish_portal_session(use_restore_token=False)

        self._node_id = node_id
        self._logical_width = w
        self._logical_height = h

        unix_fd = self._sc_iface.OpenPipeWireRemote(
            self._dbus.ObjectPath(self._session_path),
            self._dbus.Dictionary({}, signature="sv"),
        )
        self._pw_fd = int(unix_fd.take())
        LOG.info("Opened PipeWire stream node_id=%d size=%dx%d", node_id, w, h)

        self._start_pipeline(self._pw_fd, node_id)
        return (w or self.max_width, h or 720)

    def _start_pipeline(self, pw_fd: int, node_id: int) -> None:
        Gst = self._gst
        desc = (
            f"pipewiresrc fd={pw_fd} path={node_id} do-timestamp=true keepalive-time=1000 ! "
            "videoconvert ! "
            "videoscale add-borders=false ! "
            "capsfilter name=scale_caps ! "
            f"jpegenc name=enc quality={self.quality} ! "
            "appsink name=sink emit-signals=true max-buffers=1 drop=true sync=false"
        )
        pipeline = Gst.parse_launch(desc)
        self._pipeline = pipeline
        self._encoder = pipeline.get_by_name("enc")
        self._scale_caps = pipeline.get_by_name("scale_caps")
        sink = pipeline.get_by_name("sink")
        sink.connect("new-sample", self._on_new_sample)

        bus = pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._on_gst_message)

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
        elif message.type == Gst.MessageType.EOS:
            LOG.info("GStreamer stream reached EOS")

    def _on_new_sample(self, sink: Any) -> Any:
        Gst = self._gst
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK

        now = time.monotonic()
        min_interval = 1.0 / max(1, self.fps)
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

    def update_settings(
        self,
        fps: int | None = None,
        quality: int | None = None,
        max_width: int | None = None,
    ) -> None:
        if fps is not None:
            self.fps = fps
        if quality is not None:
            self.quality = quality
            if self._encoder is not None:
                self._encoder.set_property("quality", int(quality))
        if max_width is not None:
            self.max_width = max_width
            if self._src_width > 0 and self._src_height > 0:
                self._apply_scale_caps(self._src_width, self._src_height)

    def _safe_rd_call(self, fn: Any) -> None:
        if self._rd_iface is None or self._session_path is None or self._stopped.is_set():
            return
        try:
            fn()
        except Exception as exc:
            LOG.debug("RemoteDesktop input call failed: %s", exc)

    def pointer_motion_abs(self, nx: float, ny: float) -> None:
        if self._logical_width <= 0 or self._logical_height <= 0:
            return
        x = float(nx) * self._logical_width
        y = float(ny) * self._logical_height
        dbus = self._dbus
        self._safe_rd_call(
            lambda: self._rd_iface.NotifyPointerMotionAbsolute(
                dbus.ObjectPath(self._session_path),
                dbus.Dictionary({}, signature="sv"),
                dbus.UInt32(self._node_id),
                dbus.Double(x),
                dbus.Double(y),
            )
        )

    def pointer_motion_rel(self, dx: float, dy: float) -> None:
        dbus = self._dbus
        self._safe_rd_call(
            lambda: self._rd_iface.NotifyPointerMotion(
                dbus.ObjectPath(self._session_path),
                dbus.Dictionary({}, signature="sv"),
                dbus.Double(dx),
                dbus.Double(dy),
            )
        )

    def pointer_button(self, button_code: int, pressed: bool) -> None:
        dbus = self._dbus
        self._safe_rd_call(
            lambda: self._rd_iface.NotifyPointerButton(
                dbus.ObjectPath(self._session_path),
                dbus.Dictionary({}, signature="sv"),
                dbus.Int32(button_code),
                dbus.UInt32(1 if pressed else 0),
            )
        )

    def pointer_scroll(self, dx: int, dy: int) -> None:
        dbus = self._dbus
        if dy != 0:
            self._safe_rd_call(
                lambda: self._rd_iface.NotifyPointerAxisDiscrete(
                    dbus.ObjectPath(self._session_path),
                    dbus.Dictionary({}, signature="sv"),
                    dbus.UInt32(0),  # vertical axis
                    dbus.Int32(dy),
                )
            )
        if dx != 0:
            self._safe_rd_call(
                lambda: self._rd_iface.NotifyPointerAxisDiscrete(
                    dbus.ObjectPath(self._session_path),
                    dbus.Dictionary({}, signature="sv"),
                    dbus.UInt32(1),  # horizontal axis
                    dbus.Int32(dx),
                )
            )

    def keyboard_keysym(self, keysym: int, pressed: bool) -> None:
        dbus = self._dbus
        self._safe_rd_call(
            lambda: self._rd_iface.NotifyKeyboardKeysym(
                dbus.ObjectPath(self._session_path),
                dbus.Dictionary({}, signature="sv"),
                dbus.Int32(keysym),
                dbus.UInt32(1 if pressed else 0),
            )
        )

    def stop(self) -> None:
        if self._stopped.is_set():
            return
        self._stopped.set()

        if self._pipeline is not None and self._gst is not None:
            try:
                self._pipeline.set_state(self._gst.State.NULL)
            except Exception as exc:
                LOG.debug("Ignoring pipeline shutdown error: %s", exc)
            self._pipeline = None

        if self._pw_fd is not None:
            try:
                os.close(self._pw_fd)
            except OSError:
                pass
            self._pw_fd = None

        self._close_portal_session()

        if self._loop is not None:
            try:
                self._loop.quit()
            except Exception:
                pass
            self._loop = None
