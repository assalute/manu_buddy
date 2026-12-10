"""Sprite manifest loader, frame clock, graceful clip fallbacks, and particle simulation."""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import math
from pathlib import Path
import random
from typing import Any

from manu_buddy.core.models import Particle, ParticleKind

_LOGGER = logging.getLogger(__name__)

DEFAULT_FALLBACKS: dict[str, str] = {
    "jump": "walk",
    "meow": "idle_sit",
    "react_happy": "playful_roll",
    "react_irritated": "idle_sit",
    "dragged": "playful_roll",
    "fall": "walk",
    "land": "idle_sit",
    "groom": "idle_sit",
    "sleep": "idle_sit",
    "playful_roll": "idle_sit",
    "walk": "idle_sit",
}


@dataclass(frozen=True)
class ClipSpec:
    name: str
    frames: tuple[str, ...]
    fps: float
    loop: bool
    directional: bool
    canvas_width: int
    canvas_height: int
    anchor_x: float
    anchor_y: float

    @property
    def frame_count(self) -> int:
        return len(self.frames)

    @property
    def duration(self) -> float:
        if self.fps <= 0.0 or not self.frames:
            return 0.0
        return len(self.frames) / self.fps


@dataclass(frozen=True)
class SpriteManifest:
    version: int
    base_height_px: int
    clips: dict[str, ClipSpec]
    fallbacks: dict[str, str]

    def has_clip(self, clip_name: str) -> bool:
        """Return True only when `clip_name` exists directly in `clips` (no fallback)."""
        spec = self.clips.get(clip_name)
        return spec is not None and spec.frame_count > 0

    def resolve_clip(self, clip_name: str) -> ClipSpec:
        """Resolve `clip_name` to a valid ClipSpec using manifest + default fallbacks."""
        visited: set[str] = set()
        current = clip_name
        while current and current not in visited:
            visited.add(current)
            spec = self.clips.get(current)
            if spec is not None and spec.frame_count > 0:
                return spec
            nxt = self.fallbacks.get(current)
            if nxt is None:
                nxt = DEFAULT_FALLBACKS.get(current)
            if nxt is None:
                break
            current = nxt

        for candidate in ("idle_sit", "walk"):
            spec = self.clips.get(candidate)
            if spec is not None and spec.frame_count > 0:
                return spec

        for spec in self.clips.values():
            if spec.frame_count > 0:
                return spec

        # Ultimate safety net if manifest had zero valid clips
        return default_manifest().clips["idle_sit"]


def _make_default_clip(
    name: str,
    frame_count: int,
    fps: float,
    loop: bool,
    directional: bool,
    canvas_width: int = 160,
    canvas_height: int = 128,
    anchor_x: float | None = None,
    anchor_y: float | None = None,
) -> ClipSpec:
    frames = tuple(f"{name}/frame_{i:02d}.png" for i in range(1, frame_count + 1))
    return ClipSpec(
        name=name,
        frames=frames,
        fps=fps,
        loop=loop,
        directional=directional,
        canvas_width=canvas_width,
        canvas_height=canvas_height,
        anchor_x=canvas_width * 0.5 if anchor_x is None else anchor_x,
        anchor_y=float(canvas_height) if anchor_y is None else anchor_y,
    )


def default_manifest() -> SpriteManifest:
    """Return a built-in manifest covering all 12 canonical clips."""
    clips = {
        "walk": _make_default_clip("walk", 6, 8.0, True, True, 160, 128),
        "idle_sit": _make_default_clip("idle_sit", 6, 5.0, True, False, 140, 128),
        "groom": _make_default_clip("groom", 6, 6.0, True, False, 140, 128),
        "sleep": _make_default_clip("sleep", 6, 3.0, True, False, 160, 128),
        "playful_roll": _make_default_clip("playful_roll", 6, 6.0, True, False, 160, 128),
        "jump": _make_default_clip("jump", 6, 10.0, False, True, 160, 128),
        "meow": _make_default_clip("meow", 6, 7.0, False, False, 140, 128),
        "react_happy": _make_default_clip("react_happy", 6, 7.0, True, False, 140, 128),
        "react_irritated": _make_default_clip("react_irritated", 6, 7.0, True, False, 140, 128),
        "dragged": _make_default_clip(
            "dragged", 6, 8.0, True, False, 104, 200, anchor_x=52.0, anchor_y=44.0
        ),
        "fall": _make_default_clip(
            "fall", 2, 8.0, True, True, 140, 128, anchor_x=70.0, anchor_y=64.0
        ),
        "land": _make_default_clip("land", 4, 10.0, False, True, 150, 128),
    }
    fallbacks = {
        "jump": "walk",
        "meow": "idle_sit",
        "react_happy": "playful_roll",
        "react_irritated": "idle_sit",
        "dragged": "playful_roll",
        "fall": "walk",
        "land": "idle_sit",
    }
    return SpriteManifest(version=1, base_height_px=128, clips=clips, fallbacks=fallbacks)


