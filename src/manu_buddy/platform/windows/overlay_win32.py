"""Native Win32 UpdateLayeredWindow click-through overlay backend for Windows 11.

Uses a tight, per-pixel alpha layered popup window (``WS_EX_LAYERED | WS_EX_TOPMOST |
WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE``). Windows automatically passes clicks straight
through any transparent (``alpha == 0``) pixel while delivering clicks, drags, and
right-click menus on Manu's opaque pixels without ever stealing focus or appearing in
the Taskbar / Alt-Tab.
"""

from __future__ import annotations

import ctypes
import json
import logging
import math
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Any, Callable, Sequence

from PIL import Image, ImageDraw, ImageFont

from manu_buddy.core.models import (
    Facing,
    MonitorInfo,
    Particle,
    ParticleKind,
    PetState,
    Rect,
    RenderFrame,
    ScreenGeometry,
)
from manu_buddy.platform.windows import win32_api as w32

logger = logging.getLogger(__name__)

_OVERLAY_CLASS_NAME = "ManuDesktopBuddyOverlayWindow"
_DIALOG_CLASS_NAME = "ManuDesktopBuddySnoozeDialog"

_DRAG_THRESHOLD_PX = 6.0
_DRAG_SAMPLE_WINDOW_S = 0.12
_DRAG_MAX_RELEASE_IDLE_S = 0.08
_MAX_THROW_SPEED_PX_S = 2400.0
_PARTICLE_HALF_EXTENT_PX = 24

_CMD_WAKE = 1001
_CMD_SNOOZE_CUSTOM = 1002
_CMD_QUIT = 1003
_CMD_NAP = 1004
_CMD_JUMP_WINDOW = 1005
_CMD_JUMP_DOWN = 1006
_CMD_FLOOR_ONLY = 1007
_CMD_RELOAD_CONFIG = 1008
_CMD_SNOOZE_BASE = 2000
_CMD_SIZE_BASE = 2100
_CMD_MONITOR_BASE = 2200

_SIZE_OPTIONS: tuple[tuple[str, float], ...] = (
    ("Small (75%)", 0.75),
    ("Medium (100%)", 1.0),
    ("Large (125%)", 1.25),
)


def sort_and_index_monitors(raw_monitors: Sequence[MonitorInfo]) -> list[MonitorInfo]:
    """Order monitors deterministically: primary first (index 0), then left-to-right, top-to-bottom."""
    ordered = sorted(
        raw_monitors,
        key=lambda m: (0 if m.is_primary else 1, m.screen.x, m.screen.y),
    )
    indexed: list[MonitorInfo] = []
    for idx, mon in enumerate(ordered):
        tag = f"Monitor {idx + 1}"
        w, h = int(round(mon.screen.width)), int(round(mon.screen.height))
        suffix = " Primary" if mon.is_primary else ""
        label = f"{tag} ({w}x{h}{suffix})"
        indexed.append(
            MonitorInfo(
                index=idx,
                name=label,
                screen=mon.screen,
                work_area=mon.work_area,
                scale_factor=mon.scale_factor,
                is_primary=mon.is_primary,
            )
        )
    return indexed


def compute_drag_velocity(
    samples: Sequence[tuple[float, float, float]],
    *,
    now: float | None = None,
    max_release_idle_s: float = _DRAG_MAX_RELEASE_IDLE_S,
    max_speed: float = _MAX_THROW_SPEED_PX_S,
) -> tuple[float, float]:
    """Compute throw (vx, vy) from recent drag samples, ignoring stale pauses before drop."""
    if len(samples) < 2:
        return (0.0, 0.0)
    ref_time = samples[-1][0] if now is None else now
    if (ref_time - samples[-1][0]) > max_release_idle_s:
        return (0.0, 0.0)

    t1, x1, y1 = samples[-1]
    t0, x0, y0 = samples[0]
    for s_t, s_x, s_y in samples:
        if (t1 - s_t) <= _DRAG_SAMPLE_WINDOW_S:
            t0, x0, y0 = s_t, s_x, s_y
            break
    dt = t1 - t0
    if dt < 0.008:
        return (0.0, 0.0)

    vx = max(-max_speed, min(max_speed, (x1 - x0) / dt))
    vy = max(-max_speed, min(max_speed, (y1 - y0) / dt))
    return (vx, vy)


def compute_layered_bounds(frame: RenderFrame) -> tuple[int, int, int, int]:
    """Return tight integer screen box ``(x, y, width, height)`` covering sprite and particles."""
    x0 = math.floor(frame.x)
    y0 = math.floor(frame.y)
    x1 = math.ceil(frame.x + max(1.0, frame.width))
    y1 = math.ceil(frame.y + max(1.0, frame.height))

    if frame.particles:
        for p in frame.particles:
            pad = max(12, math.ceil(_PARTICLE_HALF_EXTENT_PX * max(0.5, p.scale)))
            x0 = min(x0, math.floor(p.x - pad))
            y0 = min(y0, math.floor(p.y - pad))
            x1 = max(x1, math.ceil(p.x + pad))
            y1 = max(y1, math.ceil(p.y + pad))

    return (x0, y0, max(1, x1 - x0), max(1, y1 - y0))


