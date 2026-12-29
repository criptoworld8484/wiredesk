"""Native Wayland/COSMIC system tray via StatusNotifierItem (SNI) + DBusMenu.

Zero extra GI typelib dependencies: speaks org.kde.StatusNotifierItem and
com.canonical.dbusmenu directly over the session D-Bus using python3-dbus + GLib.
"""

from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import shutil
import signal
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Callable

from PIL import Image

from .backend import DesktopBackend
from .config import ServerConfig, generate_token
from .server import WireDeskServer

LOG = logging.getLogger("wiredesk.tray")

ICONS_DIR = Path(__file__).resolve().parent / "icons"
HICOLOR_DIR = Path("/usr/share/icons/hicolor")

WATCHER_BUS_NAME = "org.kde.StatusNotifierWatcher"
WATCHER_OBJ_PATH = "/StatusNotifierWatcher"
WATCHER_IFACE = "org.kde.StatusNotifierWatcher"

SNI_IFACE = "org.kde.StatusNotifierItem"
SNI_OBJ_PATH = "/StatusNotifierItem"

DBUSMENU_IFACE = "com.canonical.dbusmenu"
DBUSMENU_OBJ_PATH = "/MenuBar"

PROPS_IFACE = "org.freedesktop.DBus.Properties"
NOTIFICATIONS_BUS = "org.freedesktop.Notifications"
NOTIFICATIONS_PATH = "/org/freedesktop/Notifications"
NOTIFICATIONS_IFACE = "org.freedesktop.Notifications"

MENU_ID_STATUS = 1
MENU_ID_ENDPOINT = 2
MENU_ID_SEP_1 = 3
MENU_ID_COPY_TOKEN = 10
MENU_ID_SHOW_INFO = 11
MENU_ID_RESET_TOKEN = 12
MENU_ID_SEP_2 = 13
MENU_ID_TOGGLE_SERVER = 14
MENU_ID_QUIT = 15

ICON_READY = "wiredesk-tray"
ICON_CONNECTED = "wiredesk-tray-connected"
ICON_PAUSED = "wiredesk-tray-paused"


@dataclass(frozen=True)
class MenuItemSpec:
    item_id: int
    label: str = ""
    enabled: bool = True
    is_separator: bool = False


@dataclass
class TrayState:
    running: bool = False
    client_count: int = 0
    port: int = 5909
    ips: list[str] = field(default_factory=list)
    last_error: str | None = None

    @property
    def icon_name(self) -> str:
        if not self.running:
            return ICON_PAUSED
        if self.client_count > 0:
            return ICON_CONNECTED
        return ICON_READY

    @property
    def status_label(self) -> str:
        if not self.running:
            if self.last_error:
                return "WireDesk · Stopped (error)"
            return "WireDesk · Stopped"
        if self.client_count == 1:
            return "WireDesk · Connected (1 client)"
        if self.client_count > 1:
            return f"WireDesk · Connected ({self.client_count} clients)"
        return "WireDesk · Running (0 clients)"

    @property
    def endpoint_label(self) -> str:
        if not self.ips:
            return f"Port {self.port}"
        primary = self.ips[0].split(":", 1)[-1].strip()
        return f"Port {self.port} · {primary}"


def build_menu_items(state: TrayState) -> list[MenuItemSpec]:
    """Build the ordered DBusMenu items list reflecting current server state."""
    toggle_label = "Stop Server" if state.running else "Start Server"
    return [
        MenuItemSpec(MENU_ID_STATUS, label=state.status_label, enabled=False),
        MenuItemSpec(MENU_ID_ENDPOINT, label=state.endpoint_label, enabled=False),
        MenuItemSpec(MENU_ID_SEP_1, is_separator=True),
        MenuItemSpec(MENU_ID_COPY_TOKEN, label="Copy Auth Token"),
        MenuItemSpec(MENU_ID_SHOW_INFO, label="Show Connection Info"),
        MenuItemSpec(MENU_ID_RESET_TOKEN, label="Reset Auth Token"),
        MenuItemSpec(MENU_ID_SEP_2, is_separator=True),
        MenuItemSpec(MENU_ID_TOGGLE_SERVER, label=toggle_label),
        MenuItemSpec(MENU_ID_QUIT, label="Quit"),
    ]


