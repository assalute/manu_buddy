"""Unit tests for pure-Python physics, config loader, and sprite animator."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import tomllib
import unittest

from manu_buddy.core.animator import Animator, load_manifest, parse_manifest_dict
from manu_buddy.core.config import (
    DEFAULT_ALWAYS_ALLOW_APPS,
    AppConfig,
    load_config,
    parse_config_dict,
    render_default_config_toml,
)
from manu_buddy.core.models import ParticleKind, Rect, ScreenGeometry, WindowSnapshot
from manu_buddy.core.physics import (
    DEFAULT_GRAVITY,
    GENTLE_MOVE_MAX_DX,
    GENTLE_MOVE_MAX_DY,
    PERCH_MIN_WIDTH_FACTOR,
    PERCH_TOP_CLEARANCE_PX,
    build_jump_trajectory,
    classify_window_move,
    find_landing_surface,
    is_window_perchable,
    perch_bounds_x,
    solve_floor_y,
    step_fall,
)


def _make_geometry() -> ScreenGeometry:
    return ScreenGeometry(
        screen=Rect(0.0, 0.0, 1920.0, 1080.0),
        work_area=Rect(0.0, 0.0, 1920.0, 1032.0),
        scale_factor=1.0,
    )


def _make_window(
    *,
    window_id: str = "win-1",
    app_class: str = "org.kde.konsole",
    x: float = 400.0,
    y: float = 300.0,
    width: float = 800.0,
    height: float = 500.0,
    is_fullscreen: bool = False,
    is_maximized: bool = False,
    is_minimized: bool = False,
    is_normal: bool = True,
) -> WindowSnapshot:
    return WindowSnapshot(
        window_id=window_id,
        title="Test Window",
        app_class=app_class,
        pid=1234,
        frame=Rect(x, y, width, height),
        is_fullscreen=is_fullscreen,
        is_maximized=is_maximized,
        is_minimized=is_minimized,
        is_normal=is_normal,
    )


class TestFloorSolver(unittest.TestCase):
    def test_uses_work_area_bottom_normally(self) -> None:
        geom = _make_geometry()
        self.assertEqual(solve_floor_y(geom, None), 1032.0)
        normal_win = _make_window()
        self.assertEqual(solve_floor_y(geom, normal_win), 1032.0)

    def test_drops_to_screen_bottom_for_allowed_fullscreen_window(self) -> None:
        geom = _make_geometry()
        fs_browser = _make_window(app_class="firefox", is_fullscreen=True)
        self.assertEqual(solve_floor_y(geom, fs_browser), 1080.0)

    def test_minimized_or_disallowed_fullscreen_stays_on_work_area(self) -> None:
        geom = _make_geometry()
        fs_min = _make_window(is_fullscreen=True, is_minimized=True)
        self.assertEqual(solve_floor_y(geom, fs_min), 1032.0)

        fs_win = _make_window(is_fullscreen=True)
        self.assertEqual(solve_floor_y(geom, fs_win, allow_fullscreen_drop=False), 1032.0)


class TestPerchEligibilityAndWindowMoves(unittest.TestCase):
    def test_valid_perchable_window(self) -> None:
        geom = _make_geometry()
        win = _make_window(x=300.0, y=260.0, width=500.0, height=400.0)
        self.assertTrue(is_window_perchable(win, 140.0, 128.0, geom))

    def test_boundary_top_clearance_and_width(self) -> None:
        geom = _make_geometry()
        sprite_w, sprite_h = 140.0, 128.0
        min_y = sprite_h + PERCH_TOP_CLEARANCE_PX
        min_w = sprite_w * PERCH_MIN_WIDTH_FACTOR

        exact_ok = _make_window(y=min_y, width=min_w)
        self.assertTrue(is_window_perchable(exact_ok, sprite_w, sprite_h, geom))

        too_high = _make_window(y=min_y - 0.5, width=min_w)
        self.assertFalse(is_window_perchable(too_high, sprite_w, sprite_h, geom))

        too_narrow = _make_window(y=min_y, width=min_w - 1.0)
        self.assertFalse(is_window_perchable(too_narrow, sprite_w, sprite_h, geom))

    def test_rejects_non_normal_minimized_maximized_fullscreen_and_none(self) -> None:
        geom = _make_geometry()
        self.assertFalse(is_window_perchable(None, 140.0, 128.0, geom))
        for flag in ("is_minimized", "is_maximized", "is_fullscreen"):
            win = _make_window(**{flag: True})
            self.assertFalse(is_window_perchable(win, 140.0, 128.0, geom), flag)
        non_normal = _make_window(is_normal=False)
        self.assertFalse(is_window_perchable(non_normal, 140.0, 128.0, geom))

    def test_perch_bounds_x_stays_inside_window_and_screen(self) -> None:
        geom = _make_geometry()
        win = _make_window(x=400.0, y=300.0, width=600.0)
        lo, hi = perch_bounds_x(win, 140.0, geometry=geom, edge_margin=10.0)
        self.assertAlmostEqual(lo, 480.0)
        self.assertAlmostEqual(hi, 920.0)

    def test_classify_window_move_gentle_vs_fast(self) -> None:
        geom = _make_geometry()
        prev = _make_window(x=400.0, y=300.0, width=600.0)

        gentle_exact = _make_window(
            x=400.0 + GENTLE_MOVE_MAX_DX,
            y=300.0 - GENTLE_MOVE_MAX_DY,
            width=600.0,
        )
        self.assertEqual(classify_window_move(prev, gentle_exact, 140.0, 128.0, geom), "ride")

        fast_x = _make_window(x=400.0 + GENTLE_MOVE_MAX_DX + 1.0, y=300.0, width=600.0)
        self.assertEqual(classify_window_move(prev, fast_x, 140.0, 128.0, geom), "fall")

        fast_y = _make_window(x=400.0, y=300.0 + GENTLE_MOVE_MAX_DY + 1.0, width=600.0)
        self.assertEqual(classify_window_move(prev, fast_y, 140.0, 128.0, geom), "fall")

        minimized = _make_window(x=400.0, y=300.0, width=600.0, is_minimized=True)
        self.assertEqual(classify_window_move(prev, minimized, 140.0, 128.0, geom), "fall")

        different_id = _make_window(window_id="win-2", x=400.0, y=300.0, width=600.0)
        self.assertEqual(classify_window_move(prev, different_id, 140.0, 128.0, geom), "fall")

        self.assertEqual(classify_window_move(prev, None, 140.0, 128.0, geom), "fall")


class TestJumpAndFallPhysics(unittest.TestCase):
    def test_jump_trajectory_floor_to_window_is_exact_parabola(self) -> None:
        geom = _make_geometry()
        traj = build_jump_trajectory(300.0, 1032.0, 720.0, 420.0, geometry=geom, sprite_height=128.0)

        sx, sy = traj.sample(0.0)
        ex, ey = traj.sample(traj.duration)
        self.assertAlmostEqual(sx, 300.0, places=5)
        self.assertAlmostEqual(sy, 1032.0, places=5)
        self.assertAlmostEqual(ex, 720.0, places=5)
        self.assertAlmostEqual(ey, 420.0, places=5)

        # Sample points along trajectory: minimum Y should be strictly above both endpoints
        ys = [traj.sample(traj.duration * i / 40.0)[1] for i in range(41)]
        self.assertLess(min(ys), 420.0)
        self.assertGreaterEqual(min(ys), 128.0)

        # Verify constant positive second difference (true downward gravity parabola)
        second_diffs = [ys[i + 2] - 2.0 * ys[i + 1] + ys[i] for i in range(len(ys) - 2)]
        for sd in second_diffs:
            self.assertGreater(sd, 0.0)
            self.assertAlmostEqual(sd, second_diffs[0], places=4)

    def test_jump_trajectory_window_to_floor(self) -> None:
        geom = _make_geometry()
        traj = build_jump_trajectory(720.0, 420.0, 600.0, 1032.0, geometry=geom)
        self.assertEqual(traj.sample(0.0), (720.0, 420.0))
        ex, ey = traj.sample(traj.duration)
        self.assertAlmostEqual(ex, 600.0, places=5)
        self.assertAlmostEqual(ey, 1032.0, places=5)
        self.assertLess(traj.apex_y, 420.0)

    def test_fall_lands_on_perchable_window_directly_underneath(self) -> None:
        geom = _make_geometry()
        win = _make_window(window_id="win-perch", x=400.0, y=500.0, width=600.0)

        x, y, vx, vy = 650.0, 260.0, 0.0, 0.0
        landed = None
        for _ in range(120):
            res = step_fall(x, y, vx, vy, 1.0 / 60.0, 1032.0, win, 140.0, 128.0, geom)
            x, y, vx, vy = res.x, res.y, res.vx, res.vy
            if res.landed is not None:
                landed = res.landed
                break

        self.assertIsNotNone(landed)
        assert landed is not None
        self.assertEqual(landed.kind, "window")
        self.assertEqual(landed.window_id, "win-perch")
        self.assertAlmostEqual(y, 500.0)
        self.assertEqual(vy, 0.0)

    def test_fall_misses_window_and_lands_on_floor(self) -> None:
        geom = _make_geometry()
        win = _make_window(window_id="win-perch", x=400.0, y=500.0, width=600.0)

        x, y, vx, vy = 200.0, 260.0, 0.0, 0.0
        landed = None
        for _ in range(120):
            res = step_fall(x, y, vx, vy, 1.0 / 60.0, 1032.0, win, 140.0, 128.0, geom)
            x, y, vx, vy = res.x, res.y, res.vx, res.vy
            if res.landed is not None:
                landed = res.landed
                break

        self.assertIsNotNone(landed)
        assert landed is not None
        self.assertEqual(landed.kind, "floor")
        self.assertIsNone(landed.window_id)
        self.assertAlmostEqual(y, 1032.0)

    def test_fall_below_window_top_does_not_snap_upward(self) -> None:
        geom = _make_geometry()
        win = _make_window(window_id="win-perch", x=400.0, y=500.0, width=600.0)
        surface = find_landing_surface(
            650.0, 560.0, 600.0, 1032.0, win, 140.0, 128.0, geometry=geom
        )
        self.assertIsNone(surface)

    def test_gravity_accelerates_downward(self) -> None:
        geom = _make_geometry()
        res = step_fall(500.0, 300.0, 100.0, 0.0, 0.1, 1032.0, None, 140.0, 128.0, geom)
        self.assertIsNone(res.landed)
        self.assertAlmostEqual(res.vy, DEFAULT_GRAVITY * 0.1, places=4)
        self.assertGreater(res.y, 300.0)
        self.assertLess(res.vx, 100.0)  # horizontal drag slows vx

        # Full 1200px drop on 1440p monitor should feel snappy (~0.75s, not moon-gravity >1.1s)
        tall_geom = ScreenGeometry(
            screen=Rect(0.0, 0.0, 2560.0, 1440.0),
            work_area=Rect(0.0, 0.0, 2560.0, 1440.0),
        )
        x, y, vx, vy, elapsed = 1200.0, 240.0, 0.0, 0.0, 0.0
        dt = 1.0 / 60.0
        landed = None
        for _ in range(120):
            step = step_fall(x, y, vx, vy, dt, 1440.0, None, 136.0, 128.0, tall_geom)
            x, y, vx, vy = step.x, step.y, step.vx, step.vy
            elapsed += dt
            if step.landed is not None:
                landed = step.landed
                break
        self.assertIsNotNone(landed)
        self.assertGreater(elapsed, 0.95)
        self.assertLess(elapsed, 1.20)


class TestConfigAndAnimator(unittest.TestCase):
    def test_config_defaults_and_toml_loading(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "nonexistent.toml"
            cfg = load_config(missing)
            self.assertEqual(cfg, AppConfig())
            self.assertEqual(cfg.game_detection.always_allow_apps, DEFAULT_ALWAYS_ALLOW_APPS)

            custom_path = Path(tmp) / "config.toml"
            custom_path.write_text(
                """
