# Manu Desktop Buddy — Agent Guide

Lightweight, living desktop pet featuring Manu on **Linux Wayland (KDE Plasma 6 / KWin)**, architected for future **Windows** and **macOS** ports.

## Stack & Target Environment

- **Runtime:** Python 3.14, GTK4 (`Gtk 4.0`, `Gdk 4.0`), `Gtk4LayerShell 1.0`, `pycairo`, `Pillow`, `psutil`, `Gio.DBus` (all system-installed on Fedora 44).
- **Target footprint:** `< 75 MB` RSS, `< 2%` CPU while roaming, `~0%` CPU (all animation timers stopped) while `SNOOZING` or `GAME_HIDDEN`.

## Reference Docs (Read When Your Branch Touches Them)

- **Interfaces, data contracts, D-Bus schema, sprite manifest, state machine:** read [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) before writing or modifying any module interface, D-Bus payload, or sprite manifest.
- **Swarm file ownership & parallel workstreams:** read [docs/SWARM_WORKSTREAMS.md](docs/SWARM_WORKSTREAMS.md) before starting a `/swarm` assignment so you only edit files owned by your workstream.
- **Sprite generation prompts (human reference):** [docs/SPRITE_PROMPTS.md](docs/SPRITE_PROMPTS.md).

## Non-Negotiable Invariants

1. **Pure Core Boundary:** Keep `src/manu_buddy/core/` pure Python standard library (`dataclasses`, `enum`, `math`, `random`, `tomllib`, `typing`). Inject all OS capabilities through the `Protocol` interfaces in `src/manu_buddy/core/models.py`. Zero imports of `gi`, `cairo`, `dbus`, `psutil`, or `PIL` inside `core/`.
2. **GTK4 Layer-Shell Preload Order:** Call `ctypes.CDLL("libgtk4-layer-shell.so.0")` **before** `gi.require_version("Gtk", "4.0")` or any GTK initialization in `src/manu_buddy/platform/linux/overlay_gtk4.py` (otherwise `zwlr_layer_shell_v1` silently fails to bind).
3. **Click-Through Overlay Mask:** Configure the Wayland layer surface on `Layer.OVERLAY` (so Manu accompanies F11-fullscreen web browsers), anchored to all 4 edges with `exclusive_zone = -1` (spanning the full output without reserving panel space) and `keyboard_mode = NONE`. On every movement or visibility change, call `Gdk.Surface.set_input_region(cairo.Region(manu_rect))` (or an empty region when hidden) so clicks outside Manu always pass straight to the desktop.
4. **Smart Game Suppression (Never Block Fullscreen Browsers):** Evaluate the browser/productivity allowlist **before** game signals. Suppress only on verified gaming signals (`com.feralinteractive.GameMode` `ClientCount > 0`, Steam/Proton/Wine/Lutris/Heroic/Gamescope window classes or `/proc/<pid>/environ` `SteamAppId`/`STEAM_COMPAT_APP_ID`, or user `always_suppress_apps`). Unmap the overlay and stop all tick timers while `GAME_HIDDEN`.
5. **Event-Driven Window Tracking & Clean Shutdown:** Receive KWin active-window updates via the ephemeral D-Bus bridge script (`org.kde.KWin /Scripting`). Unload the KWin script cleanly on normal exit, `SIGINT`, and `SIGTERM`.
6. **Adaptive Tick Rate & Dirty Drawing:** Pre-decode sprites into Cairo `ImageSurface`s at startup. Tick at `60 FPS` during motion/physics, `4–15 FPS` during stationary/sleeping loops, and `0 FPS` when hidden or snoozing.
7. **Graceful Sprite Fallbacks:** If any optional sprite clip is missing from `assets/sprites/manifest.json`, map cleanly to an existing fallback clip instead of crashing.

## Verification Commands

Run from repo root before reporting any workstream done:

```bash
# Slice/refresh sprites from generated_sprite_templates/*_new.{jpeg,png}
python3 tools/slice_sprites.py

# Run full automated test suite (built-in unittest, no external deps)
PYTHONPATH=src python3 -m unittest discover -s tests -v

# Verify pure-core boundary (must output nothing)
grep -rnE "^\s*(import|from)\s+(gi|cairo|dbus|dbus_next|psutil|PIL)\b" src/manu_buddy/core/ || true

# Launch live app on KDE Wayland
PYTHONPATH=src python3 -m manu_buddy
```
