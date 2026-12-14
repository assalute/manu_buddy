"""Event-driven KDE Plasma 6 (KWin) active-window tracker over session D-Bus.

Uses Gio.DBus directly on the GLib/GTK main loop (zero extra threads) and loads
an ephemeral KWin 6 JavaScript bridge (``kwin_bridge.js``) that pushes active
window geometry, flags, and usable work area updates to ``dev.manubuddy.Bridge``.
"""

from __future__ import annotations

import atexit
import json
import logging
import math
import os
from pathlib import Path
from typing import Any, Callable

from gi.repository import Gio, GLib

from manu_buddy.core.models import Rect, WindowSnapshot

logger = logging.getLogger(__name__)

BUS_NAME = "dev.manubuddy.Bridge"
OBJECT_PATH = "/WindowTracker"
INTERFACE_NAME = "dev.manubuddy.WindowTracker"

KWIN_BUS_NAME = "org.kde.KWin"
KWIN_SCRIPTING_PATH = "/Scripting"
KWIN_SCRIPTING_INTERFACE = "org.kde.kwin.Scripting"
KWIN_PLUGIN_NAME = "manu_buddy_bridge"

DBUS_INTROSPECTION_XML = f"""
<node>
  <interface name="{INTERFACE_NAME}">
    <method name="OnWindowChanged">
      <arg type="s" name="payload_json" direction="in"/>
    </method>
  </interface>
</node>
"""


def _finite_float(value: Any, default: float = 0.0) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    return num


def _parse_rect(raw: Any) -> Rect | None:
    if not isinstance(raw, dict):
        return None
    try:
        x = float(raw["x"])
        y = float(raw["y"])
        width = float(raw["width"])
        height = float(raw["height"])
    except (KeyError, TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in (x, y, width, height)):
        return None
    if width <= 0 or height <= 0:
        return None
    return Rect(x=x, y=y, width=width, height=height)


def parse_window_payload_with_windows(
    payload_json: str,
) -> tuple[WindowSnapshot | None, Rect | None, tuple[WindowSnapshot, ...]]:
    """Parse a JSON payload emitted by ``kwin_bridge.js`` including Z-ordered visible windows."""
    if not isinstance(payload_json, str):
        raise ValueError("Payload must be a JSON string")
    try:
        data = json.loads(payload_json)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid KWin JSON payload: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError("KWin JSON payload must be a JSON object")

    work_area = _parse_rect(data.get("work_area"))

    visible_windows: list[WindowSnapshot] = []
    raw_windows = data.get("windows")
    if isinstance(raw_windows, list):
        for item in raw_windows:
            if not isinstance(item, dict):
                continue
            w_frame = Rect(
                x=_finite_float(item.get("x", 0.0)),
                y=_finite_float(item.get("y", 0.0)),
                width=max(0.0, _finite_float(item.get("width", 0.0))),
                height=max(0.0, _finite_float(item.get("height", 0.0))),
            )
            if w_frame.width <= 0.0 or w_frame.height <= 0.0:
                continue
            try:
                w_pid = int(item.get("pid", 0) or 0)
            except (TypeError, ValueError):
                w_pid = 0
            visible_windows.append(
                WindowSnapshot(
                    window_id=str(item.get("window_id", "")),
                    title=str(item.get("title", "")),
                    app_class=str(item.get("app_class", "")),
                    pid=w_pid,
                    frame=w_frame,
                    is_fullscreen=bool(item.get("is_fullscreen", False)),
                    is_maximized=bool(item.get("is_maximized", False)),
                    is_minimized=bool(item.get("is_minimized", False)),
                    is_normal=bool(item.get("is_normal", True)),
                )
            )

    if not data.get("has_window", False):
        return None, work_area, tuple(visible_windows)

    try:
        pid = int(data.get("pid", 0) or 0)
    except (TypeError, ValueError):
        pid = 0

    frame = Rect(
        x=_finite_float(data.get("x", 0.0)),
        y=_finite_float(data.get("y", 0.0)),
        width=max(0.0, _finite_float(data.get("width", 0.0))),
        height=max(0.0, _finite_float(data.get("height", 0.0))),
    )

    snapshot = WindowSnapshot(
        window_id=str(data.get("window_id", "")),
        title=str(data.get("title", "")),
        app_class=str(data.get("app_class", "")),
        pid=pid,
        frame=frame,
        is_fullscreen=bool(data.get("is_fullscreen", False)),
        is_maximized=bool(data.get("is_maximized", False)),
        is_minimized=bool(data.get("is_minimized", False)),
        is_normal=bool(data.get("is_normal", False)),
    )
    if not visible_windows and "windows" not in data and not snapshot.is_minimized:
        visible_windows.append(snapshot)
    return snapshot, work_area, tuple(visible_windows)


