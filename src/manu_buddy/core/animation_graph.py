"""Data-driven animation graph: state->clip mapping, variants, transitions, and filter policy."""

from __future__ import annotations

import random

from manu_buddy.core.animator import SpriteManifest
from manu_buddy.core.models import PetState

# Canonical PetState -> base manifest clip name
STATE_TO_CLIP: dict[PetState, str] = {
    PetState.WALKING: "walk",
    PetState.SITTING_IDLE: "idle_sit",
    PetState.GROOMING: "groom",
    PetState.SLEEPING: "sleep",
    PetState.PLAYFUL_ROLL: "playful_roll",
    PetState.MEOWING: "meow",
    PetState.STRETCHING: "stretch",
    PetState.YAWNING: "yawn",
    PetState.RUNNING: "run",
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
    PetState.STRETCHING: 30,
    PetState.YAWNING: 30,
    PetState.RUNNING: 60,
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

DEFAULT_STATE_POSE_FAMILY: dict[PetState, str] = {
    PetState.WALKING: "stand",
    PetState.PERCHED_WALK: "stand",
    PetState.RUNNING: "stand",
    PetState.LANDING: "stand",
    PetState.SNOOZE_EXIT: "stand",
    PetState.SNOOZE_RETURN: "stand",
    PetState.SITTING_IDLE: "sit",
    PetState.PERCHED_IDLE: "sit",
    PetState.GROOMING: "sit",
    PetState.MEOWING: "sit",
    PetState.STRETCHING: "sit",
    PetState.YAWNING: "sit",
    PetState.REACT_HAPPY: "sit",
    PetState.REACT_IRRITATED: "sit",
    PetState.SLEEPING: "sleep",
    # playful_roll starts standing, flops onto back, rolls, and rolls back onto feet
    PetState.PLAYFUL_ROLL: "stand",
}

# Built-in bidirectional pose transitions: (from_family, to_family) -> (clip_name, reverse)
DEFAULT_POSE_TRANSITIONS: dict[tuple[str, str], tuple[str, bool]] = {
    ("stand", "sit"): ("transition_stand_to_sit", False),
    ("sit", "stand"): ("transition_stand_to_sit", True),
    ("sit", "sleep"): ("transition_sit_to_sleep", False),
    ("sleep", "sit"): ("transition_sit_to_sleep", True),
    ("sit", "roll"): ("transition_sit_to_roll", False),
    ("roll", "sit"): ("transition_sit_to_roll", True),
}


def resolve_render_filter(
    config_filter: str,
    manifest_filter: str,
    sprite_scale: float,
) -> str:
    """Resolve effective scaling filter ('nearest' or 'smooth').

    - Explicit ``"nearest"`` or ``"smooth"`` in config always wins.
    - ``"auto"`` uses ``"nearest"`` when the pack requests pixel-art nearest AND
      ``sprite_scale`` is an integer (e.g. 1.0, 2.0), and ``"smooth"`` at fractional
      scales (e.g. 0.75, 1.25) to avoid uneven pixel widths.
    """
    cfg = (config_filter or "auto").strip().lower()
    if cfg in ("nearest", "smooth"):
        return cfg

    pack_pref = (manifest_filter or "nearest").strip().lower()
    if pack_pref != "nearest":
        return "smooth"

    nearest_int = round(sprite_scale)
    if nearest_int >= 1 and abs(sprite_scale - nearest_int) <= 1e-3:
        return "nearest"
    return "smooth"


class AnimationGraph:
    """Resolves clips, weighted variants, pose transitions, and adaptive FPS from a manifest."""

    def __init__(self, manifest: SpriteManifest) -> None:
        self._manifest = manifest
        self._transitions: dict[tuple[str, str], tuple[str, bool]] = {}
        self._rebuild()

    def _rebuild(self) -> None:
        merged = dict(DEFAULT_POSE_TRANSITIONS)
        merged.update(self._manifest.pose_transitions)
        self._transitions = merged

    @property
    def manifest(self) -> SpriteManifest:
        return self._manifest

    def reload_manifest(self, manifest: SpriteManifest) -> None:
        self._manifest = manifest
        self._rebuild()

    def pick_clip_for_state(self, state: PetState, rng: random.Random) -> str:
        """Return base clip or a weighted variant declared in ``manifest.variants``."""
        base_clip = STATE_TO_CLIP[state]
        raw_variants = self._manifest.variants.get(base_clip)
        if not raw_variants:
            return base_clip

        valid = [v for v in raw_variants if v.weight > 0.0 and self._manifest.has_clip(v.clip)]
        if not valid:
            return base_clip
        if len(valid) == 1:
            return valid[0].clip
        weights = [v.weight for v in valid]
        return rng.choices(valid, weights=weights, k=1)[0].clip

    def resolve_transition(
        self,
        prev_state: PetState,
        next_state: PetState,
    ) -> tuple[str, bool] | None:
        """Return ``(transition_clip, reverse)`` if a smooth pose bridge applies and exists."""
        if next_state == PetState.REACT_IRRITATED:
            return None
        prev_family = DEFAULT_STATE_POSE_FAMILY.get(prev_state)
        next_family = DEFAULT_STATE_POSE_FAMILY.get(next_state)
        if prev_family is None or next_family is None or prev_family == next_family:
            return None
        trans = self._transitions.get((prev_family, next_family))
        if trans is None or not self._manifest.has_clip(trans[0]):
            return None
        return trans

    @staticmethod
    def target_fps(
        state: PetState,
        *,
        in_transition: bool = False,
        has_particles: bool = False,
    ) -> int:
        if in_transition:
            return 60
        if state == PetState.SLEEPING:
            return 15 if has_particles else 4
        return STATE_TARGET_FPS[state]
