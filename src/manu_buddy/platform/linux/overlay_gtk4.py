"""GTK4 Layer Shell transparent click-through overlay backend for Linux Wayland.

CRITICAL INVARIANT: ``ctypes.CDLL("libgtk4-layer-shell.so.0")`` MUST execute
before ``gi.require_version("Gtk", "4.0")`` or any GTK import/initialization so
``gtk4-layer-shell`` properly binds ``zwlr_layer_shell_v1`` on Wayland.
"""

from __future__ import annotations

import ctypes

# Preload libgtk4-layer-shell BEFORE importing gi / GTK4.
try:
    ctypes.CDLL("libgtk4-layer-shell.so.0", mode=ctypes.RTLD_GLOBAL)
except OSError:
    # Keep importable in environments without gtk4-layer-shell; initialization
    # will surface a clear error when attempting to create the layer surface.
    pass

import json
import logging
import math
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk4LayerShell", "1.0")

from gi.repository import Gdk, Gio, GLib, Gtk, Gtk4LayerShell  # noqa: E402

from manu_buddy.core.models import (  # noqa: E402
    Facing,
    MonitorInfo,
    Particle,
    ParticleKind,
    Rect,
    RenderFrame,
    ScreenGeometry,
)

logger = logging.getLogger(__name__)

OVERLAY_CSS = b"""
window.manu-overlay,
window.manu-overlay > * {
    background-color: transparent;
    background: none;
    box-shadow: none;
    border: none;
}
"""

_DRAG_THRESHOLD_PX = 6.0
_DIRTY_RECT_PAD_PX = 32
_PARTICLE_BASE_RADIUS_PX = 20.0


@dataclass(frozen=True)
class _LoadedClip:
    frames: tuple[cairo.ImageSurface, ...]
    directional: bool
    canvas_width: int
    canvas_height: int
    anchor_x: int
    anchor_y: int


