"""Automated unit tests for the native Windows 11 Win32 backend (runnable on Linux & Windows)."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from PIL import Image

from manu_buddy.app import find_manifest_path
from manu_buddy.core.config import AppConfig, GameDetectionConfig, default_config_path
from manu_buddy.core.models import (
    Facing,
    Particle,
    ParticleKind,
    Rect,
    RenderFrame,
    WindowSnapshot,
)
from manu_buddy.platform import (
    create_game_detector,
    create_overlay,
    create_platform_backends,
    create_runner,
    create_tray,
    create_window_tracker,
)
from manu_buddy.platform.windows import win32_api as w32
from manu_buddy.platform.windows.game_detector_win32 import (
    WindowsGameDetector,
    evaluate_windows_game_signals,
    is_windows_game_executable,
    matches_windows_app_list,
)
from manu_buddy.platform.windows.overlay_win32 import (
    WindowsOverlayBackend,
    compute_drag_velocity,
    compute_layered_bounds,
    draw_particles_on_image,
)
from manu_buddy.platform.windows.tray_win32 import format_tray_tooltip
from manu_buddy.platform.windows.window_tracker_win32 import (
    extract_process_stem,
    is_ignored_win32_window,
    is_rect_fullscreen_on_monitor,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
MANIFEST_PATH = REPO_ROOT / "assets" / "sprites" / "manifest.json"


def _make_window(
    app_class: str,
    *,
    pid: int = 1234,
    fullscreen: bool = False,
    minimized: bool = False,
) -> WindowSnapshot:
    return WindowSnapshot(
        window_id="0x1234",
        title=f"{app_class} window",
        app_class=app_class,
        pid=pid,
        frame=Rect(0.0, 0.0, 1920.0, 1080.0),
        is_fullscreen=fullscreen,
        is_maximized=False,
        is_minimized=minimized,
        is_normal=True,
    )


class TestWindowsPlatformFactory(unittest.TestCase):
    def test_factory_creates_all_windows_backends(self) -> None:
        runner = create_runner(platform_name="windows")
        backends = create_platform_backends(
            AppConfig(), platform_name="windows", application=runner
        )
        self.assertEqual(type(backends.overlay).__name__, "WindowsOverlayBackend")
        self.assertEqual(type(backends.window_tracker).__name__, "WindowsWindowTracker")
        self.assertEqual(type(backends.game_detector).__name__, "WindowsGameDetector")
        self.assertEqual(type(backends.tray).__name__, "WindowsTrayIcon")

        self.assertEqual(type(create_overlay(platform_name="windows")).__name__, "WindowsOverlayBackend")
        self.assertEqual(type(create_window_tracker(platform_name="windows")).__name__, "WindowsWindowTracker")
        self.assertEqual(type(create_game_detector(platform_name="windows")).__name__, "WindowsGameDetector")
        self.assertEqual(type(create_tray(platform_name="windows")).__name__, "WindowsTrayIcon")


class TestWin32ImageAndOverlayHelpers(unittest.TestCase):
    def test_rgba_to_premultiplied_bgra_channel_order_and_premultiply(self) -> None:
        img = Image.new("RGBA", (3, 1))
        img.putpixel((0, 0), (200, 100, 50, 255))  # opaque
        img.putpixel((1, 0), (200, 100, 50, 128))  # ~50% alpha
        img.putpixel((2, 0), (255, 255, 255, 0))   # fully transparent

        bgra = w32.pil_rgba_to_premultiplied_bgra(img)
        self.assertEqual(len(bgra), 12)
        # Pixel 0: B=50, G=100, R=200, A=255
        self.assertEqual(tuple(bgra[0:4]), (50, 100, 200, 255))
        # Pixel 1: premultiplied channels must never exceed alpha (128)
        b1, g1, r1, a1 = bgra[4:8]
        self.assertEqual(a1, 128)
        self.assertLessEqual(b1, a1)
        self.assertLessEqual(g1, a1)
        self.assertLessEqual(r1, a1)
        self.assertTrue(95 <= r1 <= 105)
        # Pixel 2: all zero
        self.assertEqual(tuple(bgra[8:12]), (0, 0, 0, 0))

    def test_layered_bounds_expand_to_include_particles(self) -> None:
        frame = RenderFrame(
            visible=True,
            clip_name="sleep",
            frame_index=0,
            x=500.0,
            y=900.0,
            width=150.0,
            height=100.0,
            facing=Facing.RIGHT,
            particles=(
                Particle(kind=ParticleKind.ZZZ, x=580.0, y=860.0, alpha=0.8, scale=1.0),
            ),
        )
        bx, by, bw, bh = compute_layered_bounds(frame)
        self.assertLess(by, 900)
        self.assertGreaterEqual(bx + bw, 650)
        self.assertGreaterEqual(by + bh, 1000)

        canvas = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
        draw_particles_on_image(canvas, frame.particles, bx, by)
        self.assertIsNotNone(canvas.getchannel("A").getbbox())

    def test_drag_velocity_ignores_stale_pause_and_clamps_fast_throw(self) -> None:
        stale_samples = [(1.00, 100.0, 200.0), (1.02, 200.0, 100.0)]
        self.assertEqual(compute_drag_velocity(stale_samples, now=1.20), (0.0, 0.0))

        fast_samples = [(1.00, 100.0, 200.0), (1.02, 300.0, 160.0)]
        vx, vy = compute_drag_velocity(fast_samples, now=1.03)
        self.assertEqual(vx, 2400.0)
        self.assertLess(vy, 0.0)

    def test_overlay_loads_real_manifest_and_caches_bgra(self) -> None:
        overlay = WindowsOverlayBackend()
        overlay.load_manifest(str(MANIFEST_PATH))
        bgra_r = overlay._get_premultiplied_bgra("walk", 0, Facing.RIGHT, 158, 108)
        bgra_l = overlay._get_premultiplied_bgra("walk", 0, Facing.LEFT, 158, 108)
        self.assertIsNotNone(bgra_r)
        self.assertIsNotNone(bgra_l)
        assert bgra_r is not None and bgra_l is not None
        self.assertEqual(len(bgra_r), 158 * 108 * 4)
        self.assertNotEqual(bgra_r, bgra_l)  # directional clip flipped horizontally

        # Non-existent clip resolves gracefully via fallback/default
        fallback_bgra = overlay._get_premultiplied_bgra("nonexistent_clip", 0, Facing.RIGHT, 64, 64)
        self.assertIsNotNone(fallback_bgra)


class TestWindowsWindowTrackerHelpers(unittest.TestCase):
    def test_extract_process_stem(self) -> None:
        self.assertEqual(extract_process_stem(r"C:\Program Files\Mozilla Firefox\firefox.exe"), "firefox")
        self.assertEqual(extract_process_stem(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"), "msedge")
        self.assertEqual(extract_process_stem(""), "")

    def test_ignored_windows_filtered_cleanly(self) -> None:
        self.assertTrue(
            is_ignored_win32_window(
                class_name="Shell_TrayWnd", process_stem="explorer", ex_style=0, is_visible=True, is_cloaked=False
            )
        )
        self.assertTrue(
            is_ignored_win32_window(
                class_name="ApplicationFrameWindow", process_stem="calc", ex_style=0, is_visible=True, is_cloaked=True
            )
        )
        self.assertTrue(
            is_ignored_win32_window(
                class_name="Tooltip", process_stem="code", ex_style=w32.WS_EX_TOOLWINDOW, is_visible=True, is_cloaked=False
            )
        )
        self.assertFalse(
            is_ignored_win32_window(
                class_name="Chrome_WidgetWin_1", process_stem="msedge", ex_style=0, is_visible=True, is_cloaked=False
            )
        )

    def test_fullscreen_detection_on_monitor(self) -> None:
        mon = Rect(0.0, 0.0, 2560.0, 1440.0)
        self.assertTrue(is_rect_fullscreen_on_monitor(Rect(0.0, 0.0, 2560.0, 1440.0), mon))
        self.assertFalse(is_rect_fullscreen_on_monitor(Rect(0.0, 0.0, 2560.0, 1392.0), mon))
        self.assertFalse(is_rect_fullscreen_on_monitor(Rect(0.0, 0.0, 2560.0, 1440.0), mon, is_minimized=True))


class TestWindowsGameDetector(unittest.TestCase):
    def test_fullscreen_browsers_never_suppressed_even_with_d3d_flag(self) -> None:
        cfg = AppConfig().game_detection
        for browser in ("firefox", "chrome", "msedge", "brave", "msedge.exe", "vivaldi"):
            win = _make_window(browser, fullscreen=True)
            self.assertFalse(
                evaluate_windows_game_signals(
                    window=win,
                    allow_apps=cfg.always_allow_apps,
                    suppress_apps=cfg.always_suppress_apps,
                    notification_state=w32.QUNS_RUNNING_D3D_FULL_SCREEN,
                    enable_process_heuristics=True,
                ),
                f"Browser {browser} must never be suppressed",
            )

    def test_game_detection_signals_and_launcher_exclusions(self) -> None:
        cfg = AppConfig().game_detection
        self.assertTrue(matches_windows_app_list("msedge.exe", cfg.always_allow_apps))
        self.assertTrue(is_windows_game_executable("eldenring"))
        self.assertTrue(is_windows_game_executable("MyGame-Win64-Shipping"))
        self.assertTrue(
            is_windows_game_executable(
                "custom_game", r"D:\Games\SteamLibrary\steamapps\common\Hades\x64\Hades.exe"
            )
        )
        # Launchers inside game directories must NOT hide Manu
        self.assertFalse(
            is_windows_game_executable("steamwebhelper", r"C:\Program Files (x86)\Steam\steamwebhelper.exe")
        )
        self.assertFalse(
            is_windows_game_executable(
                "epicgameslauncher", r"C:\Program Files (x86)\Epic Games\Launcher\EpicGamesLauncher.exe"
            )
        )

        # Native D3D exclusive fullscreen hides unknown game executable
        self.assertTrue(
            evaluate_windows_game_signals(
                window=_make_window("unknown_engine", fullscreen=True),
                allow_apps=cfg.always_allow_apps,
                suppress_apps=(),
                notification_state=w32.QUNS_RUNNING_D3D_FULL_SCREEN,
            )
        )

    def test_restore_debounce_prevents_flicker(self) -> None:
        scheduled: dict[int, tuple[int, object]] = {}
        next_id = [1]

        def schedule_ms(delay_ms: int, cb: object) -> int:
            tid = next_id[0]
            next_id[0] += 1
            scheduled[tid] = (delay_ms, cb)
            return tid

        def cancel_source(tid: int) -> None:
            scheduled.pop(tid, None)

        quns_state = [w32.QUNS_ACCEPTS_NOTIFICATIONS]
        events: list[bool] = []
        cfg = AppConfig(game_detection=GameDetectionConfig(restore_debounce_seconds=1.0))
        detector = WindowsGameDetector(
            config=cfg,
            schedule_ms=schedule_ms,
            cancel_source=cancel_source,
            notification_state_reader=lambda: quns_state[0],
            exe_path_reader=lambda _pid: "",
        )
        detector.start(events.append)

        # Launch Elden Ring -> suppresses immediately
        detector.update_active_window(_make_window("eldenring", fullscreen=True))
        self.assertTrue(detector.is_gaming())
        self.assertEqual(events, [True])

        # Switch to Notepad -> still suppressed until 1.0s debounce timer fires
        detector.update_active_window(_make_window("notepad", fullscreen=False))
        self.assertTrue(detector.is_gaming())
        self.assertEqual(events, [True])

        # Fire the 1000ms debounce timer
        debounce_entries = [(tid, cb) for tid, (ms, cb) in scheduled.items() if ms == 1000]
        self.assertEqual(len(debounce_entries), 1)
        debounce_entries[0][1]()
        self.assertFalse(detector.is_gaming())
        self.assertEqual(events, [True, False])
        detector.stop()


class TestWindowsTrayAndFrozenPaths(unittest.TestCase):
    def test_tray_tooltip_formatting(self) -> None:
        self.assertEqual(format_tray_tooltip(False), "Manu Desktop Buddy")
        self.assertEqual(format_tray_tooltip(True, 125.0), "Manu Desktop Buddy (Snoozing - 3m left)")
        self.assertEqual(format_tray_tooltip(True, 42.0), "Manu Desktop Buddy (Snoozing - 42s left)")

    def test_frozen_meipass_manifest_discovery_and_windows_config_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            mp_manifest = tmp_path / "assets" / "sprites" / "manifest.json"
            mp_manifest.parent.mkdir(parents=True)
            mp_manifest.write_text("{}", encoding="utf-8")

            with mock.patch.object(sys, "_MEIPASS", str(tmp_path), create=True):
                found = find_manifest_path()
                self.assertEqual(found, mp_manifest.resolve())

            portable_exe = tmp_path / "manu-buddy.exe"
            portable_exe.write_bytes(b"")
            portable_cfg = tmp_path / "config.toml"
            portable_cfg.write_text("sprite_scale = 1.0\n", encoding="utf-8")

            with (
                mock.patch.object(sys, "platform", "win32"),
                mock.patch.object(sys, "frozen", True, create=True),
                mock.patch.object(sys, "executable", str(portable_exe)),
                mock.patch.dict(os.environ, {"APPDATA": str(tmp_path / "roaming")}, clear=False),
            ):
                self.assertEqual(default_config_path(), portable_cfg.resolve())
                portable_cfg.unlink()
                self.assertEqual(
                    default_config_path(),
                    tmp_path / "roaming" / "manu-buddy" / "config.toml",
                )


if __name__ == "__main__":
    unittest.main()
