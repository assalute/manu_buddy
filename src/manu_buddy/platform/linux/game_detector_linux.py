"""Smart Linux game detection that never blocks fullscreen browsers.

Evaluation priority (strict):
1. Browser / productivity allowlist -> NEVER suppress (even when fullscreen).
2. User ``always_suppress_apps`` -> suppress immediately.
3. ``com.feralinteractive.GameMode`` ``ClientCount > 0`` via Gio.DBus.
4. Active window ``app_class`` heuristics, ``/proc/<pid>/environ`` markers
   (``SteamAppId``, ``STEAM_COMPAT_APP_ID``, ``LUTRIS_GAME_UUID``), or
   ``psutil`` process ancestor chain (``reaper``, ``pressure-vessel``,
   ``wine64-preloader``, ``wineserver``, ``gamescope``, ``gamemoderun``).

Entering gaming state suppresses immediately; leaving gaming state uses a
configurable restore debounce (default 1.0 s) to avoid flicker on alt-tab or
loading screen transitions.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

import psutil
from gi.repository import Gio, GLib

from manu_buddy.core.config import DEFAULT_ALWAYS_ALLOW_APPS as DEFAULT_ALWAYS_ALLOW_APPS
from manu_buddy.core.models import WindowSnapshot

logger = logging.getLogger(__name__)

GAMEMODE_BUS_NAME = "com.feralinteractive.GameMode"
GAMEMODE_OBJECT_PATH = "/com/feralinteractive/GameMode"
GAMEMODE_INTERFACE = "com.feralinteractive.GameMode"
DBUS_PROPERTIES_INTERFACE = "org.freedesktop.DBus.Properties"

# Common alternate browser WM_CLASS / app_id tokens paired with default names.
_ALLOW_ALIASES: dict[str, tuple[str, ...]] = {
    "brave-browser": ("brave",),
    "google-chrome": ("chrome",),
    "chromium": ("chromium-browser",),
    "zen": ("zen-browser", "app.zen_browser.zen"),
}

GAME_CLASS_EXACT: frozenset[str] = frozenset(
    {
        "gamescope",
        "gamescope-wl",
        "wine",
        "explorer.exe",
        "cs2",
        "dota2",
        "tf_linux64",
        "hl2_linux",
        "factorio",
        "stardewvalley",
        "minecraft",
    }
)

GAME_CLASS_PREFIXES: tuple[str, ...] = (
    "steam_app_",
    "steam_proton",
    "gamescope",
    "lutris_",
    "heroic_",
)

GAME_ENV_KEYS: tuple[str, ...] = (
    "SteamAppId",
    "STEAM_COMPAT_APP_ID",
    "LUTRIS_GAME_UUID",
    "HEROIC_APP_NAME",
)

GAME_ANCESTOR_NAMES: frozenset[str] = frozenset(
    {
        "reaper",
        "pressure-vessel",
        "pressure-vessel-wrap",
        "pv-bwrap",
        "wine64-preloader",
        "wine-preloader",
        "wineserver",
        "gamescope",
        "gamemoderun",
    }
)


def read_proc_environ(pid: int) -> dict[str, str]:
    """Read ``/proc/<pid>/environ`` into a ``{key: value}`` dictionary."""
    if pid <= 0:
        return {}
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return {}
    env: dict[str, str] = {}
    for entry in raw.split(b"\x00"):
        if not entry or b"=" not in entry:
            continue
        key_b, val_b = entry.split(b"=", 1)
        key = key_b.decode("utf-8", errors="ignore")
        val = val_b.decode("utf-8", errors="ignore")
        if key:
            env[key] = val
    return env


def read_process_ancestors(pid: int) -> list[str]:
    """Return lowercase process names for ``pid`` and its ancestor chain."""
    if pid <= 0:
        return []
    names: list[str] = []
    try:
        proc = psutil.Process(pid)
        names.append(proc.name().lower())
        for parent in proc.parents():
            try:
                names.append(parent.name().lower())
            except (psutil.Error, OSError):
                continue
    except (psutil.Error, OSError):
        return names
    return names


def matches_app_list(app_class: str, entries: Iterable[str]) -> bool:
    """Case-insensitive safe matcher for Wayland app_id / X11 WM_CLASS strings."""
    normalized = app_class.strip().lower()
    if not normalized:
        return False

    expanded: list[str] = []
    for raw in entries:
        item = raw.strip().lower()
        if not item:
            continue
        expanded.append(item)
        aliases = _ALLOW_ALIASES.get(item)
        if aliases:
            expanded.extend(aliases)

    for entry in expanded:
        if normalized == entry:
            return True
        if normalized.endswith("." + entry):
            return True
        if normalized.startswith(entry + "-") or normalized.startswith(entry + "_"):
            return True
        if "." + entry + "." in normalized:
            return True
    return False


def is_game_window_class(app_class: str) -> bool:
    """Return True if ``app_class`` strongly identifies a game or Wine/Steam title."""
    normalized = app_class.strip().lower()
    if not normalized:
        return False
    if normalized in GAME_CLASS_EXACT:
        return True
    if any(normalized.startswith(prefix) for prefix in GAME_CLASS_PREFIXES):
        return True
    if normalized.endswith(".exe"):
        return True
    return False


class LinuxGameDetector:
    """Linux GameDetector implementation with GameMode D-Bus and /proc heuristics."""

    def __init__(
        self,
        *,
        config: Any = None,
        enable_gamemode_dbus: bool | None = None,
        enable_process_heuristics: bool | None = None,
        restore_debounce_seconds: float | None = None,
        always_allow_apps: Iterable[str] | None = None,
        always_suppress_apps: Iterable[str] | None = None,
        bus: Any | None = None,
        environ_reader: Callable[[int], Mapping[str, str]] | None = None,
        ancestor_reader: Callable[[int], Iterable[str]] | None = None,
        schedule_once: Callable[[float, Callable[[], None]], Any] | None = None,
        cancel_timer: Callable[[Any], None] | None = None,
    ) -> None:
        cfg_allow = _cfg_get(config, "always_allow_apps", DEFAULT_ALWAYS_ALLOW_APPS)
        cfg_suppress = _cfg_get(config, "always_suppress_apps", ())
        cfg_gamemode = _cfg_get(config, "enable_gamemode_dbus", True)
        cfg_heuristics = _cfg_get(config, "enable_process_heuristics", True)
        cfg_debounce = _cfg_get(config, "restore_debounce_seconds", 1.0)

        self._enable_gamemode_dbus: bool = (
            bool(cfg_gamemode) if enable_gamemode_dbus is None else bool(enable_gamemode_dbus)
        )
        self._enable_process_heuristics: bool = (
            bool(cfg_heuristics) if enable_process_heuristics is None else bool(enable_process_heuristics)
        )
        self._restore_debounce_seconds: float = max(
            0.0,
            float(cfg_debounce if restore_debounce_seconds is None else restore_debounce_seconds),
        )
        self._always_allow: tuple[str, ...] = tuple(
            str(a).strip().lower()
            for a in (cfg_allow if always_allow_apps is None else always_allow_apps)
            if str(a).strip()
        )
        self._always_suppress: tuple[str, ...] = tuple(
            str(a).strip().lower()
            for a in (cfg_suppress if always_suppress_apps is None else always_suppress_apps)
            if str(a).strip()
        )

        self._injected_bus = bus
        self._environ_reader = environ_reader or read_proc_environ
        self._ancestor_reader = ancestor_reader or read_process_ancestors
        self._schedule_once = schedule_once or self._glib_schedule_once
        self._cancel_timer = cancel_timer or self._glib_cancel_timer

        self._bus: Any | None = None
        self._gamemode_sub_id: int = 0
        self._gamemode_cancellable: Any | None = None
        self._gamemode_clients: int = 0
        self._active_window: WindowSnapshot | None = None
        self._gaming: bool = False
        self._started: bool = False
        self._on_change: Callable[[bool], None] | None = None
        self._restore_timer_handle: Any | None = None

        # Micro-cache for repeated geometry updates on the same window/pid.
        self._cached_pid_key: tuple[str, int, str] | None = None
        self._cached_pid_is_game: bool = False

    def start(self, on_change: Callable[[bool], None]) -> None:
        """Start monitoring GameMode D-Bus (if enabled) and register callback."""
        self._on_change = on_change
        if self._started:
            return
        self._started = True

        if self._enable_gamemode_dbus:
            self._connect_gamemode_dbus()

        self._recompute_state()

    def stop(self) -> None:
        """Cancel timers and unsubscribe from D-Bus signals."""
        self._cancel_pending_restore()
        self._disconnect_gamemode_dbus()
        self._cached_pid_key = None
        self._started = False

    def update_active_window(self, window: WindowSnapshot | None) -> None:
        """Update the currently active desktop window and re-evaluate gaming state."""
        self._active_window = window
        self._recompute_state()

    def update_config(self, config: Any) -> None:
        """Apply refreshed game-detection config including live GameMode D-Bus toggle."""
        new_gamemode = bool(
            _cfg_get(config, "enable_gamemode_dbus", self._enable_gamemode_dbus)
        )
        self._enable_process_heuristics = bool(
            _cfg_get(config, "enable_process_heuristics", self._enable_process_heuristics)
        )
        self._restore_debounce_seconds = max(
            0.0,
            float(_cfg_get(config, "restore_debounce_seconds", self._restore_debounce_seconds)),
        )
        cfg_allow = _cfg_get(config, "always_allow_apps", DEFAULT_ALWAYS_ALLOW_APPS)
        cfg_suppress = _cfg_get(config, "always_suppress_apps", ())
        self._always_allow = tuple(str(a).strip().lower() for a in cfg_allow if str(a).strip())
        self._always_suppress = tuple(str(a).strip().lower() for a in cfg_suppress if str(a).strip())
        self._cached_pid_key = None

        if new_gamemode != self._enable_gamemode_dbus:
            self._enable_gamemode_dbus = new_gamemode
            if self._started:
                if new_gamemode:
                    self._connect_gamemode_dbus()
                else:
                    self._disconnect_gamemode_dbus()
                    self._gamemode_clients = 0

        self._recompute_state()

    def _disconnect_gamemode_dbus(self) -> None:
        if self._gamemode_cancellable is not None:
            try:
                self._gamemode_cancellable.cancel()
            except Exception:
                logger.debug("Failed to cancel initial GameMode D-Bus query", exc_info=True)
            self._gamemode_cancellable = None

        if self._bus is not None and self._gamemode_sub_id:
            try:
                self._bus.signal_unsubscribe(self._gamemode_sub_id)
            except Exception:
                logger.debug("Failed to unsubscribe from GameMode D-Bus signal", exc_info=True)
            self._gamemode_sub_id = 0

    def set_gamemode_client_count(self, client_count: int) -> None:
        """Update tracked GameMode ``ClientCount`` and re-evaluate gaming state."""
        self._gamemode_clients = max(0, int(client_count))
        self._recompute_state()

    def is_gaming(self) -> bool:
        """Return the current (debounced) gaming suppression state."""
        return self._gaming

    def _evaluate_raw_gaming(self) -> bool:
        window = self._active_window

        # 1. Browser / productivity allowlist ALWAYS wins (never suppress F11 browsers).
        if window is not None and matches_app_list(window.app_class, self._always_allow):
            return False

        # 2. Explicit user suppression overrides.
        if window is not None and matches_app_list(window.app_class, self._always_suppress):
            return True

        # 3. Feral GameMode active client count.
        if self._enable_gamemode_dbus and self._gamemode_clients > 0:
            return True

        # 4. Active window class, /proc/<pid>/environ markers, and process ancestry.
        if window is not None and self._enable_process_heuristics:
            if is_game_window_class(window.app_class):
                return True
            if window.pid > 0 and self._is_game_process(window):
                return True

        return False

    def _is_game_process(self, window: WindowSnapshot) -> bool:
        cache_key = (window.window_id, window.pid, window.app_class)
        if self._cached_pid_key == cache_key:
            return self._cached_pid_is_game

        is_game = False
        env = self._environ_reader(window.pid)
        for key in GAME_ENV_KEYS:
            val = env.get(key)
            if val is not None and str(val).strip() != "":
                is_game = True
                break

        if not is_game:
            ancestors = self._ancestor_reader(window.pid)
            for proc_name in ancestors:
                name_l = str(proc_name).strip().lower()
                if (
                    name_l in GAME_ANCESTOR_NAMES
                    or "pressure-vessel" in name_l
                    or "wine-preloader" in name_l
                    or "wine64-preloader" in name_l
                ):
                    is_game = True
                    break

        self._cached_pid_key = cache_key
        self._cached_pid_is_game = is_game
        return is_game

    def _recompute_state(self) -> None:
        raw_gaming = self._evaluate_raw_gaming()

        if raw_gaming:
            # Entering gaming state suppresses immediately.
            self._cancel_pending_restore()
            if not self._gaming:
                self._gaming = True
                self._emit_change(True)
            return

        # Leaving gaming state uses restore debounce.
        if not self._gaming:
            return

        if self._restore_debounce_seconds <= 0.0:
            self._gaming = False
            self._emit_change(False)
            return

        if self._restore_timer_handle is None:
            self._restore_timer_handle = self._schedule_once(
                self._restore_debounce_seconds,
                self._on_restore_debounce_fired,
            )

    def _on_restore_debounce_fired(self) -> None:
        self._restore_timer_handle = None
        if not self._evaluate_raw_gaming() and self._gaming:
            self._gaming = False
            self._emit_change(False)

    def _cancel_pending_restore(self) -> None:
        if self._restore_timer_handle is not None:
            try:
                self._cancel_timer(self._restore_timer_handle)
            except Exception:
                logger.debug("Failed to cancel restore debounce timer", exc_info=True)
            self._restore_timer_handle = None

    def _emit_change(self, gaming: bool) -> None:
        if self._on_change is not None:
            try:
                self._on_change(gaming)
            except Exception:
                logger.exception("Error in GameDetector on_change callback")

    def _connect_gamemode_dbus(self) -> None:
        try:
            if self._injected_bus is not None:
                self._bus = self._injected_bus
            else:
                self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except GLib.Error as exc:
            logger.warning("Session D-Bus unavailable; GameMode monitoring disabled: %s", exc)
            self._bus = None
            return

        try:
            self._gamemode_sub_id = self._bus.signal_subscribe(
                GAMEMODE_BUS_NAME,
                DBUS_PROPERTIES_INTERFACE,
                "PropertiesChanged",
                GAMEMODE_OBJECT_PATH,
                GAMEMODE_INTERFACE,
                Gio.DBusSignalFlags.NONE,
                self._on_gamemode_properties_changed,
            )
        except Exception as exc:
            logger.warning("Failed to subscribe to GameMode PropertiesChanged: %s", exc)
            self._gamemode_sub_id = 0

        self._query_initial_gamemode_count()

    def _query_initial_gamemode_count(self) -> None:
        if self._bus is None:
            return
        params = GLib.Variant("(ss)", (GAMEMODE_INTERFACE, "ClientCount"))
        if hasattr(self._bus, "call"):
            try:
                self._gamemode_cancellable = Gio.Cancellable()
                self._bus.call(
                    GAMEMODE_BUS_NAME,
                    GAMEMODE_OBJECT_PATH,
                    DBUS_PROPERTIES_INTERFACE,
                    "Get",
                    params,
                    None,
                    Gio.DBusCallFlags.NONE,
                    1000,
                    self._gamemode_cancellable,
                    self._on_initial_gamemode_count_ready,
                )
                return
            except Exception:
                # gamemoded is optional; absence is normal on desktops without active games.
                self._gamemode_clients = 0
                return
        if hasattr(self._bus, "call_sync"):
            try:
                result = self._bus.call_sync(
                    GAMEMODE_BUS_NAME,
                    GAMEMODE_OBJECT_PATH,
                    DBUS_PROPERTIES_INTERFACE,
                    "Get",
                    params,
                    None,
                    Gio.DBusCallFlags.NONE,
                    1000,
                    None,
                )
                unpacked = result.unpack() if hasattr(result, "unpack") else result
                if isinstance(unpacked, tuple) and unpacked:
                    self._gamemode_clients = max(0, int(unpacked[0]))
            except Exception:
                # gamemoded is optional; absence is normal on desktops without active games.
                self._gamemode_clients = 0

    def _on_initial_gamemode_count_ready(
        self,
        source_obj: Any,
        result: Any,
        *_user_data: Any,
    ) -> None:
        self._gamemode_cancellable = None
        if not self._started:
            return
        target = source_obj if source_obj is not None else self._bus
        if target is None or not hasattr(target, "call_finish"):
            return
        try:
            reply = target.call_finish(result)
            unpacked = reply.unpack() if hasattr(reply, "unpack") else reply
            if isinstance(unpacked, tuple) and unpacked:
                self.set_gamemode_client_count(int(unpacked[0]))
        except Exception:
            # gamemoded is optional; absence or cancellation is normal.
            pass

    def _on_gamemode_properties_changed(
        self,
        connection: Any,
        sender_name: str,
        object_path: str,
        interface_name: str,
        signal_name: str,
        parameters: GLib.Variant,
    ) -> None:
        try:
            iface, changed, _invalidated = parameters.unpack()
        except Exception:
            return
        if iface != GAMEMODE_INTERFACE or not isinstance(changed, dict):
            return
        if "ClientCount" in changed:
            try:
                self.set_gamemode_client_count(int(changed["ClientCount"]))
            except (TypeError, ValueError):
                pass

    @staticmethod
    def _glib_schedule_once(delay_seconds: float, callback: Callable[[], None]) -> int:
        delay_ms = max(1, int(round(delay_seconds * 1000.0)))

        def _wrapper() -> bool:
            callback()
            return False

        return int(GLib.timeout_add(delay_ms, _wrapper))

    @staticmethod
    def _glib_cancel_timer(handle: Any) -> None:
        if isinstance(handle, int) and handle > 0:
            GLib.source_remove(handle)


def _cfg_get(config: Any, name: str, default: Any) -> Any:
    if config is None:
        return default
    if isinstance(config, Mapping):
        return config.get(name, default)
    return getattr(config, name, default)