class Gtk4LayerOverlay:
    """Transparent full-screen Wayland ``Layer.OVERLAY`` window with click-through mask."""

    def __init__(
        self,
        *,
        application: Gtk.Application | None = None,
        snooze_presets: Sequence[int] = (15, 30, 60),
    ) -> None:
        self._application = application
        self._snooze_presets: tuple[int, ...] = (
            tuple(int(m) for m in snooze_presets if int(m) > 0) or (15, 30, 60)
        )

        self._window: Gtk.Window | None = None
        self._drawing_area: Gtk.DrawingArea | None = None
        self._popover: Gtk.PopoverMenu | None = None
        self._custom_snooze_dialog: Gtk.Window | None = None
        self._css_installed: bool = False

        self._clips: dict[str, _LoadedClip] = {}
        self._fallbacks: dict[str, str] = {}

        self._current_frame: RenderFrame | None = None
        self._last_input_region_key: tuple[bool, int, int, int, int] | None = None
        self._work_area_override: Rect | None = None

        # Multi-monitor & live display/DPI tracking
        self._selected_monitor_index: int = 0
        self._monitors_list_model: Any | None = None
        self._monitors_changed_id: int = 0
        self._bound_monitor: Gdk.Monitor | None = None
        self._monitor_geom_signal_id: int = 0
        self._monitor_scale_signal_id: int = 0

        # Dirty-rect tracking for clipped Cairo clears.
        self._last_drawn_rect: tuple[int, int, int, int] | None = None
        self._last_surface_size: tuple[int, int] | None = None
        self._force_full_clear: bool = True
        self._last_clear_was_full: bool = False
        self._last_dirty_rect: tuple[int, int, int, int] | None = None

        # Gesture tracking state for left-click vs. left-drag.
        self._drag_start_x: float = 0.0
        self._drag_start_y: float = 0.0
        self._is_dragging: bool = False
        self._drag_samples: deque[tuple[float, float, float]] = deque(maxlen=6)

        # Callbacks matching OverlayBackend protocol + v0.2 runtime controls.
        self._on_click: Callable[[float, float], None] | None = None
        self._on_drag_start: Callable[[float, float], None] | None = None
        self._on_drag_move: Callable[[float, float], None] | None = None
        self._on_drag_end: Callable[[float, float, float, float], None] | None = None
        self._on_snooze: Callable[[int], None] | None = None
        self._on_wake: Callable[[], None] | None = None
        self._on_quit: Callable[[], None] | None = None
        self._on_geometry_changed: Callable[[ScreenGeometry], None] | None = None
        self._on_nap_now: Callable[[], None] | None = None
        self._on_jump_to_window: Callable[[], None] | None = None
        self._on_jump_down: Callable[[], None] | None = None
        self._on_toggle_perching: Callable[[bool], None] | None = None
        self._on_set_scale: Callable[[float], None] | None = None
        self._on_select_monitor: Callable[[int], None] | None = None
        self._on_reload_config: Callable[[], None] | None = None

        # Runtime menu control state (synced by ManuBuddyApp)
        self._menu_is_perched: bool = False
        self._menu_can_jump_to_window: bool = False
        self._menu_enable_perching: bool = True
        self._menu_sprite_scale: float = 1.0
        self._menu_monitors: tuple[MonitorInfo, ...] = ()
        self._menu_active_monitor_index: int = 0
        self._menu_dirty: bool = True

    @property
    def window(self) -> Gtk.Window | None:
        return self._window

    def attach_application(self, application: Gtk.Application) -> None:
        """Bind a ``Gtk.Application`` and lazily ensure the overlay window exists."""
        self._application = application
        if self._window is not None and isinstance(self._window, Gtk.ApplicationWindow):
            return
        self._ensure_window()

    @staticmethod
    def _clamp_work_area(screen_rect: Rect, work_area: Rect | None) -> Rect | None:
        """Intersect ``work_area`` with ``screen_rect``; return None if disjoint or empty."""
        if work_area is None or work_area.width <= 0.0 or work_area.height <= 0.0:
            return None
        if screen_rect.width <= 0.0 or screen_rect.height <= 0.0:
            return None
        x0 = max(screen_rect.x, work_area.x)
        y0 = max(screen_rect.y, work_area.y)
        x1 = min(screen_rect.right, work_area.right)
        y1 = min(screen_rect.bottom, work_area.bottom)
        if x1 <= x0 or y1 <= y0:
            return None
        return Rect(x0, y0, x1 - x0, y1 - y0)

    def _ensure_monitors_list_listener(self) -> Any | None:
        display = Gdk.Display.get_default()
        if display is None:
            return None
        monitors = display.get_monitors()
        if monitors is None:
            return None
        if self._monitors_list_model is not monitors:
            self._disconnect_monitors_list_listener()
            self._monitors_list_model = monitors
            try:
                self._monitors_changed_id = monitors.connect(
                    "items-changed", self._on_monitors_list_changed
                )
            except Exception:
                self._monitors_changed_id = 0
        return monitors

    def _disconnect_monitors_list_listener(self) -> None:
        if self._monitors_list_model is not None and self._monitors_changed_id:
            try:
                self._monitors_list_model.disconnect(self._monitors_changed_id)
            except Exception:
                pass
        self._monitors_list_model = None
        self._monitors_changed_id = 0

    def _bind_monitor_signals(self, monitor: Gdk.Monitor | None) -> None:
        if monitor is self._bound_monitor:
            return
        self._unbind_monitor_signals()
        if monitor is None:
            return
        self._bound_monitor = monitor
        try:
            self._monitor_geom_signal_id = monitor.connect(
                "notify::geometry", self._on_monitor_property_changed
            )
            self._monitor_scale_signal_id = monitor.connect(
                "notify::scale-factor", self._on_monitor_property_changed
            )
        except Exception:
            self._monitor_geom_signal_id = 0
            self._monitor_scale_signal_id = 0

    def _unbind_monitor_signals(self) -> None:
        if self._bound_monitor is not None:
            for sig_id in (self._monitor_geom_signal_id, self._monitor_scale_signal_id):
                if sig_id:
                    try:
                        self._bound_monitor.disconnect(sig_id)
                    except Exception:
                        pass
        self._bound_monitor = None
        self._monitor_geom_signal_id = 0
        self._monitor_scale_signal_id = 0

    def _resolve_selected_gdk_monitor(self) -> tuple[Gdk.Monitor | None, int]:
        monitors = self._ensure_monitors_list_listener()
        if monitors is None:
            return None, 0
        count = monitors.get_n_items()
        if count <= 0:
            return None, 0
        idx = max(0, min(count - 1, int(self._selected_monitor_index)))
        self._selected_monitor_index = idx
        mon = monitors.get_item(idx)
        self._bind_monitor_signals(mon)
        return mon, idx

    def _on_monitor_property_changed(self, _monitor: Any, _pspec: Any) -> None:
        self._force_full_clear = True
        self._last_input_region_key = None
        self._emit_geometry_changed()

    def _on_monitors_list_changed(self, _model: Any, _pos: int, _removed: int, _added: int) -> None:
        mon, _idx = self._resolve_selected_gdk_monitor()
        self._work_area_override = None
        self._force_full_clear = True
        self._last_input_region_key = None
        if self._window is not None and mon is not None and Gtk4LayerShell.is_supported():
            try:
                was_visible = self._window.get_visible()
                if was_visible:
                    self._window.set_visible(False)
                Gtk4LayerShell.set_monitor(self._window, mon)
                if was_visible:
                    self._window.set_visible(True)
            except Exception:
                logger.debug("Failed to rebind monitor on items-changed", exc_info=True)
        self._emit_geometry_changed()

    def _emit_geometry_changed(self) -> None:
        if self._on_geometry_changed is not None:
            try:
                self._on_geometry_changed(self.get_screen_geometry())
            except Exception:
                logger.exception("Error dispatching Linux geometry change")

    def list_monitors(self) -> list[MonitorInfo]:
        """Return all attached GDK monitors in index order."""
        monitors = self._ensure_monitors_list_listener()
        if monitors is None:
            return []
        result: list[MonitorInfo] = []
        count = monitors.get_n_items()
        for i in range(count):
            mon = monitors.get_item(i)
            if mon is None:
                continue
            geom = mon.get_geometry()
            w = float(geom.width) if geom.width > 0 else 1920.0
            h = float(geom.height) if geom.height > 0 else 1080.0
            rect = Rect(float(geom.x), float(geom.y), w, h)
            scale = float(max(1, mon.get_scale_factor()))
            connector = (
                (mon.get_connector() if hasattr(mon, "get_connector") else None)
                or (mon.get_model() if hasattr(mon, "get_model") else None)
                or f"Display {i + 1}"
            )
            label = f"Monitor {i + 1} ({connector} {int(w)}x{int(h)})"
            result.append(
                MonitorInfo(
                    index=i,
                    name=label,
                    screen=rect,
                    work_area=rect,
                    scale_factor=scale,
                    is_primary=(i == 0),
                )
            )
        return result

    def get_selected_monitor_index(self) -> int:
        return self._selected_monitor_index

    def set_monitor(self, index: int) -> ScreenGeometry:
        """Bind Manu's Wayland layer surface to monitor ``index`` and return its geometry."""
        self._selected_monitor_index = max(0, int(index))
        mon, _resolved_idx = self._resolve_selected_gdk_monitor()
        self._work_area_override = None
        self._force_full_clear = True
        self._last_input_region_key = None

        if self._window is not None and mon is not None and Gtk4LayerShell.is_supported():
            try:
                was_visible = self._window.get_visible()
                if was_visible:
                    self._window.set_visible(False)
                Gtk4LayerShell.set_monitor(self._window, mon)
                if was_visible:
                    self._window.set_visible(True)
            except Exception:
                logger.warning("Failed to move layer surface to monitor %d", index, exc_info=True)

        return self.get_screen_geometry()

    def _get_monitor_geometry(self) -> tuple[Rect, float]:
        """Return ``(screen_rect, scale_factor)`` for Manu's active monitor."""
        screen_rect = Rect(0.0, 0.0, 1920.0, 1080.0)
        scale_factor = 1.0

        monitor, _idx = self._resolve_selected_gdk_monitor()
        if monitor is None:
            display = Gdk.Display.get_default()
            if self._window is not None:
                surface = self._window.get_surface()
                if surface is not None and display is not None:
                    monitor = display.get_monitor_at_surface(surface)

        if monitor is not None:
            geom = monitor.get_geometry()
            if geom.width > 0 and geom.height > 0:
                screen_rect = Rect(
                    float(geom.x),
                    float(geom.y),
                    float(geom.width),
                    float(geom.height),
                )
            scale_factor = float(max(1, monitor.get_scale_factor()))

        return screen_rect, scale_factor

    def set_work_area(self, work_area: Rect | None) -> None:
        """Update cached usable work area (supplied by KWin WindowTracker).

        Ignores work areas belonging to other monitors (disjoint from Manu's monitor)
        and clamps intersecting work areas within Manu's monitor bounds.
        """
        if work_area is None:
            self._work_area_override = None
            return
        screen_rect, _ = self._get_monitor_geometry()
        clamped = self._clamp_work_area(screen_rect, work_area)
        if clamped is None:
            logger.debug(
                "Ignoring work_area %s that does not intersect monitor %s",
                work_area,
                screen_rect,
            )
            return
        self._work_area_override = clamped

    def load_manifest(self, manifest_path: str) -> None:
        """Pre-decode all PNG frames referenced in ``manifest.json`` into Cairo surfaces."""
        path = Path(manifest_path).resolve()
        data = json.loads(path.read_text(encoding="utf-8"))
        base_dir = path.parent

        loaded: dict[str, _LoadedClip] = {}
        raw_clips = data.get("clips", {})
        for clip_name, clip_meta in raw_clips.items():
            surfaces: list[cairo.ImageSurface] = []
            for rel_frame in clip_meta.get("frames", []):
                frame_file = base_dir / rel_frame
                if not frame_file.is_file():
                    logger.warning("Missing sprite frame %s for clip %r", frame_file, clip_name)
                    continue
                try:
                    surfaces.append(cairo.ImageSurface.create_from_png(str(frame_file)))
                except Exception as exc:
                    logger.warning("Failed to decode PNG %s: %s", frame_file, exc)

            if surfaces:
                loaded[clip_name] = _LoadedClip(
                    frames=tuple(surfaces),
                    directional=bool(clip_meta.get("directional", False)),
                    canvas_width=int(clip_meta.get("canvas_width", surfaces[0].get_width())),
                    canvas_height=int(clip_meta.get("canvas_height", surfaces[0].get_height())),
                    anchor_x=int(clip_meta.get("anchor_x", surfaces[0].get_width() // 2)),
                    anchor_y=int(clip_meta.get("anchor_y", surfaces[0].get_height())),
                )

        self._clips = loaded
        self._fallbacks = {
            str(k): str(v) for k, v in data.get("fallbacks", {}).items() if k and v
        }
        logger.info("Preloaded %d sprite clips from %s", len(self._clips), path)

    def _surface_origin(self) -> tuple[float, float]:
        """Return global top-left ``(x, y)`` origin of Manu's currently bound monitor."""
        screen_rect, _ = self._get_monitor_geometry()
        return screen_rect.x, screen_rect.y

    def render(self, frame: RenderFrame) -> None:
        """Update overlay visibility, click-through input region, and redraw if dirty."""
        self._ensure_window()
        if self._window is None or self._drawing_area is None:
            return

        previous = self._current_frame
        self._current_frame = frame

        if previous is None or previous.visible != frame.visible:
            self._force_full_clear = True
            if not frame.visible:
                self._last_drawn_rect = None

        if not frame.visible:
            self._update_input_region(visible=False, x=0, y=0, width=0, height=0)
            if self._window.get_visible():
                self._window.set_visible(False)
            return

        if not self._window.get_visible():
            self._window.set_visible(True)

        ox, oy = self._surface_origin()
        local_x = frame.x - ox
        local_y = frame.y - oy

        if self._is_dragging:
            # Keep a full-surface input region for the duration of an active drag
            # so rapid pointer motion never churns Wayland input regions or outruns Manu.
            drag_w = self._drawing_area.get_width() or max(1, int(math.ceil(local_x + frame.width)))
            drag_h = self._drawing_area.get_height() or max(1, int(math.ceil(local_y + frame.height)))
            self._update_input_region(visible=True, x=0, y=0, width=drag_w, height=drag_h)
        else:
            self._update_input_region(
                visible=True,
                x=int(math.floor(local_x)),
                y=int(math.floor(local_y)),
                width=max(1, int(math.ceil(frame.width))),
                height=max(1, int(math.ceil(frame.height))),
            )

        if previous != frame:
            self._drawing_area.queue_draw()

    def get_screen_geometry(self) -> ScreenGeometry:
        """Return monitor bounds and usable work area in logical screen coordinates."""
        screen_rect, scale_factor = self._get_monitor_geometry()
        clamped = self._clamp_work_area(screen_rect, self._work_area_override)
        work_area = clamped if clamped is not None else screen_rect
        return ScreenGeometry(screen=screen_rect, work_area=work_area, scale_factor=scale_factor)

    def set_on_click(self, cb: Callable[[float, float], None]) -> None:
        self._on_click = cb

    def set_on_drag_start(self, cb: Callable[[float, float], None]) -> None:
        self._on_drag_start = cb

    def set_on_drag_move(self, cb: Callable[[float, float], None]) -> None:
        self._on_drag_move = cb

    def set_on_drag_end(self, cb: Callable[[float, float, float, float], None]) -> None:
        self._on_drag_end = cb

    def set_on_snooze(self, cb: Callable[[int], None]) -> None:
        self._on_snooze = cb

    def set_on_wake(self, cb: Callable[[], None]) -> None:
        self._on_wake = cb

    def set_on_quit(self, cb: Callable[[], None]) -> None:
        self._on_quit = cb

    def set_on_geometry_changed(self, cb: Callable[[ScreenGeometry], None]) -> None:
        self._on_geometry_changed = cb

    def set_on_nap_now(self, cb: Callable[[], None]) -> None:
        self._on_nap_now = cb

    def set_on_jump_to_window(self, cb: Callable[[], None]) -> None:
        self._on_jump_to_window = cb

    def set_on_jump_down(self, cb: Callable[[], None]) -> None:
        self._on_jump_down = cb

    def set_on_toggle_perching(self, cb: Callable[[bool], None]) -> None:
        self._on_toggle_perching = cb

    def set_on_set_scale(self, cb: Callable[[float], None]) -> None:
        self._on_set_scale = cb

    def set_on_select_monitor(self, cb: Callable[[int], None]) -> None:
        self._on_select_monitor = cb

    def set_on_reload_config(self, cb: Callable[[], None]) -> None:
        self._on_reload_config = cb

    def set_controls_state(
        self,
        *,
        is_perched: bool,
        can_jump_to_window: bool,
        enable_perching: bool,
        sprite_scale: float,
        monitors: Sequence[MonitorInfo],
        active_monitor_index: int,
    ) -> None:
        self._menu_is_perched = bool(is_perched)
        self._menu_can_jump_to_window = bool(can_jump_to_window)
        self._menu_enable_perching = bool(enable_perching)
        self._menu_sprite_scale = float(sprite_scale)
        self._menu_monitors = tuple(monitors)
        self._menu_active_monitor_index = int(active_monitor_index)
        self._menu_dirty = True

    def close(self) -> None:
        """Close the overlay window, monitor listeners, and any open custom snooze dialog."""
        self._unbind_monitor_signals()
        self._disconnect_monitors_list_listener()
        if self._custom_snooze_dialog is not None:
            self._custom_snooze_dialog.close()
            self._custom_snooze_dialog = None
        if self._popover is not None:
            self._popover.unparent()
            self._popover = None
        if self._window is not None:
            self._window.close()
            self._window = None
            self._drawing_area = None

    # ------------------------------------------------------------------
    # Internal GTK4 / LayerShell setup
    # ------------------------------------------------------------------

    def _ensure_window(self) -> None:
        if self._window is not None:
            return

        if self._application is not None:
            window: Gtk.Window = Gtk.ApplicationWindow(application=self._application)
        else:
            window = Gtk.Window()

        window.set_title("Manu Desktop Buddy")
        window.set_decorated(False)
        # Keep resizable=True so GTK4 honors zwlr_layer_surface_v1.configure dimensions
        # instead of clamping the surface buffer to its 200x200 default size.
        window.set_resizable(True)
        window.add_css_class("manu-overlay")

        self._install_css()

        if Gtk4LayerShell.is_supported():
            Gtk4LayerShell.init_for_window(window)
            Gtk4LayerShell.set_namespace(window, "manu-buddy")
            Gtk4LayerShell.set_layer(window, Gtk4LayerShell.Layer.OVERLAY)
            selected_mon, _ = self._resolve_selected_gdk_monitor()
            if selected_mon is not None:
                Gtk4LayerShell.set_monitor(window, selected_mon)
            for edge in (
                Gtk4LayerShell.Edge.TOP,
                Gtk4LayerShell.Edge.BOTTOM,
                Gtk4LayerShell.Edge.LEFT,
                Gtk4LayerShell.Edge.RIGHT,
            ):
                Gtk4LayerShell.set_anchor(window, edge, True)
            # -1 spans the full output (matching screen coordinates 1:1 even with
            # side/bottom panels) while reserving zero exclusive space of our own.
            Gtk4LayerShell.set_exclusive_zone(window, -1)
            Gtk4LayerShell.set_keyboard_mode(window, Gtk4LayerShell.KeyboardMode.NONE)
        else:
            logger.warning("Gtk4LayerShell is not supported on this display backend")

        drawing_area = Gtk.DrawingArea()
        drawing_area.set_hexpand(True)
        drawing_area.set_vexpand(True)
        drawing_area.set_draw_func(self._on_draw)

        self._attach_gestures(drawing_area)
        self._setup_context_menu(window, drawing_area)

        window.set_child(drawing_area)
        window.connect("map", self._on_window_mapped)
        window.connect("realize", self._on_window_mapped)

        self._window = window
        self._drawing_area = drawing_area

    def _install_css(self) -> None:
        if self._css_installed:
            return
        display = Gdk.Display.get_default()
        if display is None:
            return
        provider = Gtk.CssProvider()
        if hasattr(provider, "load_from_string"):
            provider.load_from_string(OVERLAY_CSS.decode("utf-8"))
        else:
            provider.load_from_data(OVERLAY_CSS)
        Gtk.StyleContext.add_provider_for_display(
            display,
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )
        self._css_installed = True

    def _on_window_mapped(self, _widget: Gtk.Widget) -> None:
        # Force-apply the current click-through input region as soon as the Gdk.Surface exists.
        self._last_input_region_key = None
        self._force_full_clear = True
        frame = self._current_frame
        if frame is not None and frame.visible:
            ox, oy = self._surface_origin()
            self._update_input_region(
                visible=True,
                x=int(math.floor(frame.x - ox)),
                y=int(math.floor(frame.y - oy)),
                width=max(1, int(math.ceil(frame.width))),
                height=max(1, int(math.ceil(frame.height))),
            )
        else:
            self._update_input_region(visible=False, x=0, y=0, width=0, height=0)

    def _update_input_region(
        self,
        *,
        visible: bool,
        x: int,
        y: int,
        width: int,
        height: int,
    ) -> None:
        if self._window is None:
            return
        surface = self._window.get_surface()
        if surface is None:
            return

        key = (visible, x, y, width, height)
        if key == self._last_input_region_key:
            return
        self._last_input_region_key = key

        if not visible or width <= 0 or height <= 0:
            surface.set_input_region(cairo.Region())
        else:
            manu_rect = cairo.RectangleInt(x, y, width, height)
            surface.set_input_region(cairo.Region(manu_rect))

    # ------------------------------------------------------------------
    # Input gestures & context menu
    # ------------------------------------------------------------------

    def _attach_gestures(self, widget: Gtk.Widget) -> None:
        drag = Gtk.GestureDrag()
        drag.set_button(Gdk.BUTTON_PRIMARY)
        drag.connect("drag-begin", self._on_gesture_drag_begin)
        drag.connect("drag-update", self._on_gesture_drag_update)
        drag.connect("drag-end", self._on_gesture_drag_end)
        drag.connect("cancel", self._on_gesture_drag_cancel)
        widget.add_controller(drag)

        right_click = Gtk.GestureClick()
        right_click.set_button(Gdk.BUTTON_SECONDARY)
        right_click.connect("pressed", self._on_right_click_pressed)
        widget.add_controller(right_click)

    def _on_gesture_drag_begin(self, _gesture: Gtk.GestureDrag, start_x: float, start_y: float) -> None:
        ox, oy = self._surface_origin()
        self._drag_start_x = float(start_x) + ox
        self._drag_start_y = float(start_y) + oy
        self._is_dragging = False
        self._drag_samples.clear()
        self._drag_samples.append((time.monotonic(), self._drag_start_x, self._drag_start_y))

    def _on_gesture_drag_update(self, _gesture: Gtk.GestureDrag, offset_x: float, offset_y: float) -> None:
        cur_x = self._drag_start_x + float(offset_x)
        cur_y = self._drag_start_y + float(offset_y)
        self._drag_samples.append((time.monotonic(), cur_x, cur_y))

        if not self._is_dragging:
            if math.hypot(offset_x, offset_y) < _DRAG_THRESHOLD_PX:
                return
            self._is_dragging = True
            if self._on_drag_start is not None:
                self._on_drag_start(self._drag_start_x, self._drag_start_y)

        if self._on_drag_move is not None:
            self._on_drag_move(cur_x, cur_y)

    def _on_gesture_drag_end(self, _gesture: Gtk.GestureDrag, offset_x: float, offset_y: float) -> None:
        end_x = self._drag_start_x + float(offset_x)
        end_y = self._drag_start_y + float(offset_y)

        if self._is_dragging:
            self._is_dragging = False
            vx, vy = self._compute_drag_velocity()
            if self._on_drag_end is not None:
                self._on_drag_end(end_x, end_y, vx, vy)
        else:
            if self._on_click is not None:
                self._on_click(self._drag_start_x, self._drag_start_y)

        self._drag_samples.clear()

    def _on_gesture_drag_cancel(self, _gesture: Gtk.GestureDrag, _sequence: Any) -> None:
        was_dragging = self._is_dragging
        self._is_dragging = False
        self._drag_samples.clear()
        if was_dragging and self._on_drag_end is not None:
            self._on_drag_end(self._drag_start_x, self._drag_start_y, 0.0, 0.0)
        elif self._current_frame is not None and self._current_frame.visible:
            f = self._current_frame
            ox, oy = self._surface_origin()
            self._update_input_region(
                visible=True,
                x=int(math.floor(f.x - ox)),
                y=int(math.floor(f.y - oy)),
                width=max(1, int(math.ceil(f.width))),
                height=max(1, int(math.ceil(f.height))),
            )

    def _compute_drag_velocity(self) -> tuple[float, float]:
        if len(self._drag_samples) < 2:
            return 0.0, 0.0
        now = time.monotonic()
        recent = [s for s in self._drag_samples if (now - s[0]) <= 0.08]
        if len(recent) < 2:
            return 0.0, 0.0
        t0, x0, y0 = recent[0]
        t1, x1, y1 = recent[-1]
        dt = t1 - t0
        if dt <= 1e-4:
            return 0.0, 0.0
        return (x1 - x0) / dt, (y1 - y0) / dt

    def _setup_context_menu(self, window: Gtk.Window, parent: Gtk.Widget) -> None:
        action_group = Gio.SimpleActionGroup()

        for name, cb in (
            ("nap-now", self._on_action_nap_now),
            ("jump-window", self._on_action_jump_to_window),
            ("jump-down", self._on_action_jump_down),
            ("toggle-perching", self._on_action_toggle_perching),
            ("snooze-custom", self._on_action_snooze_custom),
            ("reload-config", self._on_action_reload_config),
            ("quit", self._on_action_quit),
        ):
            act = Gio.SimpleAction.new(name, None)
            act.connect("activate", cb)
            action_group.add_action(act)

        scale_action = Gio.SimpleAction.new("set-scale", GLib.VariantType.new("d"))
        scale_action.connect("activate", self._on_action_set_scale)
        action_group.add_action(scale_action)

        monitor_action = Gio.SimpleAction.new("set-monitor", GLib.VariantType.new("i"))
        monitor_action.connect("activate", self._on_action_set_monitor)
        action_group.add_action(monitor_action)

        snooze_action = Gio.SimpleAction.new("snooze", GLib.VariantType.new("i"))
        snooze_action.connect("activate", self._on_action_snooze)
        action_group.add_action(snooze_action)

        window.insert_action_group("manu", action_group)

        popover = Gtk.PopoverMenu.new_from_model(self._build_context_menu_model())
        popover.set_parent(parent)
        popover.set_has_arrow(False)
        popover.set_autohide(True)
        self._popover = popover
        self._menu_dirty = False

    def _build_context_menu_model(self) -> Gio.Menu:
        root_menu = Gio.Menu()

        actions_section = Gio.Menu()
        actions_section.append("Take a Nap", "manu.nap-now")
        if self._menu_is_perched:
            actions_section.append("Jump Down", "manu.jump-down")
        elif self._menu_can_jump_to_window:
            actions_section.append("Jump to Window", "manu.jump-window")
        root_menu.append_section("Actions", actions_section)

        behavior_section = Gio.Menu()
        floor_only = not self._menu_enable_perching
        floor_label = "✓ Floor Only (No Perching)" if floor_only else "Floor Only (No Perching)"
        behavior_section.append(floor_label, "manu.toggle-perching")
        for label, scale_val in (("Small (75%)", 0.75), ("Medium (100%)", 1.0), ("Large (125%)", 1.25)):
            active = abs(self._menu_sprite_scale - scale_val) < 0.08
            prefix = "● " if active else "   "
            item = Gio.MenuItem.new(f"Size: {prefix}{label}", None)
            item.set_action_and_target_value("manu.set-scale", GLib.Variant("d", scale_val))
            behavior_section.append_item(item)
        root_menu.append_section("Behavior", behavior_section)

        if len(self._menu_monitors) > 1:
            mon_section = Gio.Menu()
            for mon in self._menu_monitors:
                active = mon.index == self._menu_active_monitor_index
                prefix = "● " if active else "   "
                item = Gio.MenuItem.new(f"{prefix}{mon.name}", None)
                item.set_action_and_target_value("manu.set-monitor", GLib.Variant("i", mon.index))
                mon_section.append_item(item)
            root_menu.append_section("Monitor", mon_section)

        snooze_section = Gio.Menu()
        for minutes in self._snooze_presets:
            item = Gio.MenuItem.new(f"Snooze {minutes} min", None)
            item.set_action_and_target_value("manu.snooze", GLib.Variant("i", minutes))
            snooze_section.append_item(item)
        snooze_section.append("Snooze Custom...", "manu.snooze-custom")
        root_menu.append_section("Snooze", snooze_section)

        app_section = Gio.Menu()
        app_section.append("Reload Config", "manu.reload-config")
        app_section.append("Quit", "manu.quit")
        root_menu.append_section(None, app_section)

        return root_menu

    def _on_right_click_pressed(
        self,
        _gesture: Gtk.GestureClick,
        _n_press: int,
        x: float,
        y: float,
    ) -> None:
        if self._popover is None:
            return
        if self._menu_dirty:
            self._popover.set_menu_model(self._build_context_menu_model())
            self._menu_dirty = False
        draw_h = self._drawing_area.get_height() if self._drawing_area is not None else 0
        if draw_h > 0 and y > draw_h * 0.5:
            self._popover.set_position(Gtk.PositionType.TOP)
        else:
            self._popover.set_position(Gtk.PositionType.BOTTOM)
        rect = Gdk.Rectangle()
        rect.x = int(round(x))
        rect.y = int(round(y))
        rect.width = 1
        rect.height = 1
        self._popover.set_pointing_to(rect)
        self._popover.popup()

    def _on_action_nap_now(self, _action: Gio.SimpleAction, _param: GLib.Variant | None) -> None:
        if self._on_nap_now is not None:
            self._on_nap_now()

    def _on_action_jump_to_window(self, _action: Gio.SimpleAction, _param: GLib.Variant | None) -> None:
        if self._on_jump_to_window is not None:
            self._on_jump_to_window()

    def _on_action_jump_down(self, _action: Gio.SimpleAction, _param: GLib.Variant | None) -> None:
        if self._on_jump_down is not None:
            self._on_jump_down()

    def _on_action_toggle_perching(self, _action: Gio.SimpleAction, _param: GLib.Variant | None) -> None:
        if self._on_toggle_perching is not None:
            self._on_toggle_perching(not self._menu_enable_perching)

    def _on_action_set_scale(self, _action: Gio.SimpleAction, param: GLib.Variant | None) -> None:
        if param is not None and self._on_set_scale is not None:
            self._on_set_scale(float(param.get_double()))

    def _on_action_set_monitor(self, _action: Gio.SimpleAction, param: GLib.Variant | None) -> None:
        if param is not None and self._on_select_monitor is not None:
            self._on_select_monitor(int(param.get_int32()))

    def _on_action_reload_config(self, _action: Gio.SimpleAction, _param: GLib.Variant | None) -> None:
        if self._on_reload_config is not None:
            self._on_reload_config()

    def _on_action_snooze(self, _action: Gio.SimpleAction, param: GLib.Variant | None) -> None:
        if param is None:
            return
        minutes = int(param.get_int32())
        if minutes > 0 and self._on_snooze is not None:
            self._on_snooze(minutes)

    def _on_action_snooze_custom(self, _action: Gio.SimpleAction, _param: GLib.Variant | None) -> None:
        self.show_custom_snooze_dialog()

    def _on_action_quit(self, _action: Gio.SimpleAction, _param: GLib.Variant | None) -> None:
        if self._on_quit is not None:
            self._on_quit()

    def show_custom_snooze_dialog(self) -> None:
        """Present a small modal-style window to choose a custom snooze duration."""
        if self._custom_snooze_dialog is not None:
            self._custom_snooze_dialog.present()
            return

        dialog = Gtk.Window(title="Snooze Manu")
        if self._application is not None:
            dialog.set_application(self._application)
        dialog.set_resizable(False)
        dialog.set_default_size(260, 120)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_margin_top(16)
        box.set_margin_bottom(16)
        box.set_margin_start(16)
        box.set_margin_end(16)

        label = Gtk.Label(label="Snooze duration (minutes):")
        label.set_xalign(0.0)
        box.append(label)

        adjustment = Gtk.Adjustment(value=20, lower=1, upper=720, step_increment=5, page_increment=15)
        spin = Gtk.SpinButton(adjustment=adjustment, climb_rate=1.0, digits=0)
        spin.set_numeric(True)
        box.append(spin)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btn_row.set_halign(Gtk.Align.END)

        cancel_btn = Gtk.Button(label="Cancel")
        confirm_btn = Gtk.Button(label="Snooze")
        confirm_btn.add_css_class("suggested-action")
        btn_row.append(cancel_btn)
        btn_row.append(confirm_btn)
        box.append(btn_row)

        def _cleanup(*_args: Any) -> None:
            self._custom_snooze_dialog = None

        def _on_cancel(*_args: Any) -> None:
            dialog.close()

        def _on_confirm(*_args: Any) -> None:
            if hasattr(spin, "update"):
                spin.update()
            minutes = max(1, int(spin.get_value()))
            dialog.close()
            if self._on_snooze is not None:
                self._on_snooze(minutes)

        key_controller = Gtk.EventControllerKey()

        def _on_key_pressed(
            _ctrl: Gtk.EventControllerKey,
            keyval: int,
            _keycode: int,
            _state: Gdk.ModifierType,
        ) -> bool:
            if keyval == Gdk.KEY_Escape:
                dialog.close()
                return True
            return False

        key_controller.connect("key-pressed", _on_key_pressed)
        dialog.add_controller(key_controller)

        spin.connect("activate", _on_confirm)
        cancel_btn.connect("clicked", _on_cancel)
        confirm_btn.connect("clicked", _on_confirm)
        dialog.connect("close-request", lambda _w: (_cleanup(), False)[1])
        dialog.connect("destroy", _cleanup)

        dialog.set_child(box)
        self._custom_snooze_dialog = dialog
        dialog.present()
        spin.grab_focus()

    _show_custom_snooze_dialog = show_custom_snooze_dialog

    # ------------------------------------------------------------------
    # Cairo rendering
    # ------------------------------------------------------------------

    def _resolve_clip(self, clip_name: str) -> _LoadedClip | None:
        if not self._clips:
            return None
        visited: set[str] = set()
        current = clip_name
        while current and current not in visited:
            visited.add(current)
            clip = self._clips.get(current)
            if clip is not None:
                return clip
            current = self._fallbacks.get(current, "")
        return self._clips.get("idle_sit") or next(iter(self._clips.values()))

    @staticmethod
    def _compute_frame_bounds(
        frame: RenderFrame | None,
        surface_w: int,
        surface_h: int,
        *,
        pad: int = _DIRTY_RECT_PAD_PX,
        origin_x: float = 0.0,
        origin_y: float = 0.0,
    ) -> tuple[int, int, int, int] | None:
        """Compute padded integer bounding box covering sprite and particles, clamped to surface."""
        if frame is None or not frame.visible:
            return None

        min_x = float(frame.x) - origin_x
        min_y = float(frame.y) - origin_y
        max_x = float(frame.x + frame.width) - origin_x
        max_y = float(frame.y + frame.height) - origin_y

        for particle in frame.particles:
            radius = _PARTICLE_BASE_RADIUS_PX * max(0.2, float(particle.scale))
            px = float(particle.x) - origin_x
            py = float(particle.y) - origin_y
            min_x = min(min_x, px - radius)
            min_y = min(min_y, py - radius)
            max_x = max(max_x, px + radius)
            max_y = max(max_y, py + radius)

        x0 = int(math.floor(min_x)) - pad
        y0 = int(math.floor(min_y)) - pad
        x1 = int(math.ceil(max_x)) + pad
        y1 = int(math.ceil(max_y)) + pad

        if surface_w > 0 and surface_h > 0:
            x0 = max(0, min(surface_w, x0))
            y0 = max(0, min(surface_h, y0))
            x1 = max(0, min(surface_w, x1))
            y1 = max(0, min(surface_h, y1))

        if x1 <= x0 or y1 <= y0:
            return None
        return (x0, y0, x1 - x0, y1 - y0)

    @staticmethod
    def _union_rects(
        a: tuple[int, int, int, int] | None,
        b: tuple[int, int, int, int] | None,
    ) -> tuple[int, int, int, int] | None:
        if a is None:
            return b
        if b is None:
            return a
        ax, ay, aw, ah = a
        bx, by, bw, bh = b
        x0 = min(ax, bx)
        y0 = min(ay, by)
        x1 = max(ax + aw, bx + bw)
        y1 = max(ay + ah, by + bh)
        if x1 <= x0 or y1 <= y0:
            return None
        return (x0, y0, x1 - x0, y1 - y0)

    def _on_draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, width: int, height: int) -> None:
        frame = self._current_frame
        ox, oy = self._surface_origin()
        size_changed = self._last_surface_size != (width, height)
        curr_bounds = self._compute_frame_bounds(frame, width, height, origin_x=ox, origin_y=oy)

        needs_full_clear = (
            self._force_full_clear
            or size_changed
            or width <= 0
            or height <= 0
            or frame is None
            or not frame.visible
            or self._last_drawn_rect is None
        )

        if needs_full_clear:
            cr.save()
            cr.set_operator(cairo.OPERATOR_CLEAR)
            cr.paint()
            cr.restore()
            self._last_clear_was_full = True
            self._last_dirty_rect = (0, 0, width, height) if (width > 0 and height > 0) else None
        else:
            dirty_rect = self._union_rects(self._last_drawn_rect, curr_bounds)
            self._last_clear_was_full = False
            self._last_dirty_rect = dirty_rect
            if dirty_rect is not None:
                dx, dy, dw, dh = dirty_rect
                cr.save()
                cr.rectangle(dx, dy, dw, dh)
                cr.clip()
                cr.set_operator(cairo.OPERATOR_CLEAR)
                cr.paint()
                cr.restore()

        self._last_surface_size = (width, height)

        if frame is None or not frame.visible:
            self._last_drawn_rect = None
            self._force_full_clear = True
            return

        self._last_drawn_rect = curr_bounds
        self._force_full_clear = False

        clip = self._resolve_clip(frame.clip_name)
        if clip is not None:
            surface = clip.frames[frame.frame_index % len(clip.frames)]
            surf_w = max(1, surface.get_width())
            surf_h = max(1, surface.get_height())
            sx = frame.width / surf_w
            sy = frame.height / surf_h
            draw_x = frame.x - ox
            draw_y = frame.y - oy

            cr.save()
            if clip.directional and frame.facing == Facing.LEFT:
                cr.translate(draw_x + frame.width, draw_y)
                cr.scale(-sx, sy)
            else:
                cr.translate(draw_x, draw_y)
                cr.scale(sx, sy)
            cr.set_source_surface(surface, 0.0, 0.0)
            cr.get_source().set_filter(cairo.FILTER_GOOD)
            cr.paint()
            cr.restore()

        for particle in frame.particles:
            self._draw_particle(cr, particle, origin_x=ox, origin_y=oy)

    def _draw_particle(
        self,
        cr: cairo.Context,
        particle: Particle,
        *,
        origin_x: float = 0.0,
        origin_y: float = 0.0,
    ) -> None:
        alpha = max(0.0, min(1.0, float(particle.alpha)))
        scale = max(0.2, float(particle.scale))
        if alpha <= 0.01:
            return

        cr.save()
        cr.translate(particle.x - origin_x, particle.y - origin_y)
        cr.scale(scale, scale)

        if particle.kind == ParticleKind.ZZZ:
            self._draw_zzz(cr, alpha)
        elif particle.kind == ParticleKind.HEART:
            self._draw_heart(cr, alpha)
        elif particle.kind == ParticleKind.ANGER:
            self._draw_anger(cr, alpha)

        cr.restore()

    @staticmethod
    def _draw_zzz(cr: cairo.Context, alpha: float) -> None:
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(18.0)
        ext = cr.text_extents("Z")
        cr.move_to(-ext.width / 2.0, ext.height / 2.0)
        cr.text_path("Z")
        cr.set_line_width(3.0)
        cr.set_source_rgba(0.18, 0.16, 0.28, alpha)
        cr.stroke_preserve()
        cr.set_source_rgba(0.92, 0.94, 1.0, alpha)
        cr.fill()

    @staticmethod
    def _draw_heart(cr: cairo.Context, alpha: float) -> None:
        cr.new_path()
        cr.move_to(0.0, 8.0)
        cr.curve_to(-12.0, -2.0, -12.0, -12.0, 0.0, -4.0)
        cr.curve_to(12.0, -12.0, 12.0, -2.0, 0.0, 8.0)
        cr.close_path()
        cr.set_source_rgba(1.0, 0.36, 0.54, alpha)
        cr.fill_preserve()
        cr.set_line_width(1.8)
        cr.set_source_rgba(0.32, 0.10, 0.16, alpha)
        cr.stroke()

    @staticmethod
    def _draw_anger(cr: cairo.Context, alpha: float) -> None:
        # Classic 4-corner comic anger vein symbol.
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        for sx, sy in ((-1.0, -1.0), (1.0, -1.0), (-1.0, 1.0), (1.0, 1.0)):
            cr.new_path()
            cr.move_to(sx * 9.0, sy * 2.5)
            cr.curve_to(sx * 4.5, sy * 2.5, sx * 2.5, sy * 4.5, sx * 2.5, sy * 9.0)
            cr.set_line_width(4.2)
            cr.set_source_rgba(0.30, 0.06, 0.06, alpha)
            cr.stroke_preserve()
            cr.set_line_width(2.2)
            cr.set_source_rgba(1.0, 0.24, 0.19, alpha)
            cr.stroke()
