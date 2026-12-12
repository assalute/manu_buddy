"""Smart Windows 11 game detection that never blocks fullscreen browsers.

Evaluation priority (strict):
1. Browser / productivity allowlist -> NEVER suppress (even when F11 fullscreen).
2. User ``always_suppress_apps`` -> suppress immediately.
3. Native ``SHQueryUserNotificationState() == QUNS_RUNNING_D3D_FULL_SCREEN``.
4. Windows game process heuristics (known game executables, Unreal ``-win64-shipping``
   binaries, or executables installed under Steam/Epic/Riot/Xbox/GOG/Ubisoft/EA/Battle.net
   game libraries).

Entering gaming state suppresses immediately; leaving gaming state uses the
configured ``restore_debounce_seconds`` (default 1.0 s) to avoid flicker.
"""

from __future__ import annotations

import ctypes
import logging
from collections.abc import Callable, Iterable
from typing import Any

from manu_buddy.core.config import DEFAULT_ALWAYS_ALLOW_APPS
from manu_buddy.core.models import WindowSnapshot
from manu_buddy.platform.windows import win32_api as w32
from manu_buddy.platform.windows.window_tracker_win32 import (
    extract_process_stem,
    query_process_image_path,
)

logger = logging.getLogger(__name__)

_WIN_ALLOW_ALIASES: dict[str, tuple[str, ...]] = {
    "brave-browser": ("brave",),
    "google-chrome": ("chrome",),
    "chromium": ("chromium-browser",),
    "microsoft-edge": ("msedge", "edge"),
    "zen": ("zen-browser",),
    "firefox": ("firefox-nightly", "firefox-esr"),
}

WINDOWS_GAME_EXE_EXACT: frozenset[str] = frozenset(
    {
        "cs2",
        "csgo",
        "dota2",
        "eldenring",
        "cyberpunk2077",
        "bg3",
        "bg3_dx11",
        "factorio",
        "stardewvalley",
        "hl2",
        "tf_win64",
        "overwatch",
        "r5apex",
        "destiny2",
        "helldivers2",
        "league of legends",
        "valorant",
        "gta5",
        "rdr2",
        "witcher3",
        "starfield",
        "palworld",
        "minecraft",
        "minecraft.windows",
    }
)

WINDOWS_GAME_EXE_SUFFIXES: tuple[str, ...] = (
    "-win64-shipping",
    "-win32-shipping",
    "_dx12",
    "_dx11",
    "_vulkan",
)

# Substrings inside normalized lowercase executable path (forward-slash separated)
WINDOWS_GAME_LIBRARY_PATH_MARKERS: tuple[str, ...] = (
    "/steamapps/common/",
    "/epic games/",
    "/riot games/",
    "/xboxgames/",
    "/gog galaxy/games/",
    "/gog games/",
    "/ubisoft game launcher/games/",
    "/ea games/",
    "/origin games/",
    "/rockstar games/",
    "/battle.net/",
)

# Launchers/helpers living inside game library dirs that are NOT games themselves
WINDOWS_GAME_LIBRARY_IGNORE_STEMS: frozenset[str] = frozenset(
    {
        "steam",
        "steamwebhelper",
        "epicgameslauncher",
        "riotclientservices",
        "riotclientux",
        "gogclient",
        "galaxyclient",
        "upc",
        "ubisoftconnect",
        "eadesktop",
        "battle.net",
        "launcher",
        "crashhandler",
        "crashreporter",
    }
)

_D3D_POLL_INTERVAL_MS = 1500


def _normalize_exe_token(raw: str) -> str:
    token = raw.strip().lower()
    if token.endswith(".exe"):
        token = token[:-4]
    return token


def matches_windows_app_list(app_class: str, entries: Iterable[str]) -> bool:
    """Case-insensitive matcher for Windows process stems (ignoring optional .exe suffix)."""
    normalized = _normalize_exe_token(app_class)
    if not normalized:
        return False

    expanded: list[str] = []
    for raw in entries:
        item = _normalize_exe_token(raw)
        if not item:
            continue
        expanded.append(item)
        aliases = _WIN_ALLOW_ALIASES.get(item)
        if aliases:
            expanded.extend(aliases)

    for entry in expanded:
        if normalized == entry:
            return True
        if normalized.startswith(entry + "-") or normalized.startswith(entry + "_"):
            return True
    return False


