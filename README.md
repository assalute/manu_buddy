# Manu Desktop Buddy

<p align="center">
  <img src="assets/previews/walk.gif" alt="Manu walking" height="115" />
  <img src="assets/previews/react_happy.gif" alt="Manu happy" height="125" />
  <img src="assets/previews/groom.gif" alt="Manu grooming" height="125" />
  <img src="assets/previews/playful_roll.gif" alt="Manu rolling playfully" height="95" />
  <img src="assets/previews/sleep.gif" alt="Manu sleeping" height="100" />
</p>

A lightweight, living desktop pet featuring **Manu** for **Linux Wayland (KDE Plasma 6 / KWin)** and **Windows 11**, architected with a pure-Python core for cross-platform portability.

- Transparent click-through overlay (GTK4 Layer Shell `Layer.OVERLAY` on Linux Wayland; native Win32 `UpdateLayeredWindow` on Windows 11 — works over F11 fullscreen web browsers)
- Event-driven active-window tracking (KWin 6 D-Bus bridge on Linux; `SetWinEventHook` + DWM bounds on Windows 11 — Manu jumps onto active windows, rides gentle drags, and falls/lands when windows move fast or close)
- Smart game suppression (auto-hides during Steam/Proton/Wine/Lutris/Gamescope/GameMode & Windows D3D/Steam/Epic/Xbox/Riot games without ever hiding for fullscreen Firefox/Chrome/Edge/Brave)
- Adaptive tick rate (`60 FPS` in motion, `4–15 FPS` stationary/sleeping, `0 FPS` while snoozing or hidden during games)

## Quick Start

### Windows 11 (Portable `.zip`)

1. Download [dist/manu-buddy-1.0.0-win64-portable.zip](dist/manu-buddy-1.0.0-win64-portable.zip) (click **Raw** / **Download raw file**).
2. Extract the `manu-buddy` folder anywhere and double-click `manu-buddy.exe` (zero Python install required).
3. Optional: run `manu-buddy.exe --install-autostart` to start with Windows, or place a `config.toml` next to `manu-buddy.exe` (`manu-buddy.exe --init-config --config config.toml`) for portable config.

To rebuild the portable Windows `.zip` yourself from Linux (ephemeral rootless Podman + Wine) or Windows:

```bash
# On Linux (deletes container and image afterward)
./packaging/windows/build_windows.sh --remove-image
```

```powershell
# Or natively on Windows 11
.\packaging\windows\build_windows.ps1
```

### Install as a Native Fedora RPM Package (`dnf`)

Build the `.noarch.rpm` cleanly inside an ephemeral rootless Podman container (automatically deleted after the build so nothing is left on your system):

```bash
# Build dist/manu-buddy-*.noarch.rpm (+ clean-room dnf install verification)
./packaging/rpm/build_rpm.sh --smoke-install --remove-image

# Install system-wide via dnf (adds KDE launcher entry, icon, and `manu-buddy` command)
sudo dnf install ./dist/manu-buddy-*.noarch.rpm

# Optional: enable login autostart and create ~/.config/manu-buddy/config.toml
manu-buddy --init-config
manu-buddy --install-autostart

# Uninstall cleanly anytime
sudo dnf remove manu-buddy
```

### Run Directly From Source

```bash
PYTHONPATH=src python3 -m manu_buddy
```

### CLI Options

| Flag | Description |
|---|---|
| `--config <path>` | Load a custom TOML config file (defaults to `~/.config/manu-buddy/config.toml`) |
| `--scale <float>` | Override Manu's sprite scale multiplier (e.g. `--scale 1.25`) |
| `--no-tray` | Disable the KDE StatusNotifierItem system tray icon |
| `--no-kwin` | Disable the KWin 6 window-tracking bridge (bottom-of-screen roaming only) |
| `--debug` | Enable verbose debug logging |
| `--init-config` | Write a commented default config file to `~/.config/manu-buddy/config.toml` (add `--force` to overwrite) |
| `--install-autostart` | Create `~/.config/autostart/manu-buddy.desktop` to launch Manu automatically on KDE Plasma login |
| `--uninstall-autostart` | Remove `~/.config/autostart/manu-buddy.desktop` |

### First-Time Setup & Login Autostart

```bash
# Generate a commented default config file
PYTHONPATH=src python3 -m manu_buddy --init-config

# Start Manu automatically on KDE Plasma login
PYTHONPATH=src python3 -m manu_buddy --install-autostart

# Remove login autostart entry
PYTHONPATH=src python3 -m manu_buddy --uninstall-autostart
```

## Controls

- **Left-click Manu:** Pet/poke Manu (`REACT_HAPPY` + floating hearts; clicking rapidly or waking Manu from sleep triggers `REACT_IRRITATED` + anger marks).
- **Left-click & drag:** Pick Manu up by the scruff and drop Manu onto the floor or an eligible window top edge.
- **Right-click Manu / System Tray Icon:** **Wake Manu Now** (when snoozing), **Take a Nap**, **Do Trick** (**Big Stretch**, **Sleepy Yawn**, **Zoomies!**, **Playful Roll**, **Meow**, **Groom**), **Jump to Window / Jump Down**, **Floor Only (No Perching)**, **Size** (`Small 75%` / `Medium 100%` / `Large 125%`), **Monitor** selector (multi-monitor setups), **Snooze** (`15 / 30 / 60 min`, `Custom...`), **Reload Config**, and **Quit**.

## Configuration (`~/.config/manu-buddy/config.toml`)

```toml
sprite_scale = 1.0
sprite_pack = "default"
render_filter = "auto"
enable_perching = true
snooze_presets_minutes = [15, 30, 60]
irritated_click_threshold = 3
irritated_window_seconds = 4.0

[game_detection]
enable_gamemode_dbus = true
enable_process_heuristics = true
restore_debounce_seconds = 1.0
always_allow_apps = [
    "firefox", "chromium", "google-chrome", "brave-browser",
    "vivaldi", "zen", "librewolf", "opera", "microsoft-edge", "epiphany"
]
always_suppress_apps = []
```

## Regenerating Sprites & Running Tests

```bash
# Re-slice all transparent PNG clips, manifest.json, and preview GIFs
python3 tools/slice_sprites.py

# Run full test suite (stdlib unittest)
PYTHONPATH=src python3 -m unittest discover -s tests -v
```
