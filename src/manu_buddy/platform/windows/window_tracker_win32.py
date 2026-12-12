"""Event-driven Windows 11 active-window tracker via Win32 SetWinEventHook & DWM."""

from __future__ import annotations

import ctypes
import logging
import os
from pathlib import Path
from time import monotonic
from typing import Any, Callable

from manu_buddy.core.models import Rect, WindowSnapshot
from manu_buddy.platform.windows import win32_api as w32

logger = logging.getLogger(__name__)

# Desktop shell / taskbar / overlay window classes that should never be treated as normal app windows
IGNORED_WINDOW_CLASSES: frozenset[str] = frozenset(
    {
        "progman",
        "workerw",
        "shell_traywnd",
        "shell_secondarytraywnd",
        "notifyiconoverflowwindow",
        "windows.ui.core.corewindow",
        "applicationmanager_impersonationwindow",
        "multitaskingviewframe",
        "foregroundstaging",
        "manuDesktopBuddyOverlayWindow".lower(),
        "manuDesktopBuddyRunnerWindow".lower(),
        "manuDesktopBuddyTrayWindow".lower(),
        "manuDesktopBuddySnoozeDialog".lower(),
    }
)

IGNORED_PROCESS_STEMS: frozenset[str] = frozenset(
    {
        "searchhost",
        "searchapp",
        "startmenuexperiencehost",
        "shellexperiencehost",
        "lockapp",
    }
)

_LOCATION_THROTTLE_S = 0.030
_FULLSCREEN_TOLERANCE_PX = 2.0


def extract_process_stem(exe_path: str) -> str:
    """Return lowercase executable stem from a Windows or POSIX path (e.g. 'C:\\...\\msedge.exe' -> 'msedge')."""
    if not exe_path:
        return ""
    cleaned = exe_path.strip().replace("\\", "/")
    name = cleaned.rsplit("/", 1)[-1].lower()
    if name.endswith(".exe"):
        name = name[:-4]
    return name


def is_ignored_win32_window(
    *,
    class_name: str,
    process_stem: str,
    ex_style: int,
    is_visible: bool,
    is_cloaked: bool,
) -> bool:
    """Return True if a Win32 HWND is a desktop/shell/cloaked/tool window rather than an app window."""
    if not is_visible or is_cloaked:
        return True
    if (ex_style & w32.WS_EX_TOOLWINDOW) != 0:
        return True
    if class_name.strip().lower() in IGNORED_WINDOW_CLASSES:
        return True
    if process_stem.strip().lower() in IGNORED_PROCESS_STEMS:
        return True
    return False


def is_rect_fullscreen_on_monitor(
    frame: Rect,
    monitor: Rect,
    *,
    is_minimized: bool = False,
    tolerance_px: float = _FULLSCREEN_TOLERANCE_PX,
) -> bool:
    """Return True when ``frame`` covers or exceeds ``monitor`` bounds (and is not minimized)."""
    if is_minimized or monitor.width <= 0.0 or monitor.height <= 0.0:
        return False
    return (
        frame.x <= monitor.x + tolerance_px
        and frame.y <= monitor.y + tolerance_px
        and frame.right >= monitor.right - tolerance_px
        and frame.bottom >= monitor.bottom - tolerance_px
    )


