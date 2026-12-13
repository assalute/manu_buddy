"""Native Windows 11 system tray icon via Win32 Shell_NotifyIconW."""

from __future__ import annotations

import ctypes
import logging
import math
import sys
from pathlib import Path
from typing import Any, Callable, Sequence

from PIL import Image

from manu_buddy.core.menu import (
    MenuAction,
    MenuActionKind,
    MenuItem,
    MenuState,
    build_menu,
    index_menu_actions,
)
from manu_buddy.platform.windows import win32_api as w32
from manu_buddy.platform.windows.menu_win32 import populate_win32_menu

logger = logging.getLogger(__name__)

_TRAY_CLASS_NAME = "ManuDesktopBuddyTrayWindow"
_TRAY_ICON_UID = 1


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
    """Native Windows notification-area tray icon with declarative menu & TaskbarCreated recovery."""

    def __init__(
        self,
        *,
        icon_path: str | None = None,
        snooze_presets: Sequence[int] | None = None,
    ) -> None:
        self._icon_path = icon_path
        presets = tuple(int(m) for m in snooze_presets if int(m) > 0) if snooze_presets else (15, 30, 60)

        self._on_menu_action: Callable[[MenuAction], None] | None = None
        self._on_activate: Callable[[], None] | None = None

        self._hwnd: Any = None
        self._hicon: Any = None
        self._owns_hicon = False
        self._class_registered = False
        self._wndproc_ref: Any = None
        self._taskbar_created_msg: int = 0
        self._added = False

        self._menu_state: MenuState = MenuState(snooze_presets=presets)
        self._menu_tree: tuple[MenuItem, ...] = build_menu(self._menu_state, surface="tray")
        self._menu_actions: dict[int, MenuAction] = index_menu_actions(self._menu_tree)

    def set_on_menu_action(self, cb: Callable[[MenuAction], None]) -> None:
        self._on_menu_action = cb

    def set_on_activate(self, cb: Callable[[], None]) -> None:
        self._on_activate = cb

    @property
    def menu_items(self) -> tuple[MenuItem, ...]:
        return self._menu_tree

    def set_menu_state(self, state: MenuState) -> None:
        old_tooltip = format_tray_tooltip(
            self._menu_state.is_snoozing, self._menu_state.snooze_remaining_seconds
        )
        if state == self._menu_state:
            return
        self._menu_state = state
        self._menu_tree = build_menu(state, surface="tray")
        self._menu_actions = index_menu_actions(self._menu_tree)
        new_tooltip = format_tray_tooltip(state.is_snoozing, state.snooze_remaining_seconds)
        if self._added and self._hwnd and new_tooltip != old_tooltip:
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
        nid.szTip = format_tray_tooltip(
            self._menu_state.is_snoozing, self._menu_state.snooze_remaining_seconds
        )[:127]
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
                if self._menu_state.is_snoozing:
                    if self._on_activate is not None:
                        self._on_activate()
                    elif self._on_menu_action is not None:
                        self._on_menu_action(MenuAction(MenuActionKind.WAKE))
                return 0

        return int(w32.user32.DefWindowProcW(hwnd, msg, wparam, lparam))

    def _show_menu(self) -> None:
        if not self._hwnd:
            return
        hmenu = w32.user32.CreatePopupMenu()
        if not hmenu:
            return
        try:
            populate_win32_menu(hmenu, self._menu_tree)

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

    def _handle_command(self, cmd: int) -> bool:
        if cmd == 0:
            return False
        action = self._menu_actions.get(cmd)
        if action is None:
            return False
        if self._on_menu_action is not None:
            self._on_menu_action(action)
        return True
