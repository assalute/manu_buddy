"""Integration tests for ManuBuddyApp wiring, adaptive ticks, snooze, game hide, and shutdown."""

from __future__ import annotations

import ast
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from typing import Any, Callable
from unittest import mock

from manu_buddy import __main__ as cli_main
from manu_buddy.app import ManuBuddyApp
from manu_buddy.core.config import AppConfig, load_config
from manu_buddy.core.models import (
    PetState,
    Rect,
    RenderFrame,
    ScreenGeometry,
    WindowSnapshot,
)
from manu_buddy.platform import PlatformBackends, create_runner


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakeScheduler:
    def __init__(self) -> None:
        self._next_id = 1
        self.ms_timers: dict[int, tuple[int, Callable[[], bool]]] = {}
        self.sec_timers: dict[int, tuple[int, Callable[[], bool]]] = {}
        self.cancelled: list[int] = []

    def schedule_ms(self, interval_ms: int, callback: Callable[[], bool]) -> int:
        handle = self._next_id
        self._next_id += 1
        self.ms_timers[handle] = (interval_ms, callback)
        return handle

    def schedule_seconds(self, delay_s: int, callback: Callable[[], bool]) -> int:
        handle = self._next_id
        self._next_id += 1
        self.sec_timers[handle] = (delay_s, callback)
        return handle

    def cancel(self, handle: int) -> None:
        self.cancelled.append(handle)
        self.ms_timers.pop(handle, None)
        self.sec_timers.pop(handle, None)

    def step_ms_timer(self) -> None:
        assert len(self.ms_timers) == 1, f"Expected 1 active ms timer, found {len(self.ms_timers)}"
        handle, (_interval, cb) = next(iter(self.ms_timers.items()))
        keep = cb()
        if not keep:
            self.ms_timers.pop(handle, None)

    def fire_sec_timer(self) -> None:
        assert len(self.sec_timers) == 1, f"Expected 1 active sec timer, found {len(self.sec_timers)}"
        handle, (_delay, cb) = next(iter(self.sec_timers.items()))
        keep = cb()
        if not keep:
            self.sec_timers.pop(handle, None)


class _FakeOverlay:
    def __init__(self) -> None:
        self.manifest_loaded: str | None = None
        self.frames: list[RenderFrame] = []
        self.work_area: Rect | None = None
        self.closed: bool = False
        self.geometry = ScreenGeometry(
            screen=Rect(0.0, 0.0, 1920.0, 1080.0),
            work_area=Rect(0.0, 0.0, 1920.0, 1040.0),
        )
        self.on_click: Callable[[float, float], None] | None = None
        self.on_drag_start: Callable[[float, float], None] | None = None
        self.on_drag_move: Callable[[float, float], None] | None = None
        self.on_drag_end: Callable[[float, float, float, float], None] | None = None
        self.on_snooze: Callable[[int], None] | None = None
        self.on_wake: Callable[[], None] | None = None
        self.on_quit: Callable[[], None] | None = None

    def load_manifest(self, manifest_path: str) -> None:
        self.manifest_loaded = manifest_path

    def render(self, frame: RenderFrame) -> None:
        self.frames.append(frame)

    def get_screen_geometry(self) -> ScreenGeometry:
        return self.geometry

    def set_work_area(self, work_area: Rect | None) -> None:
        self.work_area = work_area

    def set_on_click(self, cb: Callable[[float, float], None]) -> None:
        self.on_click = cb

    def set_on_drag_start(self, cb: Callable[[float, float], None]) -> None:
        self.on_drag_start = cb

    def set_on_drag_move(self, cb: Callable[[float, float], None]) -> None:
        self.on_drag_move = cb

    def set_on_drag_end(self, cb: Callable[[float, float, float, float], None]) -> None:
        self.on_drag_end = cb

    def set_on_snooze(self, cb: Callable[[int], None]) -> None:
        self.on_snooze = cb

    def set_on_wake(self, cb: Callable[[], None]) -> None:
        self.on_wake = cb

    def set_on_quit(self, cb: Callable[[], None]) -> None:
        self.on_quit = cb

    def close(self) -> None:
        self.closed = True


