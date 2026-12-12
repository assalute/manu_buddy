"""Native Windows 11 system tray icon via Win32 Shell_NotifyIconW."""

from __future__ import annotations

import ctypes
import logging
import math
import sys
from pathlib import Path
from typing import Any, Callable, Sequence

from PIL import Image

from manu_buddy.platform.windows import win32_api as w32

logger = logging.getLogger(__name__)

_TRAY_CLASS_NAME = "ManuDesktopBuddyTrayWindow"
_TRAY_ICON_UID = 1

_CMD_WAKE = 3001
_CMD_SNOOZE_CUSTOM = 3002
_CMD_QUIT = 3003
_CMD_NAP = 3004
_CMD_JUMP_WINDOW = 3005
_CMD_JUMP_DOWN = 3006
_CMD_FLOOR_ONLY = 3007
_CMD_RELOAD_CONFIG = 3008
_CMD_SNOOZE_BASE = 4000
_CMD_SIZE_BASE = 4100
_CMD_MONITOR_BASE = 4200

_SIZE_OPTIONS: tuple[tuple[str, float], ...] = (
    ("Small (75%)", 0.75),
    ("Medium (100%)", 1.0),
    ("Large (125%)", 1.25),
)


def format_tray_tooltip(is_snoozing: bool, remaining_seconds: float = 0.0) -> str:
    """Format Windows tray tooltip (max 127 chars for NOTIFYICONDATAW.szTip)."""
    if not is_snoozing:
        return "Manu Desktop Buddy"
    rem = max(0, int(math.ceil(remaining_seconds)))
    if rem >= 60:
        mins = max(1, int(math.ceil(rem / 60.0)))
        return f"Manu Desktop Buddy (Snoozing - {mins}m left)"
    if rem > 0:
        return f"Manu Desktop Buddy (Snoozing - {rem}s left)"
    return "Manu Desktop Buddy (Snoozing)"


def _find_ico_path(icon_path: str | None) -> Path | None:
    candidates: list[Path] = []
    if icon_path:
        p = Path(icon_path)
        if p.suffix.lower() == ".ico" and p.is_file():
            return p
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "icons" / "manu-buddy.ico")
        candidates.append(Path(meipass) / "manu-buddy.ico")
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / "manu-buddy.ico")
        candidates.append(exe_dir / "_internal" / "icons" / "manu-buddy.ico")
    resolved = Path(__file__).resolve()
    if len(resolved.parents) > 4:
        candidates.append(resolved.parents[4] / "packaging" / "icons" / "manu-buddy.ico")
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