def _dbus_menu_item_props(dbus: Any, spec: MenuItemSpec) -> Any:
    if spec.is_separator:
        return dbus.Dictionary({"type": dbus.String("separator")}, signature="sv")
    return dbus.Dictionary(
        {
            "label": dbus.String(spec.label),
            "enabled": dbus.Boolean(spec.enabled),
            "visible": dbus.Boolean(True),
        },
        signature="sv",
    )


def build_dbusmenu_node(state: TrayState, parent_id: int = 0) -> Any:
    """Build a dbus-python DBusMenu layout node ready for GetLayout marshalling.

    NOTE: dbus-python has no dbus.types.Variant class; wrap child structs inside
    an 'av' array using variant_level=1 on dbus.Struct directly.
    """
    import dbus

    items = build_menu_items(state)
    if parent_id == 0:
        children = [
            dbus.Struct(
                (
                    dbus.Int32(spec.item_id),
                    _dbus_menu_item_props(dbus, spec),
                    dbus.Array([], signature="v"),
                ),
                signature="ia{sv}av",
                variant_level=1,
            )
            for spec in items
        ]
        root_props = dbus.Dictionary(
            {"children-display": dbus.String("submenu")},
            signature="sv",
        )
        return dbus.Struct(
            (
                dbus.Int32(0),
                root_props,
                dbus.Array(children, signature="v"),
            ),
            signature="ia{sv}av",
        )

    for spec in items:
        if spec.item_id == parent_id:
            return dbus.Struct(
                (
                    dbus.Int32(spec.item_id),
                    _dbus_menu_item_props(dbus, spec),
                    dbus.Array([], signature="v"),
                ),
                signature="ia{sv}av",
            )

    return dbus.Struct(
        (
            dbus.Int32(parent_id),
            dbus.Dictionary({}, signature="sv"),
            dbus.Array([], signature="v"),
        ),
        signature="ia{sv}av",
    )


def build_sni_properties(state: TrayState, pixmaps: list[tuple[int, int, bytes]]) -> dict[str, Any]:
    """Build org.kde.StatusNotifierItem property map with exact dbus-python signatures."""
    import dbus

    icon_name = state.icon_name
    pixmap_entries = [
        dbus.Struct(
            (dbus.Int32(w), dbus.Int32(h), dbus.ByteArray(argb)),
            signature="iiay",
        )
        for w, h, argb in pixmaps
    ]
    return {
        "Category": dbus.String("ApplicationStatus"),
        "Id": dbus.String("wiredesk"),
        "Title": dbus.String("WireDesk"),
        "Status": dbus.String("Active"),
        "WindowId": dbus.UInt32(0),
        "IconName": dbus.String(icon_name),
        "IconThemePath": dbus.String(str(HICOLOR_DIR)),
        "IconPixmap": dbus.Array(pixmap_entries, signature="(iiay)"),
        "ItemIsMenu": dbus.Boolean(True),
        "Menu": dbus.ObjectPath(DBUSMENU_OBJ_PATH),
        "ToolTip": dbus.Struct(
            (
                dbus.String(icon_name),
                dbus.Array([], signature="(iiay)"),
                dbus.String("WireDesk"),
                dbus.String(state.status_label),
            ),
            signature="sa(iiay)ss",
        ),
    }


def png_to_sni_pixmap(png_path: Path) -> tuple[int, int, bytes]:
    """Load a PNG and convert it to SNI IconPixmap format (width, height, ARGB32 big-endian)."""
    with Image.open(png_path) as img:
        rgba = img.convert("RGBA")
        width, height = rgba.size
        raw = rgba.tobytes()
    # Reorder RGBA -> ARGB (network byte order)
    argb = bytearray(len(raw))
    argb[0::4] = raw[3::4]  # A
    argb[1::4] = raw[0::4]  # R
    argb[2::4] = raw[1::4]  # G
    argb[3::4] = raw[2::4]  # B
    return width, height, bytes(argb)


def default_lock_path() -> Path:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        return Path(runtime_dir) / "wiredesk.lock"
    return Path(f"/tmp/wiredesk-{os.getuid()}.lock")


def acquire_instance_lock(lock_path: Path | None = None) -> IO[str] | None:
    """Acquire a non-blocking exclusive lock; return open handle or None if already running."""
    path = lock_path if lock_path is not None else default_lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return None
    fh.seek(0)
    fh.truncate()
    fh.write(f"{os.getpid()}\n")
    fh.flush()
    return fh