def draw_particles_on_image(
    canvas: Image.Image,
    particles: Sequence[Particle],
    origin_x: int,
    origin_y: int,
) -> None:
    """Render floating Zzz, heart, and anger particles onto an RGBA PIL image."""
    if not particles:
        return
    draw = ImageDraw.Draw(canvas, "RGBA")
    font = ImageFont.load_default()
    for p in particles:
        alpha = max(0, min(255, int(round(p.alpha * 255))))
        if alpha <= 2:
            continue
        cx = p.x - origin_x
        cy = p.y - origin_y
        sc = max(0.5, min(1.5, p.scale))

        if p.kind == ParticleKind.ZZZ:
            # Crisp outlined "Z" glyphs
            text = "Z" if sc >= 0.95 else "z"
            tx = int(round(cx - 4 * sc))
            ty = int(round(cy - 6 * sc))
            for ox, oy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                draw.text((tx + ox, ty + oy), text, fill=(32, 42, 72, alpha), font=font)
            draw.text((tx, ty), text, fill=(190, 220, 255, alpha), font=font)

        elif p.kind == ParticleKind.HEART:
            r = max(3.0, 5.0 * sc)
            fill = (255, 105, 148, alpha)
            outline = (110, 24, 52, alpha)
            # Two upper lobes + lower triangle
            draw.ellipse((cx - 1.7 * r, cy - r, cx + 0.1 * r, cy + 0.6 * r), fill=fill, outline=outline)
            draw.ellipse((cx - 0.1 * r, cy - r, cx + 1.7 * r, cy + 0.6 * r), fill=fill, outline=outline)
            draw.polygon(
                [
                    (cx - 1.65 * r, cy + 0.05 * r),
                    (cx + 1.65 * r, cy + 0.05 * r),
                    (cx, cy + 1.85 * r),
                ],
                fill=fill,
            )

        elif p.kind == ParticleKind.ANGER:
            r = max(3.0, 6.0 * sc)
            col = (242, 68, 68, alpha)
            w = max(2, int(round(2.0 * sc)))
            draw.arc((cx - 1.6 * r, cy - 1.6 * r, cx - 0.1 * r, cy - 0.1 * r), 0, 90, fill=col, width=w)
            draw.arc((cx + 0.1 * r, cy - 1.6 * r, cx + 1.6 * r, cy - 0.1 * r), 90, 180, fill=col, width=w)
            draw.arc((cx - 1.6 * r, cy + 0.1 * r, cx - 0.1 * r, cy + 1.6 * r), 270, 360, fill=col, width=w)
            draw.arc((cx + 0.1 * r, cy + 0.1 * r, cx + 1.6 * r, cy + 1.6 * r), 180, 270, fill=col, width=w)


@dataclass
class _ClipAssets:
    rgba_normal: list[Image.Image]
    rgba_flipped: list[Image.Image]
    directional: bool


