# Manu Desktop Buddy — Swarm Workstreams

Disjoint ownership plan for executing implementation in **Antigravity CLI `/swarm` mode**. Every worker owns a non-overlapping slice of files and verifies its own tests before handing off to the coordinator.

## Execution Order

1. **Pre-Flight (Coordinator, before spawning workers):**
   - Create `src/manu_buddy/core/models.py` matching `docs/ARCHITECTURE.md` verbatim so all 3 parallel workers import the exact same frozen types from turn 1.
2. **Parallel Wave (3 workers simultaneously, `workspace: "share"`):**
   - `sprites`
   - `core`
   - `linux-platform`
3. **Integration Wave (Coordinator):**
   - Merge worker branches, wire `src/manu_buddy/app.py` and `src/manu_buddy/__main__.py`, run full `pytest -v`, profile CPU/RAM, and run live Wayland verification.

---

## Worker Assignments & File Ownership

### Worker 1: `sprites`
- **Owns:**
  - `tools/slice_sprites.py`
  - `assets/sprites/` (generated PNG frames + `manifest.json`)
  - `assets/previews/` (animated GIF previews)
  - `tests/test_sprites.py`
- **Delivers:**
  - Chroma-key `#00FF00` extraction with green-spill defringing (preserving white paws and whiskers, zero green fringe).
  - Cross-sheet height normalization (`base_height_px = 128`) and baseline alignment per clip (`walk`, `idle_sit`, `groom`, `sleep`, `playful_roll`, plus any newly added sheets: `jump`, `meow`, `react_happy`, `react_irritated`, `dragged`, `fall`, `land`).
  - `falling_and_landing_new` automatically split into `fall` (frames 1–2) and `land` (frames 3–6).
  - Preview GIFs in `assets/previews/<clip>.gif` so the coordinator/user can visually verify smooth loops.
- **Done Criteria:**
  - `python3 tools/slice_sprites.py` succeeds idempotently.
  - `PYTHONPATH=src python3 -m unittest tests/test_sprites.py -v` passes (checks alpha bounds, zero `#00FF00` edge pixels, uniform per-clip frame dimensions, valid `manifest.json`).

### Worker 2: `core`
- **Owns:**
  - `src/manu_buddy/core/config.py`
  - `src/manu_buddy/core/physics.py`
  - `src/manu_buddy/core/animator.py`
  - `src/manu_buddy/core/state_machine.py`
  - `tests/test_core_physics.py`
  - `tests/test_core_state_machine.py`
- **Delivers:**
  - Zero non-stdlib imports anywhere in `src/manu_buddy/core/`.
  - Deterministic `CoreEngine.tick(dt)` driving all 18 `PetState` states, floor vs. fullscreen-browser floor adjustment, window perch eligibility & jump arcs, window-move ride/fall reactivity, click mood escalation (happy vs. irritated), drag-and-drop onto window or floor, snooze walk-off/timer/return, game suppression, and programmatic `ZZZ`/`HEART`/`ANGER` particles.
- **Done Criteria:**
  - `PYTHONPATH=src python3 -m unittest discover -s tests -p "test_core_*.py" -v` passes 100% deterministically (seeded RNG, fixed `dt`).
  - `grep -rnE "^\s*(import|from)\s+(gi|cairo|dbus|dbus_next|psutil|PIL)\b" src/manu_buddy/core/` returns zero matches.

### Worker 3: `linux-platform`
- **Owns:**
  - `src/manu_buddy/platform/__init__.py`
  - `src/manu_buddy/platform/linux/__init__.py`
  - `src/manu_buddy/platform/linux/overlay_gtk4.py`
  - `src/manu_buddy/platform/linux/kwin_bridge.js`
  - `src/manu_buddy/platform/linux/window_tracker_kwin.py`
  - `src/manu_buddy/platform/linux/game_detector_linux.py`
  - `src/manu_buddy/platform/linux/tray_linux.py`
  - `tests/test_game_detector.py`
  - `tests/test_window_tracker.py`
- **Delivers:**
  - `overlay_gtk4.py`: preloads `libgtk4-layer-shell.so.0` before GTK init; `Layer.OVERLAY`, 4-edge anchor, `exclusive_zone=0`, `keyboard_mode=NONE`; Cairo `ImageSurface` sprite cache + dirty-rect rendering; exact `cairo.Region` click-through input mask; left-click, drag gesture, and right-click `Gtk.PopoverMenu` (Snooze `15/30/60/Custom`, Quit).
  - `window_tracker_kwin.py` + `kwin_bridge.js`: session D-Bus `dev.manubuddy.Bridge`, clean KWin script load/unload, graceful fallback when KWin is absent.
  - `game_detector_linux.py`: browser allowlist first, GameMode D-Bus `ClientCount`, `/proc/<pid>/environ` (`SteamAppId`, `STEAM_COMPAT_APP_ID`, `LUTRIS_GAME_UUID`), `psutil` ancestor check, user overrides, 1s restore debounce.
  - `tray_linux.py`: KDE `StatusNotifierItem` D-Bus tray icon (Wake Now, Snooze, Quit).
- **Done Criteria:**
  - `PYTHONPATH=src python3 -m unittest tests/test_game_detector.py tests/test_window_tracker.py -v` passes (explicitly asserting fullscreen Firefox/Chrome → `False`, Elden Ring / CS2 / GameMode → `True`).
  - Import & headless smoke test of `overlay_gtk4.py` and `tray_linux.py` succeeds on Fedora 44.

### Coordinator: `integrator`
- **Owns:**
  - `src/manu_buddy/__init__.py`
  - `src/manu_buddy/__main__.py`
  - `src/manu_buddy/app.py`
  - `src/manu_buddy/core/models.py` (pre-flight)
  - `README.md` / desktop autostart helper
- **Done Criteria:**
  - Full `PYTHONPATH=src python3 -m unittest discover -s tests -v` passes across all test modules.
  - Live Wayland launch verified (`< 75 MB` RSS, `< 2%` CPU roaming, `~0%` CPU snoozed/gaming, click-through verified, KWin script cleanly unloaded on exit).
