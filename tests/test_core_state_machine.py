"""Deterministic unit tests for CoreEngine covering all 18 PetState behaviors."""

from __future__ import annotations

import unittest

from manu_buddy.core.animator import default_manifest
from manu_buddy.core.config import AppConfig
from manu_buddy.core.models import (
    Facing,
    ParticleKind,
    PetState,
    Rect,
    ScreenGeometry,
    WindowSnapshot,
)
from manu_buddy.core.state_machine import STATE_TARGET_FPS, CoreEngine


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
    x: float = 500.0,
    y: float = 420.0,
    width: float = 820.0,
    height: float = 480.0,
    is_fullscreen: bool = False,
    is_maximized: bool = False,
    is_minimized: bool = False,
    is_normal: bool = True,
) -> WindowSnapshot:
    return WindowSnapshot(
        window_id=window_id,
        title="Terminal",
        app_class=app_class,
        pid=4321,
        frame=Rect(x, y, width, height),
        is_fullscreen=is_fullscreen,
        is_maximized=is_maximized,
        is_minimized=is_minimized,
        is_normal=is_normal,
    )


def _step_until(
    engine: CoreEngine,
    predicate,
    *,
    dt: float = 0.05,
    max_steps: int = 2000,
) -> bool:
    for _ in range(max_steps):
        if predicate():
            return True
        engine.tick(dt)
    return predicate()


class TestCoreEngineDeterminismAndFps(unittest.TestCase):
    def test_seeded_runs_are_identical(self) -> None:
        geom = _make_geometry()
        e1 = CoreEngine(geom, seed=1337)
        e2 = CoreEngine(geom, seed=1337)
        win = _make_window()
        e1.update_window(win)
        e2.update_window(win)

        for _ in range(400):
            f1 = e1.tick(0.05)
            f2 = e2.tick(0.05)
            self.assertEqual(f1, f2)

    def test_target_fps_bands_for_all_states(self) -> None:
        self.assertEqual(len(PetState), 21)
        self.assertEqual(set(STATE_TARGET_FPS.keys()), set(PetState))

        hidden_states = {PetState.SNOOZING, PetState.GAME_HIDDEN}
        sleeping_states = {PetState.SLEEPING}
        calm_stationary_states = {
            PetState.SITTING_IDLE,
            PetState.GROOMING,
            PetState.PLAYFUL_ROLL,
            PetState.PERCHED_IDLE,
        }
        reaction_states = {
            PetState.MEOWING,
            PetState.STRETCHING,
            PetState.YAWNING,
            PetState.REACT_HAPPY,
            PetState.REACT_IRRITATED,
        }
        motion_states = {
            PetState.WALKING,
            PetState.PERCHED_WALK,
            PetState.RUNNING,
            PetState.JUMPING_UP,
            PetState.DRAGGED,
            PetState.FALLING,
            PetState.LANDING,
            PetState.SNOOZE_EXIT,
            PetState.SNOOZE_RETURN,
        }
        self.assertEqual(
            hidden_states
            | sleeping_states
            | calm_stationary_states
            | reaction_states
            | motion_states,
            set(PetState),
        )

        for s in hidden_states:
            self.assertEqual(STATE_TARGET_FPS[s], 0)
        for s in sleeping_states:
            self.assertEqual(STATE_TARGET_FPS[s], 4)
        for s in calm_stationary_states:
            self.assertEqual(STATE_TARGET_FPS[s], 12)
        for s in reaction_states:
            self.assertEqual(STATE_TARGET_FPS[s], 30)
        for s in motion_states:
            self.assertEqual(STATE_TARGET_FPS[s], 60)