def parse_manifest_dict(data: dict[str, Any]) -> SpriteManifest:
    """Parse a raw JSON dict matching docs/ARCHITECTURE.md Section 3."""
    version = int(data.get("version", 1))
    base_height_px = int(data.get("base_height_px", 128))
    raw_clips = data.get("clips")
    clips: dict[str, ClipSpec] = {}

    if isinstance(raw_clips, dict):
        for name, entry in raw_clips.items():
            if not isinstance(name, str) or not isinstance(entry, dict):
                continue
            raw_frames = entry.get("frames")
            if not isinstance(raw_frames, list):
                continue
            frames = tuple(str(f) for f in raw_frames if isinstance(f, str) and f)
            if not frames:
                continue
            canvas_width = max(1, int(entry.get("canvas_width", base_height_px)))
            canvas_height = max(1, int(entry.get("canvas_height", base_height_px)))
            fps = float(entry.get("fps", 6.0))
            if fps <= 0.0:
                fps = 6.0
            clips[name] = ClipSpec(
                name=name,
                frames=frames,
                fps=fps,
                loop=bool(entry.get("loop", True)),
                directional=bool(entry.get("directional", False)),
                canvas_width=canvas_width,
                canvas_height=canvas_height,
                anchor_x=float(entry.get("anchor_x", canvas_width * 0.5)),
                anchor_y=float(entry.get("anchor_y", float(canvas_height))),
            )

    raw_fallbacks = data.get("fallbacks")
    fallbacks: dict[str, str] = {}
    if isinstance(raw_fallbacks, dict):
        for k, v in raw_fallbacks.items():
            if isinstance(k, str) and isinstance(v, str):
                fallbacks[k] = v

    if not clips:
        _LOGGER.warning("Sprite manifest contained no valid clips; falling back to default manifest.")
        return default_manifest()

    return SpriteManifest(
        version=version,
        base_height_px=base_height_px,
        clips=clips,
        fallbacks=fallbacks,
    )


def load_manifest(path: str | Path) -> SpriteManifest:
    """Load assets/sprites/manifest.json with graceful fallback if missing or malformed."""
    manifest_path = Path(path)
    if not manifest_path.is_file():
        _LOGGER.warning("Sprite manifest %s not found; using built-in default manifest.", manifest_path)
        return default_manifest()

    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        _LOGGER.warning("Failed to parse sprite manifest %s (%s); using default.", manifest_path, exc)
        return default_manifest()

    if not isinstance(raw, dict):
        return default_manifest()
    return parse_manifest_dict(raw)


@dataclass
class _ActiveParticle:
    kind: ParticleKind
    x: float
    y: float
    vx: float
    vy: float
    age: float
    lifetime: float
    scale_start: float
    scale_end: float
    sway_amp: float = 0.0
    sway_freq: float = 0.0
    sway_phase: float = 0.0
    origin_x: float = 0.0

    def to_particle(self) -> Particle:
        t = max(0.0, min(1.0, self.age / self.lifetime)) if self.lifetime > 0.0 else 1.0
        # Quick fade-in over first 12%, smooth fade-out over remainder
        if t < 0.12:
            alpha = t / 0.12
        else:
            alpha = 1.0 - ((t - 0.12) / 0.88)
        alpha = max(0.0, min(1.0, alpha))
        scale = self.scale_start + (self.scale_end - self.scale_start) * t
        scale = max(0.5, min(1.5, scale))
        return Particle(
            kind=self.kind,
            x=self.x,
            y=self.y,
            alpha=alpha,
            scale=scale,
        )