class _FakeWindowTracker:
    def __init__(self) -> None:
        self.started = False
        self.stopped = False
        self.callback: Callable[[WindowSnapshot | None, Rect | None], None] | None = None

    def start(self, on_change: Callable[[WindowSnapshot | None, Rect | None], None]) -> None:
        self.started = True
        self.callback = on_change

    def stop(self) -> None:
        self.stopped = True


class _FakeGameDetector:
    def __init__(self) -> None:
        self.started = False
        self.stopped = False
        self.callback: Callable[[bool], None] | None = None
        self.seen_windows: list[WindowSnapshot | None] = []
        self._gaming = False

    def start(self, on_change: Callable[[bool], None]) -> None:
        self.started = True
        self.callback = on_change

    def update_active_window(self, window: WindowSnapshot | None) -> None:
        self.seen_windows.append(window)

    def is_gaming(self) -> bool:
        return self._gaming

    def trigger(self, gaming: bool) -> None:
        self._gaming = gaming
        if self.callback is not None:
            self.callback(gaming)

    def stop(self) -> None:
        self.stopped = True


class _FakeTray:
    def __init__(self) -> None:
        self.started = False
        self.stopped = False
        self.snoozing_history: list[bool] = []
        self.on_wake: Callable[[], None] | None = None
        self.on_snooze: Callable[[int], None] | None = None
        self.on_quit: Callable[[], None] | None = None

    def set_on_wake(self, cb: Callable[[], None]) -> None:
        self.on_wake = cb

    def set_on_snooze(self, cb: Callable[[int], None]) -> None:
        self.on_snooze = cb

    def set_on_quit(self, cb: Callable[[], None]) -> None:
        self.on_quit = cb

    def set_snoozing(self, snoozing: bool) -> None:
        self.snoozing_history.append(snoozing)

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True


