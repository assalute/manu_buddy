"""Sprite manifest v1/v2 loader, pack discovery, frame clock, cues, and particles."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
import json
import logging
import math
import os
from pathlib import Path
import random
import sys
from typing import Any

from manu_buddy.core.models import Particle, ParticleKind

_LOGGER = logging.getLogger(__name__)

VALID_MANIFEST_FILTERS: frozenset[str] = frozenset({"nearest", "smooth"})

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
    "stretch": "idle_sit",
    "yawn": "idle_sit",
    "run": "walk",
    "walk": "idle_sit",
}


@dataclass(frozen=True)
class ClipVariant:
    """Weighted clip alternative for a canonical clip name (Manifest v2)."""

    clip: str
    weight: float = 1.0


@dataclass(frozen=True)
class SpritePackInfo:
    """Discovered sprite pack metadata."""

    pack_id: str
    display_name: str
    manifest_path: Path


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
    frame_durations: tuple[float, ...] | None = None
    cues: tuple[tuple[int, tuple[str, ...]], ...] = ()
    tags: tuple[str, ...] = ()

    @property
    def frame_count(self) -> int:
        return len(self.frames)

    def duration_for_frame(self, index: int) -> float:
        if self.frame_durations is not None and 0 <= index < len(self.frame_durations):
            return self.frame_durations[index]
        if self.fps <= 0.0:
            return 0.0
        return 1.0 / self.fps

    def cues_for_frame(self, index: int) -> tuple[str, ...]:
        for frame_idx, cue_names in self.cues:
            if frame_idx == index:
                return cue_names
        return ()

    @property
    def duration(self) -> float:
        if not self.frames:
            return 0.0
        if self.frame_durations is not None:
            return sum(self.frame_durations)
        if self.fps <= 0.0:
            return 0.0
        return len(self.frames) / self.fps


@dataclass(frozen=True)
class SpriteManifest:
    version: int
    base_height_px: int
    clips: dict[str, ClipSpec]
    fallbacks: dict[str, str]
    pack_id: str = "default"
    display_name: str = "Manu (Default)"
    render_filter: str = "nearest"
    variants: dict[str, tuple[ClipVariant, ...]] = field(default_factory=dict)
    pose_transitions: dict[tuple[str, str], tuple[str, bool]] = field(default_factory=dict)
    base_dir: Path | None = None

    def has_clip(self, clip_name: str) -> bool:
        """Return True only when ``clip_name`` exists directly in ``clips`` (no fallback)."""
        spec = self.clips.get(clip_name)
        return spec is not None and spec.frame_count > 0

    def resolve_clip(self, clip_name: str) -> ClipSpec:
        """Resolve ``clip_name`` to a valid ClipSpec using manifest + default fallbacks."""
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
    cues: tuple[tuple[int, tuple[str, ...]], ...] = (),
    frame_durations: tuple[float, ...] | None = None,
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
        cues=cues,
        frame_durations=frame_durations,
    )


def default_manifest() -> SpriteManifest:
    """Return a built-in manifest covering all 12 canonical clips."""
    clips = {
        "walk": _make_default_clip("walk", 12, 12.0, True, True, 160, 128),
        "idle_sit": _make_default_clip("idle_sit", 6, 5.0, True, False, 140, 128),
        "groom": _make_default_clip("groom", 13, 7.0, True, False, 140, 128),
        "sleep": _make_default_clip("sleep", 6, 3.0, True, False, 160, 128),
        "playful_roll": _make_default_clip(
            "playful_roll", 15, 6.0, False, True, 196, 112, anchor_x=101.0, anchor_y=104.0
        ),
        "jump": _make_default_clip("jump", 6, 10.0, False, True, 160, 128),
        "meow": _make_default_clip("meow", 6, 7.0, False, False, 140, 128, cues=((1, ("meow",)),)),
        "stretch": _make_default_clip(
            "stretch",
            12,
            10.0,
            False,
            False,
            174,
            156,
            frame_durations=(
                0.12, 0.12, 0.13, 0.15,
                0.40, 0.65, 0.60,
                0.16, 0.26, 0.15, 0.14, 0.14,
            ),
        ),
        "yawn": _make_default_clip("yawn", 12, 10.0, False, False, 140, 128),
        "run": _make_default_clip("run", 12, 18.0, True, True, 172, 126, anchor_x=91.0, anchor_y=126.0),
        "react_happy": _make_default_clip("react_happy", 6, 7.0, True, False, 140, 128),
        "react_irritated": _make_default_clip("react_irritated", 6, 7.0, True, False, 140, 128),
        "dragged": _make_default_clip(
            "dragged", 6, 8.0, True, False, 104, 200, anchor_x=52.0, anchor_y=44.0
        ),
        "fall": _make_default_clip(
            "fall", 2, 8.0, True, True, 140, 128, anchor_x=70.0, anchor_y=128.0
        ),
        "land": _make_default_clip("land", 4, 10.0, False, True, 150, 128, cues=((0, ("land",)),)),
    }
    fallbacks = {
        "jump": "walk",
        "meow": "idle_sit",
        "react_happy": "playful_roll",
        "react_irritated": "idle_sit",
        "dragged": "playful_roll",
        "fall": "walk",
        "land": "idle_sit",
        "stretch": "idle_sit",
        "yawn": "idle_sit",
        "run": "walk",
    }
    return SpriteManifest(
        version=2,
        base_height_px=128,
        clips=clips,
        fallbacks=fallbacks,
        pack_id="default",
        display_name="Manu (Default)",
        render_filter="nearest",
    )


def _parse_frame_durations(raw: Any, frame_count: int) -> tuple[float, ...] | None:
    if not isinstance(raw, list) or len(raw) != frame_count:
        return None
    durations: list[float] = []
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            return None
        val = float(item)
        if not math.isfinite(val) or val <= 0.0:
            return None
        durations.append(val)
    return tuple(durations)


def _parse_cues(raw: Any, frame_count: int) -> tuple[tuple[int, tuple[str, ...]], ...]:
    if not isinstance(raw, dict):
        return ()
    parsed: list[tuple[int, tuple[str, ...]]] = []
    for key, val in raw.items():
        try:
            idx = int(key)
        except (TypeError, ValueError):
            continue
        if not (0 <= idx < frame_count):
            continue
        if isinstance(val, str):
            names = (val.strip(),) if val.strip() else ()
        elif isinstance(val, list):
            names = tuple(str(c).strip() for c in val if isinstance(c, str) and c.strip())
        else:
            continue
        if names:
            parsed.append((idx, names))
    parsed.sort(key=lambda item: item[0])
    return tuple(parsed)


def _parse_variants(raw: Any) -> dict[str, tuple[ClipVariant, ...]]:
    if not isinstance(raw, dict):
        return {}
    result: dict[str, tuple[ClipVariant, ...]] = {}
    for base_clip, entries in raw.items():
        if not isinstance(base_clip, str) or not base_clip.strip() or not isinstance(entries, list):
            continue
        parsed: list[ClipVariant] = []
        for entry in entries:
            if isinstance(entry, str) and entry.strip():
                parsed.append(ClipVariant(clip=entry.strip(), weight=1.0))
            elif isinstance(entry, dict):
                clip_name = entry.get("clip")
                if not isinstance(clip_name, str) or not clip_name.strip():
                    continue
                raw_w = entry.get("weight", 1.0)
                if isinstance(raw_w, bool) or not isinstance(raw_w, (int, float)):
                    weight = 1.0
                else:
                    weight = float(raw_w)
                if math.isfinite(weight) and weight > 0.0:
                    parsed.append(ClipVariant(clip=clip_name.strip(), weight=weight))
        if parsed:
            result[base_clip.strip()] = tuple(parsed)
    return result


def _parse_pose_transitions(raw: Any) -> dict[tuple[str, str], tuple[str, bool]]:
    if not isinstance(raw, dict):
        return {}
    result: dict[tuple[str, str], tuple[str, bool]] = {}
    for key, val in raw.items():
        if not isinstance(key, str) or "->" not in key:
            continue
        left, right = key.split("->", 1)
        src, dst = left.strip(), right.strip()
        if not src or not dst:
            continue
        if isinstance(val, str) and val.strip():
            result[(src, dst)] = (val.strip(), False)
        elif isinstance(val, dict):
            clip = val.get("clip")
            if isinstance(clip, str) and clip.strip():
                result[(src, dst)] = (clip.strip(), bool(val.get("reverse", False)))
    return result


def parse_manifest_dict(
    data: dict[str, Any],
    *,
    base_dir: Path | None = None,
) -> SpriteManifest:
    """Parse a raw JSON dict matching Manifest v1 or v2 in ``docs/ARCHITECTURE.md``."""
    raw_version = data.get("version", 1)
    version = int(raw_version) if not isinstance(raw_version, bool) and isinstance(raw_version, int) else 1
    raw_base_h = data.get("base_height_px", 128)
    base_height_px = (
        int(raw_base_h)
        if not isinstance(raw_base_h, bool) and isinstance(raw_base_h, int) and raw_base_h > 0
        else 128
    )

    raw_pack_id = data.get("pack_id")
    pack_id = raw_pack_id.strip() if isinstance(raw_pack_id, str) and raw_pack_id.strip() else "default"
    raw_display_name = data.get("display_name")
    display_name = (
        raw_display_name.strip()
        if isinstance(raw_display_name, str) and raw_display_name.strip()
        else ("Manu (Default)" if pack_id == "default" else pack_id)
    )
    raw_filter = data.get("render_filter", "nearest")
    render_filter = (
        raw_filter.strip().lower()
        if isinstance(raw_filter, str) and raw_filter.strip().lower() in VALID_MANIFEST_FILTERS
        else "nearest"
    )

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
            if not math.isfinite(fps) or fps <= 0.0:
                fps = 6.0
            raw_tags = entry.get("tags")
            tags = (
                tuple(str(t).strip() for t in raw_tags if isinstance(t, str) and t.strip())
                if isinstance(raw_tags, list)
                else ()
            )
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
                frame_durations=_parse_frame_durations(entry.get("frame_durations"), len(frames)),
                cues=_parse_cues(entry.get("cues"), len(frames)),
                tags=tags,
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
        pack_id=pack_id,
        display_name=display_name,
        render_filter=render_filter,
        variants=_parse_variants(data.get("variants")),
        pose_transitions=_parse_pose_transitions(data.get("pose_transitions")),
        base_dir=base_dir,
    )


def load_manifest(path: str | Path) -> SpriteManifest:
    """Load ``manifest.json`` (v1 or v2) with graceful fallback if missing or malformed."""
    manifest_path = Path(path).expanduser()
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
    return parse_manifest_dict(raw, base_dir=manifest_path.resolve().parent)


def default_packs_dirs(default_manifest_path: Path | None = None) -> tuple[Path, ...]:
    """Return candidate directories containing ``<pack>/manifest.json`` folders."""
    dirs: list[Path] = []
    if default_manifest_path is not None:
        dirs.append(default_manifest_path.resolve().parent / "packs")

    if sys.platform == "win32":
        if getattr(sys, "frozen", False):
            dirs.append(Path(sys.executable).resolve().parent / "packs")
        appdata = os.environ.get("APPDATA")
        base = Path(appdata).expanduser() if appdata else Path.home() / "AppData" / "Roaming"
        dirs.append(base / "manu-buddy" / "packs")
    else:
        xdg_config = os.environ.get("XDG_CONFIG_HOME")
        base = Path(xdg_config).expanduser() if xdg_config else Path.home() / ".config"
        dirs.append(base / "manu-buddy" / "packs")

    deduped: list[Path] = []
    seen: set[Path] = set()
    for d in dirs:
        try:
            key = d.resolve()
        except OSError:
            key = d
        if key not in seen:
            seen.add(key)
            deduped.append(d)
    return tuple(deduped)


def _read_pack_info(manifest_path: Path, fallback_id: str) -> SpritePackInfo | None:
    if not manifest_path.is_file():
        return None
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("clips"), dict) or not raw["clips"]:
        return None
    raw_id = raw.get("pack_id")
    pack_id = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else fallback_id
    raw_name = raw.get("display_name")
    display_name = (
        raw_name.strip()
        if isinstance(raw_name, str) and raw_name.strip()
        else ("Manu (Default)" if pack_id == "default" else pack_id)
    )
    return SpritePackInfo(
        pack_id=pack_id,
        display_name=display_name,
        manifest_path=manifest_path.resolve(),
    )


def discover_sprite_packs(
    default_manifest_path: Path | None,
    *,
    extra_dirs: Sequence[Path] | None = None,
) -> tuple[SpritePackInfo, ...]:
    """Discover the built-in default sprite pack plus any bundled/user packs."""
    by_id: dict[str, SpritePackInfo] = {}

    if default_manifest_path is not None:
        info = _read_pack_info(default_manifest_path, "default")
        if info is not None:
            by_id[info.pack_id] = info

    search_dirs = (
        tuple(extra_dirs)
        if extra_dirs is not None
        else default_packs_dirs(default_manifest_path)
    )
    for packs_dir in search_dirs:
        if not packs_dir.is_dir():
            continue
        try:
            entries = sorted(packs_dir.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for child in entries:
            if not child.is_dir():
                continue
            manifest_file = child / "manifest.json"
            info = _read_pack_info(manifest_file, child.name)
            if info is not None:
                by_id[info.pack_id] = info

    ordered: list[SpritePackInfo] = []
    if "default" in by_id:
        ordered.append(by_id["default"])
    for pack_id in sorted(k for k in by_id if k != "default"):
        ordered.append(by_id[pack_id])
    return tuple(ordered)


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
    """Advances sprite clip frames, emits frame cues, and simulates particles."""

    def __init__(self, manifest: SpriteManifest, *, initial_clip: str = "idle_sit") -> None:
        self._manifest = manifest
        self._requested_clip = initial_clip
        self._clip = manifest.resolve_clip(initial_clip)
        self._frame_index = 0
        self._frame_elapsed = 0.0
        self._reverse = False
        self._finished = False
        self._particles: list[_ActiveParticle] = []
        self._pending_cues: list[str] = []
        self._emit_frame_cues(self._frame_index)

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

    def drain_cues(self) -> tuple[str, ...]:
        """Return and clear any frame-triggered cue names emitted since last drain."""
        if not self._pending_cues:
            return ()
        cues = tuple(self._pending_cues)
        self._pending_cues.clear()
        return cues

    def reload_manifest(self, manifest: SpriteManifest) -> None:
        """Hot-swap ``SpriteManifest`` while keeping current clip/progress valid."""
        self._manifest = manifest
        resolved = manifest.resolve_clip(self._requested_clip)
        self._clip = resolved
        if resolved.frame_count <= 0:
            self._frame_index = 0
        else:
            self._frame_index = min(self._frame_index, resolved.frame_count - 1)
        self._frame_elapsed = 0.0

    def _emit_frame_cues(self, frame_idx: int) -> None:
        cues = self._clip.cues_for_frame(frame_idx)
        if cues:
            self._pending_cues.extend(cues)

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
            self._emit_frame_cues(self._frame_index)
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
        prev = self._frame_index
        self._frame_index = idx
        self._frame_elapsed = 0.0
        if idx != prev:
            self._emit_frame_cues(idx)
        return self._frame_index

    def advance(self, dt: float) -> tuple[str, int]:
        """Advance current clip frame clock and active particles by ``dt`` seconds."""
        dt = max(0.0, dt)
        self._step_clip(dt)
        self._step_particles(dt)
        return self._clip.name, self._frame_index

    def _step_clip(self, dt: float) -> None:
        count = self._clip.frame_count
        if count <= 1 or dt == 0.0:
            if count <= 1 and not self._clip.loop:
                self._finished = True
            return

        if self._clip.frame_durations is None and self._clip.fps <= 0.0:
            return

        self._frame_elapsed += dt
        # Guard against pathological giant dt loops
        max_iters = max(64, count * 4)
        iters = 0
        while iters < max_iters:
            frame_dur = self._clip.duration_for_frame(self._frame_index)
            if frame_dur <= 0.0 or self._frame_elapsed < frame_dur:
                break
            self._frame_elapsed -= frame_dur
            iters += 1

            if self._reverse:
                if self._clip.loop:
                    self._frame_index = (self._frame_index - 1) % count
                    self._emit_frame_cues(self._frame_index)
                else:
                    if self._frame_index <= 0:
                        self._frame_index = 0
                        self._finished = True
                        self._frame_elapsed = 0.0
                        break
                    self._frame_index -= 1
                    self._emit_frame_cues(self._frame_index)
                    if self._frame_index == 0:
                        self._finished = True
                        self._frame_elapsed = 0.0
                        break
            elif self._clip.loop:
                self._frame_index = (self._frame_index + 1) % count
                self._emit_frame_cues(self._frame_index)
            else:
                if self._frame_index >= count - 1:
                    self._frame_index = count - 1
                    self._finished = True
                    self._frame_elapsed = 0.0
                    break
                self._frame_index += 1
                self._emit_frame_cues(self._frame_index)
                if self._frame_index == count - 1:
                    self._finished = True
                    self._frame_elapsed = 0.0
                    break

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
