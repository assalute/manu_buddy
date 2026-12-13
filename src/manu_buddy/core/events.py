"""Pure-Python typed pet event/cue contracts and lightweight subscriber bus.

Events are emitted by CoreEngine during simulation ticks and external inputs
without coupling ``core/`` to any audio, UI, or OS framework.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import logging
from typing import Any, Callable, Iterable

from manu_buddy.core.models import PetState

_LOGGER = logging.getLogger(__name__)


class EventKind(Enum):
    STATE_CHANGED = "state_changed"
    ANIMATION_CUE = "animation_cue"
    INTERACTION = "interaction"
    LANDED = "landed"
    PERCH_CHANGED = "perch_changed"
    SNOOZE_CHANGED = "snooze_changed"
    GAMING_CHANGED = "gaming_changed"
    PACK_CHANGED = "pack_changed"


@dataclass(frozen=True)
class PetEvent:
    """Immutable event emitted by CoreEngine for audio, FX, or diagnostic hooks."""

    kind: EventKind
    name: str
    sim_time: float
    state: PetState
    x: float
    y: float
    payload: tuple[tuple[str, Any], ...] = ()

    def payload_dict(self) -> dict[str, Any]:
        return dict(self.payload)


EventListener = Callable[[PetEvent], None]


class EventBus:
    """Synchronous, zero-overhead-when-empty pub/sub dispatcher for PetEvents."""

    def __init__(self) -> None:
        self._listeners: list[EventListener] = []

    @property
    def subscriber_count(self) -> int:
        return len(self._listeners)

    def subscribe(self, listener: EventListener) -> EventListener:
        if listener not in self._listeners:
            self._listeners.append(listener)
        return listener

    def unsubscribe(self, listener: EventListener) -> None:
        try:
            self._listeners.remove(listener)
        except ValueError:
            pass

    def publish(self, events: Iterable[PetEvent]) -> None:
        if not self._listeners:
            return
        listeners = tuple(self._listeners)
        for event in events:
            for listener in listeners:
                try:
                    listener(event)
                except Exception:
                    _LOGGER.exception("Error in PetEvent subscriber for %s:%s", event.kind.value, event.name)