sprite_scale = 1.25
enable_perching = false
snooze_presets_minutes = [10, 45]
irritated_click_threshold = 4
irritated_window_seconds = 5.5

[game_detection]
enable_gamemode_dbus = false
restore_debounce_seconds = 2.0
always_suppress_apps = ["my_game"]
""",
                encoding="utf-8",
            )
            loaded = load_config(custom_path)
            self.assertAlmostEqual(loaded.sprite_scale, 1.25)
            self.assertFalse(loaded.enable_perching)
            self.assertEqual(loaded.snooze_presets_minutes, (10, 45))
            self.assertEqual(loaded.irritated_click_threshold, 4)
            self.assertAlmostEqual(loaded.irritated_window_seconds, 5.5)
            self.assertFalse(loaded.game_detection.enable_gamemode_dbus)
            self.assertTrue(loaded.game_detection.enable_process_heuristics)
            self.assertAlmostEqual(loaded.game_detection.restore_debounce_seconds, 2.0)
            self.assertEqual(loaded.game_detection.always_allow_apps, DEFAULT_ALWAYS_ALLOW_APPS)
            self.assertEqual(loaded.game_detection.always_suppress_apps, ("my_game",))

            broken_path = Path(tmp) / "broken.toml"
            broken_path.write_text("not valid = [toml", encoding="utf-8")
            with self.assertLogs("manu_buddy.core.config", level="WARNING"):
                self.assertEqual(load_config(broken_path), AppConfig())

    def test_render_default_config_toml_roundtrips_to_defaults(self) -> None:
        toml_text = render_default_config_toml()
        self.assertIn("#", toml_text)
        self.assertIn("[game_detection]", toml_text)

        parsed_raw = tomllib.loads(toml_text)
        self.assertEqual(parse_config_dict(parsed_raw), AppConfig())

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(toml_text, encoding="utf-8")
            self.assertEqual(load_config(cfg_path), AppConfig())

    def test_config_sleep_settings_and_bounds_clamping(self) -> None:
        custom = parse_config_dict(
            {
                "sleep_min_seconds": 30.0,
                "sleep_max_seconds": 75.0,
                "sleep_cooldown_seconds": 12.5,
            }
        )
        self.assertAlmostEqual(custom.sleep_min_seconds, 30.0)
        self.assertAlmostEqual(custom.sleep_max_seconds, 75.0)
        self.assertAlmostEqual(custom.sleep_cooldown_seconds, 12.5)

        # sleep_max_seconds < sleep_min_seconds clamps safely to sleep_min_seconds
        inverted = parse_config_dict(
            {
                "sleep_min_seconds": 180.0,
                "sleep_max_seconds": 90.0,
                "sleep_cooldown_seconds": 0.0,
            }
        )
        self.assertAlmostEqual(inverted.sleep_min_seconds, 180.0)
        self.assertAlmostEqual(inverted.sleep_max_seconds, 180.0)
        self.assertAlmostEqual(inverted.sleep_cooldown_seconds, 0.0)

        # High sleep_min_seconds with omitted sleep_max_seconds also clamps max >= min
        high_min = parse_config_dict({"sleep_min_seconds": 300.0})
        self.assertAlmostEqual(high_min.sleep_min_seconds, 300.0)
        self.assertAlmostEqual(high_min.sleep_max_seconds, 300.0)

        # Invalid/non-positive sleep settings fall back cleanly to defaults
        invalid = parse_config_dict(
            {
                "sleep_min_seconds": -10.0,
                "sleep_max_seconds": 0.0,
                "sleep_cooldown_seconds": -5.0,
            }
        )
        defaults = AppConfig()
        self.assertAlmostEqual(invalid.sleep_min_seconds, defaults.sleep_min_seconds)
        self.assertAlmostEqual(invalid.sleep_max_seconds, defaults.sleep_max_seconds)
        self.assertAlmostEqual(invalid.sleep_cooldown_seconds, defaults.sleep_cooldown_seconds)

    def test_animator_manifest_loading_fallback_and_particles(self) -> None:
        raw = {
            "version": 1,
            "base_height_px": 128,
            "clips": {
                "idle_sit": {
                    "frames": ["idle_sit/frame_01.png", "idle_sit/frame_02.png"],
                    "fps": 4,
                    "loop": True,
                    "directional": False,
                    "canvas_width": 140,
                    "canvas_height": 128,
                    "anchor_x": 70,
                    "anchor_y": 128,
                },
                "land": {
                    "frames": ["land/f1.png", "land/f2.png", "land/f3.png"],
                    "fps": 10,
                    "loop": False,
                    "directional": True,
                    "canvas_width": 140,
                    "canvas_height": 128,
                    "anchor_x": 70,
                    "anchor_y": 128,
                },
            },
            "fallbacks": {
                "react_irritated": "idle_sit",
                "jump": "walk",
                "walk": "idle_sit",
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            manifest_file = Path(tmp) / "manifest.json"
            manifest_file.write_text(json.dumps(raw), encoding="utf-8")
            manifest = load_manifest(manifest_file)

        # Missing optional clips resolve gracefully through fallback chains
        self.assertEqual(manifest.resolve_clip("react_irritated").name, "idle_sit")
        self.assertEqual(manifest.resolve_clip("jump").name, "idle_sit")
        self.assertEqual(manifest.resolve_clip("totally_unknown_clip").name, "idle_sit")

        # Looping clip wraps
        animator = Animator(manifest, initial_clip="idle_sit")
        self.assertEqual(animator.advance(0.25), ("idle_sit", 1))
        self.assertEqual(animator.advance(0.25), ("idle_sit", 0))

        # Non-looping clip clamps at last frame and sets finished
        animator.set_clip("land", restart=True)
        animator.advance(0.5)
        self.assertEqual(animator.frame_index, 2)
        self.assertTrue(animator.finished)

        # Particles spawn, float, stay within bounds, and expire
        animator.spawn_zzz(100.0, 200.0)
        animator.spawn_hearts(100.0, 200.0, count=2)
        animator.spawn_anger(100.0, 200.0, count=1)
        animator.advance(0.2)
        particles = animator.get_particles()
        kinds = {p.kind for p in particles}
        self.assertEqual(kinds, {ParticleKind.ZZZ, ParticleKind.HEART, ParticleKind.ANGER})
        for p in particles:
            self.assertGreaterEqual(p.alpha, 0.0)
            self.assertLessEqual(p.alpha, 1.0)
            self.assertGreaterEqual(p.scale, 0.5)
            self.assertLessEqual(p.scale, 1.5)

        animator.advance(5.0)
        self.assertEqual(animator.get_particles(), ())

    def test_manifest_fallback_cycle_protection(self) -> None:
        manifest = parse_manifest_dict(
            {
                "version": 1,
                "base_height_px": 128,
                "clips": {
                    "idle_sit": {
                        "frames": ["idle_sit/frame_01.png"],
                        "fps": 5,
                        "loop": True,
                        "directional": False,
                        "canvas_width": 128,
                        "canvas_height": 128,
                        "anchor_x": 64,
                        "anchor_y": 128,
                    }
                },
                "fallbacks": {"a": "b", "b": "a"},
            }
        )
        self.assertEqual(manifest.resolve_clip("a").name, "idle_sit")


if __name__ == "__main__":
    unittest.main()