class TestAutonomousBehaviorAndPerching(unittest.TestCase):
    def test_floor_roaming_and_fullscreen_browser_floor_drop(self) -> None:
        geom = _make_geometry()
        engine = CoreEngine(geom, seed=7)
        self.assertAlmostEqual(engine.foot_y, 1032.0)

        # Enter F11 fullscreen browser -> floor smoothly lowers to screen.bottom (1080)
        fs_firefox = _make_window(
            window_id="ff-1",
            app_class="firefox",
            x=0.0,
            y=0.0,
            width=1920.0,
            height=1080.0,
            is_fullscreen=True,
        )
        engine.update_window(fs_firefox)
        reached = _step_until(engine, lambda: abs(engine.foot_y - 1080.0) < 0.5, max_steps=100)
        self.assertTrue(reached)
        self.assertAlmostEqual(engine.foot_y, 1080.0)

        # Exit fullscreen -> smoothly rises back onto work_area.bottom (1032)
        engine.update_window(None)
        returned = _step_until(engine, lambda: abs(engine.foot_y - 1032.0) < 0.5, max_steps=100)
        self.assertTrue(returned)
        self.assertAlmostEqual(engine.foot_y, 1032.0)

    def test_autonomous_jump_perch_and_roam_on_window(self) -> None:
        geom = _make_geometry()
        engine = CoreEngine(geom, seed=42, local_hour_provider=lambda: 14.0)
        win = _make_window(window_id="win-perch", x=420.0, y=460.0, width=900.0, height=450.0)
        engine.update_window(win)

        seen_states: set[PetState] = set()
        for _ in range(12000):
            frame = engine.tick(0.05)
            seen_states.add(frame.state)
            if {PetState.JUMPING_UP, PetState.PERCHED_IDLE, PetState.PERCHED_WALK}.issubset(
                seen_states
            ):
                break

        self.assertIn(PetState.JUMPING_UP, seen_states)
        self.assertIn(PetState.PERCHED_IDLE, seen_states)
        self.assertIn(PetState.PERCHED_WALK, seen_states)

    def test_window_movement_reactivity_ride_vs_fall(self) -> None:
        geom = _make_geometry()
        engine = CoreEngine(geom, seed=11)
        win = _make_window(window_id="win-move", x=500.0, y=460.0, width=800.0)
        engine.update_window(win)

        # Drag and drop directly onto the window so Manu perches deterministically
        engine.on_drag_start(800.0, 200.0)
        engine.on_drag_end(800.0, 200.0)
        perched = _step_until(engine, lambda: engine.state == PetState.PERCHED_IDLE, max_steps=200)
        self.assertTrue(perched)
        self.assertEqual(engine.perched_window_id, "win-move")
        self.assertAlmostEqual(engine.foot_y, 460.0)

        # Gentle move (+25, -12) -> rides smoothly
        before_x = engine.foot_x
        gentle_win = _make_window(window_id="win-move", x=525.0, y=448.0, width=800.0)
        engine.update_window(gentle_win)
        self.assertEqual(engine.state, PetState.PERCHED_IDLE)
        self.assertEqual(engine.perched_window_id, "win-move")
        self.assertAlmostEqual(engine.foot_x, before_x + 25.0)
        self.assertAlmostEqual(engine.foot_y, 448.0)

        # Fast drag (+120, 0) -> triggers FALLING -> LANDING -> SITTING_IDLE
        fast_win = _make_window(window_id="win-move", x=645.0, y=448.0, width=800.0)
        engine.update_window(fast_win)
        self.assertEqual(engine.state, PetState.FALLING)
        self.assertFalse(engine.is_perched)

        saw_landing = False
        for _ in range(200):
            frame = engine.tick(0.02)
            if frame.state == PetState.LANDING:
                saw_landing = True
            if saw_landing and frame.state == PetState.SITTING_IDLE:
                break
        self.assertTrue(saw_landing)
        self.assertEqual(engine.state, PetState.SITTING_IDLE)
        self.assertAlmostEqual(engine.foot_y, 1032.0)

    def test_window_minimized_or_closed_triggers_fall(self) -> None:
        geom = _make_geometry()
        engine = CoreEngine(geom, seed=12)
        win = _make_window(window_id="win-min", x=500.0, y=460.0, width=800.0)
        engine.update_window(win)

        engine.on_drag_start(850.0, 200.0)
        engine.on_drag_end(850.0, 200.0)
        self.assertTrue(_step_until(engine, lambda: engine.state == PetState.PERCHED_IDLE))

        # Minimize active window -> FALLING
        engine.update_window(_make_window(window_id="win-min", x=500.0, y=460.0, is_minimized=True))
        self.assertEqual(engine.state, PetState.FALLING)
        self.assertTrue(_step_until(engine, lambda: engine.state == PetState.SITTING_IDLE))

        # Re-perch then close window (None) -> FALLING
        engine.update_window(win)
        engine.on_drag_start(850.0, 200.0)
        engine.on_drag_end(850.0, 200.0)
        self.assertTrue(_step_until(engine, lambda: engine.state == PetState.PERCHED_IDLE))
        engine.update_window(None)
        self.assertEqual(engine.state, PetState.FALLING)

    def test_desktop_activity_weights_calm_vs_alert(self) -> None:
        geom = _make_geometry()
        engine = CoreEngine(geom, seed=99)
        win = _make_window()
        engine.update_window(win)

        alert_weights = dict(engine._floor_state_weights())
        # Advance > 95 seconds with no window updates -> calm mode
        engine._sim_time += 95.0
        calm_weights = dict(engine._floor_state_weights())

        self.assertGreater(
            calm_weights[PetState.SLEEPING] + calm_weights[PetState.GROOMING],
            alert_weights[PetState.SLEEPING] + alert_weights[PetState.GROOMING],
        )
        self.assertGreater(
            alert_weights[PetState.WALKING] + alert_weights[PetState.JUMPING_UP],
            calm_weights[PetState.WALKING] + calm_weights[PetState.JUMPING_UP],
        )

    def test_autonomous_floor_states_and_zzz_particles(self) -> None:
        geom = _make_geometry()
        engine = CoreEngine(geom, seed=5, local_hour_provider=lambda: 14.0)
        seen_states: set[PetState] = set()
        saw_zzz = False

        # Simulate calm desktop time so all autonomous floor states occur (including 2-4 min naps)
        for _ in range(12000):
            frame = engine.tick(0.1)
            seen_states.add(frame.state)
            if frame.state == PetState.SLEEPING and any(
                p.kind == ParticleKind.ZZZ for p in frame.particles
            ):
                saw_zzz = True

        for expected in (
            PetState.WALKING,
            PetState.SITTING_IDLE,
            PetState.GROOMING,
            PetState.SLEEPING,
            PetState.PLAYFUL_ROLL,
            PetState.MEOWING,
        ):
            self.assertIn(expected, seen_states)
        self.assertTrue(saw_zzz)


