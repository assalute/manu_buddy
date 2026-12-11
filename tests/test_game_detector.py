"""Unit tests for LinuxGameDetector and platform factory stubs."""

from __future__ import annotations

import unittest
from typing import Callable

from gi.repository import GLib

from manu_buddy.core import config as core_config
from manu_buddy.core.models import Rect, WindowSnapshot
from manu_buddy.platform import create_platform_backends
from manu_buddy.platform.linux.game_detector_linux import (
    DEFAULT_ALWAYS_ALLOW_APPS,
    GAMEMODE_INTERFACE,
    LinuxGameDetector,
    is_game_window_class,
)


def _make_window(
    app_class: str,
    *,
    title: str = "Window",
    pid: int = 1000,
    is_fullscreen: bool = False,
    window_id: str = "win-1",
) -> WindowSnapshot:
    return WindowSnapshot(
        window_id=window_id,
        title=title,
        app_class=app_class,
        pid=pid,
        frame=Rect(0.0, 0.0, 2560.0, 1440.0),
        is_fullscreen=is_fullscreen,
        is_maximized=False,
        is_minimized=False,
        is_normal=True,
    )


class _ManualTimerScheduler:
    """Deterministic timer fake for testing restore debounce without sleeping."""

    def __init__(self) -> None:
        self._next_id = 1
        self.pending: dict[int, tuple[float, Callable[[], None]]] = {}
        self.cancelled: list[int] = []

    def schedule(self, delay_seconds: float, callback: Callable[[], None]) -> int:
        handle = self._next_id
        self._next_id += 1
        self.pending[handle] = (delay_seconds, callback)
        return handle

    def cancel(self, handle: int) -> None:
        self.cancelled.append(handle)
        self.pending.pop(handle, None)

    def fire_all(self) -> None:
        items = list(self.pending.items())
        self.pending.clear()
        for _handle, (_delay, cb) in items:
            cb()


class _FakeDBusConnection:
    def __init__(self, initial_client_count: int = 0) -> None:
        self.initial_client_count = initial_client_count
        self.subscribed_cb = None
        self.unsubscribed_ids: list[int] = []

    def signal_subscribe(
        self,
        sender,
        interface_name,
        member,
        object_path,
        arg0,
        flags,
        callback,
    ) -> int:
        self.subscribed_cb = callback
        return 42

    def signal_unsubscribe(self, sub_id: int) -> None:
        self.unsubscribed_ids.append(sub_id)

    def call_sync(self, *_args, **_kwargs) -> GLib.Variant:
        return GLib.Variant("(v)", (GLib.Variant("i", self.initial_client_count),))

    def emit_client_count(self, count: int) -> None:
        assert self.subscribed_cb is not None
        params = GLib.Variant(
            "(sa{sv}as)",
            (GAMEMODE_INTERFACE, {"ClientCount": GLib.Variant("i", count)}, []),
        )
        self.subscribed_cb(
            self,
            "com.feralinteractive.GameMode",
            "/com/feralinteractive/GameMode",
            "org.freedesktop.DBus.Properties",
            "PropertiesChanged",
            params,
        )


class _AsyncFakeDBusConnection:
    """Fake D-Bus connection implementing async ``call`` / ``call_finish``."""

    def __init__(self, initial_client_count: int = 0, *, fail_finish: bool = False) -> None:
        self.initial_client_count = initial_client_count
        self.fail_finish = fail_finish
        self.subscribed_cb = None
        self.unsubscribed_ids: list[int] = []
        self.pending_calls: list[tuple[object, object]] = []

    def signal_subscribe(
        self,
        sender,
        interface_name,
        member,
        object_path,
        arg0,
        flags,
        callback,
    ) -> int:
        self.subscribed_cb = callback
        return 77

    def signal_unsubscribe(self, sub_id: int) -> None:
        self.unsubscribed_ids.append(sub_id)

    def call(
        self,
        bus_name,
        object_path,
        interface_name,
        method_name,
        parameters,
        reply_type,
        flags,
        timeout_msec,
        cancellable,
        callback,
    ) -> None:
        self.pending_calls.append((cancellable, callback))

    def call_finish(self, _res) -> GLib.Variant:
        if self.fail_finish:
            raise RuntimeError("org.freedesktop.DBus.Error.ServiceUnknown")
        return GLib.Variant("(v)", (GLib.Variant("i", self.initial_client_count),))

    def call_sync(self, *_args, **_kwargs) -> GLib.Variant:
        raise AssertionError("call_sync must not be called when async bus.call is available")

    def complete_all(self) -> None:
        calls = list(self.pending_calls)
        self.pending_calls.clear()
        for _cancellable, callback in calls:
            callback(self, object())


