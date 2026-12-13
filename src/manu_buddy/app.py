"""Main application wiring CoreEngine to OS platform backends with adaptive ticks."""

from __future__ import annotations

import atexit
from collections.abc import Sequence
from dataclasses import replace
import logging
import math
import os
from pathlib import Path
import sys
import time
from typing import Any, Callable

from manu_buddy.core.animator import (
    SpritePackInfo,
    discover_sprite_packs,
    load_manifest,
)
from manu_buddy.core.config import AppConfig, load_config, save_config_updates
from manu_buddy.core.events import EventBus
from manu_buddy.core.menu import MenuAction, MenuActionKind, MenuState
from manu_buddy.core.models import (
    MonitorInfo,
    PetState,
    Rect,
    RenderFrame,
    ScreenGeometry,
    WindowSnapshot,
)
from manu_buddy.core.state_machine import CoreEngine
from manu_buddy.platform import AppRunner, PlatformBackends, create_backends, create_runner

logger = logging.getLogger(__name__)

_MAX_ACTIVE_DT_S = 0.1
_SNOOZE_TOOLTIP_REFRESH_SECONDS = 30


def _clamp_work_area(screen_rect: Rect, work_area: Rect | None) -> Rect | None:
    """Intersect ``work_area`` with ``screen_rect``; return None if disjoint or empty."""
    if work_area is None or work_area.width <= 0.0 or work_area.height <= 0.0:
        return None
    if screen_rect.width <= 0.0 or screen_rect.height <= 0.0:
        return None
    x0 = max(screen_rect.x, work_area.x)
    y0 = max(screen_rect.y, work_area.y)
    x1 = min(screen_rect.right, work_area.right)
    y1 = min(screen_rect.bottom, work_area.bottom)
    if x1 <= x0 or y1 <= y0:
        return None
    return Rect(x0, y0, x1 - x0, y1 - y0)


def find_manifest_path(explicit: str | Path | None = None) -> Path | None:
    """Locate ``manifest.json`` from explicit path, env, repo/CWD, or installed FHS data dirs."""
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(Path(explicit).expanduser())

    env_data_dir = os.environ.get("MANU_BUDDY_DATA_DIR")
    if env_data_dir:
        base = Path(env_data_dir).expanduser()
        candidates.append(base / "sprites" / "manifest.json")
        candidates.append(base / "manifest.json")

    # PyInstaller frozen bundle (_MEIPASS or portable exe directory)
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        mp = Path(meipass)
        candidates.append(mp / "assets" / "sprites" / "manifest.json")
        candidates.append(mp / "sprites" / "manifest.json")
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / "assets" / "sprites" / "manifest.json")
        candidates.append(exe_dir / "sprites" / "manifest.json")

    # Repo layout: <repo>/src/manu_buddy/app.py -> parents[2] == <repo>
    resolved_file = Path(__file__).resolve()
    if len(resolved_file.parents) > 2:
        candidates.append(resolved_file.parents[2] / "assets" / "sprites" / "manifest.json")
    candidates.append(Path.cwd() / "assets" / "sprites" / "manifest.json")

    xdg_data_dirs = os.environ.get("XDG_DATA_DIRS", "")
    for raw_dir in xdg_data_dirs.split(os.pathsep):
        raw_dir = raw_dir.strip()
        if raw_dir:
            candidates.append(Path(raw_dir).expanduser() / "manu-buddy" / "sprites" / "manifest.json")

    candidates.append(Path("/usr/share/manu-buddy/sprites/manifest.json"))
    candidates.append(Path("/usr/local/share/manu-buddy/sprites/manifest.json"))

    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return None


