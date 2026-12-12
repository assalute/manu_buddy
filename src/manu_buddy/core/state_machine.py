"""Autonomous pet state machine, reactivity, click mood, drag-and-drop, snooze, and game hiding."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
import random

from manu_buddy.core.animator import Animator, SpriteManifest, default_manifest, load_manifest
from manu_buddy.core.config import AppConfig
from manu_buddy.core.models import (
    Facing,
    PetState,
    Rect,
    RenderFrame,
    ScreenGeometry,
    WindowSnapshot,
)
from manu_buddy.core.physics import (
    JumpTrajectory,
    build_jump_trajectory,
    classify_window_move,
    find_unoccluded_perch_segments,
    floor_bounds_x,
    is_point_occluded,
    is_window_perchable,
    perch_bounds_x,
    solve_floor_y,
    step_fall,
)

# Canonical PetState -> manifest clip name
STATE_TO_CLIP: dict[PetState, str] = {
    PetState.WALKING: "walk",
    PetState.SITTING_IDLE: "idle_sit",
    PetState.GROOMING: "groom",
    PetState.SLEEPING: "sleep",
    PetState.PLAYFUL_ROLL: "playful_roll",
    PetState.MEOWING: "meow",
    PetState.JUMPING_UP: "jump",
    PetState.PERCHED_IDLE: "idle_sit",
    PetState.PERCHED_WALK: "walk",
    PetState.REACT_HAPPY: "react_happy",
    PetState.REACT_IRRITATED: "react_irritated",
    PetState.DRAGGED: "dragged",
    PetState.FALLING: "fall",
    PetState.LANDING: "land",
    PetState.SNOOZE_EXIT: "walk",
    PetState.SNOOZING: "sleep",
    PetState.SNOOZE_RETURN: "walk",
    PetState.GAME_HIDDEN: "idle_sit",
}

# Adaptive tick rates: 0 hidden/snoozing, 4/15 sleeping, 12 calm stationary, 30 reactions/meow, 60 motion/physics
STATE_TARGET_FPS: dict[PetState, int] = {
    PetState.WALKING: 60,
    PetState.SITTING_IDLE: 12,
    PetState.GROOMING: 12,
    PetState.SLEEPING: 4,
    PetState.PLAYFUL_ROLL: 12,
    PetState.MEOWING: 30,
    PetState.JUMPING_UP: 60,
    PetState.PERCHED_IDLE: 12,
    PetState.PERCHED_WALK: 60,
    PetState.REACT_HAPPY: 30,
    PetState.REACT_IRRITATED: 30,
    PetState.DRAGGED: 60,
    PetState.FALLING: 60,
    PetState.LANDING: 60,
    PetState.SNOOZE_EXIT: 60,
    PetState.SNOOZING: 0,
    PetState.SNOOZE_RETURN: 60,
    PetState.GAME_HIDDEN: 0,
}

_WALK_SPEED_PX_S = 125.0
_PERCH_WALK_SPEED_PX_S = 100.0
_SNOOZE_WALK_SPEED_PX_S = 165.0
_FLOOR_GLIDE_SPEED_PX_S = 360.0
_ZZZ_SPAWN_INTERVAL_S = 2.8
_FALL_SUBSTEP_S = 0.02
_ALERT_WINDOW_S = 20.0
_CALM_THRESHOLD_S = 90.0

_STATE_POSE_FAMILY: dict[PetState, str] = {
    PetState.WALKING: "stand",
    PetState.PERCHED_WALK: "stand",
    PetState.LANDING: "stand",
    PetState.SNOOZE_EXIT: "stand",
    PetState.SNOOZE_RETURN: "stand",
    PetState.SITTING_IDLE: "sit",
    PetState.PERCHED_IDLE: "sit",
    PetState.GROOMING: "sit",
    PetState.MEOWING: "sit",
    PetState.REACT_HAPPY: "sit",
    PetState.REACT_IRRITATED: "sit",
    PetState.SLEEPING: "sleep",
    PetState.PLAYFUL_ROLL: "roll",
}

# Bidirectional pose transitions: (from_family, to_family) -> (clip_name, reverse)
_POSE_TRANSITIONS: dict[tuple[str, str], tuple[str, bool]] = {
    ("stand", "sit"): ("transition_stand_to_sit", False),
    ("sit", "stand"): ("transition_stand_to_sit", True),
    ("sit", "sleep"): ("transition_sit_to_sleep", False),
    ("sleep", "sit"): ("transition_sit_to_sleep", True),
    ("sit", "roll"): ("transition_sit_to_roll", False),
    ("roll", "sit"): ("transition_sit_to_roll", True),
}


class CoreEngine:
    """OS-independent simulation engine driving Manu's behavior and physics."""

    def __init__(
        self,
        geometry: ScreenGeometry,
        manifest: SpriteManifest | str | Path | None = None,
        config: AppConfig | None = None,
        *,
        seed: int | None = None,
    ) -> None:
        self._geometry = geometry
        if manifest is None:
            resolved_manifest = default_manifest()
        elif isinstance(manifest, SpriteManifest):
            resolved_manifest = manifest
        else:
            resolved_manifest = load_manifest(manifest)

        self._config = config if config is not None else AppConfig()
        self._rng = random.Random(seed)
        self._animator = Animator(resolved_manifest, initial_clip="idle_sit")

        self._sim_time: float = 0.0
        self._last_desktop_activity_t: float = 0.0
        self._active_window: WindowSnapshot | None = None
        self._visible_windows: tuple[WindowSnapshot, ...] = ()
        self._perched_window_id: str | None = None
        self._is_gaming: bool = False

        self._state: PetState = PetState.SITTING_IDLE
        self._state_elapsed: float = 0.0
        self._state_duration: float = self._rng.uniform(2.5, 5.0)
        self._facing: Facing = Facing.RIGHT

        # Foot-center anchor in logical screen coordinates
        self._foot_x: float = geometry.work_area.x + geometry.work_area.width * 0.5
        self._foot_y: float = solve_floor_y(geometry, None)

        # Walking state
        self._walk_target_x: float = self._foot_x

        # Jumping state
        self._jump: JumpTrajectory | None = None
        self._jump_elapsed: float = 0.0
        self._jump_target_window_id: str | None = None

        # Drag / falling state
        self._drag_x: float = self._foot_x
        self._drag_y: float = self._foot_y
        self._vx: float = 0.0
        self._vy: float = 0.0
        self._pending_landing_window_id: str | None = None
        self._fall_ignore_window_id: str | None = None

        # Click mood, sleep cooldown & ZZZ particle timers
        self._click_timestamps: list[float] = []
        self._zzz_timer: float = 0.25
        self._sleep_cooldown_until: float = 0.0

        # Snooze state
        self._snooze_remaining: float = 0.0
        self._snooze_edge: Facing = Facing.RIGHT
        self._snooze_return_target_x: float = self._foot_x
        self._pending_snooze_exit: bool = False

        # Optional pose-transition clip currently playing before main state clip
        self._transition_target_clip: str | None = None
        self._transition_restart_target: bool = False

    # ------------------------------------------------------------------
    # Read-only properties
    # ------------------------------------------------------------------
    @property
    def state(self) -> PetState:
        return self._state

    @property
    def facing(self) -> Facing:
        return self._facing

    @property
    def foot_x(self) -> float:
        return self._foot_x

    @property
    def foot_y(self) -> float:
        return self._foot_y

    @property
    def is_perched(self) -> bool:
        return self._perched_window_id is not None

    @property
    def perched_window_id(self) -> str | None:
        return self._perched_window_id

    @property
    def snooze_remaining_seconds(self) -> float:
        return self._snooze_remaining

    @property
    def is_gaming(self) -> bool:
        return self._is_gaming

    @property
    def config(self) -> AppConfig:
        return self._config

    @property
    def geometry(self) -> ScreenGeometry:
        return self._geometry

    @property
    def calm_duration(self) -> float:
        return max(0.0, self._sim_time - self._last_desktop_activity_t)

    # ------------------------------------------------------------------
    # Reference sprite metrics (consistent across clips for perch checks)
    # ------------------------------------------------------------------
    def _ref_sprite_size(self) -> tuple[float, float]:
        idle_clip = self._animator.manifest.resolve_clip("idle_sit")
        scale = self._config.sprite_scale
        return idle_clip.canvas_width * scale, idle_clip.canvas_height * scale

    def _current_floor_y(self) -> float:
        return solve_floor_y(
            self._geometry,
            self._active_window,
            allow_fullscreen_drop=not self._is_gaming,
        )

    # ------------------------------------------------------------------
    # External event handlers
    # ------------------------------------------------------------------
    def update_screen_geometry(self, geometry: ScreenGeometry) -> None:
        """Update monitor bounds / work area (e.g. on display resize)."""
        self._geometry = geometry
        if self._state not in (
            PetState.SNOOZE_EXIT,
            PetState.SNOOZING,
            PetState.SNOOZE_RETURN,
            PetState.DRAGGED,
        ):
            sprite_w, _ = self._ref_sprite_size()
            min_x, max_x = floor_bounds_x(geometry, sprite_w)
            self._foot_x = max(min_x, min(max_x, self._foot_x))

    def _find_visible_window(
        self, window_id: str | None
    ) -> tuple[WindowSnapshot, tuple[WindowSnapshot, ...]] | None:
        if not window_id:
            return None
        for idx, win in enumerate(self._visible_windows):
            if win.window_id == window_id:
                return win, self._visible_windows[:idx]
        return None

    def _perchable_visible_windows(
        self, *, exclude_window_id: str | None = None
    ) -> list[tuple[WindowSnapshot, list[tuple[float, float]]]]:
        if not self._config.enable_perching:
            return []
        sprite_w, sprite_h = self._ref_sprite_size()
        result: list[tuple[WindowSnapshot, list[tuple[float, float]]]] = []
        for idx, win in enumerate(self._visible_windows):
            if exclude_window_id is not None and win.window_id == exclude_window_id:
                continue
            if not is_window_perchable(win, sprite_w, sprite_h, self._geometry):
                continue
            segments = find_unoccluded_perch_segments(
                win, self._visible_windows[:idx], sprite_w, geometry=self._geometry
            )
            if segments:
                result.append((win, segments))
        return result

    @staticmethod
    def _segment_containing(
        segments: Sequence[tuple[float, float]], foot_x: float, tolerance: float = 10.0
    ) -> tuple[float, float] | None:
        for lo, hi in segments:
            if (lo - tolerance) <= foot_x <= (hi + tolerance):
                return lo, hi
        return None

    def update_window(
        self,
        window: WindowSnapshot | None,
        work_area: Rect | None = None,
        visible_windows: Sequence[WindowSnapshot] | None = None,
    ) -> None:
        """Receive active-window, Z-ordered visible windows, & optional work-area updates."""
        if work_area is not None:
            self._geometry = ScreenGeometry(
                screen=self._geometry.screen,
                work_area=work_area,
                scale_factor=self._geometry.scale_factor,
            )

        previous_active = self._active_window
        previous_windows = self._visible_windows
        self._active_window = window

        if visible_windows is not None:
            new_windows = list(visible_windows)
            if window is not None and all(w.window_id != window.window_id for w in new_windows):
                new_windows.insert(0, window)
            self._visible_windows = tuple(new_windows)
        elif window is not None:
            self._visible_windows = (window,)
        else:
            self._visible_windows = ()

        # Track desktop activity whenever the active window switches or moves/resizes
        if previous_active != window:
            self._last_desktop_activity_t = self._sim_time

        # If hidden, snoozing, dragged, or already airborne, do not disturb current state
        if self._state in (
            PetState.GAME_HIDDEN,
            PetState.SNOOZING,
            PetState.SNOOZE_EXIT,
            PetState.SNOOZE_RETURN,
            PetState.DRAGGED,
            PetState.FALLING,
            PetState.JUMPING_UP,
        ):
            return

        # Handle perch reactivity when perched on any visible window
        if self._perched_window_id is not None:
            sprite_w, sprite_h = self._ref_sprite_size()
            prev_perched = next(
                (w for w in previous_windows if w.window_id == self._perched_window_id),
                None,
            )
            curr_entry = self._find_visible_window(self._perched_window_id)
            if prev_perched is None or curr_entry is None:
                self._enter_falling(vx=0.0, vy=0.0)
                return

            curr_win, front_windows = curr_entry
            action = classify_window_move(prev_perched, curr_win, sprite_w, sprite_h, self._geometry)
            dx = curr_win.frame.x - prev_perched.frame.x
            next_x = self._foot_x + dx
            occluded = is_point_occluded(next_x, curr_win.frame.y, front_windows)

            if action == "ride" and not occluded:
                segments = find_unoccluded_perch_segments(
                    curr_win, front_windows, sprite_w, geometry=self._geometry
                )
                seg = self._segment_containing(segments, next_x) if segments else None
                if seg is not None:
                    min_x, max_x = seg
                else:
                    min_x, max_x = perch_bounds_x(curr_win, sprite_w, geometry=self._geometry)
                self._foot_x = max(min_x, min(max_x, next_x))
                self._foot_y = curr_win.frame.y
                if self._state == PetState.PERCHED_WALK:
                    self._walk_target_x = max(min_x, min(max_x, self._walk_target_x + dx))
            else:
                impulse_x = max(-180.0, min(180.0, dx * 2.0))
                self._enter_falling(
                    vx=impulse_x,
                    vy=0.0,
                    ignore_window_id=prev_perched.window_id,
                )

    def set_gaming(self, gaming: bool) -> None:
        """Suppress overlay completely during games and resume cleanly afterwards."""
        gaming = bool(gaming)
        if gaming == self._is_gaming:
            return
        self._is_gaming = gaming
        if gaming:
            self._perched_window_id = None
            self._jump = None
            self._pending_landing_window_id = None
            self._pending_snooze_exit = False
            self._vx = 0.0
            self._vy = 0.0
            self._animator.clear_particles()
            self._set_state(PetState.GAME_HIDDEN, duration=0.0)
        else:
            if self._snooze_remaining > 0.0:
                self._set_state(PetState.SNOOZING, duration=self._snooze_remaining)
            else:
                sprite_w, _ = self._ref_sprite_size()
                min_x, max_x = floor_bounds_x(self._geometry, sprite_w)
                self._foot_x = max(min_x, min(max_x, self._foot_x))
                self._foot_y = self._current_floor_y()
                self._set_state(PetState.SITTING_IDLE, duration=self._rng.uniform(2.0, 4.0))

    def on_click(self, x: float, y: float) -> None:
        """Handle a left-click on Manu: happy reaction, or irritated if rapid/sleeping."""
        del x, y
        if self._state in (
            PetState.SNOOZING,
            PetState.GAME_HIDDEN,
            PetState.DRAGGED,
            PetState.FALLING,
            PetState.JUMPING_UP,
            PetState.SNOOZE_EXIT,
            PetState.SNOOZE_RETURN,
        ):
            return

        self._last_desktop_activity_t = self._sim_time
        woke_from_sleep = self._state == PetState.SLEEPING

        window_s = self._config.irritated_window_seconds
        self._click_timestamps = [
            ts for ts in self._click_timestamps if (self._sim_time - ts) <= window_s
        ]
        self._click_timestamps.append(self._sim_time)

        _, sprite_h = self._ref_sprite_size()
        head_x = self._foot_x
        head_y = self._foot_y - sprite_h * 0.85

        if woke_from_sleep or len(self._click_timestamps) >= self._config.irritated_click_threshold:
            self._set_state(PetState.REACT_IRRITATED, duration=1.8, restart_clip=True)
            self._animator.spawn_anger(head_x, head_y, count=2, rng=self._rng)
        else:
            self._set_state(PetState.REACT_HAPPY, duration=1.6, restart_clip=True)
            self._animator.spawn_hearts(head_x, head_y, count=3, rng=self._rng)

    def on_drag_start(self, x: float, y: float) -> None:
        """Pick Manu up by the scruff."""
        if self._state in (PetState.SNOOZING, PetState.GAME_HIDDEN):
            return
        self._last_desktop_activity_t = self._sim_time
        self._perched_window_id = None
        self._jump = None
        self._pending_landing_window_id = None
        self._pending_snooze_exit = False
        self._vx = 0.0
        self._vy = 0.0
        self._set_state(PetState.DRAGGED, duration=0.0, restart_clip=True)
        self._update_drag_position(x, y)

    def on_drag_move(self, x: float, y: float) -> None:
        """Move Manu smoothly with pointer using top/scruff anchor."""
        if self._state in (PetState.SNOOZING, PetState.GAME_HIDDEN):
            return
        if self._state != PetState.DRAGGED:
            self.on_drag_start(x, y)
            return
        dx = x - self._drag_x
        if dx > 6.0:
            self._facing = Facing.RIGHT
        elif dx < -6.0:
            self._facing = Facing.LEFT
        self._update_drag_position(x, y)

    def on_drag_end(self, x: float, y: float, vx: float = 0.0, vy: float = 0.0) -> None:
        """Release Manu into gravity falling (or immediate landing if already on floor)."""
        if self._state != PetState.DRAGGED:
            return
        self._last_desktop_activity_t = self._sim_time
        self._update_drag_position(x, y)

        clamped_vx = max(-650.0, min(650.0, float(vx)))
        clamped_vy = max(-450.0, min(1200.0, float(vy)))

        floor_y = self._current_floor_y()
        if self._foot_y >= floor_y:
            self._foot_y = floor_y
            self._enter_landing(window_id=None)
        else:
            self._enter_falling(vx=clamped_vx, vy=clamped_vy)

    def start_snooze(self, minutes: float) -> None:
        """Walk Manu off the nearest horizontal screen edge and hide for `minutes`.

        If Manu is perched or elevated above the floor, he jumps down naturally first
        and begins walking off-screen as soon as he lands.
        """
        duration_s = max(0.0, float(minutes) * 60.0)
        self._snooze_remaining = duration_s
        self._jump = None
        self._pending_landing_window_id = None
        self._vx = 0.0
        self._vy = 0.0

        if self._is_gaming:
            self._perched_window_id = None
            self._pending_snooze_exit = False
            # Stay suppressed in GAME_HIDDEN; snooze timer still ticks down
            return

        screen = self._geometry.screen
        dist_left = self._foot_x - screen.x
        dist_right = screen.right - self._foot_x
        if dist_left <= dist_right:
            self._snooze_edge = Facing.LEFT
            self._facing = Facing.LEFT
        else:
            self._snooze_edge = Facing.RIGHT
            self._facing = Facing.RIGHT

        floor_y = self._current_floor_y()
        if self._perched_window_id is not None or self._foot_y < (floor_y - 12.0):
            # Jump down toward the snooze exit edge instead of floating in mid-air
            sprite_w, _ = self._ref_sprite_size()
            min_x, max_x = floor_bounds_x(self._geometry, sprite_w)
            hop_target_x = max(
                min_x,
                min(max_x, self._foot_x + self._snooze_edge.value * 140.0),
            )
            self._pending_snooze_exit = True
            self._start_jump_to_floor(target_x=hop_target_x)
            return

        self._perched_window_id = None
        self._pending_snooze_exit = False
        self._set_state(PetState.SNOOZE_EXIT, duration=0.0)

    def wake_now(self) -> None:
        """Cancel snooze immediately and walk Manu back onto the screen."""
        self._snooze_remaining = 0.0
        self._pending_snooze_exit = False
        if self._is_gaming:
            return
        if self._state == PetState.SNOOZING:
            self._begin_snooze_return()
        elif self._state == PetState.SNOOZE_EXIT:
            sprite_w, _ = self._ref_sprite_size()
            screen = self._geometry.screen
            min_x, max_x = floor_bounds_x(self._geometry, sprite_w)
            if min_x <= self._foot_x <= max_x:
                self._foot_y = self._current_floor_y()
                self._set_state(PetState.MEOWING, duration=1.0, restart_clip=True)
            else:
                self._facing = Facing.RIGHT if self._foot_x < min_x else Facing.LEFT
                self._snooze_return_target_x = (
                    min(max_x, screen.x + sprite_w * 1.1)
                    if self._facing == Facing.RIGHT
                    else max(min_x, screen.right - sprite_w * 1.1)
                )
                self._set_state(PetState.SNOOZE_RETURN, duration=0.0)

    # ------------------------------------------------------------------
    # Simulation step & frame emission
    # ------------------------------------------------------------------
    def tick(self, dt: float) -> RenderFrame:
        """Advance simulation by `dt` seconds and return an immutable RenderFrame."""
        dt = max(0.0, float(dt))
        self._sim_time += dt

        if self._state == PetState.GAME_HIDDEN:
            if self._snooze_remaining > 0.0:
                self._snooze_remaining = max(0.0, self._snooze_remaining - dt)
            return self.get_render_frame()

        if self._state == PetState.SNOOZING:
            if self._snooze_remaining > 0.0:
                self._snooze_remaining = max(0.0, self._snooze_remaining - dt)
            if self._snooze_remaining <= 0.0:
                self._begin_snooze_return()
            return self.get_render_frame()

        self._state_elapsed += dt
        self._animator.advance(dt)

        if self._transition_target_clip is not None:
            if self._animator.finished:
                target_clip = self._transition_target_clip
                restart_target = self._transition_restart_target
                self._transition_target_clip = None
                self._transition_restart_target = False
                self._animator.set_clip(target_clip, restart=restart_target, reverse=False)
                self._state_elapsed = 0.0
            else:
                return self.get_render_frame()

        if self._state == PetState.WALKING:
            self._tick_walking(dt)
        elif self._state == PetState.PERCHED_WALK:
            self._tick_perched_walk(dt)
        elif self._state == PetState.JUMPING_UP:
            self._tick_jumping(dt)
        elif self._state == PetState.FALLING:
            self._tick_falling(dt)
        elif self._state == PetState.LANDING:
            self._tick_landing()
        elif self._state == PetState.SNOOZE_EXIT:
            self._tick_snooze_exit(dt)
        elif self._state == PetState.SNOOZE_RETURN:
            self._tick_snooze_return(dt)
        elif self._state == PetState.DRAGGED:
            pass
        elif self._state == PetState.SLEEPING:
            self._glide_to_floor(dt)
            self._tick_sleeping_particles(dt)
            if self._state_elapsed >= self._state_duration:
                # Always wake up smoothly into SITTING_IDLE (reversing transition_sit_to_sleep)
                self._sleep_cooldown_until = self._sim_time + self._config.sleep_cooldown_seconds
                self._set_state(PetState.SITTING_IDLE, duration=self._rng.uniform(2.5, 5.0))
        elif self._state == PetState.PERCHED_IDLE:
            if self._state_elapsed >= self._state_duration:
                self._choose_next_perched_state()
        elif self._state in (PetState.REACT_HAPPY, PetState.REACT_IRRITATED):
            if not self.is_perched:
                self._glide_to_floor(dt)
            if self._state_elapsed >= self._state_duration:
                if self.is_perched:
                    self._set_state(PetState.PERCHED_IDLE, duration=self._rng.uniform(2.0, 4.5))
                else:
                    self._set_state(PetState.SITTING_IDLE, duration=self._rng.uniform(2.0, 4.5))
        elif self._state == PetState.MEOWING:
            if not self.is_perched:
                self._glide_to_floor(dt)
            if self._state_elapsed >= self._state_duration:
                if self.is_perched:
                    self._set_state(PetState.PERCHED_IDLE, duration=self._rng.uniform(2.0, 4.5))
                else:
                    self._set_state(PetState.SITTING_IDLE, duration=self._rng.uniform(2.0, 4.5))
        elif self._state in (PetState.GROOMING, PetState.PLAYFUL_ROLL):
            # Always settle back to SITTING_IDLE before starting sleep/walk/other poses
            self._glide_to_floor(dt)
            if self._state_elapsed >= self._state_duration:
                self._set_state(PetState.SITTING_IDLE, duration=self._rng.uniform(2.0, 4.5))
        else:
            # SITTING_IDLE
            self._glide_to_floor(dt)
            if self._state_elapsed >= self._state_duration:
                self._choose_next_floor_state()

        return self.get_render_frame()

    def get_render_frame(self) -> RenderFrame:
        """Build an immutable RenderFrame representing Manu's current visual state."""
        clip = self._animator.clip
        scale = self._config.sprite_scale
        width = clip.canvas_width * scale
        height = clip.canvas_height * scale
        anchor_x = clip.anchor_x * scale
        anchor_y = clip.anchor_y * scale

        visible = self._state not in (PetState.SNOOZING, PetState.GAME_HIDDEN)
        if self._state == PetState.DRAGGED:
            render_x = self._drag_x - anchor_x
            render_y = self._drag_y - anchor_y
        else:
            render_x = self._foot_x - anchor_x
            render_y = self._foot_y - height

        particles = self._animator.get_particles() if visible else ()
        if self._transition_target_clip is not None:
            target_fps = 60
        elif self._state == PetState.SLEEPING:
            target_fps = 15 if particles else 4
        else:
            target_fps = STATE_TARGET_FPS[self._state]

        return RenderFrame(
            visible=visible,
            clip_name=clip.name,
            frame_index=self._animator.frame_index,
            x=render_x,
            y=render_y,
            width=width,
            height=height,
            facing=self._facing,
            particles=particles,
            target_fps=target_fps,
            state=self._state,
        )

    # ------------------------------------------------------------------
    # State transition & per-state helpers
    # ------------------------------------------------------------------
    def _set_state(
        self,
        new_state: PetState,
        *,
        duration: float = 0.0,
        restart_clip: bool = False,
    ) -> None:
        prev_state = self._state
        self._state = new_state
        self._state_elapsed = 0.0
        self._state_duration = duration
        clip_name = STATE_TO_CLIP[new_state]

        self._transition_target_clip = None
        self._transition_restart_target = False

        # Play optional smooth pose-transition clip (forward or reversed) when available.
        prev_family = _STATE_POSE_FAMILY.get(prev_state)
        next_family = _STATE_POSE_FAMILY.get(new_state)
        if (
            prev_family is not None
            and next_family is not None
            and prev_family != next_family
            and new_state not in (PetState.REACT_IRRITATED,)
        ):
            trans = _POSE_TRANSITIONS.get((prev_family, next_family))
            if trans is not None and self._animator.manifest.has_clip(trans[0]):
                trans_clip, reverse = trans
                self._transition_target_clip = clip_name
                self._transition_restart_target = restart_clip
                self._animator.set_clip(trans_clip, restart=True, reverse=reverse)
                if new_state == PetState.SLEEPING:
                    self._zzz_timer = 0.2
                return

        self._animator.set_clip(clip_name, restart=restart_clip, reverse=False)
        if new_state == PetState.SLEEPING:
            self._zzz_timer = 0.2

    def _update_drag_position(self, x: float, y: float) -> None:
        clip = self._animator.manifest.resolve_clip("dragged")
        scale = self._config.sprite_scale
        width = clip.canvas_width * scale
        height = clip.canvas_height * scale
        anchor_x = clip.anchor_x * scale
        anchor_y = clip.anchor_y * scale

        self._drag_x = x
        self._drag_y = y
        render_x = x - anchor_x
        render_y = y - anchor_y
        self._foot_x = render_x + width * 0.5
        self._foot_y = render_y + height

    def _glide_to_floor(self, dt: float) -> None:
        """Smoothly align foot_y to the current floor (e.g. entering/exiting F11 browser)."""
        if self.is_perched or dt <= 0.0:
            return
        target_y = self._current_floor_y()
        diff = target_y - self._foot_y
        if abs(diff) <= 0.5:
            self._foot_y = target_y
            return
        max_step = _FLOOR_GLIDE_SPEED_PX_S * dt
        if abs(diff) <= max_step:
            self._foot_y = target_y
        else:
            self._foot_y += max_step if diff > 0.0 else -max_step

    def _tick_sleeping_particles(self, dt: float) -> None:
        self._zzz_timer -= dt
        if self._zzz_timer <= 0.0:
            self._zzz_timer = _ZZZ_SPAWN_INTERVAL_S
            sprite_w, sprite_h = self._ref_sprite_size()
            offset_x = sprite_w * 0.22 * self._facing.value
            self._animator.spawn_zzz(
                self._foot_x + offset_x,
                self._foot_y - sprite_h * 0.65,
                rng=self._rng,
            )

    def _tick_walking(self, dt: float) -> None:
        self._glide_to_floor(dt)
        dx = self._walk_target_x - self._foot_x
        step = _WALK_SPEED_PX_S * dt
        if abs(dx) <= step:
            self._foot_x = self._walk_target_x
            self._choose_next_floor_state(exclude_walk=True)
        else:
            direction = 1.0 if dx > 0.0 else -1.0
            self._facing = Facing.RIGHT if direction > 0.0 else Facing.LEFT
            self._foot_x += direction * step

    def _tick_perched_walk(self, dt: float) -> None:
        entry = self._find_visible_window(self._perched_window_id)
        sprite_w, sprite_h = self._ref_sprite_size()
        if entry is None:
            self._enter_falling(vx=0.0, vy=0.0)
            return
        window, front_windows = entry
        if not is_window_perchable(window, sprite_w, sprite_h, self._geometry):
            self._enter_falling(vx=0.0, vy=0.0)
            return

        segments = find_unoccluded_perch_segments(
            window, front_windows, sprite_w, geometry=self._geometry
        )
        seg = self._segment_containing(segments, self._foot_x) if segments else None
        if seg is None:
            self._enter_falling(vx=0.0, vy=0.0, ignore_window_id=window.window_id)
            return
        min_x, max_x = seg
        self._walk_target_x = max(min_x, min(max_x, self._walk_target_x))
        self._foot_y = window.frame.y

        dx = self._walk_target_x - self._foot_x
        step = _PERCH_WALK_SPEED_PX_S * dt
        if abs(dx) <= step:
            self._foot_x = self._walk_target_x
            self._set_state(PetState.PERCHED_IDLE, duration=self._rng.uniform(2.5, 5.5))
        else:
            direction = 1.0 if dx > 0.0 else -1.0
            self._facing = Facing.RIGHT if direction > 0.0 else Facing.LEFT
            self._foot_x = max(min_x, min(max_x, self._foot_x + direction * step))

    def _tick_jumping(self, dt: float) -> None:
        if self._jump is None:
            self._enter_falling(vx=0.0, vy=0.0)
            return

        self._jump_elapsed += dt
        x, y = self._jump.sample(self._jump_elapsed)
        self._foot_x = x
        self._foot_y = y
        self._animator.set_frame_progress(self._jump.progress(self._jump_elapsed))

        if not self._jump.is_complete(self._jump_elapsed):
            return

        target_window_id = self._jump_target_window_id
        self._jump = None
        self._jump_target_window_id = None

        if target_window_id is not None:
            sprite_w, sprite_h = self._ref_sprite_size()
            entry = self._find_visible_window(target_window_id)
            if entry is not None:
                win, front_windows = entry
                if is_window_perchable(win, sprite_w, sprite_h, self._geometry):
                    segments = find_unoccluded_perch_segments(
                        win, front_windows, sprite_w, geometry=self._geometry
                    )
                    seg = self._segment_containing(segments, self._foot_x, tolerance=24.0) if segments else None
                    if seg is not None:
                        min_x, max_x = seg
                        self._foot_x = max(min_x, min(max_x, self._foot_x))
                        self._foot_y = win.frame.y
                        self._perched_window_id = win.window_id
                        self._set_state(PetState.PERCHED_IDLE, duration=self._rng.uniform(2.5, 5.5))
                        return
            # Target window vanished, became unperchable, or got occluded mid-jump
            self._enter_falling(vx=0.0, vy=0.0)
        else:
            self._foot_y = self._current_floor_y()
            self._enter_landing(window_id=None)

    def _enter_falling(
        self,
        *,
        vx: float = 0.0,
        vy: float = 0.0,
        ignore_window_id: str | None = None,
    ) -> None:
        self._perched_window_id = None
        self._jump = None
        self._pending_landing_window_id = None
        self._fall_ignore_window_id = ignore_window_id
        self._vx = vx
        self._vy = vy
        self._set_state(PetState.FALLING, duration=0.0, restart_clip=True)

    def _tick_falling(self, dt: float) -> None:
        sprite_w, sprite_h = self._ref_sprite_size()
        floor_y = self._current_floor_y()

        remaining = dt
        while remaining > 0.0 or dt == 0.0:
            step_dt = min(_FALL_SUBSTEP_S, remaining) if remaining > 0.0 else 0.0
            res = step_fall(
                self._foot_x,
                self._foot_y,
                self._vx,
                self._vy,
                step_dt,
                floor_y,
                self._active_window,
                sprite_w,
                sprite_h,
                self._geometry,
                enable_perching=self._config.enable_perching,
                candidate_windows=self._visible_windows,
                ignore_window_id=self._fall_ignore_window_id,
            )
            self._foot_x = res.x
            self._foot_y = res.y
            self._vx = res.vx
            self._vy = res.vy

            if res.landed is not None:
                self._fall_ignore_window_id = None
                self._enter_landing(window_id=res.landed.window_id)
                return

            if dt == 0.0:
                break
            remaining -= step_dt

    def _enter_landing(self, *, window_id: str | None) -> None:
        self._vx = 0.0
        self._vy = 0.0
        self._pending_landing_window_id = window_id
        self._perched_window_id = window_id
        land_clip = self._animator.manifest.resolve_clip("land")
        land_duration = max(0.32, min(0.50, land_clip.duration or 0.36))
        self._set_state(PetState.LANDING, duration=land_duration, restart_clip=True)

    def _tick_landing(self) -> None:
        if self._state_elapsed < self._state_duration and not self._animator.finished:
            return
        if self._pending_landing_window_id is not None:
            sprite_w, sprite_h = self._ref_sprite_size()
            entry = self._find_visible_window(self._pending_landing_window_id)
            if entry is not None:
                win, front_windows = entry
                if (
                    is_window_perchable(win, sprite_w, sprite_h, self._geometry)
                    and not is_point_occluded(self._foot_x, win.frame.y, front_windows)
                ):
                    self._perched_window_id = win.window_id
                    self._foot_y = win.frame.y
                    self._pending_landing_window_id = None
                    self._set_state(PetState.PERCHED_IDLE, duration=self._rng.uniform(2.5, 5.0))
                    return
            self._pending_landing_window_id = None
            self._enter_falling(vx=0.0, vy=0.0)
            return

        self._perched_window_id = None
        self._foot_y = self._current_floor_y()
        if self._pending_snooze_exit and self._snooze_remaining > 0.0:
            self._pending_snooze_exit = False
            self._facing = self._snooze_edge
            self._set_state(PetState.SNOOZE_EXIT, duration=0.0)
            return
        self._pending_snooze_exit = False
        self._set_state(PetState.SITTING_IDLE, duration=self._rng.uniform(2.0, 4.5))

    def _tick_snooze_exit(self, dt: float) -> None:
        self._glide_to_floor(dt)
        sprite_w, _ = self._ref_sprite_size()
        screen = self._geometry.screen
        direction = self._snooze_edge.value
        self._facing = self._snooze_edge
        self._foot_x += direction * _SNOOZE_WALK_SPEED_PX_S * dt

        off_left = (self._foot_x + sprite_w * 0.5) < screen.x
        off_right = (self._foot_x - sprite_w * 0.5) > screen.right
        if (self._snooze_edge == Facing.LEFT and off_left) or (
            self._snooze_edge == Facing.RIGHT and off_right
        ):
            self._animator.clear_particles()
            self._set_state(PetState.SNOOZING, duration=self._snooze_remaining)

    def _begin_snooze_return(self) -> None:
        if self._is_gaming:
            self._set_state(PetState.GAME_HIDDEN, duration=0.0)
            return
        sprite_w, _ = self._ref_sprite_size()
        screen = self._geometry.screen
        min_x, max_x = floor_bounds_x(self._geometry, sprite_w)
        self._foot_y = self._current_floor_y()
        if self._snooze_edge == Facing.LEFT:
            self._foot_x = screen.x - sprite_w * 0.6
            self._facing = Facing.RIGHT
            self._snooze_return_target_x = min(max_x, screen.x + sprite_w * 1.15)
        else:
            self._foot_x = screen.right + sprite_w * 0.6
            self._facing = Facing.LEFT
            self._snooze_return_target_x = max(min_x, screen.right - sprite_w * 1.15)
        self._set_state(PetState.SNOOZE_RETURN, duration=0.0, restart_clip=True)

    def _tick_snooze_return(self, dt: float) -> None:
        self._glide_to_floor(dt)
        dx = self._snooze_return_target_x - self._foot_x
        step = _SNOOZE_WALK_SPEED_PX_S * dt
        if abs(dx) <= step:
            self._foot_x = self._snooze_return_target_x
            self._set_state(PetState.MEOWING, duration=1.0, restart_clip=True)
        else:
            direction = 1.0 if dx > 0.0 else -1.0
            self._facing = Facing.RIGHT if direction > 0.0 else Facing.LEFT
            self._foot_x += direction * step

    # ------------------------------------------------------------------
    # Autonomous decision policy
    # ------------------------------------------------------------------
    def _can_perch_on_any_window(self) -> bool:
        return bool(self._perchable_visible_windows())

    def _pick_jump_target_window(
        self, *, exclude_window_id: str | None = None
    ) -> tuple[WindowSnapshot, list[tuple[float, float]]] | None:
        candidates = self._perchable_visible_windows(exclude_window_id=exclude_window_id)
        if not candidates:
            return None
        active_id = self._active_window.window_id if self._active_window is not None else None
        weights = [2.0 if (win.window_id == active_id) else 1.0 for win, _ in candidates]
        return self._rng.choices(candidates, weights=weights, k=1)[0]

    def _floor_state_weights(self, *, exclude_walk: bool = False) -> list[tuple[PetState, float]]:
        calm = self.calm_duration
        can_jump = self._can_perch_on_any_window()

        if calm < _ALERT_WINDOW_S:
            weights: dict[PetState, float] = {
                PetState.WALKING: 34.0,
                PetState.SITTING_IDLE: 26.0,
                PetState.GROOMING: 8.0,
                PetState.PLAYFUL_ROLL: 10.0,
                PetState.MEOWING: 10.0,
                PetState.SLEEPING: 4.0,
                PetState.JUMPING_UP: 26.0 if can_jump else 0.0,
            }
        elif calm > _CALM_THRESHOLD_S:
            weights = {
                PetState.WALKING: 12.0,
                PetState.SITTING_IDLE: 18.0,
                PetState.GROOMING: 30.0,
                PetState.PLAYFUL_ROLL: 8.0,
                PetState.MEOWING: 4.0,
                PetState.SLEEPING: 36.0,
                PetState.JUMPING_UP: 8.0 if can_jump else 0.0,
            }
        else:
            weights = {
                PetState.WALKING: 28.0,
                PetState.SITTING_IDLE: 22.0,
                PetState.GROOMING: 16.0,
                PetState.PLAYFUL_ROLL: 12.0,
                PetState.MEOWING: 8.0,
                PetState.SLEEPING: 14.0,
                PetState.JUMPING_UP: 18.0 if can_jump else 0.0,
            }

        if exclude_walk:
            weights[PetState.WALKING] = 0.0
        # Only curl up to sleep or roll playfully from a clean SITTING_IDLE pose
        if self._state != PetState.SITTING_IDLE:
            weights[PetState.SLEEPING] = 0.0
            weights[PetState.PLAYFUL_ROLL] = 0.0
        elif self._sim_time < self._sleep_cooldown_until:
            weights[PetState.SLEEPING] = 0.0
        return [(state, w) for state, w in weights.items() if w > 0.0]

    def _choose_next_floor_state(self, *, exclude_walk: bool = False) -> None:
        weighted = self._floor_state_weights(exclude_walk=exclude_walk)
        states = [s for s, _ in weighted]
        weights = [w for _, w in weighted]
        chosen = self._rng.choices(states, weights=weights, k=1)[0]

        if chosen == PetState.WALKING:
            self._start_floor_walk()
        elif chosen == PetState.JUMPING_UP:
            picked = self._pick_jump_target_window()
            if picked is not None:
                self._start_jump_to_window(picked[0], segments=picked[1])
            else:
                self._set_state(PetState.SITTING_IDLE, duration=self._rng.uniform(2.5, 6.0))
        elif chosen == PetState.SITTING_IDLE:
            self._set_state(PetState.SITTING_IDLE, duration=self._rng.uniform(2.5, 6.0))
        elif chosen == PetState.GROOMING:
            self._set_state(PetState.GROOMING, duration=self._rng.uniform(3.5, 7.0))
        elif chosen == PetState.SLEEPING:
            min_s = self._config.sleep_min_seconds
            max_s = max(min_s, self._config.sleep_max_seconds)
            self._set_state(PetState.SLEEPING, duration=self._rng.uniform(min_s, max_s))
        elif chosen == PetState.PLAYFUL_ROLL:
            self._set_state(PetState.PLAYFUL_ROLL, duration=self._rng.uniform(2.5, 5.0))
        elif chosen == PetState.MEOWING:
            self._set_state(PetState.MEOWING, duration=1.1, restart_clip=True)
        else:
            self._set_state(PetState.SITTING_IDLE, duration=self._rng.uniform(2.5, 5.0))

    def _choose_next_perched_state(self) -> None:
        entry = self._find_visible_window(self._perched_window_id)
        sprite_w, sprite_h = self._ref_sprite_size()
        if entry is None:
            self._enter_falling(vx=0.0, vy=0.0)
            return
        win, front_windows = entry
        if not is_window_perchable(win, sprite_w, sprite_h, self._geometry):
            self._enter_falling(vx=0.0, vy=0.0)
            return

        segments = find_unoccluded_perch_segments(
            win, front_windows, sprite_w, geometry=self._geometry
        )
        seg = self._segment_containing(segments, self._foot_x) if segments else None
        if seg is None:
            self._enter_falling(vx=0.0, vy=0.0, ignore_window_id=win.window_id)
            return

        roll = self._rng.random()
        if roll < 0.55:
            min_x, max_x = seg
            if (max_x - min_x) > 24.0:
                target_x = self._pick_distant_x(self._foot_x, min_x, max_x, min_delta=32.0)
                self._walk_target_x = target_x
                self._facing = Facing.RIGHT if target_x >= self._foot_x else Facing.LEFT
                self._set_state(PetState.PERCHED_WALK, duration=0.0)
                return
        if roll < 0.78:
            self._set_state(PetState.PERCHED_IDLE, duration=self._rng.uniform(2.5, 5.5))
            return

        # Occasionally hop directly to another visible perchable window, else jump to floor
        other = self._pick_jump_target_window(exclude_window_id=win.window_id)
        if other is not None and self._rng.random() < 0.40:
            self._start_jump_to_window(other[0], segments=other[1])
            return

        # Jump smoothly back down to the floor
        self._start_jump_to_floor()

    def _start_floor_walk(self) -> None:
        sprite_w, _ = self._ref_sprite_size()
        min_x, max_x = floor_bounds_x(self._geometry, sprite_w)
        target_x = self._pick_distant_x(self._foot_x, min_x, max_x, min_delta=80.0)
        self._walk_target_x = target_x
        self._facing = Facing.RIGHT if target_x >= self._foot_x else Facing.LEFT
        self._set_state(PetState.WALKING, duration=0.0)

    def _start_jump_to_window(
        self,
        window: WindowSnapshot,
        *,
        segments: Sequence[tuple[float, float]] | None = None,
    ) -> None:
        sprite_w, sprite_h = self._ref_sprite_size()
        if segments:
            seg = max(segments, key=lambda s: s[1] - s[0])
            min_x, max_x = seg
        else:
            min_x, max_x = perch_bounds_x(window, sprite_w, geometry=self._geometry)
        # Prefer a diagonal jump arc rather than launching straight vertically
        target_x = self._pick_distant_x(self._foot_x, min_x, max_x, min_delta=120.0)
        self._facing = Facing.RIGHT if target_x >= self._foot_x else Facing.LEFT
        self._perched_window_id = None
        self._jump = build_jump_trajectory(
            self._foot_x,
            self._foot_y,
            target_x,
            window.frame.y,
            geometry=self._geometry,
            sprite_height=sprite_h,
        )
        self._jump_elapsed = 0.0
        self._jump_target_window_id = window.window_id
        self._set_state(PetState.JUMPING_UP, duration=self._jump.duration, restart_clip=True)

    def _start_jump_to_floor(self, *, target_x: float | None = None) -> None:
        sprite_w, sprite_h = self._ref_sprite_size()
        min_x, max_x = floor_bounds_x(self._geometry, sprite_w)
        if target_x is None:
            offset = self._rng.uniform(-180.0, 180.0)
            if abs(offset) < 80.0:
                offset = 120.0 if offset >= 0.0 else -120.0
            resolved_target_x = max(min_x, min(max_x, self._foot_x + offset))
        else:
            resolved_target_x = max(min_x, min(max_x, target_x))
        self._facing = Facing.RIGHT if resolved_target_x >= self._foot_x else Facing.LEFT
        self._perched_window_id = None
        self._jump = build_jump_trajectory(
            self._foot_x,
            self._foot_y,
            resolved_target_x,
            self._current_floor_y(),
            geometry=self._geometry,
            sprite_height=sprite_h,
        )
        self._jump_elapsed = 0.0
        self._jump_target_window_id = None
        self._set_state(PetState.JUMPING_UP, duration=self._jump.duration, restart_clip=True)

    def _pick_distant_x(
        self,
        current_x: float,
        min_x: float,
        max_x: float,
        *,
        min_delta: float,
    ) -> float:
        if max_x - min_x <= min_delta:
            return self._rng.uniform(min_x, max_x)
        for _ in range(6):
            candidate = self._rng.uniform(min_x, max_x)
            if abs(candidate - current_x) >= min_delta:
                return candidate
        return max_x if (current_x - min_x) < (max_x - current_x) else min_x
