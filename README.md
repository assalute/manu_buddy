# Manu Desktop Buddy

<p align="center">
  <img src="assets/previews/walk.gif" alt="Manu walking" height="115" />
  <img src="assets/previews/react_happy.gif" alt="Manu happy" height="125" />
  <img src="assets/previews/groom.gif" alt="Manu grooming" height="125" />
  <img src="assets/previews/playful_roll.gif" alt="Manu rolling playfully" height="95" />
  <img src="assets/previews/sleep.gif" alt="Manu sleeping" height="100" />
</p>

A lightweight, living desktop pet featuring **Manu** for **Linux Wayland (KDE Plasma 6 / KWin)**, architected with a pure-Python core for future Windows and macOS ports.

- Transparent click-through GTK4 Layer Shell overlay (`Layer.OVERLAY`, works over F11 fullscreen web browsers)
- Event-driven KWin 6 window tracking (Manu can jump onto active windows, ride gentle drags, and fall/land when windows move fast or close)
- Smart game suppression (auto-hides during Steam/Proton/Wine/Lutris/Gamescope/GameMode games without ever hiding for fullscreen Firefox/Chrome/Brave)
- Adaptive tick rate (`60 FPS` in motion, `4–15 FPS` stationary/sleeping, `0 FPS` while snoozing or hidden during games)

## Quick Start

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
- **Right-click Manu:** Open context menu with **Snooze** (`15 min`, `30 min`, `60 min`, `Custom...`) and **Quit**.
- **KDE System Tray Icon:** Left-click or open the menu to **Wake Manu Now**, **Snooze** (`15/30/60 min`, `Custom...`), or **Quit**.

## Configuration (`~/.config/manu-buddy/config.toml`)

```toml
sprite_scale = 1.0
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
