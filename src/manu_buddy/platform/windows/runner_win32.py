"""Native Win32 main loop, timer scheduler, and single-instance application runner."""

from __future__ import annotations

import ctypes
import logging
import signal
from typing import Any, Callable

from manu_buddy.platform.windows import win32_api as w32

logger = logging.getLogger(__name__)

_RUNNER_CLASS_NAME = "ManuDesktopBuddyRunnerWindow"


class WindowsAppRunner:
    """Implements ``AppRunner`` via a native Win32 message loop and named mutex."""

    def __init__(
        self,
        application_id: str = "dev.manubuddy.App",
        *,
        allow_multiple: bool = False,
    ) -> None:
        self._application_id = application_id
        self._allow_multiple = bool(allow_multiple)
        self._hwnd: Any = None
        self._mutex: Any = None
        self._class_registered = False
        self._wndproc_ref: Any = None
        self._activate_msg: int = 0
        self._next_timer_id: int = 1
        self._timers: dict[int, Callable[[], bool]] = {}
        self._on_activate: Callable[[Any], None] | None = None
        self._on_shutdown: Callable[[], None] | None = None
        self._running = False
        self._quit_posted = False

    @property
    def hwnd(self) -> Any:
        return self._hwnd

    def _window_title(self) -> str:
        return f"ManuRunner::{self._application_id}"

    def _mutex_name(self) -> str:
        safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in self._application_id)
        return f"Local\\ManuDesktopBuddy_{safe}"

    def _ensure_message_window(self) -> None:
        if self._hwnd:
            return
        w32.ensure_win32_bound()
        hinstance = w32.kernel32.GetModuleHandleW(None)
        self._activate_msg = int(
            w32.user32.RegisterWindowMessageW(f"ManuDesktopBuddy_Activate_{self._application_id}")
        )
        self._wndproc_ref = w32.WNDPROC(self._wnd_proc)

        wc = w32.WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(w32.WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinstance
        wc.lpszClassName = _RUNNER_CLASS_NAME

        atom = w32.user32.RegisterClassExW(ctypes.byref(wc))
        if atom:
            self._class_registered = True

        self._hwnd = w32.user32.CreateWindowExW(
            0,
            _RUNNER_CLASS_NAME,
            self._window_title(),
            0,
            0,
            0,
            0,
            0,
            w32.HWND_MESSAGE,
            None,
            hinstance,
            None,
        )
        if not self._hwnd:
            raise OSError(f"CreateWindowExW failed for WindowsAppRunner (err={ctypes.get_last_error()})")

    def _wnd_proc(self, hwnd: Any, msg: int, wparam: int, lparam: int) -> int:
        if msg == w32.WM_TIMER:
            timer_id = int(wparam)
            callback = self._timers.get(timer_id)
            if callback is not None:
                try:
                    keep = bool(callback())
                except Exception:
                    logger.exception("Unhandled error in Win32 timer callback %d", timer_id)
                    keep = False
                if not keep and timer_id in self._timers:
                    self.cancel_source(timer_id)
            return 0

        if self._activate_msg and msg == self._activate_msg:
            if self._on_activate is not None:
                try:
                    self._on_activate(self)
                except Exception:
                    logger.exception("Error handling secondary activation")
            return 0

        if msg == w32.WM_CLOSE:
            self.quit()
            return 0

        if msg == w32.WM_DESTROY:
            if not self._quit_posted:
                self._quit_posted = True
                w32.user32.PostQuitMessage(0)
            return 0

        return int(w32.user32.DefWindowProcW(hwnd, msg, wparam, lparam))

    def schedule_ms(self, interval_ms: int, callback: Callable[[], bool]) -> int:
        self._ensure_message_window()
        timer_id = self._next_timer_id
        self._next_timer_id += 1
        ms = max(10, int(interval_ms))
        self._timers[timer_id] = callback
        res = w32.user32.SetTimer(self._hwnd, timer_id, ms, None)
        if not res:
            self._timers.pop(timer_id, None)
            raise OSError(f"SetTimer failed (err={ctypes.get_last_error()})")
        return timer_id

    def schedule_seconds(self, delay_s: int, callback: Callable[[], bool]) -> int:
        ms = max(1000, int(delay_s) * 1000)
        return self.schedule_ms(ms, callback)

    def cancel_source(self, source_id: Any) -> None:
        if source_id is None:
            return
        timer_id = int(source_id)
        self._timers.pop(timer_id, None)
        if self._hwnd:
            try:
                w32.user32.KillTimer(self._hwnd, timer_id)
            except Exception:
                pass

    def _try_acquire_single_instance(self) -> bool:
        """Return True if this process is primary; notify existing instance and return False otherwise."""
        if self._allow_multiple:
            return True
        w32.ensure_win32_bound()
        ctypes.set_last_error(0)
        handle = w32.kernel32.CreateMutexW(None, False, self._mutex_name())
        err = ctypes.get_last_error()
        if handle and err == w32.ERROR_ALREADY_EXISTS:
            w32.kernel32.CloseHandle(handle)
            activate_msg = int(
                w32.user32.RegisterWindowMessageW(
                    f"ManuDesktopBuddy_Activate_{self._application_id}"
                )
            )
            existing = w32.user32.FindWindowExW(
                w32.HWND_MESSAGE, None, _RUNNER_CLASS_NAME, self._window_title()
            )
            if existing and activate_msg:
                w32.user32.PostMessageW(existing, activate_msg, 0, 0)
            logger.info("Another Manu Desktop Buddy instance is already running; sent wake signal.")
            return False
        self._mutex = handle
        return True

    def run(
        self,
        *,
        on_activate: Callable[[Any], None],
        on_shutdown: Callable[[], None],
    ) -> int:
        w32.enable_per_monitor_dpi_awareness()
        w32.ensure_win32_bound()

        if not self._try_acquire_single_instance():
            return 0

        self._on_activate = on_activate
        self._on_shutdown = on_shutdown
        self._running = True
        self._quit_posted = False

        self._ensure_message_window()

        def _handle_sigint(_signum: int, _frame: Any) -> None:
            self.quit()

        prev_sigint = None
        try:
            prev_sigint = signal.signal(signal.SIGINT, _handle_sigint)
        except (ValueError, OSError):
            prev_sigint = None

        try:
            on_activate(self)

            msg = w32.MSG()
            while self._running:
                ret = w32.user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                w32.user32.TranslateMessage(ctypes.byref(msg))
                w32.user32.DispatchMessageW(ctypes.byref(msg))
            return 0
        finally:
            self._running = False
            if prev_sigint is not None:
                try:
                    signal.signal(signal.SIGINT, prev_sigint)
                except (ValueError, OSError):
                    pass
            try:
                on_shutdown()
            finally:
                self._cleanup()

    def quit(self) -> None:
        self._running = False
        if not self._quit_posted and w32.IS_WINDOWS:
            self._quit_posted = True
            try:
                w32.ensure_win32_bound()
                w32.user32.PostQuitMessage(0)
            except Exception:
                pass

    def _cleanup(self) -> None:
        for timer_id in list(self._timers.keys()):
            self.cancel_source(timer_id)
        if self._hwnd:
            try:
                w32.user32.DestroyWindow(self._hwnd)
            except Exception:
                pass
            self._hwnd = None
        if self._class_registered:
            try:
                hinstance = w32.kernel32.GetModuleHandleW(None)
                w32.user32.UnregisterClassW(_RUNNER_CLASS_NAME, hinstance)
            except Exception:
                pass
            self._class_registered = False
        if self._mutex:
            try:
                w32.kernel32.CloseHandle(self._mutex)
            except Exception:
                pass
            self._mutex = None
