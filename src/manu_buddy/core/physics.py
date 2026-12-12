"""Pure-Python physics, floor solver, window perch checks, jump arcs, and gravity."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import math
from typing import Literal

from manu_buddy.core.models import Rect, ScreenGeometry, WindowSnapshot

PERCH_TOP_CLEARANCE_PX: float = 16.0
PERCH_MIN_WIDTH_FACTOR: float = 2.5
GENTLE_MOVE_MAX_DX: float = 40.0
GENTLE_MOVE_MAX_DY: float = 20.0
DEFAULT_GRAVITY: float = 2000.0
MAX_FALL_SPEED: float = 1640.0
AIR_HORIZONTAL_DRAG: float = 1.2
LANDING_TOP_TOLERANCE_PX: float = 6.0

WindowMoveAction = Literal["ride", "fall"]
SurfaceKind = Literal["window", "floor"]


@dataclass(frozen=True)
class JumpTrajectory:
    """Ballistic parabolic jump arc from (start_x, start_y) to (target_x, target_y)."""

    start_x: float
    start_y: float
    target_x: float
    target_y: float
    apex_y: float
    duration: float

    def progress(self, elapsed: float) -> float:
        if self.duration <= 0.0:
            return 1.0
        return max(0.0, min(1.0, elapsed / self.duration))

    def is_complete(self, elapsed: float) -> bool:
        return elapsed >= self.duration

    def sample(self, elapsed: float) -> tuple[float, float]:
        """Return (x, y) along the exact constant-gravity parabola at `elapsed` seconds."""
        t = self.progress(elapsed)
        x = self.start_x + (self.target_x - self.start_x) * t

        h0 = max(0.0, self.start_y - self.apex_y)
        h1 = max(0.0, self.target_y - self.apex_y)
        s0 = math.sqrt(h0)
        s1 = math.sqrt(h1)
        denom = s0 + s1
        if denom <= 1e-9:
            y = self.start_y + (self.target_y - self.start_y) * t
        else:
            t_apex = s0 / denom
            coeff = denom * denom
            y = self.apex_y + coeff * ((t - t_apex) ** 2)
        return x, y

    def velocity_at(self, elapsed: float) -> tuple[float, float]:
        """Return instantaneous (vx, vy) in px/s along the jump trajectory."""
        if self.duration <= 0.0:
            return 0.0, 0.0
        t = self.progress(elapsed)
        vx = (self.target_x - self.start_x) / self.duration

        h0 = max(0.0, self.start_y - self.apex_y)
        h1 = max(0.0, self.target_y - self.apex_y)
        s0 = math.sqrt(h0)
        s1 = math.sqrt(h1)
        denom = s0 + s1
        if denom <= 1e-9:
            vy = (self.target_y - self.start_y) / self.duration
        else:
            t_apex = s0 / denom
            coeff = denom * denom
            vy = (2.0 * coeff * (t - t_apex)) / self.duration
        return vx, vy


@dataclass(frozen=True)
class LandingSurface:
    """Resolved landing surface beneath a falling pet."""

    y: float
    kind: SurfaceKind
    window_id: str | None = None


@dataclass(frozen=True)
class FallStepResult:
    """Result of advancing gravity physics by one time step."""

    x: float
    y: float
    vx: float
    vy: float
    landed: LandingSurface | None = None


def solve_floor_y(
    geometry: ScreenGeometry,
    active_window: WindowSnapshot | None,
    *,
    allow_fullscreen_drop: bool = True,
) -> float:
    """Compute the logical floor Y coordinate.

    Uses `work_area.bottom` normally (resting atop the panel/taskbar), and drops
    to `screen.bottom` when an allowed window is fullscreen (e.g. F11 browser).
    """
    if (
        allow_fullscreen_drop
        and active_window is not None
        and active_window.is_fullscreen
        and not active_window.is_minimized
    ):
        return geometry.screen.bottom
    return geometry.work_area.bottom


def is_window_perchable(
    window: WindowSnapshot | None,
    sprite_width: float,
    sprite_height: float,
    geometry: ScreenGeometry | None = None,
) -> bool:
    """Check whether Manu can perch on the top edge of `window`."""
    if window is None:
        return False
    if (
        not window.is_normal
        or window.is_minimized
        or window.is_fullscreen
        or window.is_maximized
    ):
        return False

    frame = window.frame
    if frame.width < sprite_width * PERCH_MIN_WIDTH_FACTOR:
        return False
    if frame.height <= 0.0:
        return False

    screen_top = geometry.screen.y if geometry is not None else 0.0
    if (frame.y - screen_top) < sprite_height + PERCH_TOP_CLEARANCE_PX:
        return False

    if geometry is not None:
        if frame.y > geometry.work_area.bottom:
            return False
        visible_left = max(frame.x, geometry.screen.x)
        visible_right = min(frame.right, geometry.screen.right)
        if (visible_right - visible_left) < sprite_width:
            return False

    return True


def perch_bounds_x(
    window: WindowSnapshot,
    sprite_width: float,
    *,
    geometry: ScreenGeometry | None = None,
    edge_margin: float = 8.0,
) -> tuple[float, float]:
    """Return safe (min_foot_x, max_foot_x) range along a perchable window's top edge."""
    half_w = sprite_width * 0.5
    left = window.frame.x + half_w + edge_margin
    right = window.frame.right - half_w - edge_margin
    if geometry is not None:
        left = max(left, geometry.screen.x + half_w)
        right = min(right, geometry.screen.right - half_w)
    if left > right:
        mid = (left + right) * 0.5
        return mid, mid
    return left, right


