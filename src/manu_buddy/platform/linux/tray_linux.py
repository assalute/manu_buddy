"""Lightweight KDE StatusNotifierItem + DBusMenu tray icon over Gio.DBus.

Runs directly on the GLib/GTK main loop (zero background threads) and exposes:
- Wake Manu Now (also triggered by left-clicking the tray icon)
- Snooze presets (15m / 30m / 60m by default)
- Quit
"""

from __future__ import annotations

import logging
import math
import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import cairo
from gi.repository import Gio, GLib

logger = logging.getLogger(__name__)

SNI_WATCHER_BUS = "org.kde.StatusNotifierWatcher"
SNI_WATCHER_PATH = "/StatusNotifierWatcher"
SNI_WATCHER_INTERFACE = "org.kde.StatusNotifierWatcher"

SNI_OBJECT_PATH = "/StatusNotifierItem"
SNI_INTERFACE = "org.kde.StatusNotifierItem"

MENU_OBJECT_PATH = "/MenuBar"
MENU_INTERFACE = "com.canonical.dbusmenu"

FALLBACK_ICON_NAME = "face-smile"

SNI_INTROSPECTION_XML = f"""
<node>
  <interface name="{SNI_INTERFACE}">
    <method name="ContextMenu">
      <arg type="i" name="x" direction="in"/>
      <arg type="i" name="y" direction="in"/>
    </method>
    <method name="Activate">
      <arg type="i" name="x" direction="in"/>
      <arg type="i" name="y" direction="in"/>
    </method>
    <method name="SecondaryActivate">
      <arg type="i" name="x" direction="in"/>
      <arg type="i" name="y" direction="in"/>
    </method>
    <method name="Scroll">
      <arg type="i" name="delta" direction="in"/>
      <arg type="s" name="orientation" direction="in"/>
    </method>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewAttentionIcon"/>
    <signal name="NewOverlayIcon"/>
    <signal name="NewToolTip"/>
    <signal name="NewStatus">
      <arg type="s" name="status"/>
    </signal>
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="i" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="OverlayIconName" type="s" access="read"/>
    <property name="AttentionIconName" type="s" access="read"/>
    <property name="AttentionMovieName" type="s" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
  </interface>
</node>
"""

DBUSMENU_INTROSPECTION_XML = f"""
<node>
  <interface name="{MENU_INTERFACE}">
    <method name="GetLayout">
      <arg type="i" name="parentId" direction="in"/>
      <arg type="i" name="recursionDepth" direction="in"/>
      <arg type="as" name="propertyNames" direction="in"/>
      <arg type="u" name="revision" direction="out"/>
      <arg type="(ia{{sv}}av)" name="layout" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg type="ai" name="ids" direction="in"/>
      <arg type="as" name="propertyNames" direction="in"/>
      <arg type="a(ia{{sv}})" name="properties" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg type="i" name="id" direction="in"/>
      <arg type="s" name="name" direction="in"/>
      <arg type="v" name="value" direction="out"/>
    </method>
    <method name="Event">
      <arg type="i" name="id" direction="in"/>
      <arg type="s" name="eventId" direction="in"/>
      <arg type="v" name="data" direction="in"/>
      <arg type="u" name="timestamp" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg type="a(isvu)" name="events" direction="in"/>
      <arg type="ai" name="idErrors" direction="out"/>
    </method>
    <method name="AboutToShow">
      <arg type="i" name="id" direction="in"/>
      <arg type="b" name="needUpdate" direction="out"/>
    </method>
    <method name="AboutToShowGroup">
      <arg type="ai" name="ids" direction="in"/>
      <arg type="ai" name="updatesNeeded" direction="out"/>
      <arg type="ai" name="idErrors" direction="out"/>
    </method>
    <signal name="ItemsPropertiesUpdated">
      <arg type="a(ia{{sv}})" name="updatedProps"/>
      <arg type="a(ias)" name="removedProps"/>
    </signal>
    <signal name="LayoutUpdated">
      <arg type="u" name="revision"/>
      <arg type="i" name="parent"/>
    </signal>
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
  </interface>
</node>
"""

_MENU_ID_WAKE = 1
_MENU_ID_SEP_1 = 2
_MENU_ID_SNOOZE_BASE = 10
_MENU_ID_SNOOZE_CUSTOM = 80
_MENU_ID_SEP_2 = 90
_MENU_ID_QUIT = 99


