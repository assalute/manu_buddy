"""Autonomous pet state machine, reactivity, click mood, drag-and-drop, snooze, and game hiding."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime
from pathlib import Path
import random

from manu_buddy.core.animation_graph import (
    AnimationGraph,
    STATE_TARGET_FPS as STATE_TARGET_FPS,
    STATE_TO_CLIP as STATE_TO_CLIP,
    resolve_render_filter,
)
from manu_buddy.core.animator import Animator, SpriteManifest, default_manifest, load_manifest
from manu_buddy.core.config import AppConfig
from manu_buddy.core.events import EventKind, PetEvent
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

_WALK_SPEED_PX_S = 125.0
_PERCH_WALK_SPEED_PX_S = 100.0
_RUN_SPEED_PX_S = 780.0
_PERCH_RUN_SPEED_PX_S = 620.0
_SNOOZE_WALK_SPEED_PX_S = 165.0
_FLOOR_GLIDE_SPEED_PX_S = 360.0
_ZZZ_SPAWN_INTERVAL_S = 2.8
_FALL_SUBSTEP_S = 0.02
_ALERT_WINDOW_S = 20.0
_CALM_THRESHOLD_S = 90.0


def _default_local_hour() -> float:
    now = datetime.now()
    return now.hour + now.minute / 60.0


def matches_calm_app(app_class: str, calm_apps: Sequence[str]) -> bool:
    """Return True if ``app_class`` matches any user-configured calm-app token."""
    normalized = app_class.strip().lower()
    if normalized.endswith(".exe"):
        normalized = normalized[:-4]
    if not normalized or not calm_apps:
        return False

    segments = [seg for seg in normalized.split(".") if seg]
    for raw in calm_apps:
        token = raw.strip().lower()
        if token.endswith(".exe"):
            token = token[:-4]
        if not token:
            continue
        if normalized == token:
            return True
        if token in segments:
            return True
        if normalized.startswith(token + "-") or normalized.startswith(token + "_"):
            return True
    return False


class CoreEngine:
    """OS-independent simulation engine driving Manu's behavior and physics."""

    def __init__(
        self,
        geometry: ScreenGeometry,
        manifest: SpriteManifest | str | Path | None = None,
        config: AppConfig | None = None,
        *,
        seed: int | None = None,
        local_hour_provider: Callable[[], float] | None = None,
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
        self._local_hour_provider: Callable[[], float] = local_hour_provider or _default_local_hour
        self._graph = AnimationGraph(resolved_manifest)
        self._animator = Animator(resolved_manifest, initial_clip="idle_sit")
        self._events: list[PetEvent] = []
        self._animator.drain_cues()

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

        # Walking & zoomies state
        self._walk_target_x: float = self._foot_x
        self._zoomies_legs_remaining: int = 0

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
    def manifest(self) -> SpriteManifest:
        return self._animator.manifest

    def drain_events(self) -> tuple[PetEvent, ...]:
        """Return and clear all typed PetEvents emitted since the previous drain."""
        self._flush_animator_cues()
        if not self._events:
            return ()
        events = tuple(self._events)
        self._events.clear()
        return events

    def _emit_event(
        self,
        kind: EventKind,
        name: str,
        **payload: object,
    ) -> None:
        self._events.append(
            PetEvent(
                kind=kind,
                name=name,
                sim_time=self._sim_time,
                state=self._state,
                x=self._foot_x,
                y=self._foot_y,
                payload=tuple(payload.items()),
            )
        )

    def _flush_animator_cues(self) -> None:
        cues = self._animator.drain_cues()
        if not cues:
            return
        clip_name = self._animator.clip_name
        frame_idx = self._animator.frame_index
        for cue in cues:
            self._emit_event(
                EventKind.ANIMATION_CUE,
                cue,
                clip=clip_name,
                frame_index=frame_idx,
            )

    def reload_manifest(self, manifest: SpriteManifest) -> None:
        """Hot-swap the active SpriteManifest without restarting or losing position."""
        old_pack = self._animator.manifest.pack_id
        self._graph.reload_manifest(manifest)
        self._animator.reload_manifest(manifest)
        self._transition_target_clip = None
        self._transition_restart_target = False

        sprite_w, sprite_h = self._ref_sprite_size()
        if self._perched_window_id is not None:
            entry = self._find_visible_window(self._perched_window_id)
            if entry is not None and is_window_perchable(entry[0], sprite_w, sprite_h, self._geometry):
                lo, hi = perch_bounds_x(entry[0], sprite_w, geometry=self._geometry)
                self._foot_x = max(lo, min(hi, self._foot_x))
            else:
                self._enter_falling(vx=0.0, vy=0.0)
        elif self._state not in (
            PetState.SNOOZE_EXIT,
            PetState.SNOOZING,
            PetState.SNOOZE_RETURN,
            PetState.DRAGGED,
        ):
            min_x, max_x = floor_bounds_x(self._geometry, sprite_w)
            self._foot_x = max(min_x, min(max_x, self._foot_x))

        self._emit_event(
            EventKind.PACK_CHANGED,
            manifest.pack_id,
            previous_pack=old_pack,
            display_name=manifest.display_name,
        )

    @property
    def geometry(self) -> ScreenGeometry:
        return self._geometry

    @property
    def calm_duration(self) -> float:
        return max(0.0, self._sim_time - self._last_desktop_activity_t)

    @property
    def is_calm_app_active(self) -> bool:
        if not self._config.floor_only_on_calm_apps or not self._config.calm_apps:
            return False
        win = self._active_window
        if win is None or win.is_minimized:
            return False
        return matches_calm_app(win.app_class, self._config.calm_apps)

    @property
    def can_jump_to_window(self) -> bool:
        if self.is_calm_app_active:
            return False
        return bool(self._perchable_visible_windows(exclude_window_id=self._perched_window_id))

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
    @staticmethod
    def _rects_intersect(a: Rect, b: Rect) -> bool:
        return (
            a.x < b.right
            and a.right > b.x
            and a.y < b.bottom
            and a.bottom > b.y
        )

    def update_screen_geometry(self, geometry: ScreenGeometry) -> None:
        """Update monitor bounds / work area on display resize, DPI change, or monitor switch."""
        old_screen = self._geometry.screen
        self._geometry = geometry
        sprite_w, sprite_h = self._ref_sprite_size()
        min_x, max_x = floor_bounds_x(geometry, sprite_w)
        switched_monitor = not self._rects_intersect(old_screen, geometry.screen)

        if self._state in (
            PetState.SNOOZE_EXIT,
            PetState.SNOOZING,
            PetState.SNOOZE_RETURN,
            PetState.DRAGGED,
        ):
            if switched_monitor and self._state == PetState.SNOOZING:
                self._foot_x = max(min_x, min(max_x, geometry.screen.x + geometry.screen.width * 0.5))
                self._foot_y = self._current_floor_y()
            return

        if switched_monitor:
            # Map Manu proportionally onto the newly selected monitor's floor cleanly
            frac = (
                (self._foot_x - old_screen.x) / old_screen.width
                if old_screen.width > 0.0
                else 0.5
            )
            frac = max(0.05, min(0.95, frac))
            self._foot_x = max(min_x, min(max_x, geometry.screen.x + geometry.screen.width * frac))
            self._foot_y = self._current_floor_y()
            self._perched_window_id = None
            self._jump = None
            self._jump_target_window_id = None
            self._pending_landing_window_id = None
            self._zoomies_legs_remaining = 0
            self._vx = 0.0
            self._vy = 0.0
            if self._state != PetState.GAME_HIDDEN:
                self._set_state(PetState.SITTING_IDLE, duration=self._rng.uniform(2.0, 4.0))
            return

        # Same monitor resized / DPI or taskbar changed
        if self._perched_window_id is not None:
            entry = self._find_visible_window(self._perched_window_id)
            valid_perch = False
            if entry is not None:
                win, front_windows = entry
                if is_window_perchable(win, sprite_w, sprite_h, self._geometry):
                    segments = find_unoccluded_perch_segments(
                        win, front_windows, sprite_w, geometry=self._geometry
                    )
                    seg = self._segment_containing(segments, self._foot_x) if segments else None
                    if seg is not None:
                        self._foot_x = max(seg[0], min(seg[1], self._foot_x))
                        self._foot_y = win.frame.y
                        if self._state in (PetState.PERCHED_WALK, PetState.RUNNING):
                            self._walk_target_x = max(seg[0], min(seg[1], self._walk_target_x))
                        valid_perch = True
            if not valid_perch:
                self._foot_x = max(min_x, min(max_x, self._foot_x))
                self._enter_falling(vx=0.0, vy=0.0)
            return

        self._foot_x = max(min_x, min(max_x, self._foot_x))
        if self._state in (PetState.WALKING, PetState.RUNNING):
            self._walk_target_x = max(min_x, min(max_x, self._walk_target_x))
        if self._state not in (PetState.JUMPING_UP, PetState.FALLING, PetState.GAME_HIDDEN):
            self._foot_y = self._current_floor_y()

    def set_enable_perching(self, enabled: bool) -> None:
        """Toggle window perching at runtime; smoothly hops down if disabled while perched."""
        enabled = bool(enabled)
        if enabled == self._config.enable_perching:
            return
        self._config = replace(self._config, enable_perching=enabled)
        if (
            not enabled
            and self._perched_window_id is not None
            and self._state not in (
                PetState.GAME_HIDDEN,
                PetState.SNOOZING,
                PetState.SNOOZE_EXIT,
                PetState.SNOOZE_RETURN,
                PetState.DRAGGED,
                PetState.FALLING,
                PetState.JUMPING_UP,
            )
        ):
            self._zoomies_legs_remaining = 0
            self._start_jump_to_floor()

    def set_sprite_scale(self, scale: float) -> None:
        """Update sprite scale multiplier at runtime and keep Manu clamped in bounds."""
        clamped = max(0.5, min(2.0, float(scale)))
        if abs(clamped - self._config.sprite_scale) < 1e-4:
            return
        self._config = replace(self._config, sprite_scale=clamped)
        sprite_w, sprite_h = self._ref_sprite_size()
        if self._perched_window_id is not None:
            entry = self._find_visible_window(self._perched_window_id)
            if entry is not None and is_window_perchable(entry[0], sprite_w, sprite_h, self._geometry):
                lo, hi = perch_bounds_x(entry[0], sprite_w, geometry=self._geometry)
                self._foot_x = max(lo, min(hi, self._foot_x))
                return
            self._enter_falling(vx=0.0, vy=0.0)
            return
        if self._state not in (
            PetState.SNOOZE_EXIT,
            PetState.SNOOZING,
            PetState.SNOOZE_RETURN,
            PetState.DRAGGED,
        ):
            min_x, max_x = floor_bounds_x(self._geometry, sprite_w)
            self._foot_x = max(min_x, min(max_x, self._foot_x))

    def reload_config(self, new_config: AppConfig) -> None:
        """Apply a freshly loaded AppConfig without restarting or losing position."""
        old_perching = self._config.enable_perching
        old_scale = self._config.sprite_scale
        self._config = new_config
        if abs(new_config.sprite_scale - old_scale) >= 1e-4:
            self._config = replace(self._config, sprite_scale=old_scale)
            self.set_sprite_scale(new_config.sprite_scale)
        if old_perching and not new_config.enable_perching:
            self._config = replace(self._config, enable_perching=True)
            self.set_enable_perching(False)

    def nap_now(self) -> bool:
        """Send Manu smoothly into a nap on the floor or current window perch."""
        if self._state in (
            PetState.SNOOZING,
            PetState.GAME_HIDDEN,
            PetState.DRAGGED,
            PetState.FALLING,
            PetState.JUMPING_UP,
            PetState.SNOOZE_EXIT,
            PetState.SNOOZE_RETURN,
            PetState.SLEEPING,
        ):
            return False
        self._zoomies_legs_remaining = 0
        min_s = self._config.sleep_min_seconds
        max_s = max(min_s, self._config.sleep_max_seconds)
        self._set_state(PetState.SLEEPING, duration=self._rng.uniform(min_s, max_s))
        return True

    def do_trick(self, trick_id: str) -> bool:
        """Trigger a named animation/action on demand from the UI menu."""
        if self._state in (
            PetState.SNOOZING,
            PetState.GAME_HIDDEN,
            PetState.DRAGGED,
            PetState.FALLING,
            PetState.JUMPING_UP,
            PetState.SNOOZE_EXIT,
            PetState.SNOOZE_RETURN,
        ):
            return False
        key = trick_id.strip().lower()
        self._zoomies_legs_remaining = 0
        self._last_desktop_activity_t = self._sim_time

        if key == "stretch":
            self._start_stretch()
            return True
        if key == "yawn":
            clip = self._animator.manifest.resolve_clip("yawn")
            dur = max(1.1, clip.duration or 1.2)
            self._set_state(PetState.YAWNING, duration=dur, restart_clip=True)
            return True
        if key == "run":
            self._start_zoomies(legs=3)
            return True
        if key == "playful_roll":
            self._start_playful_roll()
            return True
        if key == "meow":
            self._set_state(PetState.MEOWING, duration=1.1, restart_clip=True)
            return True
        if key == "groom":
            self._set_state(PetState.GROOMING, duration=4.5, restart_clip=True)
            return True
        return False

    def jump_to_window_now(self) -> bool:
        """Immediately jump onto the best visible unoccluded perchable window."""
        if self._state in (
            PetState.SNOOZING,
            PetState.GAME_HIDDEN,
            PetState.DRAGGED,
            PetState.FALLING,
            PetState.JUMPING_UP,
            PetState.SNOOZE_EXIT,
            PetState.SNOOZE_RETURN,
        ):
            return False
        if not self._config.enable_perching or self.is_calm_app_active:
            return False
        picked = self._pick_jump_target_window(exclude_window_id=self._perched_window_id)
        if picked is None:
            return False
        self._zoomies_legs_remaining = 0
        self._start_jump_to_window(picked[0], segments=picked[1])
        return True

    def jump_down_now(self) -> bool:
        """Jump smoothly from the current window perch back down to the floor."""
        if self._perched_window_id is None:
            return False
        if self._state in (
            PetState.SNOOZING,
            PetState.GAME_HIDDEN,
            PetState.DRAGGED,
            PetState.FALLING,
            PetState.JUMPING_UP,
            PetState.SNOOZE_EXIT,
            PetState.SNOOZE_RETURN,
        ):
            return False
        self._zoomies_legs_remaining = 0
        self._start_jump_to_floor()
        return True

    def _find_visible_window(
        self, window_id: str | None
    ) -> tuple[WindowSnapshot, tuple[WindowSnapshot, ...]] | None:
        if not window_id:
            return None
        for idx, win in enumerate(self._visible_windows):
            if win.window_id == window_id:
                return win, self._visible_windows[:idx]
        return None

    def _has_fullscreen_on_current_monitor(self) -> bool:
        """Return True if any non-minimized fullscreen window covers Manu's current monitor."""
        screen = self._geometry.screen
        candidates: list[WindowSnapshot] = list(self._visible_windows)
        if self._active_window is not None:
            candidates.append(self._active_window)
        for win in candidates:
            if not win.is_fullscreen or win.is_minimized:
                continue
            if self._rects_intersect(win.frame, screen):
                return True
        return False

    def _perchable_visible_windows(
        self, *, exclude_window_id: str | None = None
    ) -> list[tuple[WindowSnapshot, list[tuple[float, float]]]]:
        if not self._config.enable_perching or self._has_fullscreen_on_current_monitor():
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
            if (
                window is not None
                and not window.is_minimized
                and (window.is_normal or window.is_fullscreen)
                and all(w.window_id != window.window_id for w in new_windows)
            ):
                new_windows.insert(0, window)
            self._visible_windows = tuple(new_windows)
        elif (
            window is not None
            and not window.is_minimized
            and (window.is_normal or window.is_fullscreen)
        ):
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
            occluded = (
                self._has_fullscreen_on_current_monitor()
                or is_point_occluded(next_x, curr_win.frame.y, front_windows)
            )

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
                if self._state in (PetState.PERCHED_WALK, PetState.RUNNING):
                    self._walk_target_x = max(min_x, min(max_x, self._walk_target_x + dx))
                # If the user just focused a configured calm app that Manu is perched on,
                # gently hop down to the floor so Manu stays out of the way.
                if (
                    self.is_calm_app_active
                    and window is not None
                    and window.window_id == self._perched_window_id
                ):
                    self._zoomies_legs_remaining = 0
                    self._start_jump_to_floor()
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
        self._emit_event(EventKind.GAMING_CHANGED, "gaming_started" if gaming else "gaming_ended", is_gaming=gaming)
        if gaming:
            self._perched_window_id = None
            self._jump = None
            self._pending_landing_window_id = None
            self._pending_snooze_exit = False
            self._zoomies_legs_remaining = 0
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
        self._zoomies_legs_remaining = 0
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
            self._emit_event(
                EventKind.INTERACTION,
                "pet_irritated",
                woke_from_sleep=woke_from_sleep,
            )
        else:
            self._set_state(PetState.REACT_HAPPY, duration=1.6, restart_clip=True)
            self._animator.spawn_hearts(head_x, head_y, count=3, rng=self._rng)
            self._emit_event(EventKind.INTERACTION, "pet_happy")

    def on_drag_start(self, x: float, y: float) -> None:
        """Pick Manu up by the scruff."""
        if self._state in (PetState.SNOOZING, PetState.GAME_HIDDEN):
            return
        self._last_desktop_activity_t = self._sim_time
        self._perched_window_id = None
        self._jump = None
        self._pending_landing_window_id = None
        self._pending_snooze_exit = False
        self._zoomies_legs_remaining = 0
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
        self._emit_event(EventKind.SNOOZE_CHANGED, "snooze_started", duration_seconds=duration_s)
        self._jump = None
        self._pending_landing_window_id = None
        self._zoomies_legs_remaining = 0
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
        self._emit_event(EventKind.SNOOZE_CHANGED, "snooze_cancelled")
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
        self._flush_animator_cues()

        if self._transition_target_clip is not None:
            if self._animator.finished:
                target_clip = self._transition_target_clip
                restart_target = self._transition_restart_target
                self._transition_target_clip = None
                self._transition_restart_target = False
                self._animator.set_clip(target_clip, restart=restart_target, reverse=False)
                self._flush_animator_cues()
                self._state_elapsed = 0.0
            else:
                return self.get_render_frame()

        if self._state == PetState.WALKING:
            self._tick_walking(dt)
        elif self._state == PetState.PERCHED_WALK:
            self._tick_perched_walk(dt)
        elif self._state == PetState.RUNNING:
            self._tick_running(dt)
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
                # Always wake up smoothly into SITTING_IDLE / PERCHED_IDLE (reversing transition_sit_to_sleep)
                self._sleep_cooldown_until = self._sim_time + self._config.sleep_cooldown_seconds
                next_idle = PetState.PERCHED_IDLE if self.is_perched else PetState.SITTING_IDLE
                self._set_state(next_idle, duration=self._rng.uniform(2.5, 5.0))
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
        elif self._state in (PetState.MEOWING, PetState.STRETCHING, PetState.YAWNING):
            if not self.is_perched:
                self._glide_to_floor(dt)
            if self._state_elapsed >= self._state_duration:
                if self.is_perched:
                    self._set_state(PetState.PERCHED_IDLE, duration=self._rng.uniform(2.0, 4.5))
                else:
                    self._set_state(PetState.SITTING_IDLE, duration=self._rng.uniform(2.0, 4.5))
        elif self._state in (PetState.GROOMING, PetState.PLAYFUL_ROLL):
            # Always settle back to SITTING_IDLE / PERCHED_IDLE before starting sleep/walk/other poses
            self._glide_to_floor(dt)
            if self._state_elapsed >= self._state_duration:
                next_idle = PetState.PERCHED_IDLE if self.is_perched else PetState.SITTING_IDLE
                self._set_state(next_idle, duration=self._rng.uniform(2.0, 4.5))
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
        raw_anchor_x = (
            (clip.canvas_width - clip.anchor_x)
            if (clip.directional and self._facing == Facing.LEFT)
            else clip.anchor_x
        )
        anchor_x = raw_anchor_x * scale
        anchor_y = clip.anchor_y * scale

        visible = self._state not in (PetState.SNOOZING, PetState.GAME_HIDDEN)
        if self._state == PetState.DRAGGED:
            render_x = self._drag_x - anchor_x
            render_y = self._drag_y - anchor_y
        else:
            render_x = self._foot_x - anchor_x
            render_y = self._foot_y - anchor_y

        particles = self._animator.get_particles() if visible else ()
        target_fps = self._graph.target_fps(
            self._state,
            in_transition=self._transition_target_clip is not None,
            has_particles=bool(particles),
        )
        render_filter = resolve_render_filter(
            self._config.render_filter,
            self._animator.manifest.render_filter,
            scale,
        )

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
            render_filter=render_filter,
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
        clip_name = self._graph.pick_clip_for_state(new_state, self._rng)

        self._transition_target_clip = None
        self._transition_restart_target = False

        if new_state != prev_state:
            self._emit_event(
                EventKind.STATE_CHANGED,
                new_state.name.lower(),
                previous_state=prev_state.name.lower(),
                clip=clip_name,
            )

        # Play optional smooth pose-transition clip (forward or reversed) when available.
        trans = self._graph.resolve_transition(prev_state, new_state)
        if trans is not None:
            trans_clip, reverse = trans
            self._transition_target_clip = clip_name
            self._transition_restart_target = restart_clip
            self._animator.set_clip(trans_clip, restart=True, reverse=reverse)
            self._flush_animator_cues()
            if new_state == PetState.SLEEPING:
                self._zzz_timer = 0.2
            return

        self._animator.set_clip(clip_name, restart=restart_clip, reverse=False)
        self._flush_animator_cues()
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
            # All directional clips (including sleep) face RIGHT in base orientation
            # and LEFT when horizontally mirrored, so Manu's head follows facing.value.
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
                        self._emit_event(EventKind.PERCH_CHANGED, "perched", window_id=win.window_id)
                        if self._zoomies_legs_remaining > 0:
                            if (max_x - min_x) >= 80.0:
                                target_x = self._pick_distant_x(
                                    self._foot_x, min_x, max_x, min_delta=48.0
                                )
                                self._walk_target_x = target_x
                                self._facing = (
                                    Facing.RIGHT if target_x >= self._foot_x else Facing.LEFT
                                )
                                self._set_state(PetState.RUNNING, duration=0.0)
                            else:
                                self._continue_zoomies()
                            return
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
        self._zoomies_legs_remaining = 0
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
                enable_perching=(
                    self._config.enable_perching
                    and not self._has_fullscreen_on_current_monitor()
                ),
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
        impact_vy = self._vy
        self._vx = 0.0
        self._vy = 0.0
        self._pending_landing_window_id = window_id
        self._perched_window_id = window_id
        self._emit_event(
            EventKind.LANDED,
            "window" if window_id is not None else "floor",
            window_id=window_id,
            impact_speed=impact_vy,
        )
        if window_id is not None:
            self._emit_event(EventKind.PERCH_CHANGED, "perched", window_id=window_id)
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
        if self._zoomies_legs_remaining > 0:
            self._continue_zoomies()
            return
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

    def _circadian_multiplier(self, state: PetState) -> float:
        """Return subtle time-of-day weight multiplier (1.0 when circadian rhythm disabled)."""
        if not self._config.enable_circadian_rhythm:
            return 1.0
        hour = float(self._local_hour_provider()) % 24.0
        # Morning (07:00-10:00) & evening (18:00-22:00) energetic windows
        if (7.0 <= hour < 10.0) or (18.0 <= hour < 22.0):
            if state == PetState.RUNNING:
                return 1.35
            if state == PetState.STRETCHING:
                return 1.15
            if state in (
                PetState.WALKING,
                PetState.PERCHED_WALK,
                PetState.JUMPING_UP,
                PetState.PLAYFUL_ROLL,
            ):
                return 1.25
            if state == PetState.YAWNING:
                return 0.7
            if state == PetState.SLEEPING:
                return 0.75
            return 1.0
        # Late night (22:30-06:30) calm / sleepy window
        if hour >= 22.5 or hour < 6.5:
            if state == PetState.SLEEPING:
                return 1.6
            if state == PetState.YAWNING:
                return 1.5
            if state == PetState.GROOMING:
                return 1.2
            if state == PetState.RUNNING:
                return 0.35
            if state in (
                PetState.WALKING,
                PetState.PERCHED_WALK,
                PetState.JUMPING_UP,
                PetState.PLAYFUL_ROLL,
            ):
                return 0.6
            if state == PetState.MEOWING:
                return 0.5
        return 1.0

    def _floor_state_weights(self, *, exclude_walk: bool = False) -> list[tuple[PetState, float]]:
        calm = self.calm_duration
        calm_app = self.is_calm_app_active
        can_jump = self._can_perch_on_any_window() and not calm_app

        if calm < _ALERT_WINDOW_S:
            weights: dict[PetState, float] = {
                PetState.WALKING: 34.0,
                PetState.RUNNING: 14.0,
                PetState.SITTING_IDLE: 26.0,
                PetState.STRETCHING: 8.0,
                PetState.YAWNING: 4.0,
                PetState.GROOMING: 8.0,
                PetState.PLAYFUL_ROLL: 10.0,
                PetState.MEOWING: 10.0,
                PetState.SLEEPING: 4.0,
                PetState.JUMPING_UP: 26.0 if can_jump else 0.0,
            }
        elif calm > _CALM_THRESHOLD_S:
            weights = {
                PetState.WALKING: 12.0,
                PetState.RUNNING: 2.0,
                PetState.SITTING_IDLE: 18.0,
                PetState.STRETCHING: 12.0,
                PetState.YAWNING: 18.0,
                PetState.GROOMING: 30.0,
                PetState.PLAYFUL_ROLL: 8.0,
                PetState.MEOWING: 4.0,
                PetState.SLEEPING: 36.0,
                PetState.JUMPING_UP: 8.0 if can_jump else 0.0,
            }
        else:
            weights = {
                PetState.WALKING: 28.0,
                PetState.RUNNING: 10.0,
                PetState.SITTING_IDLE: 22.0,
                PetState.STRETCHING: 10.0,
                PetState.YAWNING: 8.0,
                PetState.GROOMING: 16.0,
                PetState.PLAYFUL_ROLL: 12.0,
                PetState.MEOWING: 8.0,
                PetState.SLEEPING: 14.0,
                PetState.JUMPING_UP: 18.0 if can_jump else 0.0,
            }

        for st in list(weights.keys()):
            weights[st] *= self._circadian_multiplier(st)

        if calm_app:
            weights[PetState.JUMPING_UP] = 0.0
            weights[PetState.RUNNING] = 0.0
            weights[PetState.MEOWING] = 0.0
            weights[PetState.PLAYFUL_ROLL] *= 0.3
            weights[PetState.WALKING] *= 0.5
            weights[PetState.SITTING_IDLE] *= 1.4
            weights[PetState.YAWNING] *= 1.3
            weights[PetState.GROOMING] *= 1.3
            weights[PetState.SLEEPING] *= 1.4

        if exclude_walk:
            weights[PetState.WALKING] = 0.0
            weights[PetState.RUNNING] = 0.0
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
        elif chosen == PetState.RUNNING:
            self._start_zoomies(legs=self._rng.randint(2, 3))
        elif chosen == PetState.JUMPING_UP:
            picked = self._pick_jump_target_window()
            if picked is not None:
                self._start_jump_to_window(picked[0], segments=picked[1])
            else:
                self._set_state(PetState.SITTING_IDLE, duration=self._rng.uniform(2.5, 6.0))
        elif chosen == PetState.SITTING_IDLE:
            self._set_state(PetState.SITTING_IDLE, duration=self._rng.uniform(2.5, 6.0))
        elif chosen == PetState.STRETCHING:
            self._start_stretch()
        elif chosen == PetState.YAWNING:
            clip = self._animator.manifest.resolve_clip("yawn")
            self._set_state(PetState.YAWNING, duration=max(1.1, clip.duration or 1.2), restart_clip=True)
        elif chosen == PetState.GROOMING:
            self._set_state(PetState.GROOMING, duration=self._rng.uniform(3.5, 7.0))
        elif chosen == PetState.SLEEPING:
            min_s = self._config.sleep_min_seconds
            max_s = max(min_s, self._config.sleep_max_seconds)
            self._set_state(PetState.SLEEPING, duration=self._rng.uniform(min_s, max_s))
        elif chosen == PetState.PLAYFUL_ROLL:
            self._start_playful_roll()
        elif chosen == PetState.MEOWING:
            self._set_state(PetState.MEOWING, duration=1.1, restart_clip=True)
        else:
            self._set_state(PetState.SITTING_IDLE, duration=self._rng.uniform(2.5, 5.0))

    def _perched_choice_weights(
        self,
        *,
        seg_width: float,
        has_other_window: bool,
    ) -> list[tuple[str, float]]:
        calm = self.calm_duration
        calm_app = self.is_calm_app_active
        can_sleep = self._sim_time >= self._sleep_cooldown_until

        if calm > _CALM_THRESHOLD_S:
            raw: dict[str, float] = {
                "walk": 16.0 if seg_width > 24.0 else 0.0,
                "idle": 18.0,
                "stretch": 10.0 if seg_width >= 40.0 else 0.0,
                "yawn": 14.0,
                "groom": 22.0,
                "sleep": 26.0 if can_sleep else 0.0,
                "roll": 8.0 if seg_width >= 40.0 else 0.0,
                "meow": 3.0,
                "zoomies": 2.0 if (has_other_window or seg_width >= 80.0) else 0.0,
                "hop_other": 5.0 if has_other_window else 0.0,
                "jump_floor": 10.0,
            }
        else:
            raw = {
                "walk": 32.0 if seg_width > 24.0 else 0.0,
                "idle": 18.0,
                "stretch": 8.0 if seg_width >= 40.0 else 0.0,
                "yawn": 6.0,
                "groom": 14.0,
                "sleep": 10.0 if can_sleep else 0.0,
                "roll": 10.0 if seg_width >= 40.0 else 0.0,
                "meow": 6.0,
                "zoomies": 8.0 if (has_other_window or seg_width >= 80.0) else 0.0,
                "hop_other": 9.0 if has_other_window else 0.0,
                "jump_floor": 15.0,
            }

        state_map = {
            "walk": PetState.PERCHED_WALK,
            "idle": PetState.PERCHED_IDLE,
            "stretch": PetState.STRETCHING,
            "yawn": PetState.YAWNING,
            "groom": PetState.GROOMING,
            "sleep": PetState.SLEEPING,
            "roll": PetState.PLAYFUL_ROLL,
            "meow": PetState.MEOWING,
            "zoomies": PetState.RUNNING,
            "hop_other": PetState.JUMPING_UP,
            "jump_floor": PetState.JUMPING_UP,
        }
        for key, st in state_map.items():
            raw[key] *= self._circadian_multiplier(st)

        if calm_app:
            raw["meow"] = 0.0
            raw["zoomies"] = 0.0
            raw["hop_other"] = 0.0
            raw["roll"] *= 0.3

        return [(k, w) for k, w in raw.items() if w > 0.0]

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

        min_x, max_x = seg
        seg_width = max_x - min_x
        other = self._pick_jump_target_window(exclude_window_id=win.window_id)
        weighted = self._perched_choice_weights(
            seg_width=seg_width,
            has_other_window=other is not None,
        )
        choices = [k for k, _ in weighted]
        weights = [w for _, w in weighted]
        chosen = self._rng.choices(choices, weights=weights, k=1)[0]

        if chosen == "walk":
            target_x = self._pick_distant_x(
                self._foot_x, min_x, max_x, min_delta=32.0, prefer_facing=self._facing
            )
            self._walk_target_x = target_x
            self._facing = Facing.RIGHT if target_x >= self._foot_x else Facing.LEFT
            self._set_state(PetState.PERCHED_WALK, duration=0.0)
        elif chosen == "stretch":
            self._start_stretch()
        elif chosen == "yawn":
            clip = self._animator.manifest.resolve_clip("yawn")
            self._set_state(PetState.YAWNING, duration=max(1.1, clip.duration or 1.2), restart_clip=True)
        elif chosen == "groom":
            self._set_state(PetState.GROOMING, duration=self._rng.uniform(3.5, 6.5))
        elif chosen == "sleep":
            min_s = self._config.sleep_min_seconds
            max_s = max(min_s, self._config.sleep_max_seconds)
            self._set_state(PetState.SLEEPING, duration=self._rng.uniform(min_s, max_s))
        elif chosen == "roll":
            self._start_playful_roll()
        elif chosen == "meow":
            self._set_state(PetState.MEOWING, duration=1.1, restart_clip=True)
        elif chosen == "zoomies":
            self._start_zoomies(legs=self._rng.randint(2, 3))
        elif chosen == "hop_other" and other is not None:
            self._start_jump_to_window(other[0], segments=other[1])
        elif chosen == "jump_floor":
            self._start_jump_to_floor()
        else:
            self._set_state(PetState.PERCHED_IDLE, duration=self._rng.uniform(2.5, 5.5))

    def _start_floor_walk(self) -> None:
        sprite_w, _ = self._ref_sprite_size()
        min_x, max_x = floor_bounds_x(self._geometry, sprite_w)
        target_x = self._pick_distant_x(
            self._foot_x, min_x, max_x, min_delta=80.0, prefer_facing=self._facing
        )
        self._walk_target_x = target_x
        self._facing = Facing.RIGHT if target_x >= self._foot_x else Facing.LEFT
        self._set_state(PetState.WALKING, duration=0.0)

    def _start_stretch(self) -> None:
        clip = self._animator.manifest.resolve_clip("stretch")
        dur = max(1.1, clip.duration or 3.0)
        self._set_state(PetState.STRETCHING, duration=dur, restart_clip=True)

    def _start_playful_roll(self) -> None:
        clip = self._animator.manifest.resolve_clip("playful_roll")
        dur = max(1.1, clip.duration or 2.5)
        self._set_state(PetState.PLAYFUL_ROLL, duration=dur, restart_clip=True)

    def _start_floor_run(self) -> None:
        sprite_w, _ = self._ref_sprite_size()
        min_x, max_x = floor_bounds_x(self._geometry, sprite_w)
        span = max_x - min_x
        min_delta = min(700.0, span * 0.55) if span > 220.0 else max(80.0, span * 0.5)
        target_x = self._pick_distant_x(
            self._foot_x, min_x, max_x, min_delta=min_delta, prefer_facing=self._facing
        )
        self._walk_target_x = target_x
        self._facing = Facing.RIGHT if target_x >= self._foot_x else Facing.LEFT
        self._set_state(PetState.RUNNING, duration=0.0)

    def _start_zoomies(self, *, legs: int = 3) -> None:
        """Start a multi-leg zoomies burst: sprints + window-to-window hops when windows exist."""
        self._zoomies_legs_remaining = max(1, int(legs))
        can_window_hop = self._config.enable_perching and not self.is_calm_app_active

        if self._perched_window_id is not None:
            entry = self._find_visible_window(self._perched_window_id)
            sprite_w, sprite_h = self._ref_sprite_size()
            if entry is None or not is_window_perchable(entry[0], sprite_w, sprite_h, self._geometry):
                self._enter_falling(vx=0.0, vy=0.0)
                return
            win, front_windows = entry
            segments = find_unoccluded_perch_segments(
                win, front_windows, sprite_w, geometry=self._geometry
            )
            seg = self._segment_containing(segments, self._foot_x) if segments else None
            if seg is None:
                self._enter_falling(vx=0.0, vy=0.0, ignore_window_id=win.window_id)
                return

            min_x, max_x = seg
            seg_width = max_x - min_x
            other = (
                self._pick_jump_target_window(exclude_window_id=win.window_id)
                if can_window_hop
                else None
            )
            if other is not None:
                if seg_width >= 80.0:
                    target_x = self._pick_distant_x(
                        self._foot_x, min_x, max_x, min_delta=48.0, prefer_facing=self._facing
                    )
                    self._walk_target_x = target_x
                    self._facing = Facing.RIGHT if target_x >= self._foot_x else Facing.LEFT
                    self._set_state(PetState.RUNNING, duration=0.0)
                else:
                    self._start_jump_to_window(other[0], segments=other[1])
            else:
                self._start_jump_to_floor()
            return

        self._start_floor_run()

    def _continue_zoomies(self) -> None:
        """Advance to the next zoomies leg (window-to-window hop, floor->window jump, or sprint)."""
        self._zoomies_legs_remaining = max(0, self._zoomies_legs_remaining - 1)
        if self._zoomies_legs_remaining <= 0:
            if self._perched_window_id is not None:
                self._set_state(PetState.PERCHED_IDLE, duration=self._rng.uniform(2.0, 4.5))
            else:
                self._choose_next_floor_state(exclude_walk=True)
            return

        can_window_hop = self._config.enable_perching and not self.is_calm_app_active
        if self._perched_window_id is not None:
            other = (
                self._pick_jump_target_window(exclude_window_id=self._perched_window_id)
                if can_window_hop
                else None
            )
            if other is not None:
                self._start_jump_to_window(other[0], segments=other[1])
            else:
                self._start_jump_to_floor()
            return

        target = self._pick_jump_target_window() if can_window_hop else None
        if target is not None:
            self._start_jump_to_window(target[0], segments=target[1])
        else:
            self._start_floor_run()

    def _tick_running(self, dt: float) -> None:
        if self._perched_window_id is not None:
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
            step = _PERCH_RUN_SPEED_PX_S * dt
            if abs(dx) <= step:
                self._foot_x = self._walk_target_x
                self._continue_zoomies()
            else:
                direction = 1.0 if dx > 0.0 else -1.0
                self._facing = Facing.RIGHT if direction > 0.0 else Facing.LEFT
                self._foot_x = max(min_x, min(max_x, self._foot_x + direction * step))
            return

        self._glide_to_floor(dt)
        dx = self._walk_target_x - self._foot_x
        step = _RUN_SPEED_PX_S * dt
        if abs(dx) <= step:
            self._foot_x = self._walk_target_x
            self._continue_zoomies()
        else:
            direction = 1.0 if dx > 0.0 else -1.0
            self._facing = Facing.RIGHT if direction > 0.0 else Facing.LEFT
            self._foot_x += direction * step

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
        prefer_facing: Facing | None = None,
    ) -> float:
        if max_x - min_x <= min_delta:
            return self._rng.uniform(min_x, max_x)
        # Prefer continuing in Manu's current orientation (~70%) when room permits
        # so chained animations flow naturally without needless mid-screen turnarounds.
        if prefer_facing is not None and self._rng.random() < 0.7:
            if prefer_facing == Facing.RIGHT and (max_x - current_x) >= min_delta:
                return self._rng.uniform(current_x + min_delta, max_x)
            if prefer_facing == Facing.LEFT and (current_x - min_x) >= min_delta:
                return self._rng.uniform(min_x, current_x - min_delta)
        for _ in range(6):
            candidate = self._rng.uniform(min_x, max_x)
            if abs(candidate - current_x) >= min_delta:
                return candidate
        return max_x if (current_x - min_x) < (max_x - current_x) else min_x