def floor_bounds_x(geometry: ScreenGeometry, sprite_width: float, edge_margin: float = 8.0) -> tuple[float, float]:
    """Return safe (min_foot_x, max_foot_x) range along the screen floor."""
    half_w = sprite_width * 0.5
    left = geometry.screen.x + half_w + edge_margin
    right = geometry.screen.right - half_w - edge_margin
    if left > right:
        mid = geometry.screen.x + geometry.screen.width * 0.5
        return mid, mid
    return left, right


def classify_window_move(
    previous: WindowSnapshot,
    current: WindowSnapshot | None,
    sprite_width: float,
    sprite_height: float,
    geometry: ScreenGeometry | None = None,
) -> WindowMoveAction:
    """Decide whether a perched pet rides along with a window update or falls."""
    if current is None or current.window_id != previous.window_id:
        return "fall"
    if not is_window_perchable(current, sprite_width, sprite_height, geometry):
        return "fall"

    dx = current.frame.x - previous.frame.x
    dy = current.frame.y - previous.frame.y
    if abs(dx) <= GENTLE_MOVE_MAX_DX and abs(dy) <= GENTLE_MOVE_MAX_DY:
        return "ride"
    return "fall"


def build_jump_trajectory(
    start_x: float,
    start_y: float,
    target_x: float,
    target_y: float,
    *,
    geometry: ScreenGeometry | None = None,
    sprite_height: float = 128.0,
    min_clearance: float = 48.0,
    max_clearance: float = 120.0,
    min_duration: float = 0.47,
    max_duration: float = 0.90,
) -> JumpTrajectory:
    """Create a smooth parabolic jump trajectory between floor and window (either direction)."""
    dx = abs(target_x - start_x)
    dy = abs(target_y - start_y)
    distance = math.hypot(dx, dy)

    clearance = min(max_clearance, max(min_clearance, 42.0 + 0.14 * distance))
    apex_y = min(start_y, target_y) - clearance

    if geometry is not None:
        min_allowed_apex = geometry.screen.y + sprite_height
        apex_y = max(min_allowed_apex, apex_y)

    # Duration scales smoothly with vertical + horizontal distance
    duration = max(min_duration, min(max_duration, 0.38 + distance / 1080.0))
    return JumpTrajectory(
        start_x=start_x,
        start_y=start_y,
        target_x=target_x,
        target_y=target_y,
        apex_y=apex_y,
        duration=duration,
    )


def is_point_occluded(
    x: float,
    y: float,
    front_windows: Sequence[WindowSnapshot],
    *,
    y_tolerance: float = 2.0,
) -> bool:
    """Return True if any non-minimized window in ``front_windows`` covers ``(x, y)``."""
    for front in front_windows:
        if front.is_minimized or front.frame.width <= 0.0 or front.frame.height <= 0.0:
            continue
        if (
            front.frame.x <= x <= front.frame.right
            and (front.frame.y - y_tolerance) <= y <= front.frame.bottom
        ):
            return True
    return False


def find_unoccluded_perch_segments(
    window: WindowSnapshot,
    front_windows: Sequence[WindowSnapshot],
    sprite_width: float,
    *,
    geometry: ScreenGeometry | None = None,
    edge_margin: float = 8.0,
) -> list[tuple[float, float]]:
    """Return visible ``(min_foot_x, max_foot_x)`` segments on ``window``'s top edge."""
    min_x, max_x = perch_bounds_x(window, sprite_width, geometry=geometry, edge_margin=edge_margin)
    if max_x < min_x:
        return []

    segments: list[tuple[float, float]] = [(min_x, max_x)]
    top_y = window.frame.y
    half_foot = sprite_width * 0.25

    for front in front_windows:
        if (
            front.window_id == window.window_id
            or front.is_minimized
            or front.frame.width <= 0.0
            or front.frame.height <= 0.0
        ):
            continue
        if not ((front.frame.y - 4.0) <= top_y <= (front.frame.bottom + 4.0)):
            continue
        cut_lo = front.frame.x - half_foot
        cut_hi = front.frame.right + half_foot
        next_segments: list[tuple[float, float]] = []
        for seg_lo, seg_hi in segments:
            if cut_hi <= seg_lo or cut_lo >= seg_hi:
                next_segments.append((seg_lo, seg_hi))
                continue
            if cut_lo > seg_lo:
                next_segments.append((seg_lo, cut_lo))
            if cut_hi < seg_hi:
                next_segments.append((cut_hi, seg_hi))
        segments = next_segments
        if not segments:
            break

    return segments