class WindowsOverlayBackend:
    """Native Win32 ``OverlayBackend`` using ``UpdateLayeredWindow``."""

    def __init__(
        self,
        *,
        snooze_presets: Sequence[int] | None = None,
    ) -> None:
        self._snooze_presets: tuple[int, ...] = tuple(snooze_presets) if snooze_presets else (15, 30, 60)
        self._clips: dict[str, _ClipAssets] = {}
        self._fallbacks: dict[str, str] = {}
        self._bgra_cache: dict[tuple[str, int, bool, int, int], bytes] = {}
        self._rgba_scaled_cache: dict[tuple[str, int, bool, int, int], Image.Image] = {}

        self._hwnd: Any = None
        self._class_registered = False
        self._wndproc_ref: Any = None
        self._visible = False
        self._last_frame: RenderFrame | None = None
        self._work_area_override: Rect | None = None
        self._selected_monitor_index: int = 0

        # Reusable GDI DC / DIB buffer to avoid per-frame GDI churn
        self._mem_dc: Any = None
        self._dib_bmp: Any = None
        self._dib_old_obj: Any = None
        self._dib_bits_ptr: int = 0
        self._dib_size: tuple[int, int] = (0, 0)

        # Pointer / drag state
        self._pointer_down = False
        self._dragging = False
        self._press_pos: tuple[float, float] = (0.0, 0.0)
        self._drag_samples: deque[tuple[float, float, float]] = deque(maxlen=16)

        # Callbacks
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

        # Runtime menu state (synced by ManuBuddyApp)
        self._menu_is_perched: bool = False
        self._menu_can_jump_to_window: bool = False
        self._menu_enable_perching: bool = True
        self._menu_sprite_scale: float = 1.0
        self._menu_monitors: tuple[MonitorInfo, ...] = ()
        self._menu_active_monitor_index: int = 0

        # Custom snooze modal dialog guard
        self._dialog_open = False

    # ------------------------------------------------------------------
    # Callback setters (OverlayBackend protocol)
    # ------------------------------------------------------------------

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

    @staticmethod
    def _clamp_work_area(screen_rect: Rect, work_area: Rect | None) -> Rect | None:
        if work_area is None or work_area.width <= 0.0 or work_area.height <= 0.0:
            return None
        x0 = max(screen_rect.x, work_area.x)
        y0 = max(screen_rect.y, work_area.y)
        x1 = min(screen_rect.right, work_area.right)
        y1 = min(screen_rect.bottom, work_area.bottom)
        if x1 <= x0 or y1 <= y0:
            return None
        return Rect(x0, y0, x1 - x0, y1 - y0)

    def set_work_area(self, work_area: Rect | None) -> None:
        if work_area is None:
            self._work_area_override = None
            return
        geom = self.get_screen_geometry()
        clamped = self._clamp_work_area(geom.screen, work_area)
        if clamped is not None:
            self._work_area_override = clamped

    # ------------------------------------------------------------------
    # Manifest & sprite cache
    # ------------------------------------------------------------------

    def load_manifest(self, manifest_path: str) -> None:
        path = Path(manifest_path).resolve()
        data = json.loads(path.read_text(encoding="utf-8"))
        base_dir = path.parent

        self._clips.clear()
        self._bgra_cache.clear()
        self._rgba_scaled_cache.clear()
        self._fallbacks = {
            str(k): str(v) for k, v in (data.get("fallbacks") or {}).items()
        }

        for clip_name, meta in (data.get("clips") or {}).items():
            normal_frames: list[Image.Image] = []
            flipped_frames: list[Image.Image] = []
            directional = bool(meta.get("directional", False))
            for rel in meta.get("frames") or ():
                frame_file = base_dir / rel
                with Image.open(frame_file) as raw:
                    rgba = raw.convert("RGBA")
                normal_frames.append(rgba)
                flipped_frames.append(
                    rgba.transpose(Image.Transpose.FLIP_LEFT_RIGHT) if directional else rgba
                )
            if normal_frames:
                self._clips[str(clip_name)] = _ClipAssets(
                    rgba_normal=normal_frames,
                    rgba_flipped=flipped_frames,
                    directional=directional,
                )

    def _resolve_clip(self, clip_name: str) -> tuple[str, _ClipAssets] | None:
        visited: set[str] = set()
        name = clip_name
        while name not in self._clips:
            if name in visited or name not in self._fallbacks:
                break
            visited.add(name)
            name = self._fallbacks[name]
        clip = self._clips.get(name)
        if clip is not None:
            return (name, clip)
        if self._clips:
            first_name = next(iter(self._clips))
            return (first_name, self._clips[first_name])
        return None

    def _get_scaled_rgba(
        self,
        clip_name: str,
        frame_index: int,
        facing: Facing,
        width: int,
        height: int,
    ) -> Image.Image | None:
        resolved = self._resolve_clip(clip_name)
        if resolved is None:
            return None
        actual_name, clip = resolved
        idx = frame_index % len(clip.rgba_normal)
        use_flip = clip.directional and facing == Facing.LEFT
        key = (actual_name, idx, use_flip, width, height)
        cached = self._rgba_scaled_cache.get(key)
        if cached is not None:
            return cached
        src = clip.rgba_flipped[idx] if use_flip else clip.rgba_normal[idx]
        if src.size == (width, height):
            img = src
        else:
            img = src.resize((width, height), Image.Resampling.LANCZOS)
        self._rgba_scaled_cache[key] = img
        return img

    def _get_premultiplied_bgra(
        self,
        clip_name: str,
        frame_index: int,
        facing: Facing,
        width: int,
        height: int,
    ) -> bytes | None:
        resolved = self._resolve_clip(clip_name)
        if resolved is None:
            return None
        actual_name, clip = resolved
        idx = frame_index % len(clip.rgba_normal)
        use_flip = clip.directional and facing == Facing.LEFT
        key = (actual_name, idx, use_flip, width, height)
        cached = self._bgra_cache.get(key)
        if cached is not None:
            return cached
        img = self._get_scaled_rgba(actual_name, idx, facing, width, height)
        if img is None:
            return None
        bgra = w32.pil_rgba_to_premultiplied_bgra(img)
        self._bgra_cache[key] = bgra
        return bgra

    # ------------------------------------------------------------------
    # Screen geometry & multi-monitor support
    # ------------------------------------------------------------------

    def list_monitors(self) -> list[MonitorInfo]:
        """Enumerate attached Windows displays (primary monitor first)."""
        if not w32.IS_WINDOWS:
            return [
                MonitorInfo(
                    index=0,
                    name="Monitor 1 (1920x1080 Primary)",
                    screen=Rect(0.0, 0.0, 1920.0, 1080.0),
                    work_area=Rect(0.0, 0.0, 1920.0, 1040.0),
                    scale_factor=1.0,
                    is_primary=True,
                )
            ]

        w32.enable_per_monitor_dpi_awareness()
        w32.ensure_win32_bound()

        collected: list[MonitorInfo] = []

        def _enum_cb(hmon: Any, _hdc: Any, _lprc: Any, _data: int) -> bool:
            mi = w32.MONITORINFOEXW()
            mi.cbSize = ctypes.sizeof(w32.MONITORINFOEXW)
            if w32.user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                scr = Rect(
                    float(mi.rcMonitor.left),
                    float(mi.rcMonitor.top),
                    float(mi.rcMonitor.right - mi.rcMonitor.left),
                    float(mi.rcMonitor.bottom - mi.rcMonitor.top),
                )
                work = Rect(
                    float(mi.rcWork.left),
                    float(mi.rcWork.top),
                    float(mi.rcWork.right - mi.rcWork.left),
                    float(mi.rcWork.bottom - mi.rcWork.top),
                )
                is_primary = bool(mi.dwFlags & w32.MONITORINFOF_PRIMARY)
                scale = w32.get_monitor_dpi_scale(hmon)
                collected.append(
                    MonitorInfo(
                        index=len(collected),
                        name=mi.szDevice or f"Monitor {len(collected) + 1}",
                        screen=scr,
                        work_area=work,
                        scale_factor=scale,
                        is_primary=is_primary,
                    )
                )
            return True

        cb = w32.MONITORENUMPROC(_enum_cb)
        w32.user32.EnumDisplayMonitors(None, None, cb, 0)
        if collected:
            return sort_and_index_monitors(collected)

        # Fallback if EnumDisplayMonitors returns empty
        sw = float(w32.user32.GetSystemMetrics(w32.SM_CXSCREEN) or 1920)
        sh = float(w32.user32.GetSystemMetrics(w32.SM_CYSCREEN) or 1080)
        scr = Rect(0.0, 0.0, sw, sh)
        rc = w32.RECT()
        if w32.user32.SystemParametersInfoW(w32.SPI_GETWORKAREA, 0, ctypes.byref(rc), 0):
            work = Rect(
                float(rc.left),
                float(rc.top),
                float(rc.right - rc.left),
                float(rc.bottom - rc.top),
            )
        else:
            work = scr
        return [
            MonitorInfo(
                index=0,
                name=f"Monitor 1 ({int(sw)}x{int(sh)} Primary)",
                screen=scr,
                work_area=work,
                scale_factor=1.0,
                is_primary=True,
            )
        ]

    def get_selected_monitor_index(self) -> int:
        return self._selected_monitor_index

    def set_monitor(self, index: int) -> ScreenGeometry:
        monitors = self.list_monitors()
        if monitors:
            self._selected_monitor_index = max(0, min(len(monitors) - 1, int(index)))
        else:
            self._selected_monitor_index = 0
        self._work_area_override = None
        return self.get_screen_geometry()

    def get_screen_geometry(self) -> ScreenGeometry:
        monitors = self.list_monitors()
        if monitors:
            idx = max(0, min(len(monitors) - 1, int(self._selected_monitor_index)))
            self._selected_monitor_index = idx
            mon = monitors[idx]
            clamped = self._clamp_work_area(mon.screen, self._work_area_override)
            work = clamped if clamped is not None else mon.work_area
            return ScreenGeometry(screen=mon.screen, work_area=work, scale_factor=mon.scale_factor)
        return ScreenGeometry(
            screen=Rect(0.0, 0.0, 1920.0, 1080.0),
            work_area=Rect(0.0, 0.0, 1920.0, 1040.0),
            scale_factor=1.0,
        )

    # ------------------------------------------------------------------
    # Win32 window creation & layered rendering
    # ------------------------------------------------------------------

    def _ensure_window(self) -> None:
        if self._hwnd:
            return
        w32.enable_per_monitor_dpi_awareness()
        w32.ensure_win32_bound()

        hinstance = w32.kernel32.GetModuleHandleW(None)
        self._wndproc_ref = w32.WNDPROC(self._wnd_proc)

        wc = w32.WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(w32.WNDCLASSEXW)
        wc.style = w32.CS_HREDRAW | w32.CS_VREDRAW
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinstance
        wc.hCursor = w32.user32.LoadCursorW(None, ctypes.c_void_p(w32.IDC_ARROW))
        wc.lpszClassName = _OVERLAY_CLASS_NAME

        atom = w32.user32.RegisterClassExW(ctypes.byref(wc))
        if atom:
            self._class_registered = True

        ex_style = (
            w32.WS_EX_LAYERED
            | w32.WS_EX_TOPMOST
            | w32.WS_EX_TOOLWINDOW
            | w32.WS_EX_NOACTIVATE
        )
        self._hwnd = w32.user32.CreateWindowExW(
            ex_style,
            _OVERLAY_CLASS_NAME,
            "Manu Desktop Buddy",
            w32.WS_POPUP,
            0,
            0,
            1,
            1,
            None,
            None,
            hinstance,
            None,
        )
        if not self._hwnd:
            raise OSError(f"CreateWindowExW failed for overlay (err={ctypes.get_last_error()})")

    def _ensure_dib(self, width: int, height: int) -> None:
        if self._mem_dc and self._dib_bmp and self._dib_size == (width, height):
            return
        self._release_dib()
        screen_dc = w32.user32.GetDC(None)
        self._mem_dc = w32.gdi32.CreateCompatibleDC(screen_dc)

        bmi = w32.BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(w32.BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = width
        bmi.bmiHeader.biHeight = -height  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = w32.BI_RGB

        bits_ptr = ctypes.c_void_p()
        self._dib_bmp = w32.gdi32.CreateDIBSection(
            screen_dc,
            ctypes.byref(bmi),
            w32.DIB_RGB_COLORS,
            ctypes.byref(bits_ptr),
            None,
            0,
        )
        w32.user32.ReleaseDC(None, screen_dc)
        if not self._dib_bmp or not bits_ptr.value:
            self._release_dib()
            raise OSError(f"CreateDIBSection failed ({width}x{height})")
        self._dib_old_obj = w32.gdi32.SelectObject(self._mem_dc, self._dib_bmp)
        self._dib_bits_ptr = int(bits_ptr.value)
        self._dib_size = (width, height)

    def _release_dib(self) -> None:
        if self._mem_dc and self._dib_old_obj:
            try:
                w32.gdi32.SelectObject(self._mem_dc, self._dib_old_obj)
            except Exception:
                pass
        if self._dib_bmp:
            try:
                w32.gdi32.DeleteObject(self._dib_bmp)
            except Exception:
                pass
        if self._mem_dc:
            try:
                w32.gdi32.DeleteDC(self._mem_dc)
            except Exception:
                pass
        self._mem_dc = None
        self._dib_bmp = None
        self._dib_old_obj = None
        self._dib_bits_ptr = 0
        self._dib_size = (0, 0)

    def render(self, frame: RenderFrame) -> None:
        self._last_frame = frame
        if not w32.IS_WINDOWS:
            return
        self._ensure_window()

        if not frame.visible:
            if self._visible:
                w32.user32.ShowWindow(self._hwnd, w32.SW_HIDE)
                self._visible = False
            return

        sprite_w = max(1, int(round(frame.width)))
        sprite_h = max(1, int(round(frame.height)))

        if not frame.particles:
            win_x = int(round(frame.x))
            win_y = int(round(frame.y))
            win_w = sprite_w
            win_h = sprite_h
            bgra = self._get_premultiplied_bgra(
                frame.clip_name, frame.frame_index, frame.facing, sprite_w, sprite_h
            )
            if bgra is None:
                return
        else:
            win_x, win_y, win_w, win_h = compute_layered_bounds(frame)
            canvas = Image.new("RGBA", (win_w, win_h), (0, 0, 0, 0))
            sprite_img = self._get_scaled_rgba(
                frame.clip_name, frame.frame_index, frame.facing, sprite_w, sprite_h
            )
            if sprite_img is not None:
                px = int(round(frame.x)) - win_x
                py = int(round(frame.y)) - win_y
                canvas.paste(sprite_img, (px, py))
            draw_particles_on_image(canvas, frame.particles, win_x, win_y)
            bgra = w32.pil_rgba_to_premultiplied_bgra(canvas)

        self._ensure_dib(win_w, win_h)
        ctypes.memmove(self._dib_bits_ptr, bgra, len(bgra))

        pt_dst = w32.POINT(win_x, win_y)
        size = w32.SIZE(win_w, win_h)
        pt_src = w32.POINT(0, 0)
        blend = w32.BLENDFUNCTION(w32.AC_SRC_OVER, 0, 255, w32.AC_SRC_ALPHA)

        screen_dc = w32.user32.GetDC(None)
        try:
            w32.user32.UpdateLayeredWindow(
                self._hwnd,
                screen_dc,
                ctypes.byref(pt_dst),
                ctypes.byref(size),
                self._mem_dc,
                ctypes.byref(pt_src),
                0,
                ctypes.byref(blend),
                w32.ULW_ALPHA,
            )
        finally:
            w32.user32.ReleaseDC(None, screen_dc)

        if not self._visible:
            w32.user32.ShowWindow(self._hwnd, w32.SW_SHOWNOACTIVATE)
            w32.user32.SetWindowPos(
                self._hwnd,
                w32.HWND_TOPMOST,
                0,
                0,
                0,
                0,
                w32.SWP_NOMOVE | w32.SWP_NOSIZE | w32.SWP_NOACTIVATE,
            )
            self._visible = True

    # ------------------------------------------------------------------
    # Win32 pointer, drag, and context menu handling
    # ------------------------------------------------------------------

    def _get_cursor_screen_pos(self) -> tuple[float, float]:
        pt = w32.POINT()
        w32.user32.GetCursorPos(ctypes.byref(pt))
        return (float(pt.x), float(pt.y))

    def _wnd_proc(self, hwnd: Any, msg: int, wparam: int, lparam: int) -> int:
        if msg == w32.WM_LBUTTONDOWN:
            sx, sy = self._get_cursor_screen_pos()
            self._pointer_down = True
            self._dragging = False
            self._press_pos = (sx, sy)
            self._drag_samples.clear()
            self._drag_samples.append((monotonic(), sx, sy))
            w32.user32.SetCapture(hwnd)
            return 0

        if msg == w32.WM_MOUSEMOVE:
            if self._pointer_down:
                sx, sy = self._get_cursor_screen_pos()
                now = monotonic()
                self._drag_samples.append((now, sx, sy))
                if not self._dragging:
                    dx = sx - self._press_pos[0]
                    dy = sy - self._press_pos[1]
                    if math.hypot(dx, dy) >= _DRAG_THRESHOLD_PX:
                        self._dragging = True
                        if self._on_drag_start is not None:
                            self._on_drag_start(sx, sy)
                if self._dragging and self._on_drag_move is not None:
                    self._on_drag_move(sx, sy)
            return 0

        if msg == w32.WM_LBUTTONUP:
            if self._pointer_down:
                sx, sy = self._get_cursor_screen_pos()
                now = monotonic()
                was_dragging = self._dragging
                self._pointer_down = False
                self._dragging = False
                w32.user32.ReleaseCapture()
                if was_dragging:
                    vx, vy = compute_drag_velocity(list(self._drag_samples), now=now)
                    self._drag_samples.clear()
                    if self._on_drag_end is not None:
                        self._on_drag_end(sx, sy, vx, vy)
                else:
                    self._drag_samples.clear()
                    if self._on_click is not None:
                        self._on_click(sx, sy)
            return 0

        if msg == w32.WM_RBUTTONUP:
            sx, sy = self._get_cursor_screen_pos()
            self._show_context_menu(int(sx), int(sy))
            return 0

        if msg in (w32.WM_DISPLAYCHANGE, w32.WM_DPICHANGED) or (
            msg == w32.WM_SETTINGCHANGE and int(wparam) == w32.SPI_SETWORKAREA
        ):
            self._work_area_override = None
            if self._on_geometry_changed is not None:
                try:
                    self._on_geometry_changed(self.get_screen_geometry())
                except Exception:
                    logger.exception("Error dispatching Windows display/DPI change")
            return 0

        return int(w32.user32.DefWindowProcW(hwnd, msg, wparam, lparam))

    def _show_context_menu(self, x: int, y: int) -> None:
        if not self._hwnd:
            return
        hmenu = w32.user32.CreatePopupMenu()
        if not hmenu:
            return
        submenus: list[Any] = []
        try:
            is_snoozing = (
                self._last_frame is not None and self._last_frame.state == PetState.SNOOZING
            )
            if is_snoozing:
                w32.user32.AppendMenuW(hmenu, w32.MF_STRING, _CMD_WAKE, "Wake Manu Now")
                w32.user32.AppendMenuW(hmenu, w32.MF_SEPARATOR, 0, None)

            w32.user32.AppendMenuW(hmenu, w32.MF_STRING, _CMD_NAP, "Take a Nap")
            if self._menu_is_perched:
                w32.user32.AppendMenuW(hmenu, w32.MF_STRING, _CMD_JUMP_DOWN, "Jump Down")
            elif self._menu_can_jump_to_window:
                w32.user32.AppendMenuW(hmenu, w32.MF_STRING, _CMD_JUMP_WINDOW, "Jump to Window")

            floor_flags = w32.MF_STRING | (0 if self._menu_enable_perching else w32.MF_CHECKED)
            w32.user32.AppendMenuW(hmenu, floor_flags, _CMD_FLOOR_ONLY, "Floor Only (No Perching)")

            size_menu = w32.user32.CreatePopupMenu()
            if size_menu:
                submenus.append(size_menu)
                for idx, (label, scale_val) in enumerate(_SIZE_OPTIONS):
                    flags = w32.MF_STRING | (
                        w32.MF_CHECKED if abs(self._menu_sprite_scale - scale_val) < 0.08 else 0
                    )
                    w32.user32.AppendMenuW(size_menu, flags, _CMD_SIZE_BASE + idx, label)
                w32.user32.AppendMenuW(hmenu, w32.MF_POPUP, int(size_menu), "Size")

            if len(self._menu_monitors) > 1:
                mon_menu = w32.user32.CreatePopupMenu()
                if mon_menu:
                    submenus.append(mon_menu)
                    for mon in self._menu_monitors:
                        flags = w32.MF_STRING | (
                            w32.MF_CHECKED if mon.index == self._menu_active_monitor_index else 0
                        )
                        w32.user32.AppendMenuW(
                            mon_menu, flags, _CMD_MONITOR_BASE + mon.index, mon.name
                        )
                    w32.user32.AppendMenuW(hmenu, w32.MF_POPUP, int(mon_menu), "Monitor")

            w32.user32.AppendMenuW(hmenu, w32.MF_SEPARATOR, 0, None)
            for idx, minutes in enumerate(self._snooze_presets):
                w32.user32.AppendMenuW(
                    hmenu,
                    w32.MF_STRING,
                    _CMD_SNOOZE_BASE + idx,
                    f"Snooze {minutes} min",
                )
            w32.user32.AppendMenuW(hmenu, w32.MF_STRING, _CMD_SNOOZE_CUSTOM, "Custom snooze...")
            w32.user32.AppendMenuW(hmenu, w32.MF_SEPARATOR, 0, None)
            w32.user32.AppendMenuW(hmenu, w32.MF_STRING, _CMD_RELOAD_CONFIG, "Reload Config")
            w32.user32.AppendMenuW(hmenu, w32.MF_STRING, _CMD_QUIT, "Quit Manu")

            # Required by Win32 TrackPopupMenu so clicking outside closes the menu
            w32.user32.SetForegroundWindow(self._hwnd)
            cmd = int(
                w32.user32.TrackPopupMenuEx(
                    hmenu,
                    w32.TPM_LEFTALIGN | w32.TPM_BOTTOMALIGN | w32.TPM_RETURNCMD | w32.TPM_RIGHTBUTTON,
                    x,
                    y,
                    self._hwnd,
                    None,
                )
            )
            w32.user32.PostMessageW(self._hwnd, w32.WM_NULL, 0, 0)
            self._handle_menu_command(cmd)
        finally:
            w32.user32.DestroyMenu(hmenu)

    def _handle_menu_command(self, cmd: int) -> None:
        if cmd == 0:
            return
        if cmd == _CMD_WAKE:
            if self._on_wake is not None:
                self._on_wake()
        elif cmd == _CMD_NAP:
            if self._on_nap_now is not None:
                self._on_nap_now()
        elif cmd == _CMD_JUMP_WINDOW:
            if self._on_jump_to_window is not None:
                self._on_jump_to_window()
        elif cmd == _CMD_JUMP_DOWN:
            if self._on_jump_down is not None:
                self._on_jump_down()
        elif cmd == _CMD_FLOOR_ONLY:
            if self._on_toggle_perching is not None:
                self._on_toggle_perching(not self._menu_enable_perching)
        elif cmd == _CMD_RELOAD_CONFIG:
            if self._on_reload_config is not None:
                self._on_reload_config()
        elif cmd == _CMD_SNOOZE_CUSTOM:
            self.show_custom_snooze_dialog()
        elif cmd == _CMD_QUIT:
            if self._on_quit is not None:
                self._on_quit()
        elif _CMD_SIZE_BASE <= cmd < _CMD_SIZE_BASE + len(_SIZE_OPTIONS):
            if self._on_set_scale is not None:
                self._on_set_scale(_SIZE_OPTIONS[cmd - _CMD_SIZE_BASE][1])
        elif cmd >= _CMD_MONITOR_BASE and self._menu_monitors:
            mon_idx = cmd - _CMD_MONITOR_BASE
            if any(m.index == mon_idx for m in self._menu_monitors) and self._on_select_monitor is not None:
                self._on_select_monitor(mon_idx)
        elif _CMD_SNOOZE_BASE <= cmd < _CMD_SNOOZE_BASE + len(self._snooze_presets):
            minutes = self._snooze_presets[cmd - _CMD_SNOOZE_BASE]
            if self._on_snooze is not None:
                self._on_snooze(minutes)

    # ------------------------------------------------------------------
    # Native Win32 Custom Snooze dialog (zero tkinter dependency)
    # ------------------------------------------------------------------

    def show_custom_snooze_dialog(self) -> None:
        if not w32.IS_WINDOWS or self._dialog_open:
            return
        self._dialog_open = True
        try:
            minutes = self._run_snooze_input_dialog()
            if minutes is not None and minutes > 0 and self._on_snooze is not None:
                self._on_snooze(minutes)
        finally:
            self._dialog_open = False

    def _run_snooze_input_dialog(self) -> int | None:
        w32.ensure_win32_bound()
        hinstance = w32.kernel32.GetModuleHandleW(None)
        result_holder: dict[str, int | None] = {"value": None}
        done_flag = {"done": False}
        edit_hwnd_holder: dict[str, Any] = {"hwnd": None}

        def dlg_proc(hwnd: Any, msg: int, wparam: int, lparam: int) -> int:
            if msg == w32.WM_COMMAND:
                ctrl_id = int(wparam) & 0xFFFF
                if ctrl_id == w32.IDOK:
                    edit_hw = edit_hwnd_holder.get("hwnd")
                    if edit_hw:
                        buf = ctypes.create_unicode_buffer(32)
                        w32.user32.GetWindowTextW(edit_hw, buf, 32)
                        raw = buf.value.strip()
                        try:
                            val = int(raw)
                            if 1 <= val <= 1440:
                                result_holder["value"] = val
                        except ValueError:
                            pass
                    done_flag["done"] = True
                    w32.user32.DestroyWindow(hwnd)
                    return 0
                if ctrl_id == w32.IDCANCEL:
                    done_flag["done"] = True
                    w32.user32.DestroyWindow(hwnd)
                    return 0
            if msg == w32.WM_CLOSE:
                done_flag["done"] = True
                w32.user32.DestroyWindow(hwnd)
                return 0
            return int(w32.user32.DefWindowProcW(hwnd, msg, wparam, lparam))

        wndproc_cb = w32.WNDPROC(dlg_proc)
        wc = w32.WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(w32.WNDCLASSEXW)
        wc.lpfnWndProc = wndproc_cb
        wc.hInstance = hinstance
        wc.hCursor = w32.user32.LoadCursorW(None, ctypes.c_void_p(w32.IDC_ARROW))
        wc.hbrBackground = w32.wintypes.HBRUSH(w32.COLOR_BTNFACE + 1)
        wc.lpszClassName = _DIALOG_CLASS_NAME

        registered = bool(w32.user32.RegisterClassExW(ctypes.byref(wc)))

        geom = self.get_screen_geometry()
        dlg_w, dlg_h = 300, 145
        cx = int(geom.work_area.x + (geom.work_area.width - dlg_w) / 2)
        cy = int(geom.work_area.y + (geom.work_area.height - dlg_h) / 2)

        dlg_hwnd = w32.user32.CreateWindowExW(
            w32.WS_EX_TOPMOST | w32.WS_EX_TOOLWINDOW,
            _DIALOG_CLASS_NAME,
            "Snooze Manu",
            w32.WS_POPUP | w32.WS_CAPTION | w32.WS_SYSMENU | w32.WS_VISIBLE,
            cx,
            cy,
            dlg_w,
            dlg_h,
            None,
            None,
            hinstance,
            None,
        )
        if not dlg_hwnd:
            if registered:
                w32.user32.UnregisterClassW(_DIALOG_CLASS_NAME, hinstance)
            return None

        gui_font = w32.gdi32.GetStockObject(w32.DEFAULT_GUI_FONT)

        lbl = w32.user32.CreateWindowExW(
            0,
            "STATIC",
            "Snooze Manu for how many minutes? (1-1440)",
            w32.WS_CHILD | w32.WS_VISIBLE | w32.SS_LEFT,
            16,
            14,
            260,
            20,
            dlg_hwnd,
            None,
            hinstance,
            None,
        )
        edit = w32.user32.CreateWindowExW(
            w32.WS_EX_CLIENTEDGE,
            "EDIT",
            "20",
            w32.WS_CHILD | w32.WS_VISIBLE | w32.WS_TABSTOP | w32.WS_BORDER | w32.ES_NUMBER | w32.ES_AUTOHSCROLL,
            16,
            40,
            256,
            24,
            dlg_hwnd,
            w32.wintypes.HMENU(101),
            hinstance,
            None,
        )
        ok_btn = w32.user32.CreateWindowExW(
            0,
            "BUTTON",
            "Snooze",
            w32.WS_CHILD | w32.WS_VISIBLE | w32.WS_TABSTOP | w32.BS_DEFPUSHBUTTON,
            104,
            76,
            80,
            26,
            dlg_hwnd,
            w32.wintypes.HMENU(w32.IDOK),
            hinstance,
            None,
        )
        cancel_btn = w32.user32.CreateWindowExW(
            0,
            "BUTTON",
            "Cancel",
            w32.WS_CHILD | w32.WS_VISIBLE | w32.WS_TABSTOP | w32.BS_PUSHBUTTON,
            192,
            76,
            80,
            26,
            dlg_hwnd,
            w32.wintypes.HMENU(w32.IDCANCEL),
            hinstance,
            None,
        )
        edit_hwnd_holder["hwnd"] = edit

        for ctrl in (lbl, edit, ok_btn, cancel_btn):
            if ctrl and gui_font:
                w32.user32.SendMessageW(ctrl, w32.WM_SETFONT, gui_font, 1)

        w32.user32.SetForegroundWindow(dlg_hwnd)
        if edit:
            w32.user32.SetFocus(edit)
            w32.user32.SendMessageW(edit, w32.EM_SETSEL, 0, -1)

        msg = w32.MSG()
        while not done_flag["done"]:
            ret = w32.user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if ret <= 0:
                if ret == 0:
                    w32.user32.PostQuitMessage(int(msg.wParam))
                break
            if not w32.user32.IsDialogMessageW(dlg_hwnd, ctypes.byref(msg)):
                w32.user32.TranslateMessage(ctypes.byref(msg))
                w32.user32.DispatchMessageW(ctypes.byref(msg))

        if registered:
            try:
                w32.user32.UnregisterClassW(_DIALOG_CLASS_NAME, hinstance)
            except Exception:
                pass
        return result_holder["value"]

    # ------------------------------------------------------------------
    # Clean shutdown
    # ------------------------------------------------------------------

    def close(self) -> None:
        self._release_dib()
        if self._hwnd:
            try:
                w32.user32.DestroyWindow(self._hwnd)
            except Exception:
                pass
            self._hwnd = None
        if self._class_registered:
            try:
                hinstance = w32.kernel32.GetModuleHandleW(None)
                w32.user32.UnregisterClassW(_OVERLAY_CLASS_NAME, hinstance)
            except Exception:
                pass
            self._class_registered = False
        self._visible = False