def parse_window_payload(payload_json: str) -> tuple[WindowSnapshot | None, Rect | None]:
    """Parse a JSON payload emitted by ``kwin_bridge.js``.

    Returns ``(window_snapshot_or_none, work_area_or_none)``.
    Raises ``ValueError`` if ``payload_json`` is not valid JSON or not a JSON object.
    """
    snapshot, work_area, _windows = parse_window_payload_with_windows(payload_json)
    return snapshot, work_area


class KWinWindowTracker:
    """Session D-Bus window tracker backed by an ephemeral KWin 6 script."""

    def __init__(
        self,
        *,
        script_path: str | Path | None = None,
        plugin_name: str = KWIN_PLUGIN_NAME,
        bus: Any | None = None,
        kwin_scripting_call: Callable[[str, GLib.Variant | None], Any] | None = None,
    ) -> None:
        self._script_path = (
            Path(script_path).resolve()
            if script_path is not None
            else Path(__file__).resolve().with_name("kwin_bridge.js")
        )
        self._plugin_name = plugin_name
        self._injected_bus = bus
        self._kwin_scripting_call = kwin_scripting_call

        self._bus: Any | None = None
        self._registration_id: int = 0
        self._owner_id: int = 0
        self._script_loaded: bool = False
        self._started: bool = False
        self._on_change: Callable[[WindowSnapshot | None, Rect | None], None] | None = None
        self._last_window: WindowSnapshot | None = None
        self._last_work_area: Rect | None = None
        self._visible_windows: tuple[WindowSnapshot, ...] = ()
        self._atexit_registered: bool = False

    def get_visible_windows(self) -> tuple[WindowSnapshot, ...]:
        """Return visible normal windows on the current desktop in front-to-back Z-order."""
        return self._visible_windows

    @property
    def is_script_loaded(self) -> bool:
        return self._script_loaded

    @property
    def last_window(self) -> WindowSnapshot | None:
        return self._last_window

    @property
    def last_work_area(self) -> Rect | None:
        return self._last_work_area

    def start(self, on_change: Callable[[WindowSnapshot | None, Rect | None], None]) -> None:
        """Register the session D-Bus service and load/start ``kwin_bridge.js``."""
        self._on_change = on_change
        if self._started:
            return
        self._started = True

        self._register_dbus_service()
        if self._injected_bus is not None:
            self._load_kwin_script()

        if not self._atexit_registered:
            atexit.register(self.stop)
            self._atexit_registered = True

    def stop(self) -> None:
        """Unload the KWin bridge script and tear down the D-Bus service cleanly."""
        if not self._started and not self._script_loaded and not self._registration_id and not self._owner_id:
            return

        self._unload_kwin_script()
        self._unregister_dbus_service()
        self._started = False

    def handle_payload(self, payload_json: str) -> bool:
        """Parse and dispatch a raw JSON payload. Returns True if valid."""
        try:
            snapshot, work_area, visible_windows = parse_window_payload_with_windows(payload_json)
        except ValueError as exc:
            logger.warning("Ignoring malformed KWin window payload: %s", exc)
            return False

        own_pid = os.getpid()
        if snapshot is not None and snapshot.pid == own_pid:
            snapshot = None
        visible_windows = tuple(w for w in visible_windows if w.pid != own_pid)

        self._last_window = snapshot
        self._visible_windows = visible_windows
        if work_area is not None:
            self._last_work_area = work_area

        if self._on_change is not None:
            try:
                self._on_change(snapshot, work_area)
            except Exception:
                logger.exception("Error in WindowTracker on_change callback")
        return True

    def _register_dbus_service(self) -> None:
        try:
            if self._injected_bus is not None:
                self._bus = self._injected_bus
            else:
                self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except GLib.Error as exc:
            logger.warning("Session D-Bus unavailable; window tracking disabled: %s", exc)
            self._bus = None
            return

        try:
            node_info = Gio.DBusNodeInfo.new_for_xml(DBUS_INTROSPECTION_XML)
            interface_info = node_info.interfaces[0]
            self._registration_id = self._bus.register_object(
                OBJECT_PATH,
                interface_info,
                self._on_dbus_method_call,
                None,
                None,
            )
            if self._injected_bus is None:
                self._owner_id = Gio.bus_own_name_on_connection(
                    self._bus,
                    BUS_NAME,
                    Gio.BusNameOwnerFlags.REPLACE | Gio.BusNameOwnerFlags.ALLOW_REPLACEMENT,
                    self._on_name_acquired,
                    None,
                )
        except Exception as exc:
            logger.warning("Failed to register WindowTracker D-Bus service: %s", exc)
            self._registration_id = 0
            self._owner_id = 0

    def _on_name_acquired(self, _connection: Any, _name: str) -> None:
        if self._started and not self._script_loaded:
            self._load_kwin_script()

    def _unregister_dbus_service(self) -> None:
        if self._owner_id:
            try:
                Gio.bus_unown_name(self._owner_id)
            except Exception:
                logger.debug("Failed to unown D-Bus name %s", BUS_NAME, exc_info=True)
            self._owner_id = 0

        if self._bus is not None and self._registration_id:
            try:
                self._bus.unregister_object(self._registration_id)
            except Exception:
                logger.debug("Failed to unregister D-Bus object %s", OBJECT_PATH, exc_info=True)
            self._registration_id = 0

    def _on_dbus_method_call(
        self,
        connection: Any,
        sender: str,
        object_path: str,
        interface_name: str,
        method_name: str,
        parameters: GLib.Variant,
        invocation: Any,
    ) -> None:
        if method_name == "OnWindowChanged":
            try:
                (payload_json,) = parameters.unpack()
            except Exception as exc:
                logger.warning("Failed to unpack OnWindowChanged parameters: %s", exc)
                invocation.return_value(None)
                return
            self.handle_payload(payload_json)
            invocation.return_value(None)
        else:
            invocation.return_dbus_error(
                "org.freedesktop.DBus.Error.UnknownMethod",
                f"Unknown method: {method_name}",
            )

    def _call_kwin_scripting(self, method: str, params: GLib.Variant | None) -> Any:
        if self._kwin_scripting_call is not None:
            return self._kwin_scripting_call(method, params)
        if self._bus is None:
            raise RuntimeError("No D-Bus connection available")
        return self._bus.call_sync(
            KWIN_BUS_NAME,
            KWIN_SCRIPTING_PATH,
            KWIN_SCRIPTING_INTERFACE,
            method,
            params,
            None,
            Gio.DBusCallFlags.NONE,
            2000,
            None,
        )

    def _load_kwin_script(self) -> None:
        if not self._script_path.is_file():
            logger.warning("KWin bridge script missing at %s; roaming bottom-only", self._script_path)
            return

        # Clean up any stale instance left behind by a previous crash.
        try:
            self._call_kwin_scripting("unloadScript", GLib.Variant("(s)", (self._plugin_name,)))
        except Exception:
            pass

        try:
            result = self._call_kwin_scripting(
                "loadScript",
                GLib.Variant("(ss)", (str(self._script_path), self._plugin_name)),
            )
            script_id = self._unpack_script_id(result)
            if script_id < 0:
                logger.warning("KWin refused to load %s (id=%s); continuing bottom-only", self._plugin_name, script_id)
                return
            self._script_loaded = True
            self._call_kwin_scripting("start", None)
            logger.info("Loaded KWin bridge script %s (id=%d)", self._plugin_name, script_id)
        except Exception as exc:
            logger.warning(
                "org.kde.KWin unavailable or rejected bridge script (%s); continuing with bottom-of-screen roaming only",
                exc,
            )

    def _unload_kwin_script(self) -> None:
        if not self._script_loaded:
            return
        try:
            self._call_kwin_scripting("unloadScript", GLib.Variant("(s)", (self._plugin_name,)))
            logger.info("Unloaded KWin bridge script %s", self._plugin_name)
        except Exception as exc:
            logger.warning("Failed to unload KWin bridge script %s: %s", self._plugin_name, exc)
        finally:
            self._script_loaded = False

    @staticmethod
    def _unpack_script_id(result: Any) -> int:
        if isinstance(result, GLib.Variant):
            unpacked = result.unpack()
            if isinstance(unpacked, tuple) and unpacked:
                return int(unpacked[0])
            return int(unpacked)
        if isinstance(result, tuple) and result:
            return int(result[0])
        if result is None:
            return -1
        return int(result)
