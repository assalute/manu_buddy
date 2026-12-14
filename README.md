<div align="center">

# 🐾 Manu Desktop Buddy

**A lightweight, living pixel-art desktop pet featuring Manu — for Linux Wayland (KDE Plasma 6 / KWin) and Windows 11.**

[![Version](https://img.shields.io/badge/release-v1.0.0-blue?style=flat-square)](https://github.com/assalute/manu_buddy/releases)
[![Linux Wayland](https://img.shields.io/badge/Linux-KDE%20Plasma%206%20Wayland-1D99F3?style=flat-square&logo=kde&logoColor=white)](#fedora-linux-kde-plasma-6-wayland)
[![Windows 11](https://img.shields.io/badge/Windows-11%20Portable-0078D6?style=flat-square&logo=windows11&logoColor=white)](#windows-11-portable-zip)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/License-MIT-green?style=flat-square)](LICENSE)

<p>
  <img src="assets/previews/walk.gif" alt="Manu walking" height="110" />
  <img src="assets/previews/react_happy.gif" alt="Manu happy" height="115" />
  <img src="assets/previews/groom.gif" alt="Manu grooming" height="115" />
  <img src="assets/previews/stretch.gif" alt="Manu stretching" height="115" />
  <img src="assets/previews/playful_roll.gif" alt="Manu rolling playfully" height="95" />
  <img src="assets/previews/sleep.gif" alt="Manu sleeping" height="90" />
</p>

*Roams your desktop, leaps onto open windows, naps while you work, stays visible over fullscreen browsers, and disappears automatically with ~0% CPU when you launch a game.*

</div>

---

## ✨ Highlights

- **Living Animations & Smooth Chaining:** 18 hand-tuned pixel-art animation clips (12-frame 4-beat walk, zoomies gallop, big stretch, yawn, behind-the-ear grooming, 15-frame playful roll with roll-back-to-feet recovery, jump, fall, land, sleep, meow, and reactions) with full left/right mirroring, pose-bridge transitions, and orientation-aware chaining.
- **Window Perching & Multi-Window Awareness:** Jumps onto visible windows, rides window drags, respects Z-order occlusion and fullscreen apps, and performs full perched behaviors (nap, groom, stretch, yawn, playful roll, meow, and window-to-window zoomies).
- **Interactive & Expressive:** Left-click to pet Manu (hearts when happy, grumpy if poked repeatedly or woken from a nap), drag & drop by the scruff with gravity/landing physics, subtle circadian energy shifts, and customizable calm apps.
- **Click-Through Overlay & Smart Game Suppression:** Runs on Wayland Layer Shell (`Layer.OVERLAY`) and native Win32 layered windows — stays visible over F11 fullscreen web browsers while automatically hiding with ~0% CPU during Steam/Proton/Wine/Lutris/Heroic/Gamescope/GameMode and Windows D3D/Epic/Xbox/Riot games.
- **Lightweight & Configurable:** Adaptive tick rate (`60 FPS` motion, `4–15 FPS` idle/sleep, `0 FPS` snoozing/hidden), right-click & system tray controls (Do Trick menu, Nap, Jump, Floor Only, Size, Monitor selector, Snooze presets/custom timer), custom sprite-pack hot-reload (Manifest v2), and persistent `config.toml`.
- **Easy Packaging:** Native **Fedora 44 `.noarch.rpm`** and portable **Windows 11 `.zip`** (zero Python install required).

---

## 🚀 Quick Start

### Windows 11 (Portable `.zip`)

Zero Python install required — just unzip and run:

1. Download [**dist/manu-buddy-1.0.0-win64-portable.zip**](dist/manu-buddy-1.0.0-win64-portable.zip) (click **Raw** / **Download raw file**).
2. Extract the `manu-buddy` folder anywhere and double-click **`manu-buddy.exe`**.
3. *(Optional)* Run `manu-buddy.exe --install-autostart` to launch on Windows login, or place a portable config next to the executable with `manu-buddy.exe --init-config --config config.toml`.

### Fedora Linux (KDE Plasma 6 Wayland)

Run straight from source:

```bash
PYTHONPATH=src python3 -m manu_buddy
```

Or build and install as a native Fedora `.noarch.rpm` (built cleanly inside an ephemeral rootless Podman container that cleans up after itself):

```bash
# Build dist/manu-buddy-*.noarch.rpm (+ clean-room dnf install verification)
./packaging/rpm/build_rpm.sh --smoke-install --remove-image

# Install system-wide (adds KDE launcher entry, icon, and `manu-buddy` command)
sudo dnf install ./dist/manu-buddy-*.noarch.rpm

# Optional: generate ~/.config/manu-buddy/config.toml and enable KDE login autostart
manu-buddy --init-config
manu-buddy --install-autostart
```

> **Tip:** Uninstall anytime with `sudo dnf remove manu-buddy`.

---

## 🎮 Controls & Interactions

| Input | Action |
|---|---|
| **Left-click Manu** | Pet Manu (`REACT_HAPPY` + floating hearts). Poking rapidly or waking Manu from a nap triggers a grumpy reaction (`REACT_IRRITATED`). |
| **Left-click & Drag** | Pick Manu up by the scruff and drop him onto the floor or any visible window top edge. |
| **Right-click Manu / Tray Icon** | **Wake Manu Now** (while snoozing), **Take a Nap**, **Do Trick** *(Big Stretch, Sleepy Yawn, Zoomies!, Playful Roll, Meow, Groom)*, **Jump to Window / Jump Down**, **Floor Only**, **Size** *(75% / 100% / 125%)*, **Monitor** selector, **Snooze** *(15 / 30 / 60 min or Custom)*, **Reload Config**, and **Quit**. |

---

## ⚙️ Configuration & CLI

<details>
<summary><strong>CLI Options & First-Time Autostart Setup</strong></summary>

| Flag | Description |
|---|---|
| `--config <path>` | Load a custom TOML config file (defaults to `~/.config/manu-buddy/config.toml`) |
| `--scale <float>` | Override Manu's sprite scale multiplier (e.g. `--scale 1.25`) |
| `--no-tray` | Disable the KDE StatusNotifierItem system tray icon |
| `--no-kwin` | Disable the KWin 6 window-tracking bridge (bottom-of-screen roaming only) |
| `--debug` | Enable verbose debug logging |
| `--init-config` | Write a commented default config file (add `--force` to overwrite) |
| `--install-autostart` | Launch Manu automatically on KDE Plasma / Windows login |
| `--uninstall-autostart` | Remove login autostart entry |

```bash
# From source:
PYTHONPATH=src python3 -m manu_buddy --init-config
PYTHONPATH=src python3 -m manu_buddy --install-autostart
PYTHONPATH=src python3 -m manu_buddy --uninstall-autostart
```

</details>

<details>
<summary><strong>Example <code>~/.config/manu-buddy/config.toml</code></strong></summary>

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

</details>

<details>
<summary><strong>Building Packages, Regenerating Sprites & Running Tests</strong></summary>

```bash
# Rebuild portable Windows .zip from Linux (ephemeral Podman + Wine)
./packaging/windows/build_windows.sh --remove-image

# Or natively on Windows 11 (PowerShell)
.\packaging\windows\build_windows.ps1

# Re-slice all transparent PNG clips, manifest.json, and preview GIFs
python3 tools/slice_sprites.py

# Run full test suite (stdlib unittest, zero external test deps)
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

</details>

---

## 🧪 Feedback & Testing

Tried Manu on your KDE Plasma 6 or Windows 11 setup? Bug reports, multi-monitor feedback, game-detection edge cases, and trick/animation ideas are always welcome via [GitHub Issues](https://github.com/assalute/manu_buddy/issues)!