class TestLinuxGameDetector(unittest.TestCase):
    def test_default_always_allow_apps_deduplicated(self) -> None:
        self.assertIs(DEFAULT_ALWAYS_ALLOW_APPS, core_config.DEFAULT_ALWAYS_ALLOW_APPS)

    def test_fullscreen_browsers_never_suppress(self) -> None:
        events: list[bool] = []
        detector = LinuxGameDetector(
            enable_gamemode_dbus=False,
            environ_reader=lambda _pid: {},
            ancestor_reader=lambda _pid: [],
        )
        detector.start(events.append)

        for browser_class in (
            "firefox",
            "org.mozilla.firefox",
            "google-chrome",
            "chromium",
            "brave-browser",
            "brave",
            "vivaldi-stable",
            "zen",
            "librewolf",
            "microsoft-edge",
        ):
            detector.update_active_window(
                _make_window(browser_class, title="YouTube", is_fullscreen=True, window_id=browser_class)
            )
            self.assertFalse(detector.is_gaming(), f"Fullscreen {browser_class} must NOT trigger game suppression")

        self.assertEqual(events, [])
        detector.stop()

    def test_allowlist_has_priority_over_gamemode_and_env(self) -> None:
        scheduler = _ManualTimerScheduler()
        detector = LinuxGameDetector(
            enable_gamemode_dbus=True,
            bus=_FakeDBusConnection(initial_client_count=1),
            environ_reader=lambda _pid: {"SteamAppId": "1245620"},
            ancestor_reader=lambda _pid: ["reaper"],
            schedule_once=scheduler.schedule,
            cancel_timer=scheduler.cancel,
        )
        detector.start(lambda _g: None)
        self.assertTrue(detector.is_gaming())

        # Focusing Firefox overrides GameMode + env heuristics via allowlist priority.
        detector.update_active_window(_make_window("firefox", is_fullscreen=True, pid=2000))
        scheduler.fire_all()
        self.assertFalse(detector.is_gaming())
        detector.stop()

    def test_elden_ring_detected_by_class_and_environ(self) -> None:
        events: list[bool] = []
        detector = LinuxGameDetector(
            enable_gamemode_dbus=False,
            environ_reader=lambda _pid: {},
            ancestor_reader=lambda _pid: [],
        )
        detector.start(events.append)

        # Detection via steam_app_1245620 window class
        detector.update_active_window(
            _make_window("steam_app_1245620", title="ELDEN RING", pid=5001, is_fullscreen=True)
        )
        self.assertTrue(detector.is_gaming())
        self.assertEqual(events, [True])
        detector.stop()

        # Detection via /proc/<pid>/environ SteamAppId=1245620 even with generic window class
        events2: list[bool] = []
        detector2 = LinuxGameDetector(
            enable_gamemode_dbus=False,
            environ_reader=lambda pid: {"SteamAppId": "1245620"} if pid == 5002 else {},
            ancestor_reader=lambda _pid: [],
        )
        detector2.start(events2.append)
        detector2.update_active_window(
            _make_window("eldenring", title="ELDEN RING", pid=5002, is_fullscreen=True)
        )
        self.assertTrue(detector2.is_gaming())
        self.assertEqual(events2, [True])
        detector2.stop()

    def test_cs2_detected_by_class_and_environ(self) -> None:
        detector = LinuxGameDetector(
            enable_gamemode_dbus=False,
            environ_reader=lambda _pid: {},
            ancestor_reader=lambda _pid: [],
        )
        detector.start(lambda _g: None)
        detector.update_active_window(_make_window("cs2", title="Counter-Strike 2", pid=6001, is_fullscreen=True))
        self.assertTrue(detector.is_gaming())
        detector.stop()

        detector2 = LinuxGameDetector(
            enable_gamemode_dbus=False,
            environ_reader=lambda pid: {"SteamAppId": "730"} if pid == 6002 else {},
            ancestor_reader=lambda _pid: [],
        )
        detector2.start(lambda _g: None)
        detector2.update_active_window(_make_window("sdl_app", title="Counter-Strike 2", pid=6002, is_fullscreen=True))
        self.assertTrue(detector2.is_gaming())
        detector2.stop()

    def test_gamemode_dbus_client_count_triggers_immediately(self) -> None:
        events: list[bool] = []
        fake_bus = _FakeDBusConnection(initial_client_count=0)
        scheduler = _ManualTimerScheduler()
        detector = LinuxGameDetector(
            enable_gamemode_dbus=True,
            bus=fake_bus,
            environ_reader=lambda _pid: {},
            ancestor_reader=lambda _pid: [],
            schedule_once=scheduler.schedule,
            cancel_timer=scheduler.cancel,
        )
        detector.start(events.append)
        self.assertFalse(detector.is_gaming())

        fake_bus.emit_client_count(1)
        self.assertTrue(detector.is_gaming())
        self.assertEqual(events, [True])

        # Dropping ClientCount to 0 starts 1-second restore debounce
        fake_bus.emit_client_count(0)
        self.assertTrue(detector.is_gaming())
        self.assertEqual(len(scheduler.pending), 1)
        delay, _ = next(iter(scheduler.pending.values()))
        self.assertAlmostEqual(delay, 1.0)

        scheduler.fire_all()
        self.assertFalse(detector.is_gaming())
        self.assertEqual(events, [True, False])

        detector.stop()
        self.assertEqual(fake_bus.unsubscribed_ids, [42])

    def test_restore_debounce_cancelled_on_quick_reentry(self) -> None:
        events: list[bool] = []
        scheduler = _ManualTimerScheduler()
        detector = LinuxGameDetector(
            enable_gamemode_dbus=False,
            restore_debounce_seconds=1.0,
            environ_reader=lambda _pid: {},
            ancestor_reader=lambda _pid: [],
            schedule_once=scheduler.schedule,
            cancel_timer=scheduler.cancel,
        )
        detector.start(events.append)

        # Enter game -> immediate suppression
        detector.update_active_window(_make_window("steam_app_1245620", window_id="game"))
        self.assertTrue(detector.is_gaming())
        self.assertEqual(events, [True])

        # Briefly alt-tab to terminal -> debounce scheduled, still hidden
        detector.update_active_window(_make_window("org.kde.konsole", window_id="term"))
        self.assertTrue(detector.is_gaming())
        self.assertEqual(len(scheduler.pending), 1)

        # Return to game before 1s elapses -> timer cancelled, no restore emitted
        detector.update_active_window(_make_window("steam_app_1245620", window_id="game"))
        self.assertTrue(detector.is_gaming())
        self.assertEqual(len(scheduler.pending), 0)
        self.assertEqual(len(scheduler.cancelled), 1)
        self.assertEqual(events, [True])

        # Leave game permanently and let 1s timer fire -> restored
        detector.update_active_window(_make_window("org.kde.konsole", window_id="term"))
        scheduler.fire_all()
        self.assertFalse(detector.is_gaming())
        self.assertEqual(events, [True, False])
        detector.stop()

    def test_process_ancestors_lutris_wine_and_user_override(self) -> None:
        # Wine / Proton ancestor heuristic
        detector = LinuxGameDetector(
            enable_gamemode_dbus=False,
            environ_reader=lambda _pid: {},
            ancestor_reader=lambda _pid: ["game.x86_64", "wine64-preloader", "pressure-vessel", "reaper"],
        )
        detector.start(lambda _g: None)
        detector.update_active_window(_make_window("unknown_app", pid=7001))
        self.assertTrue(detector.is_gaming())
        detector.stop()

        # Lutris env heuristic
        detector_lutris = LinuxGameDetector(
            enable_gamemode_dbus=False,
            environ_reader=lambda _pid: {"LUTRIS_GAME_UUID": "abc-123"},
            ancestor_reader=lambda _pid: [],
        )
        detector_lutris.start(lambda _g: None)
        detector_lutris.update_active_window(_make_window("custom_engine", pid=7002))
        self.assertTrue(detector_lutris.is_gaming())
        detector_lutris.stop()

        # .exe window class
        detector_exe = LinuxGameDetector(
            enable_gamemode_dbus=False,
            environ_reader=lambda _pid: {},
            ancestor_reader=lambda _pid: [],
        )
        detector_exe.start(lambda _g: None)
        detector_exe.update_active_window(_make_window("witcher3.exe", pid=7003))
        self.assertTrue(detector_exe.is_gaming())
        detector_exe.stop()

        # User always_suppress_apps override
        detector_user = LinuxGameDetector(
            enable_gamemode_dbus=False,
            always_suppress_apps=["retroarch"],
            environ_reader=lambda _pid: {},
            ancestor_reader=lambda _pid: [],
        )
        detector_user.start(lambda _g: None)
        detector_user.update_active_window(_make_window("retroarch", pid=7004))
        self.assertTrue(detector_user.is_gaming())
        detector_user.stop()

    def test_wine_gamescope_wl_and_explorer_exe_detection(self) -> None:
        for game_cls in ("wine", "Wine", "gamescope-wl", "Gamescope-WL", "explorer.exe", "Explorer.EXE"):
            self.assertTrue(is_game_window_class(game_cls), f"Expected game class detection for {game_cls}")

        detector = LinuxGameDetector(
            enable_gamemode_dbus=False,
            restore_debounce_seconds=0.0,
            environ_reader=lambda _pid: {},
            ancestor_reader=lambda _pid: [],
        )
        detector.start(lambda _g: None)

        for game_cls in ("wine", "gamescope-wl", "explorer.exe"):
            detector.update_active_window(_make_window(game_cls, pid=8100, is_fullscreen=True, window_id=game_cls))
            self.assertTrue(detector.is_gaming(), f"{game_cls} must trigger game suppression")

        # Browser allowlist stays priority #1 even for fullscreen browsers
        for browser_cls in ("firefox", "google-chrome", "chromium", "brave-browser", "zen"):
            detector.update_active_window(
                _make_window(browser_cls, pid=8200, is_fullscreen=True, window_id=browser_cls)
            )
            self.assertFalse(detector.is_gaming(), f"Fullscreen {browser_cls} must remain False")

        detector.stop()

    def test_async_gamemode_initial_count_query(self) -> None:
        events: list[bool] = []
        async_bus = _AsyncFakeDBusConnection(initial_client_count=2)
        detector = LinuxGameDetector(
            enable_gamemode_dbus=True,
            bus=async_bus,
            environ_reader=lambda _pid: {},
            ancestor_reader=lambda _pid: [],
        )
        detector.start(events.append)
        # Non-blocking start: pending async D-Bus query has not completed yet.
        self.assertEqual(len(async_bus.pending_calls), 1)
        self.assertFalse(detector.is_gaming())
        self.assertEqual(events, [])

        # Completing the async query updates state and notifies callback.
        async_bus.complete_all()
        self.assertTrue(detector.is_gaming())
        self.assertEqual(events, [True])
        detector.stop()
        self.assertEqual(async_bus.unsubscribed_ids, [77])

        # Missing gamemoded (call_finish raises) degrades cleanly.
        failing_bus = _AsyncFakeDBusConnection(initial_client_count=1, fail_finish=True)
        detector_fail = LinuxGameDetector(
            enable_gamemode_dbus=True,
            bus=failing_bus,
            environ_reader=lambda _pid: {},
            ancestor_reader=lambda _pid: [],
        )
        detector_fail.start(lambda _g: None)
        failing_bus.complete_all()
        self.assertFalse(detector_fail.is_gaming())
        detector_fail.stop()

        # Stopping before async completion cancels query and ignores late callback.
        late_events: list[bool] = []
        late_bus = _AsyncFakeDBusConnection(initial_client_count=1)
        detector_late = LinuxGameDetector(
            enable_gamemode_dbus=True,
            bus=late_bus,
            environ_reader=lambda _pid: {},
            ancestor_reader=lambda _pid: [],
        )
        detector_late.start(late_events.append)
        cancellable, _cb = late_bus.pending_calls[0]
        detector_late.stop()
        self.assertTrue(cancellable.is_cancelled())
        late_bus.complete_all()
        self.assertFalse(detector_late.is_gaming())
        self.assertEqual(late_events, [])

    def test_platform_factory_stubs_for_windows_and_macos(self) -> None:
        win_backends = create_platform_backends(platform_name="windows")
        self.assertEqual(type(win_backends.game_detector).__name__, "WindowsGameDetector")
        with self.assertRaises(NotImplementedError):
            create_platform_backends(platform_name="macos")


if __name__ == "__main__":
    unittest.main()
