"""Windows 11 native Win32 platform backend bundle for Manu Desktop Buddy."""

from __future__ import annotations

from typing import Any, Callable, Sequence

from manu_buddy.platform import PlatformBackends
from manu_buddy.platform.windows.game_detector_win32 import WindowsGameDetector
from manu_buddy.platform.windows.overlay_win32 import WindowsOverlayBackend
from manu_buddy.platform.windows.runner_win32 import WindowsAppRunner
from manu_buddy.platform.windows.tray_win32 import WindowsTrayIcon
from manu_buddy.platform.windows.window_tracker_win32 import WindowsWindowTracker


def create_windows_overlay(
    *,
    application: Any = None,
    snooze_presets: Sequence[int] | None = None,
) -> WindowsOverlayBackend:
    del application
    return WindowsOverlayBackend(snooze_presets=snooze_presets)


def create_windows_window_tracker() -> WindowsWindowTracker:
    return WindowsWindowTracker()


def create_windows_game_detector(
    *,
    config: Any = None,
    runner: Any = None,
) -> WindowsGameDetector:
    schedule_ms = getattr(runner, "schedule_ms", None) if runner is not None else None
    cancel_source = getattr(runner, "cancel_source", None) if runner is not None else None
    return WindowsGameDetector(
        config=config,
        schedule_ms=schedule_ms,
        cancel_source=cancel_source,
    )


def create_windows_tray(
    *,
    icon_path: str | None = None,
    snooze_presets: Sequence[int] | None = None,
    on_wake: Callable[[], None] | None = None,
    on_snooze: Callable[[int], None] | None = None,
    on_snooze_custom: Callable[[], None] | None = None,
    on_quit: Callable[[], None] | None = None,
) -> WindowsTrayIcon:
    del on_snooze, on_snooze_custom, on_quit
    tray = WindowsTrayIcon(
        icon_path=icon_path,
        snooze_presets=snooze_presets,
    )
    if on_wake is not None:
        tray.set_on_activate(on_wake)
    return tray


def create_windows_runner(
    *,
    application_id: str = "dev.manubuddy.App",
    allow_multiple: bool = False,
) -> WindowsAppRunner:
    return WindowsAppRunner(
        application_id=application_id,
        allow_multiple=allow_multiple,
    )


def create_windows_backends(
    *,
    application: Any = None,
    config: Any = None,
    icon_path: str | None = None,
    snooze_presets: Sequence[int] | None = None,
) -> PlatformBackends:
    return PlatformBackends(
        overlay=create_windows_overlay(application=application, snooze_presets=snooze_presets),
        window_tracker=create_windows_window_tracker(),
        game_detector=create_windows_game_detector(config=config, runner=application),
        tray=create_windows_tray(icon_path=icon_path, snooze_presets=snooze_presets),
    )


__all__ = [
    "WindowsAppRunner",
    "WindowsGameDetector",
    "WindowsOverlayBackend",
    "WindowsTrayIcon",
    "WindowsWindowTracker",
    "create_windows_backends",
    "create_windows_game_detector",
    "create_windows_overlay",
    "create_windows_runner",
    "create_windows_tray",
    "create_windows_window_tracker",
]
