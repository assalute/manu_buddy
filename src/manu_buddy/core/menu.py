"""Single pure-Python declarative menu specification shared by all UI surfaces.

All four platform UI surfaces (GTK4 overlay popover, KDE StatusNotifierItem
DBusMenu, Win32 overlay popup, Win32 tray popup) render from ``build_menu()``
and emit typed ``MenuAction`` commands back to ``ManuBuddyApp``.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Literal

from manu_buddy.core.models import MonitorInfo

MenuSurface = Literal["overlay", "tray"]
MenuToggleType = Literal["none", "check", "radio"]

SIZE_OPTIONS: tuple[tuple[str, float], ...] = (
    ("Small (75%)", 0.75),
    ("Medium (100%)", 1.0),
    ("Large (125%)", 1.25),
)

TRICK_OPTIONS: tuple[tuple[str, str], ...] = (
    ("stretch", "Big Stretch"),
    ("yawn", "Sleepy Yawn"),
    ("run", "Zoomies!"),
    ("playful_roll", "Playful Roll"),
    ("meow", "Meow"),
    ("groom", "Groom"),
)


class MenuActionKind(Enum):
    WAKE = "wake"
    NAP_NOW = "nap_now"
    DO_TRICK = "do_trick"
    JUMP_TO_WINDOW = "jump_to_window"
    JUMP_DOWN = "jump_down"
    TOGGLE_PERCHING = "toggle_perching"
    SET_SCALE = "set_scale"
    SELECT_MONITOR = "select_monitor"
    SELECT_PACK = "select_pack"
    SNOOZE = "snooze"
    SNOOZE_CUSTOM = "snooze_custom"
    RELOAD_CONFIG = "reload_config"
    QUIT = "quit"


@dataclass(frozen=True)
class MenuAction:
    """Typed UI command dispatched from any overlay or tray menu."""

    kind: MenuActionKind
    value: Any = None


@dataclass(frozen=True)
class MenuState:
    """Immutable snapshot of UI-facing runtime state used to build menus."""

    is_snoozing: bool = False
    snooze_remaining_seconds: float = 0.0
    is_perched: bool = False
    can_jump_to_window: bool = False
    enable_perching: bool = True
    sprite_scale: float = 1.0
    monitors: tuple[MonitorInfo, ...] = ()
    active_monitor_index: int = 0
    snooze_presets: tuple[int, ...] = (15, 30, 60)
    available_packs: tuple[tuple[str, str], ...] = ()  # (pack_id, display_name)
    active_pack: str = "default"
    allow_custom_snooze: bool = True


@dataclass(frozen=True)
class MenuItem:
    """Declarative menu node rendered by GTK4, DBusMenu, and Win32 adapters."""

    id: int
    label: str = ""
    action: MenuAction | None = None
    enabled: bool = True
    checked: bool = False
    toggle_type: MenuToggleType = "none"
    is_separator: bool = False
    children: tuple[MenuItem, ...] = ()
    section: str | None = None


def build_menu(state: MenuState, *, surface: MenuSurface = "overlay") -> tuple[MenuItem, ...]:
    """Build the complete declarative menu tree with deterministic sequential IDs."""
    next_id = 1

    def alloc() -> int:
        nonlocal next_id
        val = next_id
        next_id += 1
        return val

    items: list[MenuItem] = []

    def add_sep(section: str | None = None) -> None:
        items.append(MenuItem(id=alloc(), is_separator=True, section=section))

    # 1. Wake item (always shown on tray; shown on overlay only when snoozing)
    if surface == "tray":
        items.append(
            MenuItem(
                id=alloc(),
                label="Wake Manu Now" if state.is_snoozing else "Wake Manu Now (Awake)",
                action=MenuAction(MenuActionKind.WAKE),
                enabled=state.is_snoozing,
                section="Wake",
            )
        )
        add_sep("Wake")
    elif state.is_snoozing:
        items.append(
            MenuItem(
                id=alloc(),
                label="Wake Manu Now",
                action=MenuAction(MenuActionKind.WAKE),
                enabled=True,
                section="Actions",
            )
        )
        add_sep("Actions")

    # 2. Actions section
    items.append(
        MenuItem(
            id=alloc(),
            label="Take a Nap",
            action=MenuAction(MenuActionKind.NAP_NOW),
            enabled=not state.is_snoozing,
            section="Actions",
        )
    )
    trick_children = tuple(
        MenuItem(
            id=alloc(),
            label=label,
            action=MenuAction(MenuActionKind.DO_TRICK, trick_id),
            enabled=not state.is_snoozing,
            section="Do Trick",
        )
        for trick_id, label in TRICK_OPTIONS
    )
    items.append(
        MenuItem(
            id=alloc(),
            label="Do Trick",
            enabled=not state.is_snoozing,
            children=trick_children,
            section="Do Trick",
        )
    )
    if state.is_perched:
        items.append(
            MenuItem(
                id=alloc(),
                label="Jump Down",
                action=MenuAction(MenuActionKind.JUMP_DOWN),
                enabled=not state.is_snoozing,
                section="Actions",
            )
        )
    elif surface == "tray" or state.can_jump_to_window:
        items.append(
            MenuItem(
                id=alloc(),
                label="Jump to Window",
                action=MenuAction(MenuActionKind.JUMP_TO_WINDOW),
                enabled=(not state.is_snoozing) and state.can_jump_to_window,
                section="Actions",
            )
        )

    # 3. Behavior section
    items.append(
        MenuItem(
            id=alloc(),
            label="Floor Only (No Perching)",
            action=MenuAction(MenuActionKind.TOGGLE_PERCHING, not state.enable_perching),
            enabled=True,
            checked=not state.enable_perching,
            toggle_type="check",
            section="Behavior",
        )
    )

    size_children = tuple(
        MenuItem(
            id=alloc(),
            label=label,
            action=MenuAction(MenuActionKind.SET_SCALE, scale_val),
            enabled=True,
            checked=abs(state.sprite_scale - scale_val) < 0.08,
            toggle_type="radio",
            section="Behavior",
        )
        for label, scale_val in SIZE_OPTIONS
    )
    items.append(
        MenuItem(
            id=alloc(),
            label="Size",
            enabled=True,
            children=size_children,
            section="Behavior",
        )
    )

    # 4. Sprite Pack submenu (shown only when >1 pack is available)
    if len(state.available_packs) > 1:
        pack_children = tuple(
            MenuItem(
                id=alloc(),
                label=display_name,
                action=MenuAction(MenuActionKind.SELECT_PACK, pack_id),
                enabled=True,
                checked=(pack_id == state.active_pack),
                toggle_type="radio",
                section="Sprite Pack",
            )
            for pack_id, display_name in state.available_packs
        )
        items.append(
            MenuItem(
                id=alloc(),
                label="Sprite Pack",
                enabled=True,
                children=pack_children,
                section="Sprite Pack",
            )
        )

    # 5. Monitor submenu (shown only on multi-monitor setups)
    if len(state.monitors) > 1:
        mon_children = tuple(
            MenuItem(
                id=alloc(),
                label=mon.name,
                action=MenuAction(MenuActionKind.SELECT_MONITOR, mon.index),
                enabled=True,
                checked=(mon.index == state.active_monitor_index),
                toggle_type="radio",
                section="Monitor",
            )
            for mon in state.monitors
        )
        items.append(
            MenuItem(
                id=alloc(),
                label="Monitor",
                enabled=True,
                children=mon_children,
                section="Monitor",
            )
        )

    add_sep("Snooze")

    # 6. Snooze section
    presets = tuple(int(m) for m in state.snooze_presets if int(m) > 0) or (15, 30, 60)
    for minutes in presets:
        items.append(
            MenuItem(
                id=alloc(),
                label=f"Snooze {minutes} min",
                action=MenuAction(MenuActionKind.SNOOZE, minutes),
                enabled=True,
                section="Snooze",
            )
        )
    if state.allow_custom_snooze:
        items.append(
            MenuItem(
                id=alloc(),
                label="Snooze Custom...",
                action=MenuAction(MenuActionKind.SNOOZE_CUSTOM),
                enabled=True,
                section="Snooze",
            )
        )

    add_sep("App")

    # 7. App section
    items.append(
        MenuItem(
            id=alloc(),
            label="Reload Config",
            action=MenuAction(MenuActionKind.RELOAD_CONFIG),
            enabled=True,
            section="App",
        )
    )
    items.append(
        MenuItem(
            id=alloc(),
            label="Quit",
            action=MenuAction(MenuActionKind.QUIT),
            enabled=True,
            section="App",
        )
    )

    return tuple(items)


def index_menu_actions(items: tuple[MenuItem, ...]) -> dict[int, MenuAction]:
    """Flatten a declarative menu tree into ``{item_id: MenuAction}`` for dispatch."""
    actions: dict[int, MenuAction] = {}

    def walk(nodes: tuple[MenuItem, ...]) -> None:
        for node in nodes:
            if node.action is not None:
                actions[node.id] = node.action
            if node.children:
                walk(node.children)

    walk(items)
    return actions