def is_windows_game_executable(app_class: str, exe_path: str = "") -> bool:
    """Return True if process name or install path strongly identifies a Windows game."""
    stem = _normalize_exe_token(app_class) or extract_process_stem(exe_path)
    if not stem or stem in WINDOWS_GAME_LIBRARY_IGNORE_STEMS:
        return False

    if stem in WINDOWS_GAME_EXE_EXACT:
        return True
    if any(stem.endswith(suffix) for suffix in WINDOWS_GAME_EXE_SUFFIXES):
        return True

    if exe_path:
        norm_path = exe_path.strip().replace("\\", "/").lower()
        if any(marker in norm_path for marker in WINDOWS_GAME_LIBRARY_PATH_MARKERS):
            return True
    return False


def query_user_notification_state() -> int | None:
    """Call Win32 SHQueryUserNotificationState(), returning QUNS_* int or None."""
    if not w32.IS_WINDOWS:
        return None
    w32.ensure_win32_bound()
    state = ctypes.c_int(0)
    try:
        hr = w32.shell32.SHQueryUserNotificationState(ctypes.byref(state))
        if hr == 0:
            return int(state.value)
    except Exception:
        logger.debug("SHQueryUserNotificationState failed", exc_info=True)
    return None


def evaluate_windows_game_signals(
    *,
    window: WindowSnapshot | None,
    allow_apps: Iterable[str],
    suppress_apps: Iterable[str],
    notification_state: int | None,
    enable_process_heuristics: bool = True,
    exe_path: str = "",
) -> bool:
    """Pure decision function implementing strict browser-first Windows game suppression."""
    active_class = window.app_class if (window is not None and not window.is_minimized) else ""

    # 1. Browser / productivity allowlist ALWAYS wins (never hide for F11 fullscreen browser!)
    if active_class and matches_windows_app_list(active_class, allow_apps):
        return False

    # 2. Explicit user suppression list
    if active_class and matches_windows_app_list(active_class, suppress_apps):
        return True

    # 3. Native Windows Direct3D / Vulkan exclusive fullscreen state
    if notification_state == w32.QUNS_RUNNING_D3D_FULL_SCREEN:
        return True

    # 4. Game executable & library-directory heuristics (catches borderless-fullscreen Win11 games)
    if enable_process_heuristics and active_class:
        if is_windows_game_executable(active_class, exe_path):
            return True

    return False