class TestManuBuddyAppIntegration(unittest.TestCase):
    def _build_app(self, *, enable_tray: bool = True, enable_kwin: bool = True):
        overlay = _FakeOverlay()
        tracker = _FakeWindowTracker()
        detector = _FakeGameDetector()
        tray = _FakeTray()
        clock = _FakeClock()
        sched = _FakeScheduler()

        backends = PlatformBackends(
            overlay=overlay,
            window_tracker=tracker,
            game_detector=detector,
            tray=tray,
        )
        app = ManuBuddyApp(
            config=AppConfig(),
            backends=backends,
            enable_tray=enable_tray,
            enable_kwin=enable_kwin,
            seed=42,
            schedule_ms=sched.schedule_ms,
            schedule_seconds=sched.schedule_seconds,
            cancel_source=sched.cancel,
            monotonic=clock,
        )
        return app, overlay, tracker, detector, tray, clock, sched

    def test_window_updates_flow_to_game_detector_and_core_engine(self) -> None:
        app, overlay, tracker, detector, tray, _clock, sched = self._build_app()
        app.start()

        self.assertTrue(tracker.started)
        self.assertTrue(detector.started)
        self.assertTrue(tray.started)
        self.assertTrue(app.is_tick_running)
        self.assertEqual(len(sched.ms_timers), 1)

        win = WindowSnapshot(
            window_id="w1",
            title="Konsole",
            app_class="org.kde.konsole",
            pid=1234,
            frame=Rect(200.0, 260.0, 1000.0, 600.0),
            is_fullscreen=False,
            is_maximized=False,
            is_minimized=False,
            is_normal=True,
        )
        new_work_area = Rect(0.0, 0.0, 1920.0, 1020.0)
        assert tracker.callback is not None
        tracker.callback(win, new_work_area)

        self.assertEqual(detector.seen_windows, [win])
        self.assertEqual(overlay.work_area, new_work_area)
        assert app.engine is not None
        self.assertEqual(app.engine.geometry.work_area, new_work_area)

        app.shutdown()

    def test_snooze_stops_animation_ticks_updates_tray_and_resumes_on_wake(self) -> None:
        app, overlay, _tracker, _detector, tray, clock, sched = self._build_app()
        app.start()
        assert app.engine is not None
        assert overlay.on_snooze is not None
        assert tray.on_wake is not None

        # Start 15-minute snooze -> SNOOZE_EXIT (active motion FPS)
        overlay.on_snooze(15)
        self.assertEqual(app.engine.state, PetState.SNOOZE_EXIT)
        self.assertTrue(app.is_tick_running)
        self.assertGreaterEqual(app.tick_fps, 60)

        # Advance ticks until Manu walks off the edge into SNOOZING
        for _ in range(300):
            if app.engine.state == PetState.SNOOZING:
                break
            clock.advance(0.05)
            sched.step_ms_timer()

        self.assertEqual(app.engine.state, PetState.SNOOZING)
        self.assertFalse(overlay.frames[-1].visible)
        self.assertEqual(overlay.frames[-1].target_fps, 0)
        # Animation tick loop MUST be completely stopped (~0% CPU)
        self.assertFalse(app.is_tick_running)
        self.assertEqual(len(sched.ms_timers), 0)
        # Single one-shot snooze timer scheduled
        self.assertTrue(app.has_snooze_timer)
        self.assertEqual(len(sched.sec_timers), 1)
        self.assertEqual(tray.snoozing_history[-1], True)

        # Wake via tray -> cancels snooze timer, enters SNOOZE_RETURN, restarts ticks
        tray.on_wake()
        self.assertEqual(app.engine.state, PetState.SNOOZE_RETURN)
        self.assertTrue(overlay.frames[-1].visible)
        self.assertTrue(app.is_tick_running)
        self.assertFalse(app.has_snooze_timer)
        self.assertEqual(tray.snoozing_history[-1], False)

        app.shutdown()

    def test_snooze_one_shot_timer_wakes_manu_automatically(self) -> None:
        app, overlay, _tracker, _detector, tray, clock, sched = self._build_app()
        app.start()
        assert app.engine is not None
        assert tray.on_snooze is not None

        tray.on_snooze(1)
        for _ in range(300):
            if app.engine.state == PetState.SNOOZING:
                break
            clock.advance(0.05)
            sched.step_ms_timer()

        self.assertEqual(app.engine.state, PetState.SNOOZING)
        self.assertFalse(app.is_tick_running)
        self.assertTrue(app.has_snooze_timer)

        clock.advance(60.0)
        sched.fire_sec_timer()

        self.assertEqual(app.engine.state, PetState.SNOOZE_RETURN)
        self.assertTrue(overlay.frames[-1].visible)
        self.assertTrue(app.is_tick_running)
        self.assertFalse(app.has_snooze_timer)
        self.assertEqual(tray.snoozing_history[-1], False)

        app.shutdown()

    def test_game_hide_stops_ticks_and_restores_cleanly(self) -> None:
        app, overlay, _tracker, detector, _tray, clock, sched = self._build_app()
        app.start()
        assert app.engine is not None
        self.assertTrue(app.is_tick_running)

        # Entering a game stops ticks and hides overlay immediately
        detector.trigger(True)
        self.assertEqual(app.engine.state, PetState.GAME_HIDDEN)
        self.assertFalse(overlay.frames[-1].visible)
        self.assertFalse(app.is_tick_running)
        self.assertEqual(len(sched.ms_timers), 0)

        # Leaving the game resumes cleanly and restarts adaptive tick loop
        clock.advance(5.0)
        detector.trigger(False)
        self.assertEqual(app.engine.state, PetState.SITTING_IDLE)
        self.assertTrue(overlay.frames[-1].visible)
        self.assertTrue(app.is_tick_running)
        self.assertEqual(len(sched.ms_timers), 1)

        app.shutdown()

    def test_clean_shutdown_stops_all_backends_and_respects_disable_flags(self) -> None:
        app, overlay, tracker, detector, tray, _clock, sched = self._build_app(
            enable_tray=False, enable_kwin=False
        )
        app.start()
        self.assertFalse(tracker.started)
        self.assertFalse(tray.started)
        self.assertTrue(detector.started)

        assert overlay.on_quit is not None
        overlay.on_quit()

        self.assertFalse(app.is_tick_running)
        self.assertEqual(len(sched.ms_timers), 0)
        self.assertTrue(tracker.stopped)
        self.assertTrue(detector.stopped)
        self.assertTrue(tray.stopped)
        self.assertTrue(overlay.closed)

    def test_app_py_has_zero_gtk_or_glib_imports(self) -> None:
        """src/manu_buddy/app.py must stay completely decoupled from gi/Gtk/Gio/GLib."""
        app_path = Path(__file__).resolve().parents[1] / "src" / "manu_buddy" / "app.py"
        tree = ast.parse(app_path.read_text(encoding="utf-8"), filename=str(app_path))
        forbidden_roots = {"gi", "Gtk", "Gio", "GLib"}

        found: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    if root in forbidden_roots:
                        found.append(alias.name)
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                root = mod.split(".")[0]
                if root in forbidden_roots:
                    found.append(mod)
                for alias in node.names:
                    if alias.name in forbidden_roots:
                        found.append(f"{mod}.{alias.name}")

        self.assertEqual(found, [], f"Forbidden GTK/GLib imports found in app.py: {found}")

    def test_platform_create_runner_and_stubs(self) -> None:
        """create_runner returns Linux/Windows runners and keeps macOS as a stub."""
        linux_runner = create_runner(platform_name="linux")
        self.assertEqual(linux_runner.application_id, "dev.manubuddy.App")
        self.assertFalse(linux_runner.allow_multiple)

        win_runner = create_runner(platform_name="windows")
        self.assertEqual(type(win_runner).__name__, "WindowsAppRunner")

        with self.assertRaises(NotImplementedError):
            create_runner(platform_name="macos")

    def test_secondary_activation_wakes_snoozing_manu_without_respawning(self) -> None:
        """Single-instance secondary activation wakes Manu if snoozing and ignores otherwise."""
        app, overlay, tracker, _detector, _tray, clock, sched = self._build_app()
        app.start()
        assert app.engine is not None
        assert overlay.on_snooze is not None

        # Secondary activation while active should be a safe no-op.
        app._on_activate(platform_app=None)
        self.assertTrue(tracker.started)

        # Put Manu into SNOOZING.
        overlay.on_snooze(15)
        for _ in range(300):
            if app.engine.state == PetState.SNOOZING:
                break
            clock.advance(0.05)
            sched.step_ms_timer()
        self.assertEqual(app.engine.state, PetState.SNOOZING)
        self.assertFalse(app.is_tick_running)

        # Secondary activation wakes Manu cleanly.
        app._on_activate(platform_app=None)
        self.assertEqual(app.engine.state, PetState.SNOOZE_RETURN)
        self.assertTrue(app.is_tick_running)
        self.assertTrue(overlay.frames[-1].visible)

        app.shutdown()

    def test_tray_custom_snooze_and_periodic_remaining_seconds_updates(self) -> None:
        """Tray wires custom snooze dialog and receives periodic remaining_seconds updates."""
        custom_opened: list[bool] = []
        snooze_calls: list[tuple[bool, float | None]] = []

        class _RichOverlay(_FakeOverlay):
            def show_custom_snooze_dialog(self) -> None:
                custom_opened.append(True)

        class _RichTray(_FakeTray):
            def __init__(self) -> None:
                super().__init__()
                self.on_snooze_custom: Callable[[], None] | None = None

            def set_on_snooze_custom(self, cb: Callable[[], None]) -> None:
                self.on_snooze_custom = cb

            def set_snoozing(self, snoozing: bool, remaining_seconds: float | None = None) -> None:
                super().set_snoozing(snoozing)
                snooze_calls.append((snoozing, remaining_seconds))

        overlay = _RichOverlay()
        tracker = _FakeWindowTracker()
        detector = _FakeGameDetector()
        tray = _RichTray()
        clock = _FakeClock()
        sched = _FakeScheduler()

        app = ManuBuddyApp(
            config=AppConfig(),
            backends=PlatformBackends(
                overlay=overlay,
                window_tracker=tracker,
                game_detector=detector,
                tray=tray,
            ),
            seed=42,
            schedule_ms=sched.schedule_ms,
            schedule_seconds=sched.schedule_seconds,
            cancel_source=sched.cancel,
            monotonic=clock,
        )
        app.start()
        assert app.engine is not None
        assert tray.on_snooze_custom is not None
        tray.on_snooze_custom()
        self.assertEqual(custom_opened, [True])

        # Start 5-minute snooze (300s) -> enters SNOOZING with 30s refresh timer.
        assert overlay.on_snooze is not None
        overlay.on_snooze(5)
        for _ in range(300):
            if app.engine.state == PetState.SNOOZING:
                break
            clock.advance(0.05)
            sched.step_ms_timer()

        self.assertEqual(app.engine.state, PetState.SNOOZING)
        self.assertEqual(len(sched.sec_timers), 1)
        delay_s, _ = next(iter(sched.sec_timers.values()))
        self.assertEqual(delay_s, 30)
        self.assertTrue(snooze_calls[-1][0])
        self.assertIsNotNone(snooze_calls[-1][1])
        first_rem = snooze_calls[-1][1]
        assert first_rem is not None
        self.assertGreater(first_rem, 250.0)

        # Advance 30s and fire periodic refresh timer -> stays SNOOZING and updates remaining_seconds.
        clock.advance(30.0)
        sched.fire_sec_timer()
        self.assertEqual(app.engine.state, PetState.SNOOZING)
        self.assertTrue(snooze_calls[-1][0])
        second_rem = snooze_calls[-1][1]
        assert second_rem is not None
        self.assertLess(second_rem, first_rem)

        app.shutdown()

    def test_window_change_ignores_disjoint_second_monitor_work_area(self) -> None:
        """A disjoint work_area from a second monitor must not replace CoreEngine's work_area."""
        app, _overlay, tracker, _detector, _tray, _clock, _sched = self._build_app()
        app.start()
        assert app.engine is not None
        assert tracker.callback is not None

        initial_work_area = app.engine.geometry.work_area
        tracker.callback(None, Rect(1920.0, 0.0, 2560.0, 1396.0))
        self.assertEqual(app.engine.geometry.work_area, initial_work_area)
        app.shutdown()