def load_sni_icon_pixmap(icon_path: str | Path | None, size: int = 32) -> list[tuple[int, int, bytes]]:
    """Decode a PNG sprite into a KDE SNI ARGB32 big-endian ``IconPixmap`` list."""
    if not icon_path:
        return []
    path = Path(icon_path)
    if not path.is_file():
        return []

    try:
        src = cairo.ImageSurface.create_from_png(str(path))
        src_w = src.get_width()
        src_h = src.get_height()
        if src_w <= 0 or src_h <= 0:
            return []

        dst = cairo.ImageSurface(cairo.FORMAT_ARGB32, size, size)
        ctx = cairo.Context(dst)
        scale = min(size / src_w, size / src_h)
        draw_w = src_w * scale
        draw_h = src_h * scale
        ctx.translate((size - draw_w) / 2.0, (size - draw_h) / 2.0)
        ctx.scale(scale, scale)
        ctx.set_source_surface(src, 0, 0)
        ctx.get_source().set_filter(cairo.FILTER_GOOD)
        ctx.paint()
        dst.flush()

        # Cairo FORMAT_ARGB32 on little-endian stores premultiplied [B, G, R, A].
        # KDE StatusNotifierItem expects network byte order straight [A, R, G, B].
        raw = bytes(dst.get_data())
        out = bytearray(len(raw))
        for i in range(0, len(raw), 4):
            b, g, r, a = raw[i], raw[i + 1], raw[i + 2], raw[i + 3]
            if 0 < a < 255:
                r = min(255, (r * 255) // a)
                g = min(255, (g * 255) // a)
                b = min(255, (b * 255) // a)
            out[i] = a
            out[i + 1] = r
            out[i + 2] = g
            out[i + 3] = b
        return [(size, size, bytes(out))]
    except Exception as exc:
        logger.warning("Could not load tray icon PNG %s (%s); using fallback icon", path, exc)
        return []


def _default_icon_candidates() -> tuple[Path, ...]:
    candidates: list[Path] = []
    env_data_dir = os.environ.get("MANU_BUDDY_DATA_DIR")
    if env_data_dir:
        base = Path(env_data_dir).expanduser()
        candidates.append(base / "sprites" / "idle_sit" / "frame_01.png")

    resolved = Path(__file__).resolve()
    if len(resolved.parents) > 4:
        repo_root = resolved.parents[4]
        candidates.append(repo_root / "assets" / "sprites" / "idle_sit" / "frame_01.png")
        candidates.append(repo_root / "assets" / "sprites" / "meow" / "frame_01.png")

    candidates.extend(
        (
            Path("/usr/share/icons/hicolor/128x128/apps/manu-buddy.png"),
            Path("/usr/share/manu-buddy/sprites/idle_sit/frame_01.png"),
            Path("/usr/local/share/manu-buddy/sprites/idle_sit/frame_01.png"),
        )
    )
    return tuple(candidates)


class LinuxTrayIcon:
    """KDE Plasma 6 StatusNotifierItem tray icon backed by Gio.DBus."""

    _instance_counter = 0

    def __init__(
        self,
        *,
        icon_path: str | Path | None = None,
        fallback_icon_name: str = FALLBACK_ICON_NAME,
        snooze_presets: Sequence[int] = (15, 30, 60),
        bus: Any | None = None,
    ) -> None:
        LinuxTrayIcon._instance_counter += 1
        self._service_name = f"org.kde.StatusNotifierItem-{os.getpid()}-{LinuxTrayIcon._instance_counter}"
        self._fallback_icon_name = fallback_icon_name
        self._snooze_presets: tuple[int, ...] = tuple(int(m) for m in snooze_presets if int(m) > 0) or (15, 30, 60)
        self._injected_bus = bus

        resolved_icon = self._resolve_icon_path(icon_path)
        self._icon_pixmap: list[tuple[int, int, bytes]] = load_sni_icon_pixmap(resolved_icon)
        self._icon_name: str = "" if self._icon_pixmap else self._fallback_icon_name

        self._bus: Any | None = None
        self._sni_reg_id: int = 0
        self._menu_reg_id: int = 0
        self._owner_id: int = 0
        self._revision: int = 1
        self._started: bool = False
        self._snoozing: bool = False
        self._snooze_remaining_seconds: float | None = None

        self._on_wake: Callable[[], None] | None = None
        self._on_snooze: Callable[[int], None] | None = None
        self._on_snooze_custom: Callable[[], None] | None = None
        self._on_quit: Callable[[], None] | None = None

    @staticmethod
    def _resolve_icon_path(explicit: str | Path | None) -> Path | None:
        if explicit is not None:
            p = Path(explicit)
            if p.is_file():
                return p
        for candidate in _default_icon_candidates():
            if candidate.is_file():
                return candidate
        return None

    def set_on_wake(self, cb: Callable[[], None]) -> None:
        self._on_wake = cb

    def set_on_snooze(self, cb: Callable[[int], None]) -> None:
        self._on_snooze = cb

    def set_on_snooze_custom(self, cb: Callable[[], None]) -> None:
        self._on_snooze_custom = cb

    def set_on_quit(self, cb: Callable[[], None]) -> None:
        self._on_quit = cb

    @property
    def is_snoozing(self) -> bool:
        return self._snoozing

    def _tooltip_subtitle(self) -> str:
        if not self._snoozing:
            return "Manu desktop pet"
        rem = self._snooze_remaining_seconds
        if rem is not None and math.isfinite(rem) and rem > 0:
            if rem < 60:
                return "Manu is snoozing (<1 min left)"
            minutes = max(1, int(round(rem / 60.0)))
            return f"Manu is snoozing (~{minutes} min left)"
        return "Manu is snoozing"

    def set_snoozing(self, snoozing: bool, remaining_seconds: float | None = None) -> None:
        """Update tray tooltip and menu state when Manu enters or leaves SNOOZING."""
        snoozing = bool(snoozing)
        normalized_remaining: float | None = None
        if snoozing and remaining_seconds is not None:
            try:
                rem_f = float(remaining_seconds)
            except (TypeError, ValueError):
                rem_f = 0.0
            if math.isfinite(rem_f) and rem_f > 0:
                normalized_remaining = rem_f

        old_snoozing = self._snoozing
        old_subtitle = self._tooltip_subtitle()

        self._snoozing = snoozing
        self._snooze_remaining_seconds = normalized_remaining

        state_changed = snoozing != old_snoozing
        tooltip_changed = self._tooltip_subtitle() != old_subtitle
        if not state_changed and not tooltip_changed:
            return

        if state_changed:
            self._revision += 1

        if self._bus is not None and self._started:
            try:
                if state_changed or tooltip_changed:
                    self._bus.emit_signal(
                        None,
                        SNI_OBJECT_PATH,
                        SNI_INTERFACE,
                        "NewToolTip",
                        None,
                    )
                if state_changed:
                    self._bus.emit_signal(
                        None,
                        MENU_OBJECT_PATH,
                        MENU_INTERFACE,
                        "LayoutUpdated",
                        GLib.Variant("(ui)", (self._revision, 0)),
                    )
            except Exception:
                logger.debug("Failed to emit tray snooze state update signals", exc_info=True)

    def start(self) -> None:
        """Export StatusNotifierItem + DBusMenu on session D-Bus and register with KDE."""
        if self._started:
            return
        self._started = True

        try:
            self._bus = self._injected_bus or Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except GLib.Error as exc:
            logger.warning("Session D-Bus unavailable; system tray icon disabled: %s", exc)
            self._bus = None
            return

        try:
            sni_info = Gio.DBusNodeInfo.new_for_xml(SNI_INTROSPECTION_XML).interfaces[0]
            menu_info = Gio.DBusNodeInfo.new_for_xml(DBUSMENU_INTROSPECTION_XML).interfaces[0]

            self._sni_reg_id = self._bus.register_object(
                SNI_OBJECT_PATH,
                sni_info,
                self._on_sni_method_call,
                self._on_sni_get_property,
                None,
            )
            self._menu_reg_id = self._bus.register_object(
                MENU_OBJECT_PATH,
                menu_info,
                self._on_menu_method_call,
                self._on_menu_get_property,
                None,
            )
            if self._injected_bus is None:
                self._owner_id = Gio.bus_own_name_on_connection(
                    self._bus,
                    self._service_name,
                    Gio.BusNameOwnerFlags.NONE,
                    self._on_name_acquired,
                    None,
                )
            else:
                self._register_with_watcher()
        except Exception as exc:
            logger.warning("Failed to initialize KDE StatusNotifierItem tray: %s", exc)
            self.stop()

    def stop(self) -> None:
        """Unregister D-Bus tray objects and release bus name."""
        if self._owner_id:
            try:
                Gio.bus_unown_name(self._owner_id)
            except Exception:
                pass
            self._owner_id = 0

        if self._bus is not None:
            if self._sni_reg_id:
                try:
                    self._bus.unregister_object(self._sni_reg_id)
                except Exception:
                    pass
                self._sni_reg_id = 0
            if self._menu_reg_id:
                try:
                    self._bus.unregister_object(self._menu_reg_id)
                except Exception:
                    pass
                self._menu_reg_id = 0

        self._started = False

    def _on_name_acquired(self, connection: Any, name: str) -> None:
        self._register_with_watcher()

    def _register_with_watcher(self) -> None:
        if self._bus is None:
            return
        try:
            self._bus.call_sync(
                SNI_WATCHER_BUS,
                SNI_WATCHER_PATH,
                SNI_WATCHER_INTERFACE,
                "RegisterStatusNotifierItem",
                GLib.Variant("(s)", (self._service_name,)),
                None,
                Gio.DBusCallFlags.NONE,
                1500,
                None,
            )
        except Exception as exc:
            logger.warning("Could not register tray icon with StatusNotifierWatcher: %s", exc)

    def _menu_items(self) -> list[tuple[int, dict[str, GLib.Variant]]]:
        items: list[tuple[int, dict[str, GLib.Variant]]] = [
            (
                _MENU_ID_WAKE,
                {
                    "label": GLib.Variant(
                        "s",
                        "Wake Manu Now" if self._snoozing else "Wake Manu Now (Awake)",
                    ),
                    "enabled": GLib.Variant("b", self._snoozing),
                    "visible": GLib.Variant("b", True),
                },
            ),
            (
                _MENU_ID_SEP_1,
                {
                    "type": GLib.Variant("s", "separator"),
                    "visible": GLib.Variant("b", True),
                },
            ),
        ]
        for idx, minutes in enumerate(self._snooze_presets):
            items.append(
                (
                    _MENU_ID_SNOOZE_BASE + idx,
                    {
                        "label": GLib.Variant("s", f"Snooze {minutes} min"),
                        "enabled": GLib.Variant("b", True),
                        "visible": GLib.Variant("b", True),
                    },
                )
            )
        items.append(
            (
                _MENU_ID_SNOOZE_CUSTOM,
                {
                    "label": GLib.Variant("s", "Snooze Custom..."),
                    "enabled": GLib.Variant("b", True),
                    "visible": GLib.Variant("b", True),
                },
            )
        )
        items.append(
            (
                _MENU_ID_SEP_2,
                {
                    "type": GLib.Variant("s", "separator"),
                    "visible": GLib.Variant("b", True),
                },
            )
        )
        items.append(
            (
                _MENU_ID_QUIT,
                {
                    "label": GLib.Variant("s", "Quit"),
                    "enabled": GLib.Variant("b", True),
                    "visible": GLib.Variant("b", True),
                },
            )
        )
        return items

    def trigger_menu_item(self, item_id: int) -> bool:
        """Dispatch a menu item click by ID. Returns True if handled."""
        if item_id == _MENU_ID_WAKE:
            if self._on_wake is not None:
                self._on_wake()
            return True

        if item_id == _MENU_ID_SNOOZE_CUSTOM:
            if self._on_snooze_custom is not None:
                self._on_snooze_custom()
            return True

        snooze_idx = item_id - _MENU_ID_SNOOZE_BASE
        if 0 <= snooze_idx < len(self._snooze_presets):
            minutes = self._snooze_presets[snooze_idx]
            if self._on_snooze is not None:
                self._on_snooze(minutes)
            return True

        if item_id == _MENU_ID_QUIT:
            if self._on_quit is not None:
                self._on_quit()
            return True

        return False

    def _build_layout_tuple(
        self, parent_id: int, recursion_depth: int
    ) -> tuple[int, dict[str, GLib.Variant], list[GLib.Variant]]:
        items_map = {item_id: props for item_id, props in self._menu_items()}
        if parent_id == 0:
            root_props = {"children-display": GLib.Variant("s", "submenu")}
            children: list[GLib.Variant] = []
            if recursion_depth != 0:
                for item_id, props in self._menu_items():
                    children.append(GLib.Variant("(ia{sv}av)", (item_id, props, [])))
            return (0, root_props, children)

        props = items_map.get(parent_id, {})
        return (parent_id, props, [])

    def _on_sni_get_property(
        self,
        connection: Any,
        sender: str,
        object_path: str,
        interface_name: str,
        property_name: str,
    ) -> GLib.Variant | None:
        if property_name == "Category":
            return GLib.Variant("s", "ApplicationStatus")
        if property_name == "Id":
            return GLib.Variant("s", "manu-buddy")
        if property_name == "Title":
            return GLib.Variant("s", "Manu Desktop Buddy")
        if property_name == "Status":
            return GLib.Variant("s", "Active")
        if property_name == "WindowId":
            return GLib.Variant("i", 0)
        if property_name == "IconName":
            return GLib.Variant("s", self._icon_name)
        if property_name == "IconPixmap":
            return GLib.Variant("a(iiay)", self._icon_pixmap)
        if property_name in ("OverlayIconName", "AttentionIconName", "AttentionMovieName"):
            return GLib.Variant("s", "")
        if property_name == "ToolTip":
            subtitle = self._tooltip_subtitle()
            return GLib.Variant(
                "(sa(iiay)ss)",
                (self._icon_name, self._icon_pixmap, "Manu Desktop Buddy", subtitle),
            )
        if property_name == "ItemIsMenu":
            return GLib.Variant("b", False)
        if property_name == "Menu":
            return GLib.Variant("o", MENU_OBJECT_PATH)
        return None

    def _on_sni_method_call(
        self,
        connection: Any,
        sender: str,
        object_path: str,
        interface_name: str,
        method_name: str,
        parameters: GLib.Variant,
        invocation: Any,
    ) -> None:
        if method_name == "Activate":
            if self._on_wake is not None:
                self._on_wake()
            invocation.return_value(None)
        elif method_name in ("ContextMenu", "SecondaryActivate", "Scroll"):
            invocation.return_value(None)
        else:
            invocation.return_dbus_error(
                "org.freedesktop.DBus.Error.UnknownMethod",
                f"Unknown StatusNotifierItem method: {method_name}",
            )

    def _on_menu_get_property(
        self,
        connection: Any,
        sender: str,
        object_path: str,
        interface_name: str,
        property_name: str,
    ) -> GLib.Variant | None:
        if property_name == "Version":
            return GLib.Variant("u", 3)
        if property_name == "TextDirection":
            return GLib.Variant("s", "ltr")
        if property_name == "Status":
            return GLib.Variant("s", "normal")
        if property_name == "IconThemePath":
            return GLib.Variant("as", [])
        return None

    def _on_menu_method_call(
        self,
        connection: Any,
        sender: str,
        object_path: str,
        interface_name: str,
        method_name: str,
        parameters: GLib.Variant,
        invocation: Any,
    ) -> None:
        if method_name == "GetLayout":
            parent_id, recursion_depth, _prop_names = parameters.unpack()
            layout_tuple = self._build_layout_tuple(int(parent_id), int(recursion_depth))
            invocation.return_value(GLib.Variant("(u(ia{sv}av))", (self._revision, layout_tuple)))
            return

        if method_name == "GetGroupProperties":
            ids, _prop_names = parameters.unpack()
            items_map = {item_id: props for item_id, props in self._menu_items()}
            result = [(int(item_id), items_map.get(int(item_id), {})) for item_id in ids]
            invocation.return_value(GLib.Variant("(a(ia{sv}))", (result,)))
            return

        if method_name == "GetProperty":
            item_id, name = parameters.unpack()
            items_map = {mid: props for mid, props in self._menu_items()}
            val = items_map.get(int(item_id), {}).get(str(name), GLib.Variant("s", ""))
            invocation.return_value(GLib.Variant("(v)", (val,)))
            return

        if method_name == "Event":
            item_id, event_id, _data, _timestamp = parameters.unpack()
            if event_id == "clicked":
                self.trigger_menu_item(int(item_id))
            invocation.return_value(None)
            return

        if method_name == "EventGroup":
            (events,) = parameters.unpack()
            errors: list[int] = []
            for item_id, event_id, _data, _timestamp in events:
                if event_id == "clicked" and not self.trigger_menu_item(int(item_id)):
                    errors.append(int(item_id))
            invocation.return_value(GLib.Variant("(ai)", (errors,)))
            return

        if method_name == "AboutToShow":
            invocation.return_value(GLib.Variant("(b)", (False,)))
            return

        if method_name == "AboutToShowGroup":
            invocation.return_value(GLib.Variant("(aiai)", ([], [])))
            return

        invocation.return_dbus_error(
            "org.freedesktop.DBus.Error.UnknownMethod",
            f"Unknown DBusMenu method: {method_name}",
        )
