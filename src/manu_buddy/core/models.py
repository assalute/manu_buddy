"""Core data contracts, enums, and platform protocol interfaces."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, auto
from typing import TYPE_CHECKING, Any, Callable, Protocol, Sequence

if TYPE_CHECKING:
    from manu_buddy.core.menu import MenuAction, MenuState


@dataclass(frozen=True)
class Rect:
    x: float
    y: float
    width: float
    height: float

    @property
    def right(self) -> float:
        return self.x + self.width

    @property
    def bottom(self) -> float:
        return self.y + self.height


@dataclass(frozen=True)
class ScreenGeometry:
    """Full monitor bounds and usable work area (excluding panels/taskbar)."""

    screen: Rect
    work_area: Rect
    scale_factor: float = 1.0


@dataclass(frozen=True)
class MonitorInfo:
    """Metadata describing an attached physical/logical display output."""

    index: int
    name: str
    screen: Rect
    work_area: Rect
    scale_factor: float = 1.0
    is_primary: bool = False


@dataclass(frozen=True)
class WindowSnapshot:
    """Active window metadata pushed by the platform WindowTracker."""

    window_id: str
    title: str
    app_class: str  # e.g. "firefox", "steam_app_1245620", "org.kde.konsole"
    pid: int
    frame: Rect  # Outer window rect in logical screen coordinates
    is_fullscreen: bool
    is_maximized: bool
    is_minimized: bool
    is_normal: bool  # True for normal app windows (False for desktop/panel/popups)


class Facing(Enum):
    RIGHT = 1
    LEFT = -1


class PetState(Enum):
    WALKING = auto()
    SITTING_IDLE = auto()
    GROOMING = auto()
    SLEEPING = auto()
    PLAYFUL_ROLL = auto()
    MEOWING = auto()
    STRETCHING = auto()
    YAWNING = auto()
    RUNNING = auto()
    JUMPING_UP = auto()
    PERCHED_IDLE = auto()
    PERCHED_WALK = auto()
    REACT_HAPPY = auto()
    REACT_IRRITATED = auto()
    DRAGGED = auto()
    FALLING = auto()
    LANDING = auto()
    SNOOZE_EXIT = auto()
    SNOOZING = auto()
    SNOOZE_RETURN = auto()
    GAME_HIDDEN = auto()


class ParticleKind(Enum):
    ZZZ = "zzz"
    HEART = "heart"
    ANGER = "anger"


@dataclass(frozen=True)
class Particle:
    kind: ParticleKind
    x: float
    y: float
    alpha: float  # 0.0 .. 1.0
    scale: float  # 0.5 .. 1.5


@dataclass(frozen=True)
class RenderFrame:
    """Immutable snapshot emitted by CoreEngine for OverlayBackend to draw."""

    visible: bool
    clip_name: str  # Key into manifest.json clips
    frame_index: int  # 0-based index into clip's frames
    x: float  # Top-left sprite X in logical screen coords
    y: float  # Top-left sprite Y in logical screen coords
    width: float  # Logical draw width
    height: float  # Logical draw height
    facing: Facing
    particles: tuple[Particle, ...] = ()
    target_fps: int = 12  # 0 when sleeping/hidden; 6-8 stationary; 15-20 motion
    state: PetState = PetState.SITTING_IDLE
    render_filter: str = "nearest"  # "nearest" (pixel-crisp) or "smooth"


class OverlayBackend(Protocol):
    def load_manifest(self, manifest_path: str) -> None: ...
    def render(self, frame: RenderFrame) -> None: ...
    def get_screen_geometry(self) -> ScreenGeometry: ...
    def list_monitors(self) -> Sequence[MonitorInfo]: ...
    def get_selected_monitor_index(self) -> int: ...
    def set_monitor(self, index: int) -> ScreenGeometry: ...
    def set_work_area(self, work_area: Rect | None) -> None: ...
    def set_menu_state(self, state: MenuState) -> None: ...
    def set_on_menu_action(self, cb: Callable[[MenuAction], None]) -> None: ...
    def show_custom_snooze_dialog(self) -> None: ...
    def set_on_click(self, cb: Callable[[float, float], None]) -> None: ...
    def set_on_drag_start(self, cb: Callable[[float, float], None]) -> None: ...
    def set_on_drag_move(self, cb: Callable[[float, float], None]) -> None: ...
    def set_on_drag_end(self, cb: Callable[[float, float, float, float], None]) -> None: ...
    def set_on_geometry_changed(self, cb: Callable[[ScreenGeometry], None]) -> None: ...
    def close(self) -> None: ...


class TrayBackend(Protocol):
    def start(self) -> None: ...
    def stop(self) -> None: ...
    def set_menu_state(self, state: MenuState) -> None: ...
    def set_on_menu_action(self, cb: Callable[[MenuAction], None]) -> None: ...
    def set_on_activate(self, cb: Callable[[], None]) -> None: ...


class WindowTracker(Protocol):
    def start(self, on_change: Callable[[WindowSnapshot | None, Rect | None], None]) -> None: ...
    def get_visible_windows(self) -> tuple[WindowSnapshot, ...]: ...
    def stop(self) -> None: ...


class GameDetector(Protocol):
    def start(self, on_change: Callable[[bool], None]) -> None: ...
    def update_active_window(self, window: WindowSnapshot | None) -> None: ...
    def update_config(self, config: Any) -> None: ...
    def is_gaming(self) -> bool: ...
    def stop(self) -> None: ...