class WindowsGameDetector:
    """Event-driven + lightweight D3D-state ``GameDetector`` for Windows 11."""

    def __init__(
        self,
        config: Any = None,
        *,
        schedule_ms: Callable[[int, Callable[[], bool]], Any] | None = None,
        cancel_source: Callable[[Any], None] | None = None,
        notification_state_reader: Callable[[], int | None] | None = None,
        exe_path_reader: Callable[[int], str] | None = None,
    ) -> None:
        gd_cfg = getattr(config, "game_detection", config)
        self._enable_process_heuristics: bool = bool(
            getattr(gd_cfg, "enable_process_heuristics", True)
        )
        self._restore_debounce_seconds: float = max(
            0.0, float(getattr(gd_cfg, "restore_debounce_seconds", 1.0))
        )
        allow_raw = getattr(gd_cfg, "always_allow_apps", DEFAULT_ALWAYS_ALLOW_APPS)
        self._allow_apps: tuple[str, ...] = tuple(allow_raw) if allow_raw else DEFAULT_ALWAYS_ALLOW_APPS
        suppress_raw = getattr(gd_cfg, "always_suppress_apps", ())
        self._suppress_apps: tuple[str, ...] = tuple(suppress_raw) if suppress_raw else ()

        self._schedule_ms = schedule_ms
        self._cancel_source = cancel_source
        self._read_notification_state = notification_state_reader or query_user_notification_state
        self._read_exe_path = exe_path_reader or query_process_image_path

        self._on_change: Callable[[bool], None] | None = None
        self._active_window: WindowSnapshot | None = None
        self._exe_path_cache: dict[int, str] = {}
        self._is_gaming: bool = False
        self._started: bool = False
        self._poll_source: Any = None
        self._debounce_source: Any = None

    def start(self, on_change: Callable[[bool], None]) -> None:
        if self._started:
            return
        self._on_change = on_change
        self._started = True

        if self._schedule_ms is not None:
            self._poll_source = self._schedule_ms(_D3D_POLL_INTERVAL_MS, self._on_poll_tick)
        self._reevaluate()

    def stop(self) -> None:
        self._started = False
        self._on_change = None
        self._cancel_debounce()
        if self._poll_source is not None and self._cancel_source is not None:
            try:
                self._cancel_source(self._poll_source)
            except Exception:
                pass
        self._poll_source = None
        self._exe_path_cache.clear()

    def is_gaming(self) -> bool:
        return self._is_gaming

    def update_active_window(self, window: WindowSnapshot | None) -> None:
        self._active_window = window
        if len(self._exe_path_cache) > 64:
            self._exe_path_cache.clear()
        self._reevaluate()

    def update_config(self, config: Any) -> None:
        """Apply refreshed game-detection config without restarting polling."""
        gd_cfg = getattr(config, "game_detection", config)
        self._enable_process_heuristics = bool(
            getattr(gd_cfg, "enable_process_heuristics", self._enable_process_heuristics)
        )
        self._restore_debounce_seconds = max(
            0.0,
            float(getattr(gd_cfg, "restore_debounce_seconds", self._restore_debounce_seconds)),
        )
        allow_raw = getattr(gd_cfg, "always_allow_apps", DEFAULT_ALWAYS_ALLOW_APPS)
        self._allow_apps = tuple(allow_raw) if allow_raw else DEFAULT_ALWAYS_ALLOW_APPS
        suppress_raw = getattr(gd_cfg, "always_suppress_apps", ())
        self._suppress_apps = tuple(suppress_raw) if suppress_raw else ()
        self._exe_path_cache.clear()
        self._reevaluate()

    def _on_poll_tick(self) -> bool:
        if not self._started:
            self._poll_source = None
            return False
        self._reevaluate()
        return True

    def _get_exe_path(self, pid: int) -> str:
        if pid <= 0:
            return ""
        cached = self._exe_path_cache.get(pid)
        if cached is not None:
            return cached
        path = self._read_exe_path(pid)
        self._exe_path_cache[pid] = path
        return path

    def _cancel_debounce(self) -> None:
        if self._debounce_source is not None and self._cancel_source is not None:
            try:
                self._cancel_source(self._debounce_source)
            except Exception:
                pass
        self._debounce_source = None

    def _reevaluate(self) -> None:
        exe_path = ""
        if self._active_window is not None and self._active_window.pid > 0:
            exe_path = self._get_exe_path(self._active_window.pid)

        quns = self._read_notification_state()
        raw_gaming = evaluate_windows_game_signals(
            window=self._active_window,
            allow_apps=self._allow_apps,
            suppress_apps=self._suppress_apps,
            notification_state=quns,
            enable_process_heuristics=self._enable_process_heuristics,
            exe_path=exe_path,
        )

        if raw_gaming:
            self._cancel_debounce()
            if not self._is_gaming:
                self._is_gaming = True
                self._emit_change(True)
            return

        if not self._is_gaming:
            self._cancel_debounce()
            return

        # Leaving gaming state: apply restore debounce if timer available
        if self._restore_debounce_seconds <= 0.0 or self._schedule_ms is None:
            self._cancel_debounce()
            self._is_gaming = False
            self._emit_change(False)
            return

        if self._debounce_source is None:
            delay_ms = max(50, int(round(self._restore_debounce_seconds * 1000.0)))
            self._debounce_source = self._schedule_ms(delay_ms, self._on_restore_debounce_fired)

    def _on_restore_debounce_fired(self) -> bool:
        self._debounce_source = None
        if not self._started:
            return False
        exe_path = ""
        if self._active_window is not None and self._active_window.pid > 0:
            exe_path = self._get_exe_path(self._active_window.pid)
        quns = self._read_notification_state()
        still_gaming = evaluate_windows_game_signals(
            window=self._active_window,
            allow_apps=self._allow_apps,
            suppress_apps=self._suppress_apps,
            notification_state=quns,
            enable_process_heuristics=self._enable_process_heuristics,
            exe_path=exe_path,
        )
        if not still_gaming and self._is_gaming:
            self._is_gaming = False
            self._emit_change(False)
        return False

    def _emit_change(self, is_gaming: bool) -> None:
        if self._on_change is not None:
            try:
                self._on_change(is_gaming)
            except Exception:
                logger.exception("Error invoking game detector callback")
