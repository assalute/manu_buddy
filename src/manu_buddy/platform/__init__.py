"""OS platform backend factory for Manu Desktop Buddy.

Currently provides Linux Wayland (KDE Plasma 6 / KWin / GTK4 Layer Shell)
implementations, with clear stub boundaries for future Windows and macOS ports.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Any, Callable, Protocol, Sequence

from manu_buddy.core.models import GameDetector, OverlayBackend, TrayBackend, WindowTracker


class AppRunner(Protocol):
    """OS-specific main loop, timer scheduler, and single-instance application runner."""

    def schedule_ms(self, interval_ms: int, callback: Callable[[], bool]) -> Any: ...
    def schedule_seconds(self, delay_s: int, callback: Callable[[], bool]) -> Any: ...
    def cancel_source(self, source_id: Any) -> None: ...
    def run(
        self,
        *,
        on_activate: Callable[[Any], None],
        on_shutdown: Callable[[], None],
    ) -> int: ...
    def quit(self) -> None: ...


@dataclass
class PlatformBackends:
    """Container bundling all OS-specific backends wired by ``app.py``."""

    overlay: OverlayBackend
    window_tracker: WindowTracker
    game_detector: GameDetector
    tray: TrayBackend | None


def _normalize_platform(platform_name: str | None) -> str:
    raw = (platform_name or sys.platform).lower()
    if raw.startswith("linux"):
        return "linux"
    if raw in ("win32", "windows", "cygwin", "msys"):
        return "windows"
    if raw in ("darwin", "macos", "osx"):
        return "macos"
    return raw


def create_platform_backends(
    config: Any = None,
    *,
    platform_name: str | None = None,
    application: Any = None,
    icon_path: str | None = None,
    snooze_presets: Sequence[int] | None = None,
) -> PlatformBackends:
    """Instantiate platform backends for the active (or specified) OS."""
    target = _normalize_platform(platform_name)

    if target == "linux":
        from manu_buddy.platform.linux import create_linux_backends

        return create_linux_backends(
            application=application,
            config=config,
            icon_path=icon_path,
            snooze_presets=snooze_presets,
        )

    if target == "windows":
        from manu_buddy.platform.windows import create_windows_backends

        return create_windows_backends(
            application=application,
            config=config,
            icon_path=icon_path,
            snooze_presets=snooze_presets,
        )

    if target == "macos":
        raise NotImplementedError(
            "macOS platform backend is not yet implemented "
            "(planned: NSWindow floating overlay, NSWorkspace/Accessibility window tracker, "
            "and Game Mode / process detection)."
        )

    raise NotImplementedError(f"Unsupported platform: {target!r}")


def create_overlay(
    *,
    platform_name: str | None = None,
    application: Any = None,
    snooze_presets: Sequence[int] | None = None,
) -> OverlayBackend:
    """Create only the OS overlay backend."""
    target = _normalize_platform(platform_name)
    if target == "linux":
        from manu_buddy.platform.linux import create_linux_overlay

        return create_linux_overlay(
            application=application,
            snooze_presets=snooze_presets,
        )
    if target == "windows":
        from manu_buddy.platform.windows import create_windows_overlay

        return create_windows_overlay(
            application=application,
            snooze_presets=snooze_presets,
        )
    if target == "macos":
        raise NotImplementedError("macOS overlay backend is not yet implemented.")
    raise NotImplementedError(f"Unsupported platform: {target!r}")


def create_window_tracker(*, platform_name: str | None = None) -> WindowTracker:
    """Create only the OS active-window tracker backend."""
    target = _normalize_platform(platform_name)
    if target == "linux":
        from manu_buddy.platform.linux import create_linux_window_tracker

        return create_linux_window_tracker()
    if target == "windows":
        from manu_buddy.platform.windows import create_windows_window_tracker

        return create_windows_window_tracker()
    if target == "macos":
        raise NotImplementedError("macOS window tracker is not yet implemented.")
    raise NotImplementedError(f"Unsupported platform: {target!r}")


def create_game_detector(
    *,
    platform_name: str | None = None,
    config: Any = None,
) -> GameDetector:
    """Create only the OS game detector backend."""
    target = _normalize_platform(platform_name)
    if target == "linux":
        from manu_buddy.platform.linux import create_linux_game_detector

        return create_linux_game_detector(config=config)
    if target == "windows":
        from manu_buddy.platform.windows import create_windows_game_detector

        return create_windows_game_detector(config=config)
    if target == "macos":
        raise NotImplementedError("macOS game detector is not yet implemented.")
    raise NotImplementedError(f"Unsupported platform: {target!r}")


def create_tray(
    *,
    platform_name: str | None = None,
    icon_path: str | None = None,
    snooze_presets: Sequence[int] | None = None,
    on_wake: Callable[[], None] | None = None,
    on_snooze: Callable[[int], None] | None = None,
    on_snooze_custom: Callable[[], None] | None = None,
    on_quit: Callable[[], None] | None = None,
) -> Any:
    """Create only the OS system tray backend."""
    target = _normalize_platform(platform_name)
    if target == "linux":
        from manu_buddy.platform.linux import create_linux_tray

        return create_linux_tray(
            icon_path=icon_path,
            snooze_presets=snooze_presets,
            on_wake=on_wake,
            on_snooze=on_snooze,
            on_snooze_custom=on_snooze_custom,
            on_quit=on_quit,
        )
    if target == "windows":
        from manu_buddy.platform.windows import create_windows_tray

        return create_windows_tray(
            icon_path=icon_path,
            snooze_presets=snooze_presets,
            on_wake=on_wake,
            on_snooze=on_snooze,
            on_snooze_custom=on_snooze_custom,
            on_quit=on_quit,
        )
    if target == "macos":
        raise NotImplementedError("macOS tray backend is not yet implemented.")
    raise NotImplementedError(f"Unsupported platform: {target!r}")


def create_runner(
    *,
    platform_name: str | None = None,
    application_id: str = "dev.manubuddy.App",
    allow_multiple: bool = False,
) -> AppRunner:
    """Create the OS main-loop and single-instance application runner."""
    target = _normalize_platform(platform_name)
    if target == "linux":
        from manu_buddy.platform.linux import create_linux_runner

        return create_linux_runner(
            application_id=application_id,
            allow_multiple=allow_multiple,
        )
    if target == "windows":
        from manu_buddy.platform.windows import create_windows_runner

        return create_windows_runner(
            application_id=application_id,
            allow_multiple=allow_multiple,
        )
    if target == "macos":
        raise NotImplementedError("macOS application runner is not yet implemented.")
    raise NotImplementedError(f"Unsupported platform: {target!r}")


create_backends = create_platform_backends

__all__ = [
    "AppRunner",
    "PlatformBackends",
    "create_backends",
    "create_game_detector",
    "create_overlay",
    "create_platform_backends",
    "create_runner",
    "create_tray",
    "create_window_tracker",
]
