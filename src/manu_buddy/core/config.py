"""TOML configuration loader and defaults for Manu Desktop Buddy."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import os
from pathlib import Path
import sys
import tomllib
from typing import Any

_LOGGER = logging.getLogger(__name__)

DEFAULT_ALWAYS_ALLOW_APPS: tuple[str, ...] = (
    "firefox",
    "chromium",
    "google-chrome",
    "brave-browser",
    "vivaldi",
    "zen",
    "librewolf",
    "opera",
    "microsoft-edge",
    "epiphany",
)

DEFAULT_SNOOZE_PRESETS_MINUTES: tuple[int, ...] = (15, 30, 60)
DEFAULT_CALM_APPS: tuple[str, ...] = ()


@dataclass(frozen=True)
class GameDetectionConfig:
    enable_gamemode_dbus: bool = True
    enable_process_heuristics: bool = True
    restore_debounce_seconds: float = 1.0
    always_allow_apps: tuple[str, ...] = DEFAULT_ALWAYS_ALLOW_APPS
    always_suppress_apps: tuple[str, ...] = ()


@dataclass(frozen=True)
class AppConfig:
    sprite_scale: float = 1.0
    enable_perching: bool = True
    monitor_index: int = 0
    enable_circadian_rhythm: bool = True
    floor_only_on_calm_apps: bool = True
    calm_apps: tuple[str, ...] = DEFAULT_CALM_APPS
    snooze_presets_minutes: tuple[int, ...] = DEFAULT_SNOOZE_PRESETS_MINUTES
    irritated_click_threshold: int = 3
    irritated_window_seconds: float = 4.0
    sleep_min_seconds: float = 120.0
    sleep_max_seconds: float = 240.0
    sleep_cooldown_seconds: float = 45.0
    game_detection: GameDetectionConfig = GameDetectionConfig()


def default_config_path() -> Path:
    """Return the user config file path (XDG on Linux/macOS, portable or %APPDATA% on Windows)."""
    if sys.platform == "win32":
        if getattr(sys, "frozen", False):
            portable = Path(sys.executable).resolve().parent / "config.toml"
            if portable.is_file():
                return portable
        appdata = os.environ.get("APPDATA")
        base = Path(appdata).expanduser() if appdata else Path.home() / "AppData" / "Roaming"
        return base / "manu-buddy" / "config.toml"

    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg_config).expanduser() if xdg_config else Path.home() / ".config"
    return base / "manu-buddy" / "config.toml"


def _as_bool(value: Any, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def _as_positive_float(value: Any, default: float, *, allow_zero: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    result = float(value)
    if allow_zero:
        return result if result >= 0.0 else default
    return result if result > 0.0 else default


def _as_non_negative_int(value: Any, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value if value >= 0 else default


def _as_positive_int(value: Any, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value if value >= 1 else default


def _as_str_tuple(value: Any, default: tuple[str, ...]) -> tuple[str, ...]:
    if not isinstance(value, list):
        return default
    items = tuple(item.strip() for item in value if isinstance(item, str) and item.strip())
    return items


def _as_snooze_presets(value: Any, default: tuple[int, ...]) -> tuple[int, ...]:
    if not isinstance(value, list):
        return default
    presets = tuple(
        item for item in value if not isinstance(item, bool) and isinstance(item, int) and item > 0
    )
    return presets if presets else default


def parse_config_dict(raw: dict[str, Any]) -> AppConfig:
    """Parse a raw TOML dictionary into an AppConfig with safe defaults."""
    defaults = AppConfig()
    gd_defaults = defaults.game_detection

    gd_raw = raw.get("game_detection")
    if not isinstance(gd_raw, dict):
        gd_raw = {}

    game_detection = GameDetectionConfig(
        enable_gamemode_dbus=_as_bool(
            gd_raw.get("enable_gamemode_dbus"), gd_defaults.enable_gamemode_dbus
        ),
        enable_process_heuristics=_as_bool(
            gd_raw.get("enable_process_heuristics"), gd_defaults.enable_process_heuristics
        ),
        restore_debounce_seconds=_as_positive_float(
            gd_raw.get("restore_debounce_seconds"),
            gd_defaults.restore_debounce_seconds,
            allow_zero=True,
        ),
        always_allow_apps=_as_str_tuple(
            gd_raw.get("always_allow_apps"), gd_defaults.always_allow_apps
        ),
        always_suppress_apps=_as_str_tuple(
            gd_raw.get("always_suppress_apps"), gd_defaults.always_suppress_apps
        ),
    )

    sleep_min_seconds = _as_positive_float(
        raw.get("sleep_min_seconds"), defaults.sleep_min_seconds
    )
    sleep_max_seconds = max(
        sleep_min_seconds,
        _as_positive_float(raw.get("sleep_max_seconds"), defaults.sleep_max_seconds),
    )
    sleep_cooldown_seconds = _as_positive_float(
        raw.get("sleep_cooldown_seconds"),
        defaults.sleep_cooldown_seconds,
        allow_zero=True,
    )

    return AppConfig(
        sprite_scale=_as_positive_float(raw.get("sprite_scale"), defaults.sprite_scale),
        enable_perching=_as_bool(raw.get("enable_perching"), defaults.enable_perching),
        monitor_index=_as_non_negative_int(raw.get("monitor_index"), defaults.monitor_index),
        enable_circadian_rhythm=_as_bool(
            raw.get("enable_circadian_rhythm"), defaults.enable_circadian_rhythm
        ),
        floor_only_on_calm_apps=_as_bool(
            raw.get("floor_only_on_calm_apps"), defaults.floor_only_on_calm_apps
        ),
        calm_apps=_as_str_tuple(raw.get("calm_apps"), defaults.calm_apps),
        snooze_presets_minutes=_as_snooze_presets(
            raw.get("snooze_presets_minutes"), defaults.snooze_presets_minutes
        ),
        irritated_click_threshold=_as_positive_int(
            raw.get("irritated_click_threshold"), defaults.irritated_click_threshold
        ),
        irritated_window_seconds=_as_positive_float(
            raw.get("irritated_window_seconds"), defaults.irritated_window_seconds
        ),
        sleep_min_seconds=sleep_min_seconds,
        sleep_max_seconds=sleep_max_seconds,
        sleep_cooldown_seconds=sleep_cooldown_seconds,
        game_detection=game_detection,
    )


def _toml_bool(value: bool) -> str:
    return "true" if value else "false"


def _toml_str(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _toml_str_list(values: tuple[str, ...]) -> str:
    if not values:
        return "[]"
    entries = ",\n".join(f"    {_toml_str(item)}" for item in values)
    return f"[\n{entries},\n]"


def render_default_config_toml() -> str:
    """Return a commented TOML configuration template matching all AppConfig defaults."""
    cfg = AppConfig()
    gd = cfg.game_detection
    presets = ", ".join(str(m) for m in cfg.snooze_presets_minutes)
    return (
        "# Manu Desktop Buddy configuration\n"
        "# Location: ~/.config/manu-buddy/config.toml\n"
        "\n"
        "# Scale multiplier applied to Manu's sprites (1.0 = native 128px base height).\n"
        f"sprite_scale = {cfg.sprite_scale}\n"
        "\n"
        "# Allow Manu to jump onto and perch on top of active desktop windows.\n"
        f"enable_perching = {_toml_bool(cfg.enable_perching)}\n"
        "\n"
        "# Preferred monitor index (0 = primary monitor; clamped if fewer monitors exist).\n"
        f"monitor_index = {cfg.monitor_index}\n"
        "\n"
        "# Subtle time-of-day energy shifts (more playful morning/evening, calmer late at night).\n"
        f"enable_circadian_rhythm = {_toml_bool(cfg.enable_circadian_rhythm)}\n"
        "\n"
        "# Keep Manu calm and on the floor (no jumping/random meows) when a calm_apps window is active.\n"
        f"floor_only_on_calm_apps = {_toml_bool(cfg.floor_only_on_calm_apps)}\n"
        "\n"
        "# Optional list of app classes/process names where Manu stays calm and floor-only.\n"
        "# Example for popular voice/video call & media apps:\n"
        '# calm_apps = ["zoom", "teams", "ms-teams", "discord", "obs", "vlc", "mpv"]\n'
        f"calm_apps = {_toml_str_list(cfg.calm_apps)}\n"
        "\n"
        "# Quick snooze duration presets (minutes) shown in the right-click and tray menus.\n"
        f"snooze_presets_minutes = [{presets}]\n"
        "\n"
        "# Number of rapid clicks within irritated_window_seconds before Manu gets irritated.\n"
        f"irritated_click_threshold = {cfg.irritated_click_threshold}\n"
        f"irritated_window_seconds = {cfg.irritated_window_seconds}\n"
        "\n"
        "# Autonomous nap duration range and post-nap cooldown (seconds).\n"
        f"sleep_min_seconds = {cfg.sleep_min_seconds}\n"
        f"sleep_max_seconds = {cfg.sleep_max_seconds}\n"
        f"sleep_cooldown_seconds = {cfg.sleep_cooldown_seconds}\n"
        "\n"
        "[game_detection]\n"
        "# Automatically hide Manu when Feral GameMode reports an active game.\n"
        f"enable_gamemode_dbus = {_toml_bool(gd.enable_gamemode_dbus)}\n"
        "\n"
        "# Detect Steam/Proton/Wine/Lutris/Heroic/Gamescope games via window class & /proc.\n"
        f"enable_process_heuristics = {_toml_bool(gd.enable_process_heuristics)}\n"
        "\n"
        "# Delay (seconds) before showing Manu again after a game exits.\n"
        f"restore_debounce_seconds = {gd.restore_debounce_seconds}\n"
        "\n"
        "# Apps that should NEVER trigger game suppression (evaluated before game signals).\n"
        f"always_allow_apps = {_toml_str_list(gd.always_allow_apps)}\n"
        "\n"
        "# Additional app classes/process names that should always hide Manu.\n"
        f"always_suppress_apps = {_toml_str_list(gd.always_suppress_apps)}\n"
    )


def load_config(path: str | Path | None = None) -> AppConfig:
    """Load AppConfig from TOML, falling back cleanly to defaults if missing or invalid."""
    config_path = Path(path).expanduser() if path is not None else default_config_path()
    if not config_path.is_file():
        return AppConfig()

    try:
        with config_path.open("rb") as fh:
            raw = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        _LOGGER.warning("Failed to load config from %s (%s); using defaults.", config_path, exc)
        return AppConfig()

    if not isinstance(raw, dict):
        return AppConfig()
    return parse_config_dict(raw)