class ManuBuddyApp:
    """Coordinates CoreEngine, OverlayBackend, WindowTracker, GameDetector, and TrayBackend."""

    def __init__(
        self,
        *,
        config: AppConfig | None = None,
        config_path: str | Path | None = None,
        manifest_path: str | Path | None = None,
        packs_dirs: Sequence[Path] | None = None,
        persist_config: bool | None = None,
        scale_override: float | None = None,
        enable_tray: bool = True,
        enable_kwin: bool = True,
        backends: PlatformBackends | None = None,
        engine: CoreEngine | None = None,
        runner: AppRunner | None = None,
        application_id: str = "dev.manubuddy.App",
        allow_multiple: bool = False,
        seed: int | None = None,
        schedule_ms: Callable[[int, Callable[[], bool]], Any] | None = None,
        schedule_seconds: Callable[[int, Callable[[], bool]], Any] | None = None,
        cancel_source: Callable[[Any], None] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        loaded_cfg = config if config is not None else load_config(config_path)
        if scale_override is not None and scale_override > 0:
            loaded_cfg = replace(loaded_cfg, sprite_scale=float(scale_override))
        self._config: AppConfig = loaded_cfg
        self._config_path: str | Path | None = config_path
        self._persist_config: bool = (config is None) if persist_config is None else bool(persist_config)

        self._default_manifest_path: Path | None = find_manifest_path(manifest_path)
        self._packs_dirs: tuple[Path, ...] | None = tuple(packs_dirs) if packs_dirs is not None else None
        self._available_packs: tuple[SpritePackInfo, ...] = ()
        self._active_pack_id: str = "default"
        self._active_manifest_path: Path | None = self._default_manifest_path

        self._enable_tray: bool = bool(enable_tray)
        self._enable_kwin: bool = bool(enable_kwin)
        self._seed: int | None = seed

        self._backends: PlatformBackends | None = backends
        self._engine: CoreEngine | None = engine
        self._runner: AppRunner | None = runner
        self._events: EventBus = EventBus()
        self._application_id: str = application_id
        self._allow_multiple: bool = bool(allow_multiple)

        self._schedule_ms = schedule_ms
        self._schedule_seconds = schedule_seconds
        self._cancel_source = cancel_source
        self._monotonic: Callable[[], float] = monotonic or time.monotonic

        self._started: bool = False
        self._shutdown_done: bool = False
        self._atexit_registered: bool = False

        self._tick_source: Any | None = None
        self._tick_fps: int = 0
        self._snooze_source: Any | None = None
        self._snooze_timer_is_final: bool = False
        self._last_tick_time: float = self._monotonic()
        self._active_monitor_index: int = self._config.monitor_index
        self._last_menu_state: MenuState | None = None

    @property
    def config(self) -> AppConfig:
        return self._config

    @property
    def engine(self) -> CoreEngine | None:
        return self._engine

    @property
    def backends(self) -> PlatformBackends | None:
        return self._backends

    @property
    def events(self) -> EventBus:
        return self._events

    @property
    def available_packs(self) -> tuple[SpritePackInfo, ...]:
        return self._available_packs

    @property
    def active_pack_id(self) -> str:
        return self._active_pack_id

    @property
    def tick_fps(self) -> int:
        return self._tick_fps

    @property
    def is_tick_running(self) -> bool:
        return self._tick_source is not None

    @property
    def has_snooze_timer(self) -> bool:
        return self._snooze_source is not None

    def _ensure_runner(self) -> AppRunner:
        if self._runner is None:
            self._runner = create_runner(
                application_id=self._application_id,
                allow_multiple=self._allow_multiple,
            )
        return self._runner

    def _ensure_schedulers(self) -> None:
        if (
            self._schedule_ms is not None
            and self._schedule_seconds is not None
            and self._cancel_source is not None
        ):
            return
        runner = self._ensure_runner()
        if self._schedule_ms is None:
            self._schedule_ms = runner.schedule_ms
        if self._schedule_seconds is None:
            self._schedule_seconds = runner.schedule_seconds
        if self._cancel_source is None:
            self._cancel_source = runner.cancel_source

    def _refresh_packs(self) -> None:
        self._available_packs = discover_sprite_packs(
            self._default_manifest_path,
            extra_dirs=self._packs_dirs,
        )

    def _resolve_pack_manifest(self, requested_pack: str) -> tuple[str, Path | None]:
        by_id = {p.pack_id: p for p in self._available_packs}
        if requested_pack in by_id:
            chosen = by_id[requested_pack]
            return chosen.pack_id, chosen.manifest_path
        if requested_pack != "default":
            logger.warning("Configured sprite_pack %r not found; falling back to 'default'", requested_pack)
        if "default" in by_id:
            chosen = by_id["default"]
            return chosen.pack_id, chosen.manifest_path
        if self._available_packs:
            first = self._available_packs[0]
            return first.pack_id, first.manifest_path
        return "default", self._default_manifest_path

    def _persist_updates(self, **updates: Any) -> None:
        if not self._persist_config or not updates:
            return
        save_config_updates(updates, path=self._config_path)

    def start(self, platform_app: Any | None = None, *, gtk_app: Any | None = None) -> None:
        """Initialize backends, CoreEngine, callbacks, and begin adaptive ticking."""
        if self._started:
            return
        self._started = True
        self._shutdown_done = False
        self._ensure_schedulers()
        self._refresh_packs()
        self._active_pack_id, self._active_manifest_path = self._resolve_pack_manifest(
            self._config.sprite_pack
        )

        app_handle = platform_app if platform_app is not None else gtk_app

        if self._backends is None:
            icon_path: str | None = None
            if self._active_manifest_path is not None:
                candidate = self._active_manifest_path.parent / "idle_sit" / "frame_01.png"
                if candidate.is_file():
                    icon_path = str(candidate)
            self._backends = create_backends(
                self._config,
                application=app_handle,
                icon_path=icon_path,
                snooze_presets=self._config.snooze_presets_minutes,
            )

        overlay = self._backends.overlay
        if app_handle is not None and hasattr(overlay, "attach_application"):
            overlay.attach_application(app_handle)

        if self._active_manifest_path is not None:
            overlay.load_manifest(str(self._active_manifest_path))
        else:
            logger.warning("assets/sprites/manifest.json not found; using CoreEngine default manifest metadata")

        if self._config.monitor_index > 0:
            try:
                overlay.set_monitor(self._config.monitor_index)
            except Exception:
                logger.warning(
                    "Failed to select configured monitor_index=%d; using default monitor",
                    self._config.monitor_index,
                    exc_info=True,
                )

        if self._engine is None:
            geometry = overlay.get_screen_geometry()
            self._engine = CoreEngine(
                geometry=geometry,
                manifest=self._active_manifest_path,
                config=self._config,
                seed=self._seed,
            )

        self._wire_callbacks()

        # Start platform subsystems.
        self._backends.game_detector.start(self._on_gaming_changed)
        if self._enable_kwin:
            self._backends.window_tracker.start(self._on_window_change)
        else:
            logger.info("Window tracker disabled (--no-kwin); bottom-of-screen roaming only")

        if self._enable_tray and self._backends.tray is not None:
            self._backends.tray.start()
        elif not self._enable_tray:
            logger.info("System tray icon disabled (--no-tray)")

        if not self._atexit_registered:
            atexit.register(self.shutdown)
            self._atexit_registered = True

        self._last_tick_time = self._monotonic()
        initial_frame = self._engine.get_render_frame()
        self._apply_frame(initial_frame, force_menu_sync=True)

    def _on_activate(self, platform_app: Any) -> None:
        """Handle primary launch or secondary single-instance activation."""
        if self._started:
            if self._engine is not None and self._engine.state in (
                PetState.SNOOZING,
                PetState.SNOOZE_EXIT,
            ):
                logger.info("Secondary activation received while snoozing; waking Manu")
                self._on_wake()
            else:
                logger.info("Secondary activation received; Manu is already running")
            return
        self.start(platform_app=platform_app)

    def run(self) -> int:
        """Run the OS application main loop with single-instance & signal handling."""
        runner = self._ensure_runner()
        return int(
            runner.run(
                on_activate=self._on_activate,
                on_shutdown=self.shutdown,
            )
        )

    def shutdown(self) -> None:
        """Idempotent clean shutdown: stop timers, unload KWin script, stop tray/detectors, quit runner."""
        if self._shutdown_done:
            return
        self._shutdown_done = True
        self._started = False

        self._stop_tick_timer()
        self._stop_snooze_timer()

        if self._backends is not None:
            for name, obj in (
                ("window_tracker", self._backends.window_tracker),
                ("game_detector", self._backends.game_detector),
                ("tray", self._backends.tray),
            ):
                if obj is None:
                    continue
                try:
                    obj.stop()
                except Exception:
                    logger.warning("Error stopping %s during shutdown", name, exc_info=True)

            try:
                self._backends.overlay.close()
            except Exception:
                logger.debug("Error closing overlay during shutdown", exc_info=True)

        if self._runner is not None:
            try:
                self._runner.quit()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Typed callback & declarative menu wiring
    # ------------------------------------------------------------------

    def _wire_callbacks(self) -> None:
        assert self._backends is not None
        overlay = self._backends.overlay
        overlay.set_on_click(self._on_click)
        overlay.set_on_drag_start(self._on_drag_start)
        overlay.set_on_drag_move(self._on_drag_move)
        overlay.set_on_drag_end(self._on_drag_end)
        overlay.set_on_geometry_changed(self._on_geometry_changed)
        overlay.set_on_menu_action(self._on_menu_action)

        tray = self._backends.tray
        if tray is not None:
            tray.set_on_activate(self._on_wake)
            tray.set_on_menu_action(self._on_menu_action)

    def _on_menu_action(self, action: MenuAction) -> None:
        """Unified dispatcher for MenuActions emitted by any overlay or tray menu."""
        kind = action.kind
        if kind == MenuActionKind.WAKE:
            self._on_wake()
        elif kind == MenuActionKind.NAP_NOW:
            self._on_nap_now()
        elif kind == MenuActionKind.DO_TRICK:
            self._on_do_trick(str(action.value))
        elif kind == MenuActionKind.JUMP_TO_WINDOW:
            self._on_jump_to_window()
        elif kind == MenuActionKind.JUMP_DOWN:
            self._on_jump_down()
        elif kind == MenuActionKind.TOGGLE_PERCHING:
            self._on_toggle_perching(bool(action.value))
        elif kind == MenuActionKind.SET_SCALE:
            self._on_set_scale(float(action.value))
        elif kind == MenuActionKind.SELECT_MONITOR:
            self._on_select_monitor(int(action.value))
        elif kind == MenuActionKind.SELECT_PACK:
            self._on_select_pack(str(action.value))
        elif kind == MenuActionKind.SNOOZE:
            self._on_snooze(int(action.value))
        elif kind == MenuActionKind.SNOOZE_CUSTOM:
            if self._backends is not None:
                self._backends.overlay.show_custom_snooze_dialog()
        elif kind == MenuActionKind.RELOAD_CONFIG:
            self._on_reload_config()
        elif kind == MenuActionKind.QUIT:
            self._on_quit()

    def _on_nap_now(self) -> None:
        if self._engine is None:
            return
        if self._engine.nap_now():
            self._last_tick_time = self._monotonic()
            self._apply_frame(self._engine.get_render_frame())

    def _on_do_trick(self, trick_id: str) -> None:
        if self._engine is None:
            return
        if self._engine.do_trick(trick_id):
            self._last_tick_time = self._monotonic()
            self._apply_frame(self._engine.get_render_frame())

    def _on_jump_to_window(self) -> None:
        if self._engine is None:
            return
        if self._engine.jump_to_window_now():
            self._last_tick_time = self._monotonic()
            self._apply_frame(self._engine.get_render_frame())

    def _on_jump_down(self) -> None:
        if self._engine is None:
            return
        if self._engine.jump_down_now():
            self._last_tick_time = self._monotonic()
            self._apply_frame(self._engine.get_render_frame())

    def _on_toggle_perching(self, enabled: bool) -> None:
        if self._engine is None:
            return
        self._engine.set_enable_perching(bool(enabled))
        self._config = self._engine.config
        self._persist_updates(enable_perching=self._config.enable_perching)
        self._last_tick_time = self._monotonic()
        self._apply_frame(self._engine.get_render_frame(), force_menu_sync=True)

    def _on_set_scale(self, scale: float) -> None:
        if self._engine is None:
            return
        self._engine.set_sprite_scale(float(scale))
        self._config = self._engine.config
        self._persist_updates(sprite_scale=self._config.sprite_scale)
        self._apply_frame(self._engine.get_render_frame(), force_menu_sync=True)

    def _on_geometry_changed(self, geometry: ScreenGeometry) -> None:
        if self._engine is None or self._backends is None:
            return
        try:
            self._active_monitor_index = int(self._backends.overlay.get_selected_monitor_index())
        except Exception:
            pass
        self._engine.update_screen_geometry(geometry)
        self._last_tick_time = self._monotonic()
        self._apply_frame(self._engine.get_render_frame(), force_menu_sync=True)

    def _on_select_monitor(self, index: int, *, persist: bool = True) -> None:
        if self._backends is None or self._engine is None:
            return
        try:
            geom = self._backends.overlay.set_monitor(int(index))
        except Exception:
            logger.warning("Failed to switch to monitor %d", index, exc_info=True)
            return
        if isinstance(geom, ScreenGeometry):
            self._active_monitor_index = int(self._backends.overlay.get_selected_monitor_index())
            self._config = replace(self._config, monitor_index=self._active_monitor_index)
            if persist:
                self._persist_updates(monitor_index=self._active_monitor_index)
            self._on_geometry_changed(geom)

    def _apply_pack(self, pack_id: str, manifest_path: Path | None) -> bool:
        if self._backends is None or self._engine is None or manifest_path is None:
            return False
        self._backends.overlay.load_manifest(str(manifest_path))
        manifest = load_manifest(manifest_path)
        self._engine.reload_manifest(manifest)
        self._active_pack_id = pack_id
        self._active_manifest_path = manifest_path
        return True

    def _on_select_pack(self, pack_id: str, *, persist: bool = True) -> None:
        if self._backends is None or self._engine is None:
            return
        self._refresh_packs()
        resolved_id, manifest_path = self._resolve_pack_manifest(pack_id)
        if manifest_path is None:
            return
        self._apply_pack(resolved_id, manifest_path)
        self._config = replace(self._config, sprite_pack=resolved_id)
        self._engine.reload_config(self._config)
        if persist:
            self._persist_updates(sprite_pack=resolved_id)
        self._last_tick_time = self._monotonic()
        self._apply_frame(self._engine.get_render_frame(), force_menu_sync=True)

    def _on_reload_config(self) -> None:
        if self._engine is None or self._backends is None:
            return
        new_cfg = load_config(self._config_path)
        self._config = new_cfg
        self._engine.reload_config(new_cfg)

        try:
            self._backends.game_detector.update_config(new_cfg)
        except Exception:
            logger.warning("Failed to reload game detector config", exc_info=True)

        self._refresh_packs()
        resolved_pack_id, manifest_path = self._resolve_pack_manifest(new_cfg.sprite_pack)
        if manifest_path is not None:
            # Always hot-reload manifest on Reload Config so artist edits take effect immediately.
            self._apply_pack(resolved_pack_id, manifest_path)

        if new_cfg.monitor_index != self._active_monitor_index:
            self._on_select_monitor(new_cfg.monitor_index, persist=False)
            return

        self._last_tick_time = self._monotonic()
        self._apply_frame(self._engine.get_render_frame(), force_menu_sync=True)

    def _list_monitors(self) -> tuple[MonitorInfo, ...]:
        if self._backends is None:
            return ()
        try:
            return tuple(self._backends.overlay.list_monitors())
        except Exception:
            return ()

    def _build_menu_state(self, *, is_snoozing: bool, remaining_seconds: float) -> MenuState:
        assert self._engine is not None and self._backends is not None
        monitors = self._list_monitors()
        try:
            self._active_monitor_index = int(self._backends.overlay.get_selected_monitor_index())
        except Exception:
            pass
        rounded_remaining = (
            float(max(0, int(math.ceil(remaining_seconds)))) if is_snoozing else 0.0
        )
        return MenuState(
            is_snoozing=is_snoozing,
            snooze_remaining_seconds=rounded_remaining,
            is_perched=self._engine.is_perched,
            can_jump_to_window=self._engine.can_jump_to_window,
            enable_perching=self._engine.config.enable_perching,
            sprite_scale=round(self._engine.config.sprite_scale, 2),
            monitors=monitors,
            active_monitor_index=self._active_monitor_index,
            snooze_presets=self._config.snooze_presets_minutes,
            available_packs=tuple((p.pack_id, p.display_name) for p in self._available_packs),
            active_pack=self._active_pack_id,
        )

    def _sync_menu_state(
        self,
        *,
        is_snoozing: bool,
        remaining_seconds: float,
        force: bool = False,
    ) -> None:
        if self._backends is None or self._engine is None:
            return
        state = self._build_menu_state(
            is_snoozing=is_snoozing,
            remaining_seconds=remaining_seconds,
        )
        if not force and state == self._last_menu_state:
            return
        self._last_menu_state = state

        try:
            self._backends.overlay.set_menu_state(state)
        except Exception:
            logger.debug("Failed to sync overlay menu state", exc_info=True)
        if self._backends.tray is not None:
            try:
                self._backends.tray.set_menu_state(state)
            except Exception:
                logger.debug("Failed to sync tray menu state", exc_info=True)

    def _on_click(self, x: float, y: float) -> None:
        if self._engine is None:
            return
        self._engine.on_click(x, y)
        self._apply_frame(self._engine.get_render_frame())

    def _on_drag_start(self, x: float, y: float) -> None:
        if self._engine is None:
            return
        self._engine.on_drag_start(x, y)
        self._apply_frame(self._engine.get_render_frame())

    def _on_drag_move(self, x: float, y: float) -> None:
        if self._engine is None:
            return
        self._engine.on_drag_move(x, y)
        self._apply_frame(self._engine.get_render_frame())

    def _on_drag_end(self, x: float, y: float, vx: float, vy: float) -> None:
        if self._engine is None:
            return
        self._engine.on_drag_end(x, y, vx, vy)
        self._last_tick_time = self._monotonic()
        self._apply_frame(self._engine.get_render_frame())

    def _on_snooze(self, minutes: int) -> None:
        if self._engine is None:
            return
        self._engine.start_snooze(minutes)
        self._last_tick_time = self._monotonic()
        self._apply_frame(self._engine.get_render_frame())

    def _on_wake(self) -> None:
        if self._engine is None:
            return
        self._stop_snooze_timer()
        self._engine.wake_now()
        self._last_tick_time = self._monotonic()
        self._apply_frame(self._engine.get_render_frame())

    def _on_quit(self) -> None:
        self.shutdown()

    def _on_window_change(self, window: WindowSnapshot | None, work_area: Rect | None) -> None:
        if self._backends is None or self._engine is None:
            return

        effective_work_area: Rect | None = None
        if work_area is not None:
            self._backends.overlay.set_work_area(work_area)
            # Clamp work_area into Manu's monitor bounds so a second monitor's
            # panel never shifts Manu's floor.
            effective_work_area = _clamp_work_area(self._engine.geometry.screen, work_area)

        # Evaluate game suppression before updating pet behavior so games hide immediately.
        self._backends.game_detector.update_active_window(window)
        visible_windows = self._backends.window_tracker.get_visible_windows()
        self._engine.update_window(
            window,
            effective_work_area,
            visible_windows=visible_windows or None,
        )
        self._apply_frame(self._engine.get_render_frame())

    def _on_gaming_changed(self, is_gaming: bool) -> None:
        if self._engine is None:
            return
        now = self._monotonic()
        if not is_gaming and self._engine.state == PetState.GAME_HIDDEN:
            elapsed = max(0.0, now - self._last_tick_time)
            if elapsed > 0.0:
                self._engine.tick(elapsed)
        self._engine.set_gaming(is_gaming)
        self._last_tick_time = now
        self._apply_frame(self._engine.get_render_frame())

    # ------------------------------------------------------------------
    # Adaptive tick & snooze timer loop
    # ------------------------------------------------------------------

    def _on_tick(self) -> bool:
        if not self._started or self._engine is None:
            self._tick_source = None
            self._tick_fps = 0
            return False

        now = self._monotonic()
        dt = min(_MAX_ACTIVE_DT_S, max(0.0, now - self._last_tick_time))
        self._last_tick_time = now

        prev_fps = self._tick_fps
        frame = self._engine.tick(dt)
        self._apply_frame(frame)

        # Return True only if the current timer is still active at the same FPS.
        return self._tick_source is not None and self._tick_fps == prev_fps

    def _on_snooze_timer_fired(self) -> bool:
        is_final = self._snooze_timer_is_final
        self._snooze_source = None
        self._snooze_timer_is_final = False
        if not self._started or self._engine is None:
            return False

        now = self._monotonic()
        elapsed = max(0.0, now - self._last_tick_time)
        self._last_tick_time = now

        if self._engine.state == PetState.SNOOZING:
            remaining = self._engine.snooze_remaining_seconds
            if is_final or elapsed >= remaining:
                # Advance by at least remaining seconds so snooze completes cleanly.
                advance_dt = max(elapsed, remaining)
            else:
                advance_dt = elapsed
            frame = self._engine.tick(advance_dt)
            self._apply_frame(frame)
        return False

    def _apply_frame(self, frame: RenderFrame, *, force_menu_sync: bool = False) -> None:
        if self._backends is None or self._engine is None:
            return

        self._backends.overlay.render(frame)
        events = self._engine.drain_events()
        if events:
            self._events.publish(events)

        is_snoozing = frame.state == PetState.SNOOZING
        self._sync_menu_state(
            is_snoozing=is_snoozing,
            remaining_seconds=self._engine.snooze_remaining_seconds if is_snoozing else 0.0,
            force=force_menu_sync,
        )

        if frame.target_fps <= 0:
            self._stop_tick_timer()
            if is_snoozing:
                self._ensure_snooze_timer(self._engine.snooze_remaining_seconds)
            else:
                self._stop_snooze_timer()
            return

        self._stop_snooze_timer()
        if self._tick_source is None or self._tick_fps != frame.target_fps:
            self._start_tick_timer(frame.target_fps)

    def _start_tick_timer(self, fps: int) -> None:
        self._stop_tick_timer()
        assert self._schedule_ms is not None
        interval_ms = max(16, int(round(1000.0 / max(1, fps))))
        self._tick_fps = int(fps)
        self._tick_source = self._schedule_ms(interval_ms, self._on_tick)

    def _stop_tick_timer(self) -> None:
        if self._tick_source is not None and self._cancel_source is not None:
            try:
                self._cancel_source(self._tick_source)
            except Exception:
                pass
        self._tick_source = None
        self._tick_fps = 0

    def _ensure_snooze_timer(self, remaining_seconds: float) -> None:
        if self._snooze_source is not None:
            return
        assert self._schedule_seconds is not None
        remaining_ceil = max(1, int(math.ceil(max(0.0, remaining_seconds))))
        if remaining_ceil <= _SNOOZE_TOOLTIP_REFRESH_SECONDS:
            delay_s = remaining_ceil
            self._snooze_timer_is_final = True
        else:
            delay_s = _SNOOZE_TOOLTIP_REFRESH_SECONDS
            self._snooze_timer_is_final = False
        self._snooze_source = self._schedule_seconds(delay_s, self._on_snooze_timer_fired)

    def _stop_snooze_timer(self) -> None:
        if self._snooze_source is not None and self._cancel_source is not None:
            try:
                self._cancel_source(self._snooze_source)
            except Exception:
                pass
        self._snooze_source = None
        self._snooze_timer_is_final = False