def find_landing_surface(
    foot_x: float,
    prev_foot_y: float,
    next_foot_y: float,
    floor_y: float,
    active_window: WindowSnapshot | None,
    sprite_width: float,
    sprite_height: float,
    *,
    geometry: ScreenGeometry | None = None,
    enable_perching: bool = True,
    candidate_windows: Sequence[WindowSnapshot] | None = None,
    ignore_window_id: str | None = None,
) -> LandingSurface | None:
    """Detect whether descending feet hit any visible unoccluded window top edge or the floor."""
    if next_foot_y < prev_foot_y:
        # Moving upward; cannot land on a downward surface yet.
        return None

    if enable_perching:
        if candidate_windows is not None:
            windows: Sequence[WindowSnapshot] = candidate_windows
        elif active_window is not None:
            windows = (active_window,)
        else:
            windows = ()

        best_surface: LandingSurface | None = None
        half_foot = sprite_width * 0.25

        for idx, win in enumerate(windows):
            if ignore_window_id is not None and win.window_id == ignore_window_id:
                continue
            if not is_window_perchable(win, sprite_width, sprite_height, geometry):
                continue

            top_y = win.frame.y
            over_window = (
                (win.frame.x + half_foot) <= foot_x <= (win.frame.right - half_foot)
                or (win.frame.x <= foot_x <= win.frame.right and win.frame.width < sprite_width)
            )
            if not (
                over_window
                and prev_foot_y <= top_y + LANDING_TOP_TOLERANCE_PX
                and next_foot_y >= top_y
            ):
                continue

            if idx > 0 and is_point_occluded(foot_x, top_y, windows[:idx]):
                continue

            if best_surface is None or top_y < best_surface.y:
                best_surface = LandingSurface(y=top_y, kind="window", window_id=win.window_id)

        if best_surface is not None and best_surface.y <= floor_y:
            return best_surface

    if next_foot_y >= floor_y:
        return LandingSurface(y=floor_y, kind="floor", window_id=None)

    return None


def step_fall(
    foot_x: float,
    foot_y: float,
    vx: float,
    vy: float,
    dt: float,
    floor_y: float,
    active_window: WindowSnapshot | None,
    sprite_width: float,
    sprite_height: float,
    geometry: ScreenGeometry,
    *,
    enable_perching: bool = True,
    gravity: float = DEFAULT_GRAVITY,
    max_fall_speed: float = MAX_FALL_SPEED,
    candidate_windows: Sequence[WindowSnapshot] | None = None,
    ignore_window_id: str | None = None,
) -> FallStepResult:
    """Advance gravity falling by `dt` seconds and detect landing surface."""
    dt = max(0.0, dt)
    if dt == 0.0:
        surface = find_landing_surface(
            foot_x,
            foot_y,
            foot_y,
            floor_y,
            active_window,
            sprite_width,
            sprite_height,
            geometry=geometry,
            enable_perching=enable_perching,
            candidate_windows=candidate_windows,
            ignore_window_id=ignore_window_id,
        )
        if surface is not None:
            return FallStepResult(x=foot_x, y=surface.y, vx=0.0, vy=0.0, landed=surface)
        return FallStepResult(x=foot_x, y=foot_y, vx=vx, vy=vy, landed=None)

    next_vy = min(max_fall_speed, vy + gravity * dt)
    next_vx = vx * math.exp(-AIR_HORIZONTAL_DRAG * dt)

    next_x = foot_x + next_vx * dt
    min_x, max_x = floor_bounds_x(geometry, sprite_width, edge_margin=0.0)
    if next_x < min_x:
        next_x = min_x
        next_vx = 0.0
    elif next_x > max_x:
        next_x = max_x
        next_vx = 0.0

    # Trapezoidal integration for smooth vertical motion
    next_y = foot_y + 0.5 * (vy + next_vy) * dt

    surface = find_landing_surface(
        next_x,
        foot_y,
        next_y,
        floor_y,
        active_window,
        sprite_width,
        sprite_height,
        geometry=geometry,
        enable_perching=enable_perching,
        candidate_windows=candidate_windows,
        ignore_window_id=ignore_window_id,
    )
    if surface is not None:
        return FallStepResult(x=next_x, y=surface.y, vx=0.0, vy=0.0, landed=surface)

    return FallStepResult(x=next_x, y=next_y, vx=next_vx, vy=next_vy, landed=None)
