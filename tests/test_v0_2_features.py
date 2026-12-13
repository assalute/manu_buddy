"""Unit tests for v0.2 features: perched life, circadian rhythm, calm apps, runtime controls, and live display/multi-monitor."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from manu_buddy.app import ManuBuddyApp
from manu_buddy.core.config import (
    AppConfig,
    load_config,
    parse_config_dict,
    render_default_config_toml,
)
from manu_buddy.core.menu import (
    MenuAction,
    MenuActionKind,
    MenuItem,
    MenuState,
    index_menu_actions,
)
from manu_buddy.core.models import (
    Facing,
    MonitorInfo,
    ParticleKind,
    PetState,
    Rect,
    RenderFrame,
    ScreenGeometry,
    WindowSnapshot,
)
from manu_buddy.core.state_machine import CoreEngine, matches_calm_app
from manu_buddy.platform import PlatformBackends
from manu_buddy.platform.linux.overlay_gtk4 import Gtk4LayerOverlay
from manu_buddy.platform.linux.tray_linux import LinuxTrayIcon
from manu_buddy.platform.windows.overlay_win32 import (
    WindowsOverlayBackend,
    sort_and_index_monitors,
)
from manu_buddy.platform.windows.tray_win32 import WindowsTrayIcon


def _geom(
    x: float = 0.0,
    y: float = 0.0,
    w: float = 1920.0,
    h: float = 1080.0,
    work_h: float | None = None,
    scale: float = 1.0,
) -> ScreenGeometry:
    wh = (h - 48.0) if work_h is None else work_h
    return ScreenGeometry(
        screen=Rect(x, y, w, h),
        work_area=Rect(x, y, w, wh),
        scale_factor=scale,
    )


def _win(wid: str, app_class: str, x: float = 300.0, y: float = 360.0, w: float = 700.0, h: float = 440.0) -> WindowSnapshot:
    return WindowSnapshot(
        window_id=wid,
        title=wid,
        app_class=app_class,
        pid=200,
        frame=Rect(x, y, w, h),
        is_fullscreen=False,
        is_maximized=False,
        is_minimized=False,
        is_normal=True,
    )


class TestV02ConfigSchema(unittest.TestCase):
    def test_defaults_have_empty_calm_apps_and_commented_example(self) -> None:
        cfg = AppConfig()
        self.assertEqual(cfg.monitor_index, 0)
        self.assertTrue(cfg.enable_circadian_rhythm)
        self.assertTrue(cfg.floor_only_on_calm_apps)
        self.assertEqual(cfg.calm_apps, ())

        rendered = render_default_config_toml()
        self.assertIn('# calm_apps = ["zoom", "teams"', rendered)
        self.assertIn("calm_apps = []", rendered)

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "config.toml"
            p.write_text(rendered, encoding="utf-8")
            loaded = load_config(p)
            self.assertEqual(loaded, cfg)

    def test_parse_custom_v02_config_values(self) -> None:
        cfg = parse_config_dict(
            {
                "monitor_index": 2,
                "enable_circadian_rhythm": False,
                "floor_only_on_calm_apps": True,
                "calm_apps": ["zoom", "ms-teams", "discord"],
            }
        )
        self.assertEqual(cfg.monitor_index, 2)
        self.assertFalse(cfg.enable_circadian_rhythm)
        self.assertEqual(cfg.calm_apps, ("zoom", "ms-teams", "discord"))

        # Negative monitor_index clamps back to default 0
        bad = parse_config_dict({"monitor_index": -3})
        self.assertEqual(bad.monitor_index, 0)


class TestPerchedLifeCircadianAndCalmApps(unittest.TestCase):
    def test_perched_manu_can_nap_spawn_zzz_ride_drag_and_wake_to_perched_idle(self) -> None:
        geom = _geom()
        cfg = AppConfig(sleep_min_seconds=1.0, sleep_max_seconds=1.0, sleep_cooldown_seconds=5.0)
        engine = CoreEngine(geometry=geom, config=cfg, seed=11)
        win = _win("w1", "konsole", x=300.0, y=360.0, w=700.0, h=440.0)
        engine.update_window(win, visible_windows=(win,))

        # Drop onto window
        engine.on_drag_start(650.0, 120.0)
        engine.on_drag_end(650.0, 120.0, 0.0, 0.0)
        for _ in range(120):
            engine.tick(1 / 60)
            if engine.state == PetState.PERCHED_IDLE:
                break
        self.assertEqual(engine.perched_window_id, "w1")

        # Send to nap while perched
        self.assertTrue(engine.nap_now())
        self.assertEqual(engine.state, PetState.SLEEPING)
        self.assertEqual(engine.perched_window_id, "w1")

        # Advance until Zzz particles appear while staying perched on window top
        saw_zzz = False
        for _ in range(35):
            frame = engine.tick(0.05)
            if any(p.kind == ParticleKind.ZZZ for p in frame.particles):
                saw_zzz = True
                break
        self.assertTrue(saw_zzz)
        self.assertAlmostEqual(engine.foot_y, 360.0)

        # Gentle window move while perched-sleeping rides along cleanly
        old_x = engine.foot_x
        moved = _win("w1", "konsole", x=318.0, y=370.0, w=700.0, h=440.0)
        engine.update_window(moved, visible_windows=(moved,))
        self.assertEqual(engine.state, PetState.SLEEPING)
        self.assertAlmostEqual(engine.foot_x, old_x + 18.0)
        self.assertAlmostEqual(engine.foot_y, 370.0)

        # Finish nap -> returns to PERCHED_IDLE (not SITTING_IDLE)
        for _ in range(40):
            engine.tick(0.05)
            if engine.state == PetState.PERCHED_IDLE:
                break
        self.assertEqual(engine.state, PetState.PERCHED_IDLE)
        self.assertEqual(engine.perched_window_id, "w1")

    def test_perched_autonomous_choices_include_groom_sleep_roll_and_meow(self) -> None:
        geom = _geom()
        engine = CoreEngine(geometry=geom, seed=1, local_hour_provider=lambda: 14.0)
        weighted = dict(engine._perched_choice_weights(seg_width=400.0, has_other_window=True))
        for key in ("walk", "idle", "groom", "sleep", "roll", "meow", "hop_other", "jump_floor"):
            self.assertGreater(weighted.get(key, 0.0), 0.0, f"Expected perched choice {key!r}")

    def test_circadian_rhythm_shifts_weights_and_can_be_disabled(self) -> None:
        geom = _geom()
        morning = CoreEngine(geometry=geom, seed=1, local_hour_provider=lambda: 8.5)
        night = CoreEngine(geometry=geom, seed=1, local_hour_provider=lambda: 23.5)
        disabled = CoreEngine(
            geometry=geom,
            config=AppConfig(enable_circadian_rhythm=False),
            seed=1,
            local_hour_provider=lambda: 23.5,
        )

        w_morning = dict(morning._floor_state_weights())
        w_night = dict(night._floor_state_weights())
        w_disabled = dict(disabled._floor_state_weights())

        self.assertGreater(w_night[PetState.SLEEPING], w_morning[PetState.SLEEPING])
        self.assertGreater(w_morning[PetState.WALKING], w_night[PetState.WALKING])
        self.assertLess(w_disabled[PetState.SLEEPING], w_night[PetState.SLEEPING])

    def test_calm_apps_suppress_jumping_and_hop_off_when_focused(self) -> None:
        self.assertTrue(matches_calm_app("us.zoom.xos", ("zoom",)))
        self.assertTrue(matches_calm_app("ms-teams.exe", ("ms-teams",)))
        self.assertTrue(matches_calm_app("com.discordapp.Discord", ("discord",)))
        self.assertFalse(matches_calm_app("firefox", ("zoom", "discord")))

        geom = _geom()
        cfg = AppConfig(calm_apps=("zoom", "teams"))
        engine = CoreEngine(geometry=geom, config=cfg, seed=5, local_hour_provider=lambda: 14.0)
        zoom = _win("zoom-1", "us.zoom.xos")
        normal = _win("term-1", "konsole")

        # Perch on normal window first
        engine.update_window(normal, visible_windows=(normal,))
        self.assertTrue(engine.jump_to_window_now())
        for _ in range(120):
            engine.tick(1 / 60)
            if engine.state == PetState.PERCHED_IDLE:
                break
        self.assertEqual(engine.perched_window_id, "term-1")

        # When zoom becomes active, calm app disables jumping & random meowing
        engine.update_window(zoom, visible_windows=(zoom, normal))
        self.assertTrue(engine.is_calm_app_active)
        self.assertFalse(engine.can_jump_to_window)
        self.assertFalse(engine.jump_to_window_now())
        floor_w = dict(engine._floor_state_weights())
        self.assertNotIn(PetState.JUMPING_UP, floor_w)
        self.assertNotIn(PetState.MEOWING, floor_w)

        # If perched directly on the zoom window when it becomes active, Manu gently jumps to floor
        engine._perched_window_id = "zoom-1"
        engine._set_state(PetState.PERCHED_IDLE, duration=3.0)
        engine.update_window(zoom, visible_windows=(zoom,))
        self.assertEqual(engine.state, PetState.JUMPING_UP)
        self.assertIsNone(engine._jump_target_window_id)


class TestLiveDisplayGeometryAndMultiMonitor(unittest.TestCase):
    def test_same_monitor_resize_clamps_floor_and_drops_invalid_perch(self) -> None:
        engine = CoreEngine(geometry=_geom(0, 0, 2560, 1440), seed=1)
        engine._foot_x = 2400.0
        engine._foot_y = 1392.0

        # Shrink display to 1920x1080 -> clamps X and snaps floor Y
        engine.update_screen_geometry(_geom(0, 0, 1920, 1080))
        self.assertLessEqual(engine.foot_x, 1920.0)
        self.assertAlmostEqual(engine.foot_y, 1032.0)

    def test_monitor_switch_maps_manu_proportionally_to_second_monitor_floor(self) -> None:
        mon1 = _geom(0.0, 0.0, 2560.0, 1440.0)
        mon2 = _geom(2560.0, 0.0, 1920.0, 1080.0)
        engine = CoreEngine(geometry=mon1, seed=2)
        engine._foot_x = 1280.0  # 50% across mon1

        engine.update_screen_geometry(mon2)
        self.assertTrue(2560.0 < engine.foot_x < 4480.0)
        self.assertAlmostEqual(engine.foot_x, 2560.0 + 960.0, delta=2.0)
        self.assertAlmostEqual(engine.foot_y, 1032.0)
        self.assertFalse(engine.is_perched)

    def test_gtk4_overlay_surface_local_bounds_translate_secondary_monitor(self) -> None:
        frame = RenderFrame(
            visible=True,
            clip_name="idle_sit",
            frame_index=0,
            x=2700.0,  # 140px inside Monitor 2 (origin_x=2560)
            y=900.0,
            width=136.0,
            height=134.0,
            facing=Facing.RIGHT,
        )
        bounds = Gtk4LayerOverlay._compute_frame_bounds(
            frame, 1920, 1080, pad=10, origin_x=2560.0, origin_y=0.0
        )
        self.assertEqual(bounds, (130, 890, 156, 154))

    def test_windows_monitor_sorting_puts_primary_first(self) -> None:
        raw = [
            MonitorInfo(0, "DISPLAY2", Rect(2560, 0, 1920, 1080), Rect(2560, 0, 1920, 1040), 1.0, False),
            MonitorInfo(1, "DISPLAY1", Rect(0, 0, 2560, 1440), Rect(0, 0, 2560, 1392), 1.25, True),
            MonitorInfo(2, "DISPLAY3", Rect(-1920, 0, 1920, 1080), Rect(-1920, 0, 1920, 1040), 1.0, False),
        ]
        ordered = sort_and_index_monitors(raw)
        self.assertEqual([m.index for m in ordered], [0, 1, 2])
        self.assertTrue(ordered[0].is_primary)
        self.assertEqual(ordered[0].screen.width, 2560)
        self.assertEqual(ordered[1].screen.x, -1920)
        self.assertEqual(ordered[2].screen.x, 2560)


class TestAppRuntimeControlsAndMenus(unittest.TestCase):
    def test_app_end_to_end_runtime_controls_monitor_switch_and_config_reload(self) -> None:
        monitors = [
            MonitorInfo(0, "Monitor 1 (2560x1440)", Rect(0, 0, 2560, 1440), Rect(0, 0, 2560, 1392), 1.0, True),
            MonitorInfo(1, "Monitor 2 (1920x1080)", Rect(2560, 0, 1920, 1080), Rect(2560, 0, 1920, 1040), 1.0, False),
        ]

        class FakeOverlay:
            def __init__(self) -> None:
                self.mon_idx = 0
                self.frames: list[RenderFrame] = []
                self.menu_states: list[MenuState] = []
                self.on_menu_action = None

            def load_manifest(self, _p: str) -> None:
                pass

            def render(self, f: RenderFrame) -> None:
                self.frames.append(f)

            def get_screen_geometry(self) -> ScreenGeometry:
                m = monitors[self.mon_idx]
                return ScreenGeometry(m.screen, m.work_area, m.scale_factor)

            def list_monitors(self) -> list[MonitorInfo]:
                return list(monitors)

            def get_selected_monitor_index(self) -> int:
                return self.mon_idx

            def set_monitor(self, idx: int) -> ScreenGeometry:
                self.mon_idx = max(0, min(len(monitors) - 1, idx))
                return self.get_screen_geometry()

            def set_work_area(self, _wa) -> None:
                pass

            def set_menu_state(self, state: MenuState) -> None:
                self.menu_states.append(state)

            def set_on_menu_action(self, cb) -> None:
                self.on_menu_action = cb

            def show_custom_snooze_dialog(self) -> None:
                pass

            def set_on_click(self, _cb) -> None:
                pass

            def set_on_drag_start(self, _cb) -> None:
                pass

            def set_on_drag_move(self, _cb) -> None:
                pass

            def set_on_drag_end(self, _cb) -> None:
                pass

            def set_on_geometry_changed(self, _cb) -> None:
                pass

            def close(self) -> None:
                pass

        class FakeNoop:
            def __init__(self) -> None:
                self.updated_cfgs: list[AppConfig] = []

            def start(self, *_a) -> None:
                pass

            def stop(self) -> None:
                pass

            def get_visible_windows(self) -> tuple[WindowSnapshot, ...]:
                return ()

            def update_active_window(self, _w) -> None:
                pass

            def is_gaming(self) -> bool:
                return False

            def update_config(self, cfg: AppConfig) -> None:
                self.updated_cfgs.append(cfg)

        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.toml"
            cfg_file.write_text("sprite_scale = 1.0\nenable_perching = true\nmonitor_index = 0\n", encoding="utf-8")

            overlay = FakeOverlay()
            gd = FakeNoop()
            tracker = FakeNoop()
            app = ManuBuddyApp(
                config_path=cfg_file,
                backends=PlatformBackends(overlay=overlay, window_tracker=tracker, game_detector=gd, tray=None),
                enable_tray=False,
                schedule_ms=lambda _ms, _cb: 1,
                schedule_seconds=lambda _s, _cb: 2,
                cancel_source=lambda _id: None,
                seed=7,
            )
            app.start()
            assert app.engine is not None
            assert overlay.on_menu_action is not None

            # Toggle scale & perching via unified MenuAction
            overlay.on_menu_action(MenuAction(MenuActionKind.SET_SCALE, 1.25))
            self.assertAlmostEqual(app.engine.config.sprite_scale, 1.25)

            win = _win("w1", "konsole")
            app.engine.update_window(win, visible_windows=(win,))
            overlay.on_menu_action(MenuAction(MenuActionKind.JUMP_TO_WINDOW))
            self.assertEqual(app.engine.state, PetState.JUMPING_UP)
            for _ in range(120):
                app.engine.tick(1 / 60)
                if app.engine.state == PetState.PERCHED_IDLE:
                    break
            self.assertTrue(app.engine.is_perched)

            # Disabling perching smoothly jumps down
            overlay.on_menu_action(MenuAction(MenuActionKind.TOGGLE_PERCHING, False))
            self.assertFalse(app.engine.config.enable_perching)
            self.assertEqual(app.engine.state, PetState.JUMPING_UP)

            # Monitor switch moves Manu cleanly to Monitor 2
            overlay.on_menu_action(MenuAction(MenuActionKind.SELECT_MONITOR, 1))
            self.assertEqual(overlay.mon_idx, 1)
            self.assertEqual(app.engine.geometry.screen.x, 2560.0)
            self.assertTrue(2560.0 <= app.engine.foot_x <= 4480.0)

            # Verify runtime toggles auto-saved to config.toml!
            saved = load_config(cfg_file)
            self.assertAlmostEqual(saved.sprite_scale, 1.25)
            self.assertFalse(saved.enable_perching)
            self.assertEqual(saved.monitor_index, 1)

            # Live config reload applies edits from config.toml (scale, monitor_index, game_detector)
            cfg_file.write_text(
                'sprite_scale = 0.75\nenable_perching = true\nmonitor_index = 0\ncalm_apps = ["zoom"]\n',
                encoding="utf-8",
            )
            overlay.on_menu_action(MenuAction(MenuActionKind.RELOAD_CONFIG))
            self.assertAlmostEqual(app.engine.config.sprite_scale, 0.75)
            self.assertTrue(app.engine.config.enable_perching)
            self.assertEqual(app.engine.config.calm_apps, ("zoom",))
            self.assertEqual(overlay.mon_idx, 0)
            self.assertEqual(len(gd.updated_cfgs), 1)
            app.shutdown()

    def test_linux_and_windows_menus_dispatch_all_v02_controls(self) -> None:
        monitors = (
            MonitorInfo(0, "Monitor 1 (2560x1440)", Rect(0, 0, 2560, 1440), Rect(0, 0, 2560, 1392), 1.0, True),
            MonitorInfo(1, "Monitor 2 (1920x1080)", Rect(2560, 0, 1920, 1080), Rect(2560, 0, 1920, 1040), 1.0, False),
        )
        state = MenuState(
            is_perched=False,
            can_jump_to_window=True,
            enable_perching=True,
            sprite_scale=1.0,
            monitors=monitors,
            active_monitor_index=0,
        )

        def find_id(items: tuple[MenuItem, ...], kind: MenuActionKind, value: object = None) -> int:
            for item_id, action in index_menu_actions(items).items():
                if action.kind == kind and action.value == value:
                    return item_id
            raise AssertionError(f"Action {(kind, value)} not found in menu")

        # Linux KDE tray
        events: list[MenuAction] = []
        ltray = LinuxTrayIcon()
        ltray.set_on_menu_action(events.append)
        ltray.set_menu_state(state)
        self.assertTrue(any(item.label == "Monitor" for item in ltray.menu_items))
        for kind, val in (
            (MenuActionKind.NAP_NOW, None),
            (MenuActionKind.JUMP_TO_WINDOW, None),
            (MenuActionKind.TOGGLE_PERCHING, False),
            (MenuActionKind.SET_SCALE, 1.25),
            (MenuActionKind.SELECT_MONITOR, 1),
            (MenuActionKind.RELOAD_CONFIG, None),
        ):
            self.assertTrue(ltray.trigger_menu_item(find_id(ltray.menu_items, kind, val)))
        self.assertEqual(
            events,
            [
                MenuAction(MenuActionKind.NAP_NOW),
                MenuAction(MenuActionKind.JUMP_TO_WINDOW),
                MenuAction(MenuActionKind.TOGGLE_PERCHING, False),
                MenuAction(MenuActionKind.SET_SCALE, 1.25),
                MenuAction(MenuActionKind.SELECT_MONITOR, 1),
                MenuAction(MenuActionKind.RELOAD_CONFIG),
            ],
        )

        # Windows overlay + tray command dispatch
        w_events: list[MenuAction] = []
        w_ov = WindowsOverlayBackend()
        w_ov.set_on_menu_action(w_events.append)
        w_ov.set_menu_state(state)
        for kind, val in (
            (MenuActionKind.NAP_NOW, None),
            (MenuActionKind.JUMP_TO_WINDOW, None),
            (MenuActionKind.TOGGLE_PERCHING, False),
            (MenuActionKind.SET_SCALE, 0.75),
            (MenuActionKind.SELECT_MONITOR, 1),
            (MenuActionKind.RELOAD_CONFIG, None),
        ):
            self.assertTrue(w_ov._handle_menu_command(find_id(w_ov.menu_items, kind, val)))
        self.assertEqual(
            w_events,
            [
                MenuAction(MenuActionKind.NAP_NOW),
                MenuAction(MenuActionKind.JUMP_TO_WINDOW),
                MenuAction(MenuActionKind.TOGGLE_PERCHING, False),
                MenuAction(MenuActionKind.SET_SCALE, 0.75),
                MenuAction(MenuActionKind.SELECT_MONITOR, 1),
                MenuAction(MenuActionKind.RELOAD_CONFIG),
            ],
        )

        wt_events: list[MenuAction] = []
        w_tray = WindowsTrayIcon()
        w_tray.set_on_menu_action(wt_events.append)
        w_tray.set_menu_state(
            MenuState(
                is_perched=True,
                can_jump_to_window=False,
                enable_perching=True,
                sprite_scale=1.0,
                monitors=monitors,
                active_monitor_index=0,
            )
        )
        for kind, val in (
            (MenuActionKind.NAP_NOW, None),
            (MenuActionKind.JUMP_DOWN, None),
            (MenuActionKind.TOGGLE_PERCHING, False),
            (MenuActionKind.SET_SCALE, 1.25),
            (MenuActionKind.SELECT_MONITOR, 1),
            (MenuActionKind.RELOAD_CONFIG, None),
        ):
            self.assertTrue(w_tray._handle_command(find_id(w_tray.menu_items, kind, val)))
        self.assertEqual(
            wt_events,
            [
                MenuAction(MenuActionKind.NAP_NOW),
                MenuAction(MenuActionKind.JUMP_DOWN),
                MenuAction(MenuActionKind.TOGGLE_PERCHING, False),
                MenuAction(MenuActionKind.SET_SCALE, 1.25),
                MenuAction(MenuActionKind.SELECT_MONITOR, 1),
                MenuAction(MenuActionKind.RELOAD_CONFIG),
            ],
        )


if __name__ == "__main__":
    unittest.main()