class Animator:
    """Advances sprite clip frames and simulates lightweight programmatic particles."""

    def __init__(self, manifest: SpriteManifest, *, initial_clip: str = "idle_sit") -> None:
        self._manifest = manifest
        self._requested_clip = initial_clip
        self._clip = manifest.resolve_clip(initial_clip)
        self._frame_index = 0
        self._frame_elapsed = 0.0
        self._reverse = False
        self._finished = False
        self._particles: list[_ActiveParticle] = []

    @property
    def manifest(self) -> SpriteManifest:
        return self._manifest

    @property
    def clip(self) -> ClipSpec:
        return self._clip

    @property
    def clip_name(self) -> str:
        return self._clip.name

    @property
    def frame_index(self) -> int:
        return self._frame_index

    @property
    def finished(self) -> bool:
        return self._finished

    def set_clip(
        self,
        clip_name: str,
        *,
        restart: bool = False,
        reverse: bool = False,
    ) -> ClipSpec:
        """Select a clip by name (applying fallback resolution if missing)."""
        resolved = self._manifest.resolve_clip(clip_name)
        changed = (
            (resolved.name != self._clip.name)
            or (clip_name != self._requested_clip)
            or (reverse != self._reverse)
        )
        self._requested_clip = clip_name
        if changed or restart:
            self._clip = resolved
            self._reverse = bool(reverse)
            self._frame_index = (resolved.frame_count - 1) if self._reverse else 0
            self._frame_elapsed = 0.0
            self._finished = False
        return self._clip

    def set_frame_progress(self, progress: float) -> int:
        """Map normalized progress [0.0, 1.0] directly to the current clip's frame index."""
        count = self._clip.frame_count
        if count <= 1:
            self._frame_index = 0
            return 0
        t = max(0.0, min(1.0, float(progress)))
        idx = min(count - 1, int(t * count))
        if self._reverse:
            idx = (count - 1) - idx
        self._frame_index = idx
        self._frame_elapsed = 0.0
        return self._frame_index

    def advance(self, dt: float) -> tuple[str, int]:
        """Advance current clip frame clock and active particles by `dt` seconds."""
        dt = max(0.0, dt)
        self._step_clip(dt)
        self._step_particles(dt)
        return self._clip.name, self._frame_index

    def _step_clip(self, dt: float) -> None:
        count = self._clip.frame_count
        if count <= 1 or self._clip.fps <= 0.0 or dt == 0.0:
            if count <= 1 and not self._clip.loop:
                self._finished = True
            return

        frame_duration = 1.0 / self._clip.fps
        self._frame_elapsed += dt
        steps = int(self._frame_elapsed / frame_duration)
        if steps <= 0:
            return
        self._frame_elapsed -= steps * frame_duration

        if self._reverse:
            if self._clip.loop:
                self._frame_index = (self._frame_index - steps) % count
            else:
                next_idx = self._frame_index - steps
                if next_idx <= 0:
                    self._frame_index = 0
                    self._finished = True
                else:
                    self._frame_index = next_idx
        elif self._clip.loop:
            self._frame_index = (self._frame_index + steps) % count
        else:
            next_idx = self._frame_index + steps
            if next_idx >= count - 1:
                self._frame_index = count - 1
                self._finished = True
            else:
                self._frame_index = next_idx

    def _step_particles(self, dt: float) -> None:
        if not self._particles or dt == 0.0:
            return
        alive: list[_ActiveParticle] = []
        for p in self._particles:
            p.age += dt
            if p.age >= p.lifetime:
                continue
            p.origin_x += p.vx * dt
            p.y += p.vy * dt
            if p.sway_amp > 0.0:
                p.x = p.origin_x + math.sin(p.age * p.sway_freq + p.sway_phase) * p.sway_amp
            else:
                p.x = p.origin_x
            alive.append(p)
        self._particles = alive

    def spawn_zzz(self, x: float, y: float, *, rng: random.Random | None = None) -> None:
        """Spawn a floating ZZZ particle while Manu is sleeping."""
        jitter = rng.uniform(-6.0, 6.0) if rng is not None else 0.0
        phase = rng.uniform(0.0, math.tau) if rng is not None else 0.0
        start_x = x + jitter
        self._particles.append(
            _ActiveParticle(
                kind=ParticleKind.ZZZ,
                x=start_x,
                y=y,
                vx=8.0,
                vy=-26.0,
                age=0.0,
                lifetime=2.2,
                scale_start=0.6,
                scale_end=1.2,
                sway_amp=6.0,
                sway_freq=2.8,
                sway_phase=phase,
                origin_x=start_x,
            )
        )

    def spawn_hearts(
        self,
        x: float,
        y: float,
        *,
        count: int = 3,
        rng: random.Random | None = None,
    ) -> None:
        """Spawn buoyant HEART particles on happy clicks."""
        for i in range(max(1, count)):
            spread = (i - (count - 1) * 0.5) * 18.0
            vx = (rng.uniform(-16.0, 16.0) if rng is not None else spread * 0.4)
            vy = rng.uniform(-58.0, -40.0) if rng is not None else -48.0
            lifetime = rng.uniform(1.05, 1.45) if rng is not None else 1.25
            start_x = x + spread
            start_y = y - i * 4.0
            self._particles.append(
                _ActiveParticle(
                    kind=ParticleKind.HEART,
                    x=start_x,
                    y=start_y,
                    vx=vx,
                    vy=vy,
                    age=0.0,
                    lifetime=lifetime,
                    scale_start=0.75,
                    scale_end=1.15,
                    sway_amp=3.5,
                    sway_freq=4.5,
                    sway_phase=float(i),
                    origin_x=start_x,
                )
            )

    def spawn_anger(
        self,
        x: float,
        y: float,
        *,
        count: int = 2,
        rng: random.Random | None = None,
    ) -> None:
        """Spawn brief ANGER particles when irritated or woken from sleep."""
        for i in range(max(1, count)):
            offset_x = (i - (count - 1) * 0.5) * 20.0
            vx = rng.uniform(-12.0, 12.0) if rng is not None else offset_x * 0.3
            vy = rng.uniform(-28.0, -16.0) if rng is not None else -22.0
            start_x = x + offset_x
            self._particles.append(
                _ActiveParticle(
                    kind=ParticleKind.ANGER,
                    x=start_x,
                    y=y - i * 5.0,
                    vx=vx,
                    vy=vy,
                    age=0.0,
                    lifetime=0.95,
                    scale_start=0.85,
                    scale_end=1.25,
                    origin_x=start_x,
                )
            )

    def clear_particles(self) -> None:
        self._particles.clear()

    def get_particles(self) -> tuple[Particle, ...]:
        return tuple(p.to_particle() for p in self._particles)