class TestClickMoodDragSnoozeAndGaming(unittest.TestCase):
    def test_click_mood_happy_and_irritated_rapid_or_sleeping(self) -> None:
        geom = _make_geometry()
        cfg = AppConfig(irritated_click_threshold=3, irritated_window_seconds=4.0)
        engine = CoreEngine(geom, config=cfg, seed=3)

        # Single click -> REACT_HAPPY + HEART particles
        engine.on_click(engine.foot_x, engine.foot_y - 40.0)
        f1 = engine.tick(0.05)
        self.assertEqual(f1.state, PetState.REACT_HAPPY)
        self.assertTrue(any(p.kind == ParticleKind.HEART for p in f1.particles))

        # Second click within 4s -> still REACT_HAPPY
        engine.tick(0.5)
        engine.on_click(engine.foot_x, engine.foot_y - 40.0)
        self.assertEqual(engine.state, PetState.REACT_HAPPY)

        # Third click within 4s -> REACT_IRRITATED + ANGER particles
        engine.tick(0.5)
        engine.on_click(engine.foot_x, engine.foot_y - 40.0)
        f3 = engine.tick(0.05)
        self.assertEqual(f3.state, PetState.REACT_IRRITATED)
        self.assertTrue(any(p.kind == ParticleKind.ANGER for p in f3.particles))

        # Wait > 4s for window to clear -> single click is happy again
        for _ in range(100):
            engine.tick(0.05)
        engine.on_click(engine.foot_x, engine.foot_y - 40.0)
        self.assertEqual(engine.state, PetState.REACT_HAPPY)

        # Waking from SLEEPING with a single click -> REACT_IRRITATED + ANGER
        engine._set_state(PetState.SLEEPING, duration=10.0)
        engine._click_timestamps.clear()
        engine.on_click(engine.foot_x, engine.foot_y - 40.0)
        f_wake = engine.tick(0.05)
        self.assertEqual(f_wake.state, PetState.REACT_IRRITATED)
        self.assertTrue(any(p.kind == ParticleKind.ANGER for p in f_wake.particles))

    def test_drag_scruff_anchor_and_drop_onto_window_or_floor(self) -> None:
        geom = _make_geometry()
        manifest = default_manifest()
        engine = CoreEngine(geom, manifest=manifest, seed=8)
        dragged_clip = manifest.resolve_clip("dragged")

        # Drag start uses top/scruff anchor
        pointer_x, pointer_y = 700.0, 260.0
        engine.on_drag_start(pointer_x, pointer_y)
        frame = engine.get_render_frame()
        self.assertEqual(frame.state, PetState.DRAGGED)
        self.assertEqual(frame.clip_name, "dragged")
        self.assertAlmostEqual(frame.x, pointer_x - dragged_clip.anchor_x)
        self.assertAlmostEqual(frame.y, pointer_y - dragged_clip.anchor_y)
        # Scruff anchor is near top of sprite, NOT bottom
        self.assertLess(dragged_clip.anchor_y, dragged_clip.canvas_height * 0.35)

        # Drag move updates facing & follows pointer
        engine.on_drag_move(760.0, 240.0)
        self.assertEqual(engine.facing, Facing.RIGHT)
        engine.on_drag_move(720.0, 240.0)
        self.assertEqual(engine.facing, Facing.LEFT)

        # Release over empty desktop -> FALLING -> LANDING -> SITTING_IDLE on floor
        engine.on_drag_end(720.0, 240.0, 20.0, 0.0)
        self.assertEqual(engine.state, PetState.FALLING)
        saw_landing = False
        for _ in range(200):
            f = engine.tick(0.02)
            if f.state == PetState.LANDING:
                saw_landing = True
            if saw_landing and f.state == PetState.SITTING_IDLE:
                break
        self.assertTrue(saw_landing)
        self.assertEqual(engine.state, PetState.SITTING_IDLE)
        self.assertAlmostEqual(engine.foot_y, 1032.0)

        # Release above a perchable window -> FALLING -> LANDING -> PERCHED_IDLE
        win = _make_window(window_id="drop-target", x=500.0, y=600.0, width=700.0)
        engine.update_window(win)
        engine.on_drag_start(800.0, 250.0)
        engine.on_drag_end(800.0, 250.0)
        self.assertEqual(engine.state, PetState.FALLING)
        self.assertTrue(_step_until(engine, lambda: engine.state == PetState.PERCHED_IDLE))
        self.assertEqual(engine.perched_window_id, "drop-target")
        self.assertAlmostEqual(engine.foot_y, 600.0)

    def test_snooze_exit_hidden_timer_and_wake_now(self) -> None:
        geom = _make_geometry()
        engine = CoreEngine(geom, seed=15)

        # Place near left edge -> exits left
        engine._foot_x = 300.0
        engine.start_snooze(15)
        self.assertEqual(engine.state, PetState.SNOOZE_EXIT)
        self.assertEqual(engine.facing, Facing.LEFT)

        entered_snoozing = _step_until(engine, lambda: engine.state == PetState.SNOOZING, max_steps=300)
        self.assertTrue(entered_snoozing)
        snooze_frame = engine.get_render_frame()
        self.assertFalse(snooze_frame.visible)
        self.assertEqual(snooze_frame.target_fps, 0)
        self.assertEqual(snooze_frame.particles, ())

        # Advance 15 minutes -> SNOOZE_RETURN -> MEOWING
        engine.tick(15.0 * 60.0)
        self.assertEqual(engine.state, PetState.SNOOZE_RETURN)
        self.assertEqual(engine.facing, Facing.RIGHT)
        returned_meow = _step_until(engine, lambda: engine.state == PetState.MEOWING, max_steps=300)
        self.assertTrue(returned_meow)
        self.assertTrue(engine.get_render_frame().visible)

        # Test right edge exit + wake_now()
        engine._foot_x = 1650.0
        engine.start_snooze(30)
        self.assertEqual(engine.state, PetState.SNOOZE_EXIT)
        self.assertEqual(engine.facing, Facing.RIGHT)
        self.assertTrue(_step_until(engine, lambda: engine.state == PetState.SNOOZING, max_steps=300))

        engine.wake_now()
        self.assertEqual(engine.state, PetState.SNOOZE_RETURN)
        self.assertEqual(engine.facing, Facing.LEFT)
        self.assertTrue(_step_until(engine, lambda: engine.state == PetState.MEOWING, max_steps=300))

    def test_game_suppression_and_clean_resume(self) -> None:
        geom = _make_geometry()
        engine = CoreEngine(geom, seed=21)
        engine.on_click(engine.foot_x, engine.foot_y - 40.0)
        self.assertTrue(len(engine.tick(0.05).particles) > 0)

        engine.set_gaming(True)
        hidden = engine.tick(0.1)
        self.assertEqual(hidden.state, PetState.GAME_HIDDEN)
        self.assertFalse(hidden.visible)
        self.assertEqual(hidden.target_fps, 0)
        self.assertEqual(hidden.particles, ())

        # Clicks and drags while hidden are ignored
        engine.on_click(500.0, 500.0)
        engine.on_drag_start(500.0, 500.0)
        self.assertEqual(engine.state, PetState.GAME_HIDDEN)

        # Resume cleanly
        engine.set_gaming(False)
        resumed = engine.get_render_frame()
        self.assertTrue(resumed.visible)
        self.assertEqual(resumed.state, PetState.SITTING_IDLE)
        self.assertGreater(resumed.target_fps, 0)

        # Gaming during active snooze keeps Manu snoozing until timer finishes
        engine.start_snooze(15)
        self.assertTrue(_step_until(engine, lambda: engine.state == PetState.SNOOZING, max_steps=400))
        engine.set_gaming(True)
        self.assertEqual(engine.state, PetState.GAME_HIDDEN)
        engine.tick(60.0)  # 1 minute passes (14 min remaining)
        engine.set_gaming(False)
        self.assertEqual(engine.state, PetState.SNOOZING)
        self.assertFalse(engine.get_render_frame().visible)

    def test_perching_disabled_and_dynamic_work_area_update(self) -> None:
        geom = _make_geometry()
        cfg = AppConfig(enable_perching=False)
        engine = CoreEngine(geom, config=cfg, seed=42)
        win = _make_window(window_id="win-no-perch", x=500.0, y=500.0, width=800.0)
        engine.update_window(win, work_area=Rect(0.0, 0.0, 1920.0, 1000.0))

        # Drag-drop directly above window ignores window perch and lands on updated floor (1000.0)
        engine.on_drag_start(800.0, 200.0)
        engine.on_drag_end(800.0, 200.0)
        self.assertTrue(_step_until(engine, lambda: engine.state == PetState.SITTING_IDLE))
        self.assertFalse(engine.is_perched)
        self.assertAlmostEqual(engine.foot_y, 1000.0)

        # Autonomous ticks never enter JUMPING_UP or perched states when disabled
        for _ in range(600):
            f = engine.tick(0.05)
            self.assertNotIn(
                f.state,
                (PetState.JUMPING_UP, PetState.PERCHED_IDLE, PetState.PERCHED_WALK),
            )

    def test_all_18_pet_states_visited_via_public_api(self) -> None:
        geom = _make_geometry()
        engine = CoreEngine(geom, seed=5, local_hour_provider=lambda: 14.0)
        visited: set[PetState] = set()

        def record() -> None:
            frame = engine.get_render_frame()
            visited.add(frame.state)

        record()
        # Autonomous floor states (WALKING, SITTING_IDLE, GROOMING, SLEEPING, PLAYFUL_ROLL, MEOWING)
        for _ in range(12000):
            visited.add(engine.tick(0.1).state)
            if {
                PetState.WALKING,
                PetState.SITTING_IDLE,
                PetState.GROOMING,
                PetState.SLEEPING,
                PetState.PLAYFUL_ROLL,
                PetState.MEOWING,
            }.issubset(visited):
                break

        # Perch states (JUMPING_UP, PERCHED_IDLE, PERCHED_WALK)
        if engine.state == PetState.SLEEPING:
            engine.on_click(engine.foot_x, engine.foot_y - 40.0)
        win = _make_window(window_id="win-all", x=450.0, y=460.0, width=850.0)
        engine.update_window(win)
        for _ in range(30000):
            visited.add(engine.tick(0.05).state)
            if {PetState.JUMPING_UP, PetState.PERCHED_IDLE, PetState.PERCHED_WALK}.issubset(
                visited
            ):
                break

        # Click reactions (REACT_HAPPY, REACT_IRRITATED)
        engine.update_window(None)
        _step_until(engine, lambda: engine.state == PetState.SITTING_IDLE)
        for trick_name in ("stretch", "yawn", "run"):
            self.assertTrue(engine.do_trick(trick_name))
            visited.add(engine.tick(0.05).state)
        engine.on_click(engine.foot_x, engine.foot_y - 40.0)
        visited.add(engine.tick(0.05).state)
        for _ in range(3):
            engine.on_click(engine.foot_x, engine.foot_y - 40.0)
            visited.add(engine.tick(0.05).state)

        # Drag / fall / land (DRAGGED, FALLING, LANDING)
        engine.on_drag_start(700.0, 220.0)
        record()
        engine.on_drag_end(700.0, 220.0)
        record()
        for _ in range(150):
            visited.add(engine.tick(0.02).state)

        # Snooze lifecycle (SNOOZE_EXIT, SNOOZING, SNOOZE_RETURN)
        engine.start_snooze(5)
        record()
        for _ in range(400):
            visited.add(engine.tick(0.05).state)
            if engine.state == PetState.SNOOZING:
                break
        engine.wake_now()
        record()

        # Game suppression (GAME_HIDDEN)
        engine.set_gaming(True)
        record()

        self.assertEqual(visited, set(PetState))

    def test_snooze_while_perched_jumps_down_before_walking_off(self) -> None:
        """Snoozing while perched must jump down & land before walking off-screen (never float)."""
        geom = _make_geometry()
        engine = CoreEngine(geom, seed=11)
        win = _make_window(window_id="win-snooze", x=500.0, y=420.0, width=800.0)
        engine.update_window(win)

        # Place Manu perched on the window via drag-drop
        engine.on_drag_start(800.0, 200.0)
        engine.on_drag_end(800.0, 200.0)
        perched = _step_until(engine, lambda: engine.state == PetState.PERCHED_IDLE, max_steps=200)
        self.assertTrue(perched)
        self.assertAlmostEqual(engine.foot_y, 420.0, places=2)

        # Trigger snooze -> must jump down first, NOT walk in mid-air
        engine.start_snooze(10)
        self.assertEqual(engine.state, PetState.JUMPING_UP)

        seen_states: list[PetState] = [engine.state]
        for _ in range(400):
            frame = engine.tick(0.02)
            if not seen_states or seen_states[-1] != frame.state:
                seen_states.append(frame.state)
            if frame.state == PetState.SNOOZE_EXIT:
                # Must already be grounded on the floor before walking away
                self.assertAlmostEqual(engine.foot_y, geom.work_area.bottom, delta=2.0)
                break

        self.assertIn(PetState.JUMPING_UP, seen_states)
        self.assertIn(PetState.LANDING, seen_states)
        self.assertIn(PetState.SNOOZE_EXIT, seen_states)

    def test_pose_transition_plays_forward_and_reversed_when_present(self) -> None:
        """Optional transition clips play forward (stand->sit) and reversed (sit->stand)."""
        from manu_buddy.core.animator import ClipSpec, SpriteManifest, default_manifest

        base = default_manifest()
        clips = dict(base.clips)
        clips["transition_stand_to_sit"] = ClipSpec(
            name="transition_stand_to_sit",
            frames=tuple(f"transition_stand_to_sit/frame_{i:02d}.png" for i in range(1, 5)),
            fps=12.0,
            loop=False,
            directional=True,
            canvas_width=140,
            canvas_height=128,
            anchor_x=70.0,
            anchor_y=128.0,
        )
        manifest = SpriteManifest(
            version=base.version,
            base_height_px=base.base_height_px,
            clips=clips,
            fallbacks=base.fallbacks,
        )
        engine = CoreEngine(_make_geometry(), manifest=manifest, seed=3)

        # Start in SITTING_IDLE -> transition to WALKING should play transition_stand_to_sit in reverse (3 -> 0)
        engine._start_floor_walk()
        f0 = engine.get_render_frame()
        self.assertEqual(f0.clip_name, "transition_stand_to_sit")
        self.assertEqual(f0.frame_index, 3)

        # Advance until transition finishes and enters walk clip
        for _ in range(20):
            f = engine.tick(0.05)
            if f.clip_name == "walk":
                break
        self.assertEqual(engine.get_render_frame().clip_name, "walk")

        # Now WALKING -> SITTING_IDLE should play transition_stand_to_sit forward (0 -> 3)
        engine._set_state(PetState.SITTING_IDLE, duration=3.0)
        f_fwd = engine.get_render_frame()
        self.assertEqual(f_fwd.clip_name, "transition_stand_to_sit")
        self.assertEqual(f_fwd.frame_index, 0)

    def test_sleep_lasts_minutes_and_only_transitions_via_sitting_idle(self) -> None:
        """Sleep must last >= 120s and always enter from / wake into SITTING_IDLE."""
        geom = _make_geometry()
        engine = CoreEngine(geom, seed=19)
        prev_state = engine.state
        sleep_entries: list[PetState] = []
        sleep_exits: list[PetState] = []
        sleep_durations: list[float] = []
        cur_sleep_time = 0.0

        for _ in range(20000):
            dt = 0.1
            frame = engine.tick(dt)
            cur = frame.state
            if cur == PetState.SLEEPING:
                cur_sleep_time += dt
            if cur != prev_state:
                if cur == PetState.SLEEPING:
                    sleep_entries.append(prev_state)
                    cur_sleep_time = 0.0
                elif prev_state == PetState.SLEEPING:
                    sleep_exits.append(cur)
                    sleep_durations.append(cur_sleep_time)
                prev_state = cur

        self.assertGreater(len(sleep_entries), 0)
        self.assertGreater(len(sleep_exits), 0)
        self.assertTrue(all(s == PetState.SITTING_IDLE for s in sleep_entries), f"Bad entries: {sleep_entries}")
        self.assertTrue(all(s == PetState.SITTING_IDLE for s in sleep_exits), f"Bad exits: {sleep_exits}")
        self.assertTrue(all(d >= 119.0 for d in sleep_durations), f"Too short naps: {sleep_durations}")

    def test_custom_sleep_duration_and_cooldown_config_respected(self) -> None:
        geom = _make_geometry()
        cfg = AppConfig(
            sleep_min_seconds=12.0,
            sleep_max_seconds=18.0,
            sleep_cooldown_seconds=30.0,
        )
        engine = CoreEngine(geom, config=cfg, seed=19)

        prev_state = engine.state
        sim_t = 0.0
        cur_sleep_start = 0.0
        last_wake_t: float | None = None
        sleep_durations: list[float] = []
        inter_nap_gaps: list[float] = []
        cooldown_blocked_verified = False

        dt = 0.1
        for _ in range(12000):
            frame = engine.tick(dt)
            sim_t += dt
            cur = frame.state
            if cur != prev_state:
                if cur == PetState.SLEEPING:
                    cur_sleep_start = sim_t
                    if last_wake_t is not None:
                        inter_nap_gaps.append(sim_t - last_wake_t)
                elif prev_state == PetState.SLEEPING:
                    sleep_durations.append(sim_t - cur_sleep_start)
                    last_wake_t = sim_t
                    # Immediately after waking, SLEEPING must be suppressed by cooldown
                    weights = dict(engine._floor_state_weights())
                    self.assertNotIn(PetState.SLEEPING, weights)
                    cooldown_blocked_verified = True
                prev_state = cur

        self.assertTrue(cooldown_blocked_verified)
        self.assertGreaterEqual(len(sleep_durations), 3)
        self.assertGreaterEqual(len(inter_nap_gaps), 2)
        for dur in sleep_durations:
            self.assertGreaterEqual(dur, 11.9)
            self.assertLessEqual(dur, 18.2)
        for gap in inter_nap_gaps:
            self.assertGreaterEqual(gap, 29.9)

    def test_adaptive_sleeping_fps_tracks_zzz_particles(self) -> None:
        from manu_buddy.core.animator import ClipSpec, SpriteManifest

        geom = _make_geometry()
        engine = CoreEngine(geom, seed=23)

        # Enter SLEEPING with no active particles -> 4 FPS
        engine._set_state(PetState.SLEEPING, duration=15.0)
        f_idle = engine.get_render_frame()
        self.assertEqual(f_idle.state, PetState.SLEEPING)
        self.assertEqual(f_idle.particles, ())
        self.assertEqual(f_idle.target_fps, 4)

        # Tick until first Zzz spawns -> 15 FPS
        saw_active_zzz = False
        for _ in range(20):
            f = engine.tick(0.05)
            if any(p.kind == ParticleKind.ZZZ for p in f.particles):
                self.assertEqual(f.target_fps, 15)
                saw_active_zzz = True
                break
        self.assertTrue(saw_active_zzz)

        # Tick until the Zzz particle expires naturally between spawns -> drops back to 4 FPS
        saw_between_spawns = False
        for _ in range(80):
            f = engine.tick(0.05)
            if f.particles:
                self.assertEqual(f.target_fps, 15)
            else:
                self.assertEqual(f.target_fps, 4)
                saw_between_spawns = True
                break
        self.assertTrue(saw_between_spawns)

        # Tick until the next Zzz spawns -> rises back to 15 FPS
        saw_second_zzz = False
        for _ in range(40):
            f = engine.tick(0.05)
            if any(p.kind == ParticleKind.ZZZ for p in f.particles):
                self.assertEqual(f.target_fps, 15)
                saw_second_zzz = True
                break
        self.assertTrue(saw_second_zzz)

        # Pose transition into SLEEPING still uses 60 FPS until transition finishes
        base = default_manifest()
        clips = dict(base.clips)
        clips["transition_sit_to_sleep"] = ClipSpec(
            name="transition_sit_to_sleep",
            frames=tuple(f"transition_sit_to_sleep/frame_{i:02d}.png" for i in range(1, 5)),
            fps=12.0,
            loop=False,
            directional=False,
            canvas_width=160,
            canvas_height=128,
            anchor_x=80.0,
            anchor_y=128.0,
        )
        manifest = SpriteManifest(
            version=base.version,
            base_height_px=base.base_height_px,
            clips=clips,
            fallbacks=base.fallbacks,
        )
        trans_engine = CoreEngine(geom, manifest=manifest, seed=23)
        trans_engine._set_state(PetState.SLEEPING, duration=15.0)
        f_trans = trans_engine.get_render_frame()
        self.assertEqual(f_trans.clip_name, "transition_sit_to_sleep")
        self.assertEqual(f_trans.target_fps, 60)

        for _ in range(20):
            f = trans_engine.tick(0.05)
            if f.clip_name == "sleep":
                self.assertEqual(f.particles, ())
                self.assertEqual(f.target_fps, 4)
                break
        else:
            self.fail("transition_sit_to_sleep did not complete into sleep clip")

    def test_do_trick_stretch_yawn_and_pose_transitions(self) -> None:
        from manu_buddy.core.animator import ClipSpec, SpriteManifest, default_manifest

        geom = _make_geometry()
        base = default_manifest()
        clips = dict(base.clips)
        clips["transition_stand_to_sit"] = ClipSpec(
            name="transition_stand_to_sit",
            frames=tuple(f"transition_stand_to_sit/frame_{i:02d}.png" for i in range(1, 7)),
            fps=14.0,
            loop=False,
            directional=True,
            canvas_width=168,
            canvas_height=130,
            anchor_x=84.0,
            anchor_y=130.0,
        )
        manifest = SpriteManifest(
            version=base.version,
            base_height_px=base.base_height_px,
            clips=clips,
            fallbacks=base.fallbacks,
        )
        engine = CoreEngine(geom, manifest=manifest, seed=7)

        # Stretch from SITTING_IDLE starts directly into stretch (zero walk-frame transition jerk)
        # and lingers in the deep stretch (> 2.5s) before returning to SITTING_IDLE
        self.assertTrue(engine.do_trick("stretch"))
        self.assertEqual(engine.state, PetState.STRETCHING)
        self.assertEqual(engine.get_render_frame().clip_name, "stretch")

        elapsed = 0.0
        down_frames_seen = 0
        for _ in range(120):
            f = engine.tick(0.05)
            elapsed += 0.05
            if f.clip_name == "stretch" and f.frame_index in (4, 5, 6):
                down_frames_seen += 1
            if engine.state == PetState.SITTING_IDLE:
                break
        self.assertEqual(engine.state, PetState.SITTING_IDLE)
        self.assertGreater(elapsed, 2.5)
        self.assertGreaterEqual(down_frames_seen, 20)

        # Stretching from WALKING smoothly sits down via transition_stand_to_sit before stretching
        engine._set_state(PetState.WALKING, duration=0.0)
        self.assertTrue(engine.do_trick("stretch"))
        self.assertEqual(engine.get_render_frame().clip_name, "transition_stand_to_sit")
        seen_from_walk: list[str] = []
        for _ in range(40):
            seen_from_walk.append(engine.tick(0.05).clip_name)
            if seen_from_walk[-1] == "stretch":
                break
        self.assertIn("stretch", seen_from_walk)

        # Yawn from SITTING_IDLE stays in sit family (no stand_to_sit transition) and returns to SITTING_IDLE
        engine._set_state(PetState.SITTING_IDLE, duration=3.0)
        self.assertTrue(engine.do_trick("yawn"))
        self.assertEqual(engine.state, PetState.YAWNING)
        self.assertEqual(engine.get_render_frame().clip_name, "yawn")
        self.assertTrue(_step_until(engine, lambda: engine.state == PetState.SITTING_IDLE, max_steps=60))

        # Unknown trick returns False; blocked while hidden for game
        self.assertFalse(engine.do_trick("backflip"))
        engine.set_gaming(True)
        self.assertFalse(engine.do_trick("stretch"))

    def test_zoomies_hops_window_to_window_when_windows_present(self) -> None:
        geom = _make_geometry()
        engine = CoreEngine(geom, seed=42)
        win_a = _make_window(window_id="win-a", x=220.0, y=520.0, width=600.0)
        win_b = _make_window(window_id="win-b", x=1020.0, y=460.0, width=620.0)
        engine.update_window(win_a, visible_windows=(win_a, win_b))

        self.assertTrue(engine.do_trick("run"))
        self.assertEqual(engine.state, PetState.RUNNING)

        seen_states: set[PetState] = set()
        perched_windows: list[str] = []
        for _ in range(600):
            f = engine.tick(0.04)
            seen_states.add(f.state)
            wid = engine.perched_window_id
            if wid is not None and (not perched_windows or perched_windows[-1] != wid):
                perched_windows.append(wid)
            if len(set(perched_windows)) >= 2 and f.state == PetState.PERCHED_IDLE:
                break

        self.assertIn(PetState.RUNNING, seen_states)
        self.assertIn(PetState.JUMPING_UP, seen_states)
        self.assertGreaterEqual(
            len(set(perched_windows)),
            2,
            f"Expected zoomies to hop across >= 2 windows, visited: {perched_windows}",
        )

    def test_zoomies_floor_only_and_calm_app_suppression(self) -> None:
        geom = _make_geometry()
        cfg = AppConfig(enable_perching=False)
        engine = CoreEngine(geom, config=cfg, seed=19)
        win_a = _make_window(window_id="win-a", x=300.0, y=500.0, width=700.0)
        engine.update_window(win_a)

        self.assertTrue(engine.do_trick("run"))
        self.assertEqual(engine.state, PetState.RUNNING)
        start_x = engine.foot_x
        engine.tick(0.25)
        self.assertGreaterEqual(abs(engine.foot_x - start_x), 180.0)
        seen_states: set[PetState] = set()
        for _ in range(450):
            f = engine.tick(0.05)
            seen_states.add(f.state)
            self.assertIsNone(engine.perched_window_id)
        self.assertNotIn(PetState.JUMPING_UP, seen_states)

        # Calm app suppresses autonomous RUNNING and boosts YAWNING weight
        calm_cfg = AppConfig(calm_apps=("zoom",), floor_only_on_calm_apps=True)
        calm_eng = CoreEngine(geom, config=calm_cfg, seed=5, local_hour_provider=lambda: 23.5)
        zoom_win = WindowSnapshot(
            window_id="z1",
            title="Meeting",
            app_class="zoom",
            pid=99,
            frame=Rect(200.0, 300.0, 800.0, 600.0),
            is_fullscreen=False,
            is_maximized=False,
            is_minimized=False,
            is_normal=True,
        )
        calm_eng.update_window(zoom_win)
        w_calm = dict(calm_eng._floor_state_weights())
        self.assertNotIn(PetState.RUNNING, w_calm)
        self.assertIn(PetState.YAWNING, w_calm)

        day_eng = CoreEngine(geom, seed=5, local_hour_provider=lambda: 14.0)
        w_day = dict(day_eng._floor_state_weights())
        self.assertGreater(w_calm[PetState.YAWNING], w_day[PetState.YAWNING])

    def test_directional_anchor_x_mirrors_on_left_facing_and_preserves_chain_orientation(self) -> None:
        from manu_buddy.core.animator import ClipSpec, SpriteManifest, default_manifest

        geom = _make_geometry()
        base = default_manifest()
        clips = dict(base.clips)
        clips["idle_sit"] = ClipSpec(
            name="idle_sit",
            frames=base.clips["idle_sit"].frames,
            fps=5.0,
            loop=True,
            directional=True,
            canvas_width=136,
            canvas_height=134,
            anchor_x=59.0,
            anchor_y=134.0,
        )
        manifest = SpriteManifest(
            version=base.version,
            base_dir=base.base_dir,
            base_height_px=base.base_height_px,
            clips=clips,
            fallbacks=base.fallbacks,
        )
        engine = CoreEngine(geom, manifest=manifest, seed=7)
        foot_x = engine.foot_x

        engine._facing = Facing.RIGHT
        f_right = engine.get_render_frame()
        self.assertAlmostEqual(f_right.x, foot_x - 59.0)

        engine._facing = Facing.LEFT
        f_left = engine.get_render_frame()
        # Mirrored anchor_x = 136 - 59 = 77 so body center stays pinned to foot_x
        self.assertAlmostEqual(f_left.x, foot_x - (136.0 - 59.0))

        # Chaining stationary tricks keeps Manu's LEFT orientation intact
        for trick in ("groom", "stretch", "yawn", "meow", "playful_roll"):
            self.assertTrue(engine.do_trick(trick))
            self.assertEqual(engine.facing, Facing.LEFT)

        # Sleeping ZZZ particles spawn on Manu's head side (left when LEFT, right when RIGHT)
        self.assertTrue(engine.nap_now())
        f_sleep_l = engine.tick(0.3)
        self.assertTrue(f_sleep_l.particles)
        self.assertLess(f_sleep_l.particles[-1].x, engine.foot_x)

        engine._facing = Facing.RIGHT
        engine._zzz_timer = 0.0
        f_sleep_r = engine.tick(0.05)
        self.assertGreater(f_sleep_r.particles[-1].x, engine.foot_x)


if __name__ == "__main__":
    unittest.main()