def query_process_image_path(pid: int) -> str:
    """Return full executable path for ``pid`` using QueryFullProcessImageNameW, or ''."""
    if not w32.IS_WINDOWS or pid <= 0:
        return ""
    w32.ensure_win32_bound()
    handle = w32.kernel32.OpenProcess(w32.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf_len = w32.wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(buf_len.value)
        if w32.kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
            return buf.value
        return ""
    finally:
        w32.kernel32.CloseHandle(handle)


def _get_window_frame(hwnd: Any) -> Rect | None:
    rc = w32.RECT()
    got_dwm = False
    if w32.dwmapi is not None:
        try:
            hr = w32.dwmapi.DwmGetWindowAttribute(
                hwnd,
                w32.DWMWA_EXTENDED_FRAME_BOUNDS,
                ctypes.byref(rc),
                ctypes.sizeof(rc),
            )
            got_dwm = hr == 0
        except Exception:
            got_dwm = False
    if not got_dwm:
        if not w32.user32.GetWindowRect(hwnd, ctypes.byref(rc)):
            return None
    w = float(rc.right - rc.left)
    h = float(rc.bottom - rc.top)
    if w <= 0.0 or h <= 0.0:
        return None
    return Rect(float(rc.left), float(rc.top), w, h)


def _is_window_cloaked(hwnd: Any) -> bool:
    if w32.dwmapi is None:
        return False
    cloaked = w32.wintypes.DWORD(0)
    try:
        hr = w32.dwmapi.DwmGetWindowAttribute(
            hwnd,
            w32.DWMWA_CLOAKED,
            ctypes.byref(cloaked),
            ctypes.sizeof(cloaked),
        )
        return hr == 0 and cloaked.value != 0
    except Exception:
        return False


def _get_monitor_rects_for_window(hwnd: Any) -> tuple[Rect, Rect] | None:
    hmon = w32.user32.MonitorFromWindow(hwnd, w32.MONITOR_DEFAULTTONEAREST)
    if not hmon:
        return None
    mi = w32.MONITORINFO()
    mi.cbSize = ctypes.sizeof(w32.MONITORINFO)
    if not w32.user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
        return None
    mon = Rect(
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
    return (mon, work)


class WindowsWindowTracker:
    """Event-driven ``WindowTracker`` backed by Win32 ``SetWinEventHook``."""

    def __init__(self) -> None:
        self._on_change: Callable[[WindowSnapshot | None, Rect | None], None] | None = None
        self._hooks: list[Any] = []
        self._proc_ref: Any = None
        self._current_hwnd: int = 0
        self._visible_windows: tuple[WindowSnapshot, ...] = ()
        self._last_location_emit: float = 0.0
        self._last_emitted: tuple[WindowSnapshot | None, Rect | None, tuple[WindowSnapshot, ...]] | None = None
        self._started = False

    def get_visible_windows(self) -> tuple[WindowSnapshot, ...]:
        """Return currently visible top-level windows in front-to-back Z-order."""
        return self._visible_windows

    def start(self, on_change: Callable[[WindowSnapshot | None, Rect | None], None]) -> None:
        if self._started:
            return
        self._on_change = on_change
        self._started = True

        if not w32.IS_WINDOWS:
            return

        w32.ensure_win32_bound()
        self._proc_ref = w32.WINEVENTPROC(self._on_win_event)

        flags = w32.WINEVENT_OUTOFCONTEXT | w32.WINEVENT_SKIPOWNPROCESS
        event_ranges = (
            (w32.EVENT_SYSTEM_FOREGROUND, w32.EVENT_SYSTEM_FOREGROUND),
            (w32.EVENT_SYSTEM_MOVESIZEEND, w32.EVENT_SYSTEM_MOVESIZEEND),
            (w32.EVENT_SYSTEM_MINIMIZESTART, w32.EVENT_SYSTEM_MINIMIZEEND),
            (w32.EVENT_OBJECT_DESTROY, w32.EVENT_OBJECT_DESTROY),
            (w32.EVENT_OBJECT_LOCATIONCHANGE, w32.EVENT_OBJECT_LOCATIONCHANGE),
        )
        for ev_min, ev_max in event_ranges:
            hook = w32.user32.SetWinEventHook(ev_min, ev_max, None, self._proc_ref, 0, 0, flags)
            if hook:
                self._hooks.append(hook)

        # Emit initial active window state immediately
        fg = w32.user32.GetForegroundWindow()
        self._inspect_and_emit(fg)

    def stop(self) -> None:
        self._started = False
        self._on_change = None
        for hook in self._hooks:
            try:
                w32.user32.UnhookWinEvent(hook)
            except Exception:
                pass
        self._hooks.clear()
        self._proc_ref = None
        self._current_hwnd = 0
        self._visible_windows = ()
        self._last_emitted = None

    def _on_win_event(
        self,
        _hook: Any,
        event: int,
        hwnd: Any,
        id_object: int,
        id_child: int,
        _thread_id: int,
        _event_time: int,
    ) -> None:
        if not self._started or self._on_change is None:
            return

        hwnd_int = int(hwnd or 0)
        if event == w32.EVENT_SYSTEM_FOREGROUND:
            self._inspect_and_emit(hwnd)
            return

        if event == w32.EVENT_OBJECT_DESTROY:
            if id_object == w32.OBJID_WINDOW and hwnd_int:
                was_tracked = (
                    hwnd_int == self._current_hwnd
                    or any(w.window_id == hex(hwnd_int) for w in self._visible_windows)
                )
                if was_tracked:
                    if hwnd_int == self._current_hwnd:
                        self._current_hwnd = 0
                    fg = w32.user32.GetForegroundWindow()
                    self._inspect_and_emit(fg if int(fg or 0) != hwnd_int else None)
            return

        if event == w32.EVENT_OBJECT_LOCATIONCHANGE:
            if (
                id_object != w32.OBJID_WINDOW
                or id_child != w32.CHILDID_SELF
                or not hwnd_int
                or hwnd_int != self._current_hwnd
            ):
                return
            now = monotonic()
            if (now - self._last_location_emit) < _LOCATION_THROTTLE_S:
                return
            self._last_location_emit = now
            self._inspect_and_emit(hwnd)
            return

        if event in (
            w32.EVENT_SYSTEM_MOVESIZEEND,
            w32.EVENT_SYSTEM_MINIMIZESTART,
            w32.EVENT_SYSTEM_MINIMIZEEND,
        ):
            fg = w32.user32.GetForegroundWindow()
            self._inspect_and_emit(fg)

    def _inspect_and_emit(self, hwnd: Any) -> None:
        if self._on_change is None:
            return
        snapshot, work_area = self._build_snapshot(hwnd)
        visible = self._enumerate_visible_windows(int(hwnd or 0), snapshot)
        payload = (snapshot, work_area, visible)
        if payload == self._last_emitted:
            return
        self._visible_windows = visible
        self._last_emitted = payload
        try:
            self._on_change(snapshot, work_area)
        except Exception:
            logger.exception("Error dispatching Windows window snapshot")

    def _enumerate_visible_windows(
        self,
        active_hwnd_int: int,
        active_snapshot: WindowSnapshot | None,
    ) -> tuple[WindowSnapshot, ...]:
        """Walk top-level Win32 windows in front-to-back Z-order."""
        results: list[WindowSnapshot] = []
        seen_ids: set[str] = set()
        hwnd = w32.user32.GetTopWindow(None)
        steps = 0
        while hwnd and steps < 256:
            steps += 1
            hwnd_int = int(hwnd)
            if hwnd_int == active_hwnd_int and active_snapshot is not None:
                if active_snapshot.window_id not in seen_ids:
                    results.append(active_snapshot)
                    seen_ids.add(active_snapshot.window_id)
            else:
                snap = self._build_background_snapshot(hwnd)
                if snap is not None and snap.window_id not in seen_ids:
                    results.append(snap)
                    seen_ids.add(snap.window_id)
            hwnd = w32.user32.GetWindow(hwnd, w32.GW_HWNDNEXT)
        return tuple(results)

    def _build_background_snapshot(self, hwnd: Any) -> WindowSnapshot | None:
        hwnd_int = int(hwnd or 0)
        if not hwnd_int or not w32.user32.IsWindow(hwnd):
            return None
        if not w32.user32.IsWindowVisible(hwnd) or w32.user32.IsIconic(hwnd):
            return None
        if bool(w32.user32.GetWindow(hwnd, w32.GW_OWNER)):
            return None

        pid_val = w32.wintypes.DWORD(0)
        w32.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
        pid = int(pid_val.value)
        if pid == os.getpid():
            return None

        ex_style = int(w32.user32.GetWindowLongW(hwnd, w32.GWL_EXSTYLE))
        if (ex_style & w32.WS_EX_TOOLWINDOW) != 0:
            return None

        cls_buf = ctypes.create_unicode_buffer(256)
        w32.user32.GetClassNameW(hwnd, cls_buf, 256)
        class_name = cls_buf.value
        if class_name.strip().lower() in IGNORED_WINDOW_CLASSES:
            return None

        if _is_window_cloaked(hwnd):
            return None

        frame = _get_window_frame(hwnd)
        if frame is None:
            return None

        mon_rects = _get_monitor_rects_for_window(hwnd)
        mon_rect = mon_rects[0] if mon_rects is not None else None
        is_maximized = bool(w32.user32.IsZoomed(hwnd))
        is_fullscreen = (
            is_rect_fullscreen_on_monitor(frame, mon_rect, is_minimized=False)
            if mon_rect is not None
            else False
        )

        return WindowSnapshot(
            window_id=hex(hwnd_int),
            title="",
            app_class=class_name.lower(),
            pid=0,
            frame=frame,
            is_fullscreen=is_fullscreen,
            is_maximized=is_maximized,
            is_minimized=False,
            is_normal=True,
        )

    def _build_snapshot(self, hwnd: Any) -> tuple[WindowSnapshot | None, Rect | None]:
        hwnd_int = int(hwnd or 0)
        if not hwnd_int or not w32.user32.IsWindow(hwnd):
            self._current_hwnd = 0
            return (None, None)

        cls_buf = ctypes.create_unicode_buffer(256)
        w32.user32.GetClassNameW(hwnd, cls_buf, 256)
        class_name = cls_buf.value

        pid_val = w32.wintypes.DWORD(0)
        w32.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
        pid = int(pid_val.value)
        if pid == os.getpid():
            self._current_hwnd = 0
            return (None, None)
        exe_path = query_process_image_path(pid)
        proc_stem = extract_process_stem(exe_path)

        pid_val = w32.wintypes.DWORD(0)
        w32.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
        pid = int(pid_val.value)
        if pid == os.getpid():
            return None

        ex_style = int(w32.user32.GetWindowLongW(hwnd, w32.GWL_EXSTYLE))
        is_visible = bool(w32.user32.IsWindowVisible(hwnd))
        is_cloaked = _is_window_cloaked(hwnd)

        mon_rects = _get_monitor_rects_for_window(hwnd)
        work_area = mon_rects[1] if mon_rects is not None else None
        mon_rect = mon_rects[0] if mon_rects is not None else None

        if is_ignored_win32_window(
            class_name=class_name,
            process_stem=proc_stem,
            ex_style=ex_style,
            is_visible=is_visible,
            is_cloaked=is_cloaked,
        ):
            self._current_hwnd = 0
            return (None, work_area)

        frame = _get_window_frame(hwnd)
        if frame is None:
            self._current_hwnd = 0
            return (None, work_area)

        title_len = w32.user32.GetWindowTextLengthW(hwnd)
        title = ""
        if title_len > 0:
            t_buf = ctypes.create_unicode_buffer(title_len + 1)
            w32.user32.GetWindowTextW(hwnd, t_buf, title_len + 1)
            title = t_buf.value

        is_minimized = bool(w32.user32.IsIconic(hwnd))
        is_maximized = bool(w32.user32.IsZoomed(hwnd))
        is_fullscreen = (
            is_rect_fullscreen_on_monitor(frame, mon_rect, is_minimized=is_minimized)
            if mon_rect is not None
            else False
        )

        # Normal top-level windows have no owner window
        is_normal = not bool(w32.user32.GetWindow(hwnd, w32.GW_OWNER))

        self._current_hwnd = hwnd_int
        app_class = proc_stem or class_name.lower()
        snapshot = WindowSnapshot(
            window_id=hex(hwnd_int),
            title=title,
            app_class=app_class,
            pid=pid,
            frame=frame,
            is_fullscreen=is_fullscreen,
            is_maximized=is_maximized,
            is_minimized=is_minimized,
            is_normal=is_normal,
        )
        return (snapshot, work_area)
