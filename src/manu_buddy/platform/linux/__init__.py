"""Linux Wayland (KDE Plasma 6 / KWin / GTK4 Layer Shell) platform backends."""

from __future__ import annotations

import ctypes
import logging
import os
import signal
from typing import Any, Callable, Sequence

from manu_buddy.core.models import GameDetector, OverlayBackend, WindowTracker
from manu_buddy.platform import PlatformBackends

logger = logging.getLogger(__name__)

_PRELOADED = False


def preload_gtk4_layer_shell() -> None:
    """Preload ``libgtk4-layer-shell.so.0`` and configure lightweight Cairo GSK rendering.

    CRITICAL INVARIANT: Must run BEFORE ``gi.require_version("Gtk", "4.0")`` or any
    GTK4 initialization so ``zwlr_layer_shell_v1`` binds properly on Wayland.
    """
    global _PRELOADED
    if _PRELOADED:
        return
    _PRELOADED = True
    os.environ.setdefault("GSK_RENDERER", "cairo")
    os.environ.setdefault("GDK_DISABLE", "vulkan,gl")
    try:
        ctypes.CDLL("libgtk4-layer-shell.so.0", mode=ctypes.RTLD_GLOBAL)
    except OSError:
        pass


# Ensure preload runs as soon as the Linux platform package is imported.
preload_gtk4_layer_shell()


def _import_glib() -> Any:
    preload_gtk4_layer_shell()
    from gi.repository import GLib

    return GLib


class LinuxAppRunner:
    """GTK4/GLib application runner with single-instance lock, timers, and Unix signals."""

    def __init__(
        self,
        *,
        application_id: str = "dev.manubuddy.App",
        allow_multiple: bool = False,
    ) -> None:
        self._application_id = application_id
        self._allow_multiple = bool(allow_multiple)
        self._gtk_app: Any | None = None
        self._held: bool = False
        self._signal_sources: list[Any] = []

    @property
    def application_id(self) -> str:
        return self._application_id

    @property
    def allow_multiple(self) -> bool:
        return self._allow_multiple

    def schedule_ms(self, interval_ms: int, callback: Callable[[], bool]) -> Any:
        return _import_glib().timeout_add(interval_ms, callback)

    def schedule_seconds(self, delay_s: int, callback: Callable[[], bool]) -> Any:
        return _import_glib().timeout_add_seconds(delay_s, callback)

    def cancel_source(self, source_id: Any) -> None:
        try:
            _import_glib().source_remove(source_id)
        except Exception:
            pass

    def _clear_signal_sources(self) -> None:
        if not self._signal_sources:
            return
        sources = list(self._signal_sources)
        self._signal_sources.clear()
        for src_id in sources:
            self.cancel_source(src_id)

    def run(
        self,
        *,
        on_activate: Callable[[Any], None],
        on_shutdown: Callable[[], None],
    ) -> int:
        """Run the GTK4 application main loop with single-instance lock & SIGINT/SIGTERM handling."""
        preload_gtk4_layer_shell()
        import gi

        gi.require_version("Gtk", "4.0")
        from gi.repository import Gio, GLib, Gtk

        default_flags = getattr(
            Gio.ApplicationFlags,
            "DEFAULT_FLAGS",
            getattr(Gio.ApplicationFlags, "FLAGS_NONE", 0),
        )
        flags = Gio.ApplicationFlags.NON_UNIQUE if self._allow_multiple else default_flags

        gtk_app = Gtk.Application(
            application_id=self._application_id,
            flags=flags,
        )
        self._gtk_app = gtk_app

        def _handle_activate(app: Any) -> None:
            if not self._held:
                app.hold()
                self._held = True
            on_activate(app)

        def _handle_unix_signal() -> bool:
            logger.info("Received termination signal; shutting down Manu Desktop Buddy cleanly")
            on_shutdown()
            self.quit()
            return False

        gtk_app.connect("activate", _handle_activate)
        gtk_app.connect("shutdown", lambda _app: on_shutdown())

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                src_id = GLib.unix_signal_add(GLib.PRIORITY_HIGH, sig, _handle_unix_signal)
                self._signal_sources.append(src_id)
            except Exception:
                logger.debug("Could not attach GLib unix signal handler for %s", sig, exc_info=True)

        try:
            exit_code = int(gtk_app.run(None))
        finally:
            self._clear_signal_sources()
            on_shutdown()
        return exit_code

    def quit(self) -> None:
        """Release application hold, remove signal sources, and exit GTK main loop."""
        self._clear_signal_sources()
        if self._gtk_app is not None:
            if self._held:
                self._held = False
                try:
                    self._gtk_app.release()
                except Exception:
                    pass
            try:
                self._gtk_app.quit()
            except Exception:
                pass