def detect_local_ips() -> list[str]:
    """Return non-loopback IPv4 interface labels (prefers wg* interfaces first)."""
    try:
        out = subprocess.check_output(["ip", "-brief", "addr"], text=True, timeout=2.0)
    except Exception:
        return []
    wg_ips: list[str] = []
    other_ips: list[str] = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 3 or parts[0] == "lo":
            continue
        iface = parts[0]
        for token in parts[2:]:
            if "/" in token and ":" not in token:
                entry = f"{iface}: {token.split('/', 1)[0]}"
                if iface.startswith("wg"):
                    wg_ips.append(entry)
                else:
                    other_ips.append(entry)
    return wg_ips + other_ips


def send_notification(summary: str, body: str, icon: str = "wiredesk") -> None:
    """Send a desktop notification via org.freedesktop.Notifications (best effort)."""
    try:
        import dbus

        bus = dbus.SessionBus()
        obj = bus.get_object(NOTIFICATIONS_BUS, NOTIFICATIONS_PATH)
        iface = dbus.Interface(obj, NOTIFICATIONS_IFACE)
        iface.Notify(
            dbus.String("WireDesk"),
            dbus.UInt32(0),
            dbus.String(icon),
            dbus.String(summary),
            dbus.String(body),
            dbus.Array([], signature="s"),
            dbus.Dictionary({}, signature="sv"),
            dbus.Int32(5000),
        )
    except Exception as exc:
        LOG.info("Notification (%s): %s [%s]", summary, body, exc)


def copy_to_clipboard(text: str) -> bool:
    """Copy text to the desktop clipboard using GTK3 (or wl-copy/xclip fallback)."""
    try:
        import gi

        gi.require_version("Gtk", "3.0")
        from gi.repository import Gdk, Gtk

        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        clipboard.set_text(text, -1)
        clipboard.store()
        return True
    except Exception as exc:
        LOG.debug("Gtk.Clipboard unavailable: %s", exc)

    for cmd in (["wl-copy"], ["xclip", "-selection", "clipboard"]):
        exe = shutil.which(cmd[0])
        if exe:
            try:
                subprocess.run([exe, *cmd[1:]], input=text, text=True, check=True, timeout=2.0)
                return True
            except Exception as exc:
                LOG.debug("%s clipboard failed: %s", cmd[0], exc)
    return False


class _ServerRunner:
    """Runs WireDeskServer's asyncio loop in a dedicated background thread."""

    def __init__(
        self,
        config: ServerConfig,
        *,
        use_mock: bool = False,
        on_state_change: Callable[[bool, int, str | None], None],
    ) -> None:
        self.config = config
        self.use_mock = use_mock
        self._on_state_change = on_state_change
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_event: asyncio.Event | None = None
        self._running = False

    @property
    def running(self) -> bool:
        with self._lock:
            return self._running

    def start(self) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._thread = threading.Thread(target=self._run_thread, name="wiredesk-srv", daemon=True)
            self._thread.start()
            return True

    def stop(self) -> None:
        with self._lock:
            loop = self._loop
            stop_ev = self._stop_event
            thread = self._thread
        if loop is not None and stop_ev is not None and not loop.is_closed():
            loop.call_soon_threadsafe(stop_ev.set)
        if thread is not None and thread.is_alive():
            thread.join(timeout=4.0)

    def _run_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        stop_ev = asyncio.Event()
        with self._lock:
            self._loop = loop
            self._stop_event = stop_ev

        backend: DesktopBackend
        if self.use_mock:
            from .mock_backend import MockBackend

            backend = MockBackend(self.config)
        else:
            from .portal import PortalBackend

            backend = PortalBackend(self.config, use_external_glib_loop=True)

        def _on_clients(count: int) -> None:
            self._on_state_change(True, count, None)

        server = WireDeskServer(self.config, backend, on_clients_changed=_on_clients)
        error_msg: str | None = None

        async def _serve() -> None:
            await server.start()
            with self._lock:
                self._running = True
            self._on_state_change(True, 0, None)

            serve_task = asyncio.create_task(server.serve_forever())
            await stop_ev.wait()
            serve_task.cancel()
            try:
                await serve_task
            except asyncio.CancelledError:
                pass
            await server.stop()

        try:
            loop.run_until_complete(_serve())
        except Exception as exc:
            error_msg = str(exc)
            LOG.error("WireDesk server stopped with error: %s", exc)
            try:
                loop.run_until_complete(server.stop())
            except Exception:
                pass
        finally:
            with self._lock:
                self._running = False
                self._loop = None
                self._stop_event = None
            loop.close()
            self._on_state_change(False, 0, error_msg)