class WindowsTrayIcon:
    """Native Windows notification-area tray icon with snooze menu & TaskbarCreated recovery."""

    def __init__(
        self,
        *,
        icon_path: str | None = None,
        snooze_presets: Sequence[int] | None = None,
        on_wake: Callable[[], None] | None = None,
        on_snooze: Callable[[int], None] | None = None,
        on_snooze_custom: Callable[[], None] | None = None,
        on_quit: Callable[[], None] | None = None,
    ) -> None:
        self._icon_path = icon_path
        self._snooze_presets: tuple[int, ...] = tuple(snooze_presets) if snooze_presets else (15, 30, 60)
        self._on_wake = on_wake
        self._on_snooze = on_snooze
        self._on_snooze_custom = on_snooze_custom
        self._on_quit = on_quit
        self._on_nap_now: Callable[[], None] | None = None
        self._on_jump_to_window: Callable[[], None] | None = None
        self._on_jump_down: Callable[[], None] | None = None
        self._on_toggle_perching: Callable[[bool], None] | None = None
        self._on_set_scale: Callable[[float], None] | None = None
        self._on_select_monitor: Callable[[int], None] | None = None
        self._on_reload_config: Callable[[], None] | None = None

        self._hwnd: Any = None
        self._hicon: Any = None
        self._owns_hicon = False
        self._class_registered = False
        self._wndproc_ref: Any = None
        self._taskbar_created_msg: int = 0
        self._added = False
        self._is_snoozing = False
        self._remaining_seconds = 0.0
        self._is_perched = False
        self._can_jump_to_window = False
        self._enable_perching = True
        self._sprite_scale = 1.0
        self._monitors: tuple[Any, ...] = ()
        self._active_monitor_index = 0

    def set_on_wake(self, cb: Callable[[], None]) -> None:
        self._on_wake = cb

    def set_on_snooze(self, cb: Callable[[int], None]) -> None:
        self._on_snooze = cb

    def set_on_snooze_custom(self, cb: Callable[[], None]) -> None:
        self._on_snooze_custom = cb

    def set_on_quit(self, cb: Callable[[], None]) -> None:
        self._on_quit = cb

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
        monitors: Sequence[Any],
        active_monitor_index: int,
    ) -> None:
        self._is_perched = bool(is_perched)
        self._can_jump_to_window = bool(can_jump_to_window)
        self._enable_perching = bool(enable_perching)
        self._sprite_scale = float(sprite_scale)
        self._monitors = tuple(monitors)
        self._active_monitor_index = int(active_monitor_index)

    def set_snoozing(self, is_snoozing: bool, *, remaining_seconds: float = 0.0) -> None:
        self._is_snoozing = bool(is_snoozing)
        self._remaining_seconds = max(0.0, float(remaining_seconds))
        if self._added and self._hwnd:
            self._update_notify_icon(w32.NIM_MODIFY)

    def start(self) -> None:
        if not w32.IS_WINDOWS or self._added:
            return
        w32.ensure_win32_bound()
        hinstance = w32.kernel32.GetModuleHandleW(None)
        self._taskbar_created_msg = int(w32.user32.RegisterWindowMessageW("TaskbarCreated"))
        self._wndproc_ref = w32.WNDPROC(self._wnd_proc)

        wc = w32.WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(w32.WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinstance
        wc.lpszClassName = _TRAY_CLASS_NAME

        atom = w32.user32.RegisterClassExW(ctypes.byref(wc))
        if atom:
            self._class_registered = True

        # Top-level hidden window (NOT HWND_MESSAGE) so we receive broadcast TaskbarCreated messages
        self._hwnd = w32.user32.CreateWindowExW(
            0,
            _TRAY_CLASS_NAME,
            "ManuTrayWindow",
            0,
            0,
            0,
            0,
            0,
            None,
            None,
            hinstance,
            None,
        )
        if not self._hwnd:
            logger.warning("Failed to create Windows tray window (err=%d)", ctypes.get_last_error())
            return

        self._hicon, self._owns_hicon = self._load_hicon()
        if self._update_notify_icon(w32.NIM_ADD):
            self._added = True
        else:
            logger.warning("Shell_NotifyIconW(NIM_ADD) failed (err=%d)", ctypes.get_last_error())

    def stop(self) -> None:
        if self._added and self._hwnd:
            try:
                nid = w32.NOTIFYICONDATAW()
                nid.cbSize = ctypes.sizeof(w32.NOTIFYICONDATAW)
                nid.hWnd = self._hwnd
                nid.uID = _TRAY_ICON_UID
                w32.shell32.Shell_NotifyIconW(w32.NIM_DELETE, ctypes.byref(nid))
            except Exception:
                pass
            self._added = False

        if self._hicon and self._owns_hicon:
            try:
                w32.user32.DestroyIcon(self._hicon)
            except Exception:
                pass
        self._hicon = None
        self._owns_hicon = False

        if self._hwnd:
            try:
                w32.user32.DestroyWindow(self._hwnd)
            except Exception:
                pass
            self._hwnd = None

        if self._class_registered:
            try:
                hinstance = w32.kernel32.GetModuleHandleW(None)
                w32.user32.UnregisterClassW(_TRAY_CLASS_NAME, hinstance)
            except Exception:
                pass
            self._class_registered = False

    def _load_hicon(self) -> tuple[Any, bool]:
        ico_path = _find_ico_path(self._icon_path)
        if ico_path is not None:
            hicon = w32.user32.LoadImageW(
                None,
                str(ico_path),
                w32.IMAGE_ICON,
                0,
                0,
                w32.LR_LOADFROMFILE | w32.LR_DEFAULTSIZE,
            )
            if hicon:
                return (hicon, True)

        if self._icon_path and Path(self._icon_path).is_file():
            try:
                with Image.open(self._icon_path) as img:
                    hicon = w32.create_hicon_from_image(img, size=32)
                    if hicon:
                        return (hicon, True)
            except Exception:
                logger.debug("Failed to create HICON from %s", self._icon_path, exc_info=True)

        fallback = w32.user32.LoadIconW(None, ctypes.c_void_p(w32.IDI_APPLICATION))
        return (fallback, False)

    def _update_notify_icon(self, action: int) -> bool:
        nid = w32.NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(w32.NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = _TRAY_ICON_UID
        nid.uFlags = w32.NIF_MESSAGE | w32.NIF_ICON | w32.NIF_TIP
        nid.uCallbackMessage = w32.WM_TRAY_CALLBACK
        nid.hIcon = self._hicon
        nid.szTip = format_tray_tooltip(self._is_snoozing, self._remaining_seconds)[:127]
        return bool(w32.shell32.Shell_NotifyIconW(action, ctypes.byref(nid)))

    def _wnd_proc(self, hwnd: Any, msg: int, wparam: int, lparam: int) -> int:
        if self._taskbar_created_msg and msg == self._taskbar_created_msg:
            if self._update_notify_icon(w32.NIM_ADD):
                self._added = True
            return 0

        if msg == w32.WM_TRAY_CALLBACK:
            mouse_msg = int(lparam) & 0xFFFF
            if mouse_msg in (w32.WM_RBUTTONUP, w32.WM_CONTEXTMENU):
                self._show_menu()
                return 0
            if mouse_msg in (w32.WM_LBUTTONUP, w32.WM_LBUTTONDBLCLK):
                if self._is_snoozing and self._on_wake is not None:
                    self._on_wake()
                return 0

        return int(w32.user32.DefWindowProcW(hwnd, msg, wparam, lparam))

    def _show_menu(self) -> None:
        if not self._hwnd:
            return
        hmenu = w32.user32.CreatePopupMenu()
        if not hmenu:
            return
        try:
            if self._is_snoozing:
                w32.user32.AppendMenuW(hmenu, w32.MF_STRING, _CMD_WAKE, "Wake Manu Now")
                w32.user32.AppendMenuW(hmenu, w32.MF_SEPARATOR, 0, None)

            nap_flags = w32.MF_STRING | (w32.MF_GRAYED if self._is_snoozing else 0)
            w32.user32.AppendMenuW(hmenu, nap_flags, _CMD_NAP, "Take a Nap")
            if self._is_perched:
                w32.user32.AppendMenuW(hmenu, nap_flags, _CMD_JUMP_DOWN, "Jump Down")
            else:
                jump_flags = w32.MF_STRING | (
                    0 if ((not self._is_snoozing) and self._can_jump_to_window) else w32.MF_GRAYED
                )
                w32.user32.AppendMenuW(hmenu, jump_flags, _CMD_JUMP_WINDOW, "Jump to Window")

            floor_flags = w32.MF_STRING | (0 if self._enable_perching else w32.MF_CHECKED)
            w32.user32.AppendMenuW(hmenu, floor_flags, _CMD_FLOOR_ONLY, "Floor Only (No Perching)")

            size_menu = w32.user32.CreatePopupMenu()
            if size_menu:
                for idx, (label, scale_val) in enumerate(_SIZE_OPTIONS):
                    flags = w32.MF_STRING | (
                        w32.MF_CHECKED if abs(self._sprite_scale - scale_val) < 0.08 else 0
                    )
                    w32.user32.AppendMenuW(size_menu, flags, _CMD_SIZE_BASE + idx, label)
                w32.user32.AppendMenuW(hmenu, w32.MF_POPUP, int(size_menu), "Size")

            if len(self._monitors) > 1:
                mon_menu = w32.user32.CreatePopupMenu()
                if mon_menu:
                    for mon in self._monitors:
                        mon_idx = int(getattr(mon, "index", 0))
                        mon_name = str(getattr(mon, "name", f"Monitor {mon_idx + 1}"))
                        flags = w32.MF_STRING | (
                            w32.MF_CHECKED if mon_idx == self._active_monitor_index else 0
                        )
                        w32.user32.AppendMenuW(mon_menu, flags, _CMD_MONITOR_BASE + mon_idx, mon_name)
                    w32.user32.AppendMenuW(hmenu, w32.MF_POPUP, int(mon_menu), "Monitor")

            w32.user32.AppendMenuW(hmenu, w32.MF_SEPARATOR, 0, None)
            for idx, minutes in enumerate(self._snooze_presets):
                w32.user32.AppendMenuW(
                    hmenu,
                    w32.MF_STRING,
                    _CMD_SNOOZE_BASE + idx,
                    f"Snooze {minutes} min",
                )
            if self._on_snooze_custom is not None:
                w32.user32.AppendMenuW(hmenu, w32.MF_STRING, _CMD_SNOOZE_CUSTOM, "Custom snooze...")
            w32.user32.AppendMenuW(hmenu, w32.MF_SEPARATOR, 0, None)
            w32.user32.AppendMenuW(hmenu, w32.MF_STRING, _CMD_RELOAD_CONFIG, "Reload Config")
            w32.user32.AppendMenuW(hmenu, w32.MF_STRING, _CMD_QUIT, "Quit Manu")

            pt = w32.POINT()
            w32.user32.GetCursorPos(ctypes.byref(pt))
            w32.user32.SetForegroundWindow(self._hwnd)
            cmd = int(
                w32.user32.TrackPopupMenuEx(
                    hmenu,
                    w32.TPM_LEFTALIGN | w32.TPM_BOTTOMALIGN | w32.TPM_RETURNCMD | w32.TPM_RIGHTBUTTON,
                    pt.x,
                    pt.y,
                    self._hwnd,
                    None,
                )
            )
            w32.user32.PostMessageW(self._hwnd, w32.WM_NULL, 0, 0)
            self._handle_command(cmd)
        finally:
            w32.user32.DestroyMenu(hmenu)

    def _handle_command(self, cmd: int) -> None:
        if cmd == 0:
            return
        if cmd == _CMD_WAKE and self._on_wake is not None:
            self._on_wake()
        elif cmd == _CMD_NAP and self._on_nap_now is not None:
            self._on_nap_now()
        elif cmd == _CMD_JUMP_WINDOW and self._on_jump_to_window is not None:
            self._on_jump_to_window()
        elif cmd == _CMD_JUMP_DOWN and self._on_jump_down is not None:
            self._on_jump_down()
        elif cmd == _CMD_FLOOR_ONLY and self._on_toggle_perching is not None:
            self._on_toggle_perching(not self._enable_perching)
        elif cmd == _CMD_RELOAD_CONFIG and self._on_reload_config is not None:
            self._on_reload_config()
        elif cmd == _CMD_SNOOZE_CUSTOM and self._on_snooze_custom is not None:
            self._on_snooze_custom()
        elif cmd == _CMD_QUIT and self._on_quit is not None:
            self._on_quit()
        elif _CMD_SIZE_BASE <= cmd < _CMD_SIZE_BASE + len(_SIZE_OPTIONS):
            if self._on_set_scale is not None:
                self._on_set_scale(_SIZE_OPTIONS[cmd - _CMD_SIZE_BASE][1])
        elif cmd >= _CMD_MONITOR_BASE and self._monitors:
            mon_idx = cmd - _CMD_MONITOR_BASE
            if (
                any(int(getattr(m, "index", -1)) == mon_idx for m in self._monitors)
                and self._on_select_monitor is not None
            ):
                self._on_select_monitor(mon_idx)
        elif _CMD_SNOOZE_BASE <= cmd < _CMD_SNOOZE_BASE + len(self._snooze_presets):
            if self._on_snooze is not None:
                self._on_snooze(self._snooze_presets[cmd - _CMD_SNOOZE_BASE])