def create_linux_runner(
    *,
    application_id: str = "dev.manubuddy.App",
    allow_multiple: bool = False,
) -> LinuxAppRunner:
    """Construct the Linux GTK4/GLib application runner."""
    return LinuxAppRunner(
        application_id=application_id,
        allow_multiple=allow_multiple,
    )


def _extract_snooze_presets(config: Any, explicit: Sequence[int] | None) -> tuple[int, ...]:
    if explicit is not None:
        return tuple(int(m) for m in explicit)
    if config is not None:
        presets = getattr(config, "snooze_presets_minutes", None)
        if presets:
            return tuple(int(m) for m in presets)
    return (15, 30, 60)


def create_linux_overlay(
    *,
    application: Any = None,
    snooze_presets: Sequence[int] | None = None,
) -> OverlayBackend:
    """Construct the GTK4 Layer Shell overlay backend."""
    from manu_buddy.platform.linux.overlay_gtk4 import Gtk4LayerOverlay

    return Gtk4LayerOverlay(
        application=application,
        snooze_presets=tuple(snooze_presets) if snooze_presets is not None else (15, 30, 60),
    )


def create_linux_window_tracker() -> WindowTracker:
    """Construct the KDE KWin 6 D-Bus window tracker backend."""
    from manu_buddy.platform.linux.window_tracker_kwin import KWinWindowTracker

    return KWinWindowTracker()


def create_linux_game_detector(*, config: Any = None) -> GameDetector:
    """Construct the Linux game detector (allowlist + GameMode + /proc + psutil)."""
    from manu_buddy.platform.linux.game_detector_linux import LinuxGameDetector

    game_cfg = getattr(config, "game_detection", config)
    return LinuxGameDetector(config=game_cfg)


def create_linux_tray(
    *,
    icon_path: str | None = None,
    snooze_presets: Sequence[int] | None = None,
    on_wake: Callable[[], None] | None = None,
    on_snooze: Callable[[int], None] | None = None,
    on_snooze_custom: Callable[[], None] | None = None,
    on_quit: Callable[[], None] | None = None,
) -> Any:
    """Construct the KDE StatusNotifierItem D-Bus tray icon."""
    from manu_buddy.platform.linux.tray_linux import LinuxTrayIcon

    tray = LinuxTrayIcon(
        icon_path=icon_path,
        snooze_presets=tuple(snooze_presets) if snooze_presets is not None else (15, 30, 60),
    )
    if on_wake is not None:
        tray.set_on_wake(on_wake)
    if on_snooze is not None:
        tray.set_on_snooze(on_snooze)
    if on_snooze_custom is not None and hasattr(tray, "set_on_snooze_custom"):
        tray.set_on_snooze_custom(on_snooze_custom)
    if on_quit is not None:
        tray.set_on_quit(on_quit)
    return tray


def create_linux_backends(
    *,
    application: Any = None,
    config: Any = None,
    icon_path: str | None = None,
    snooze_presets: Sequence[int] | None = None,
) -> PlatformBackends:
    """Instantiate all Linux backends in one bundle."""
    presets = _extract_snooze_presets(config, snooze_presets)
    return PlatformBackends(
        overlay=create_linux_overlay(application=application, snooze_presets=presets),
        window_tracker=create_linux_window_tracker(),
        game_detector=create_linux_game_detector(config=config),
        tray=create_linux_tray(icon_path=icon_path, snooze_presets=presets),
    )


__all__ = [
    "LinuxAppRunner",
    "create_linux_backends",
    "create_linux_game_detector",
    "create_linux_overlay",
    "create_linux_runner",
    "create_linux_tray",
    "create_linux_window_tracker",
    "preload_gtk4_layer_shell",
]