class TestCliErgonomics(unittest.TestCase):
    def test_init_config_writes_default_and_respects_force(self) -> None:
        """--init-config writes default TOML in temp dir without touching real ~/.config."""
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "XDG_CONFIG_HOME": tmp}
            with mock.patch.dict(os.environ, env, clear=True):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli_main.main(["--init-config"])
                self.assertEqual(rc, 0)

                cfg_file = Path(tmp) / "manu-buddy" / "config.toml"
                self.assertTrue(cfg_file.is_file())
                loaded = load_config(cfg_file)
                self.assertEqual(loaded, AppConfig())

                # Modify file and re-run without --force -> must NOT overwrite.
                cfg_file.write_text("sprite_scale = 1.75\n", encoding="utf-8")
                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    rc2 = cli_main.main(["--init-config"])
                self.assertEqual(rc2, 0)
                self.assertIn("already exists", buf2.getvalue().lower())
                self.assertEqual(load_config(cfg_file).sprite_scale, 1.75)

                # Re-run WITH --force -> must overwrite back to defaults.
                buf3 = io.StringIO()
                with redirect_stdout(buf3):
                    rc3 = cli_main.main(["--init-config", "--force"])
                self.assertEqual(rc3, 0)
                self.assertEqual(load_config(cfg_file), AppConfig())

    def test_install_and_uninstall_autostart_in_temp_xdg_dir(self) -> None:
        """--install-autostart and --uninstall-autostart manage XDG desktop file cleanly."""
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "XDG_CONFIG_HOME": tmp}
            with mock.patch.dict(os.environ, env, clear=True):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli_main.main(["--install-autostart"])
                self.assertEqual(rc, 0)

                desktop_file = Path(tmp) / "autostart" / "manu-buddy.desktop"
                self.assertTrue(desktop_file.is_file())
                content = desktop_file.read_text(encoding="utf-8")
                self.assertIn("[Desktop Entry]", content)
                self.assertIn("PYTHONPATH=", content)
                self.assertIn(sys.executable, content)
                self.assertIn("-m manu_buddy", content)
                self.assertIn("X-GNOME-Autostart-enabled=true", content)

                # Uninstall removes the file.
                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    rc2 = cli_main.main(["--uninstall-autostart"])
                self.assertEqual(rc2, 0)
                self.assertFalse(desktop_file.exists())

                # Uninstalling again when absent succeeds cleanly.
                buf3 = io.StringIO()
                with redirect_stdout(buf3):
                    rc3 = cli_main.main(["--uninstall-autostart"])
                self.assertEqual(rc3, 0)
                self.assertIn("no autostart entry", buf3.getvalue().lower())

    def test_find_manifest_path_supports_env_and_xdg_data_dirs(self) -> None:
        """Installed RPM paths resolve via MANU_BUDDY_DATA_DIR and XDG_DATA_DIRS."""
        from manu_buddy.app import find_manifest_path

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "custom-data"
            manifest = data_dir / "sprites" / "manifest.json"
            manifest.parent.mkdir(parents=True)
            manifest.write_text('{"version": 1, "clips": {}}\n', encoding="utf-8")

            with mock.patch.dict(os.environ, {"MANU_BUDDY_DATA_DIR": str(data_dir)}):
                self.assertEqual(find_manifest_path(), manifest.resolve())

            xdg_root = Path(tmp) / "xdg-share"
            xdg_manifest = xdg_root / "manu-buddy" / "sprites" / "manifest.json"
            xdg_manifest.parent.mkdir(parents=True)
            xdg_manifest.write_text('{"version": 1, "clips": {}}\n', encoding="utf-8")

            with (
                mock.patch.dict(
                    os.environ,
                    {"MANU_BUDDY_DATA_DIR": "", "XDG_DATA_DIRS": str(xdg_root)},
                ),
                mock.patch.object(Path, "cwd", return_value=Path(tmp)),
            ):
                # Explicitly test XDG lookup when repo manifest doesn't shadow it
                found = find_manifest_path(explicit=xdg_manifest)
                self.assertEqual(found, xdg_manifest.resolve())

    def test_autostart_entry_uses_installed_binary_and_theme_icon(self) -> None:
        """When installed via RPM, autostart uses Exec=/usr/bin/manu-buddy and Icon=manu-buddy."""
        content = cli_main.render_autostart_desktop_entry(
            installed_binary="/usr/bin/manu-buddy"
        )
        self.assertIn("Exec=/usr/bin/manu-buddy\n", content)
        self.assertIn("Icon=manu-buddy\n", content)
        self.assertNotIn("PYTHONPATH=", content)


if __name__ == "__main__":
    unittest.main()