class TrayApp:
    """Owns the GLib main loop, SNI tray item, DBusMenu, and background server runner."""

    def __init__(self, config: ServerConfig, *, use_mock: bool = False) -> None:
        self.config = config
        self.use_mock = use_mock
        self.state = TrayState(running=False, client_count=0, port=config.port, ips=detect_local_ips())
        self._runner = _ServerRunner(
            config,
            use_mock=use_mock,
            on_state_change=self._handle_server_state_from_thread,
        )
        self._lock_handle: IO[str] | None = None
        self._loop: Any = None
        self._bus: Any = None
        self._bus_name_obj: Any = None
        self._bus_name: str = ""
        self._sni: Any = None
        self._menu: Any = None
        self._glib: Any = None
        self._dbus: Any = None
        self._pixmaps_cache: dict[str, list[tuple[int, int, bytes]]] = {}
        self._register_attempts = 0
        self._quitting = False

    def _load_pixmaps(self, icon_name: str) -> list[tuple[int, int, bytes]]:
        if icon_name in self._pixmaps_cache:
            return self._pixmaps_cache[icon_name]
        pixmaps: list[tuple[int, int, bytes]] = []
        for size in (22, 48):
            path = ICONS_DIR / f"{icon_name}-{size}.png"
            if path.exists():
                try:
                    pixmaps.append(png_to_sni_pixmap(path))
                except Exception as exc:
                    LOG.debug("Failed to load icon pixmap %s: %s", path, exc)
        self._pixmaps_cache[icon_name] = pixmaps
        return pixmaps

    def _handle_server_state_from_thread(self, running: bool, clients: int, error: str | None) -> None:
        if self._glib is None:
            return
        self._glib.idle_add(self._apply_server_state, running, clients, error)

    def _apply_server_state(self, running: bool, clients: int, error: str | None) -> bool:
        prev_running = self.state.running
        self.state.running = running
        self.state.client_count = clients
        self.state.port = self.config.port
        self.state.ips = detect_local_ips()
        self.state.last_error = error
        self._refresh_tray()
        if prev_running and not running and error and not self._quitting:
            send_notification(
                "WireDesk server stopped",
                f"{error}\nClick the tray icon to retry.",
                icon=ICON_PAUSED,
            )
        elif not prev_running and running and not self._quitting:
            send_notification(
                "WireDesk is ready",
                self.state.endpoint_label,
                icon="wiredesk",
            )
        return False

    def _refresh_tray(self) -> None:
        if self._sni is not None:
            self._sni.emit_updated()
        if self._menu is not None:
            self._menu.bump_layout()

    def _on_menu_action(self, item_id: int) -> None:
        if item_id == MENU_ID_COPY_TOKEN:
            if copy_to_clipboard(self.config.token):
                send_notification("Token copied", "WireDesk auth token copied to clipboard.")
            else:
                send_notification("WireDesk Auth Token", self.config.token)
        elif item_id == MENU_ID_SHOW_INFO:
            ips = detect_local_ips()
            lines = [f"Port: {self.config.port}", f"Token: {self.config.token}"]
            if ips:
                lines.append("Interfaces: " + ", ".join(ips))
            else:
                lines.append(f"Endpoint: ws://<wireguard-ip>:{self.config.port}/ws")
            send_notification("WireDesk Connection Info", "\n".join(lines))
        elif item_id == MENU_ID_RESET_TOKEN:
            self.config.token = generate_token()
            self.config.save()
            copied = copy_to_clipboard(self.config.token)
            suffix = " (copied to clipboard)" if copied else ""
            send_notification("Auth token rotated", f"New token: {self.config.token}{suffix}")
        elif item_id == MENU_ID_TOGGLE_SERVER:
            if self._runner.running:
                self._runner.stop()
            else:
                self.state.last_error = None
                self._runner.start()
        elif item_id == MENU_ID_QUIT:
            self.quit()

    def _register_with_watcher(self) -> bool:
        try:
            watcher = self._bus.get_object(WATCHER_BUS_NAME, WATCHER_OBJ_PATH)
            watcher.RegisterStatusNotifierItem(
                self._dbus.String(self._bus_name),
                dbus_interface=WATCHER_IFACE,
            )
            LOG.info("Registered StatusNotifierItem %s", self._bus_name)
            self._register_attempts = 0
            return False
        except Exception as exc:
            self._register_attempts += 1
            LOG.debug("StatusNotifierWatcher not ready yet (attempt %d): %s", self._register_attempts, exc)
            return self._register_attempts < 10

    def _on_name_owner_changed(self, name: str, _old_owner: str, new_owner: str) -> None:
        if str(name) == WATCHER_BUS_NAME and str(new_owner):
            LOG.info("StatusNotifierWatcher appeared; re-registering tray icon")
            self._register_attempts = 0
            self._glib.idle_add(self._register_with_watcher)

    def _build_dbus_objects(self) -> None:
        import dbus
        import dbus.service

        app = self

        class _DBusMenuService(dbus.service.Object):
            def __init__(self, bus_name_obj: Any) -> None:
                super().__init__(bus_name_obj, DBUSMENU_OBJ_PATH)
                self._revision = 1

            def bump_layout(self) -> None:
                self._revision += 1
                self.LayoutUpdated(dbus.UInt32(self._revision), dbus.Int32(0))

            @dbus.service.method(DBUSMENU_IFACE, in_signature="iias", out_signature="u(ia{sv}av)")
            def GetLayout(self, parent_id: int, _depth: int, _prop_names: Any) -> Any:
                return (dbus.UInt32(self._revision), build_dbusmenu_node(app.state, int(parent_id)))

            @dbus.service.method(DBUSMENU_IFACE, in_signature="aias", out_signature="a(ia{sv})")
            def GetGroupProperties(self, ids: Any, _prop_names: Any) -> Any:
                wanted = {int(i) for i in ids} if ids else None
                out = []
                for spec in build_menu_items(app.state):
                    if wanted is None or spec.item_id in wanted:
                        out.append(
                            dbus.Struct(
                                (dbus.Int32(spec.item_id), _dbus_menu_item_props(dbus, spec)),
                                signature="ia{sv}",
                            )
                        )
                return dbus.Array(out, signature="(ia{sv})")

            @dbus.service.method(DBUSMENU_IFACE, in_signature="is", out_signature="v")
            def GetProperty(self, item_id: int, prop_name: str) -> Any:
                for spec in build_menu_items(app.state):
                    if spec.item_id == int(item_id):
                        props = _dbus_menu_item_props(dbus, spec)
                        return props.get(str(prop_name), dbus.String(""))
                return dbus.String("")

            @dbus.service.method(DBUSMENU_IFACE, in_signature="isvu", out_signature="")
            def Event(self, item_id: int, event_id: str, _data: Any, _timestamp: int) -> None:
                if str(event_id) == "clicked":
                    target_id = int(item_id)
                    app._glib.idle_add(lambda: (app._on_menu_action(target_id), False)[1])

            @dbus.service.method(DBUSMENU_IFACE, in_signature="a(isvu)", out_signature="ai")
            def EventGroup(self, events: Any) -> Any:
                for item_id, event_id, _data, _timestamp in events:
                    if str(event_id) == "clicked":
                        target_id = int(item_id)
                        app._glib.idle_add(lambda tid=target_id: (app._on_menu_action(tid), False)[1])
                return dbus.Array([], signature="i")

            @dbus.service.method(DBUSMENU_IFACE, in_signature="i", out_signature="b")
            def AboutToShow(self, _item_id: int) -> bool:
                ips = detect_local_ips()
                if ips != app.state.ips:
                    app.state.ips = ips
                    self.bump_layout()
                    return True
                return False

            @dbus.service.signal(DBUSMENU_IFACE, signature="ui")
            def LayoutUpdated(self, revision: int, parent: int) -> None:
                pass

            @dbus.service.method(PROPS_IFACE, in_signature="ss", out_signature="v")
            def Get(self, _iface: str, prop: str) -> Any:
                if prop == "Version":
                    return dbus.UInt32(3)
                if prop == "TextDirection":
                    return dbus.String("ltr")
                if prop == "Status":
                    return dbus.String("normal")
                return dbus.String("")

            @dbus.service.method(PROPS_IFACE, in_signature="s", out_signature="a{sv}")
            def GetAll(self, _iface: str) -> Any:
                return dbus.Dictionary(
                    {
                        "Version": dbus.UInt32(3),
                        "TextDirection": dbus.String("ltr"),
                        "Status": dbus.String("normal"),
                    },
                    signature="sv",
                )

        class _StatusNotifierItem(dbus.service.Object):
            def __init__(self, bus_name_obj: Any) -> None:
                super().__init__(bus_name_obj, SNI_OBJ_PATH)

            def _all_props(self) -> dict[str, Any]:
                return build_sni_properties(app.state, app._load_pixmaps(app.state.icon_name))

            def emit_updated(self) -> None:
                self.NewIcon()
                self.NewToolTip()
                self.NewStatus(dbus.String("Active"))

            @dbus.service.method(SNI_IFACE, in_signature="ii", out_signature="")
            def Activate(self, _x: int, _y: int) -> None:
                app._glib.idle_add(lambda: (app._on_menu_action(MENU_ID_SHOW_INFO), False)[1])

            @dbus.service.method(SNI_IFACE, in_signature="ii", out_signature="")
            def SecondaryActivate(self, _x: int, _y: int) -> None:
                app._glib.idle_add(lambda: (app._on_menu_action(MENU_ID_TOGGLE_SERVER), False)[1])

            @dbus.service.method(SNI_IFACE, in_signature="ii", out_signature="")
            def ContextMenu(self, _x: int, _y: int) -> None:
                pass

            @dbus.service.method(SNI_IFACE, in_signature="is", out_signature="")
            def Scroll(self, _delta: int, _orientation: str) -> None:
                pass

            @dbus.service.signal(SNI_IFACE, signature="")
            def NewIcon(self) -> None:
                pass

            @dbus.service.signal(SNI_IFACE, signature="")
            def NewTitle(self) -> None:
                pass

            @dbus.service.signal(SNI_IFACE, signature="")
            def NewToolTip(self) -> None:
                pass

            @dbus.service.signal(SNI_IFACE, signature="s")
            def NewStatus(self, status: str) -> None:
                pass

            @dbus.service.method(PROPS_IFACE, in_signature="ss", out_signature="v")
            def Get(self, _iface: str, prop: str) -> Any:
                return self._all_props().get(str(prop), dbus.String(""))

            @dbus.service.method(PROPS_IFACE, in_signature="s", out_signature="a{sv}")
            def GetAll(self, _iface: str) -> Any:
                return dbus.Dictionary(self._all_props(), signature="sv")

        self._menu = _DBusMenuService(self._bus_name_obj)
        self._sni = _StatusNotifierItem(self._bus_name_obj)

    def quit(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        self._runner.stop()
        if self._loop is not None:
            self._loop.quit()

    def run(self) -> int:
        lock = acquire_instance_lock()
        if lock is None:
            send_notification(
                "WireDesk is already running",
                "Look for the WireDesk icon in your status bar.",
            )
            return 0
        self._lock_handle = lock

        import dbus
        import dbus.service
        from dbus.mainloop.glib import DBusGMainLoop, threads_init
        import gi

        try:
            gi.require_version("Gtk", "3.0")
            from gi.repository import Gtk

            Gtk.init_check([])
        except Exception as exc:
            LOG.debug("GTK init skipped: %s", exc)

        from gi.repository import GLib

        threads_init()
        DBusGMainLoop(set_as_default=True)
        self._dbus = dbus
        self._glib = GLib
        self._loop = GLib.MainLoop()

        self._bus = dbus.SessionBus()
        self._bus_name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"
        self._bus_name_obj = dbus.service.BusName(self._bus_name, self._bus)
        self._build_dbus_objects()

        self._bus.add_signal_receiver(
            self._on_name_owner_changed,
            signal_name="NameOwnerChanged",
            dbus_interface="org.freedesktop.DBus",
            arg0=WATCHER_BUS_NAME,
        )

        # Register immediately and retry briefly if COSMIC panel is still starting up at login
        if self._register_with_watcher():
            GLib.timeout_add_seconds(2, self._register_with_watcher)

        # Auto-start server after loop begins
        GLib.idle_add(lambda: (self._runner.start(), False)[1])

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, lambda: (self.quit(), False)[1])
            except Exception:
                pass

        LOG.info("WireDesk tray started (bus=%s, port=%d)", self._bus_name, self.config.port)
        try:
            self._loop.run()
        finally:
            self._runner.stop()
            if self._lock_handle is not None:
                self._lock_handle.close()
                self._lock_handle = None
        return 0
