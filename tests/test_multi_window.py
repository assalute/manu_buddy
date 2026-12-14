"""Unit tests for multi-window landing, occlusion, perching, and Z-order tracking."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

from manu_buddy.core.models import PetState, Rect, ScreenGeometry, WindowSnapshot
from manu_buddy.core.physics import (
    find_landing_surface,
    find_unoccluded_perch_segments,
    is_point_occluded,
)
from manu_buddy.core.state_machine import CoreEngine
from manu_buddy.platform.linux.window_tracker_kwin import (
    KWinWindowTracker,
    parse_window_payload_with_windows,
)


def _geom() -> ScreenGeometry:
    return ScreenGeometry(
        screen=Rect(0.0, 0.0, 1920.0, 1080.0),
        work_area=Rect(0.0, 0.0, 1920.0, 1032.0),
    )


def _win(
    wid: str,
    x: float,
    y: float,
    width: float = 550.0,
    height: float = 420.0,
    *,
    is_maximized: bool = False,
    is_minimized: bool = False,
    is_fullscreen: bool = False,
) -> WindowSnapshot:
    return WindowSnapshot(
        window_id=wid,
        title=wid,
        app_class=wid,
        pid=100,
        frame=Rect(x, y, width, height),
        is_fullscreen=is_fullscreen,
        is_maximized=is_maximized,
        is_minimized=is_minimized,
        is_normal=True,
    )


class TestMultiWindowPhysicsAndOcclusion(unittest.TestCase):
    def test_lands_on_non_active_visible_window(self) -> None:
        geom = _geom()
        active = _win("win-left", 80.0, 320.0, 520.0, 420.0)
        other = _win("win-right", 960.0, 440.0, 560.0, 400.0)

        surface = find_landing_surface(
            foot_x=1220.0,
            prev_foot_y=420.0,
            next_foot_y=455.0,
            floor_y=geom.work_area.bottom,
            active_window=active,
            sprite_width=136.0,
            sprite_height=134.0,
            geometry=geom,
            candidate_windows=(active, other),
        )
        self.assertIsNotNone(surface)
        assert surface is not None
        self.assertEqual(surface.kind, "window")
        self.assertEqual(surface.window_id, "win-right")
        self.assertAlmostEqual(surface.y, 440.0)

    def test_occluded_back_window_edge_does_not_catch_fall_but_exposed_edge_does(self) -> None:
        geom = _geom()
        front = _win("front", 300.0, 240.0, 600.0, 500.0)  # covers x=300..900, y=240..740
        back = _win("back", 250.0, 480.0, 1200.0, 400.0)   # top at y=480; x=900..1450 exposed

        self.assertTrue(is_point_occluded(600.0, 480.0, (front,)))
        self.assertFalse(is_point_occluded(1180.0, 480.0, (front,)))

        # Occluded middle of back window -> passes through (returns None before floor)
        occluded_hit = find_landing_surface(
            foot_x=600.0,
            prev_foot_y=460.0,
            next_foot_y=500.0,
            floor_y=geom.work_area.bottom,
            active_window=front,
            sprite_width=136.0,
            sprite_height=134.0,
            geometry=geom,
            candidate_windows=(front, back),
        )
        self.assertIsNone(occluded_hit)

        # Exposed right side of back window -> lands cleanly on back window
        exposed_hit = find_landing_surface(
            foot_x=1180.0,
            prev_foot_y=460.0,
            next_foot_y=500.0,
            floor_y=geom.work_area.bottom,
            active_window=front,
            sprite_width=136.0,
            sprite_height=134.0,
            geometry=geom,
            candidate_windows=(front, back),
        )
        self.assertIsNotNone(exposed_hit)
        assert exposed_hit is not None
        self.assertEqual(exposed_hit.window_id, "back")
        self.assertAlmostEqual(exposed_hit.y, 480.0)

        segments = find_unoccluded_perch_segments(back, (front,), 136.0, geometry=geom)
        self.assertEqual(len(segments), 1)
        self.assertGreater(segments[0][0], 900.0)
        self.assertLess(segments[0][1], 1450.0)

    def test_stacked_windows_pick_highest_visible_edge(self) -> None:
        geom = _geom()
        upper = _win("upper", 400.0, 320.0, 600.0, 200.0)
        lower = _win("lower", 350.0, 340.0, 700.0, 400.0)
        surface = find_landing_surface(
            foot_x=650.0,
            prev_foot_y=300.0,
            next_foot_y=360.0,
            floor_y=geom.work_area.bottom,
            active_window=lower,
            sprite_width=136.0,
            sprite_height=134.0,
            geometry=geom,
            candidate_windows=(lower, upper),
        )
        self.assertIsNotNone(surface)
        assert surface is not None
        self.assertEqual(surface.window_id, "upper")
        self.assertAlmostEqual(surface.y, 320.0)


class TestMultiWindowCoreEngine(unittest.TestCase):
    def test_drop_onto_non_active_window_perches_and_survives_focus_change(self) -> None:
        geom = _geom()
        engine = CoreEngine(geometry=geom, seed=42)
        win_a = _win("win-a", 80.0, 300.0, 540.0, 400.0)
        win_b = _win("win-b", 960.0, 440.0, 560.0, 400.0)
        engine.update_window(win_a, visible_windows=(win_a, win_b))

        # Drag Manu above non-active win_b and drop
        engine.on_drag_start(1220.0, 200.0)
        engine.on_drag_move(1220.0, 200.0)
        engine.on_drag_end(1220.0, 200.0, 0.0, 0.0)

        for _ in range(120):
            engine.tick(1 / 60)
            if engine.state == PetState.PERCHED_IDLE:
                break

        self.assertEqual(engine.state, PetState.PERCHED_IDLE)
        self.assertEqual(engine.perched_window_id, "win-b")
        self.assertAlmostEqual(engine.foot_y, 440.0)

        # Clicking win_a (still active) or bringing win_c in front elsewhere keeps Manu on win_b
        win_c = _win("win-c", 60.0, 260.0, 520.0, 380.0)
        engine.update_window(win_c, visible_windows=(win_c, win_a, win_b))
        self.assertEqual(engine.state, PetState.PERCHED_IDLE)
        self.assertEqual(engine.perched_window_id, "win-b")

        # Moving a window in front of win_b to cover Manu's perch causes him to fall
        covering = _win("win-c", 900.0, 240.0, 700.0, 500.0)
        engine.update_window(covering, visible_windows=(covering, win_a, win_b))
        self.assertEqual(engine.state, PetState.FALLING)

    def test_closing_upper_window_drops_manu_onto_lower_window(self) -> None:
        geom = _geom()
        engine = CoreEngine(geometry=geom, seed=7)
        upper = _win("upper", 500.0, 300.0, 560.0, 260.0)
        lower = _win("lower", 480.0, 620.0, 620.0, 320.0)
        engine.update_window(upper, visible_windows=(upper, lower))

        # Drop above upper (dragged scruff anchor puts feet ~162px below cursor, so y=100 -> feet at ~262 < 300)
        engine.on_drag_start(780.0, 100.0)
        engine.on_drag_end(780.0, 100.0, 0.0, 0.0)
        for _ in range(120):
            engine.tick(1 / 60)
            if engine.state == PetState.PERCHED_IDLE:
                break
        self.assertEqual(engine.perched_window_id, "upper")

        # Upper window closes -> Manu falls and lands cleanly on lower window!
        engine.update_window(lower, visible_windows=(lower,))
        self.assertEqual(engine.state, PetState.FALLING)
        for _ in range(120):
            engine.tick(1 / 60)
            if engine.state == PetState.PERCHED_IDLE:
                break
        self.assertEqual(engine.state, PetState.PERCHED_IDLE)
        self.assertEqual(engine.perched_window_id, "lower")
        self.assertAlmostEqual(engine.foot_y, 620.0)

    def test_can_perch_on_non_active_window_when_active_is_maximized(self) -> None:
        geom = _geom()
        engine = CoreEngine(geometry=geom, seed=3)
        max_win = _win("max", 0.0, 0.0, 1920.0, 1032.0, is_maximized=True)
        floating = _win("float", 900.0, 360.0, 560.0, 400.0)
        # Floating window is in front of maximized backdrop
        engine.update_window(max_win, visible_windows=(floating, max_win))
        self.assertTrue(engine._can_perch_on_any_window())
        picked = engine._pick_jump_target_window()
        self.assertIsNotNone(picked)
        assert picked is not None
        self.assertEqual(picked[0].window_id, "float")

    def test_fullscreen_window_blocks_perching_and_drops_perched_manu(self) -> None:
        geom = _geom()
        engine = CoreEngine(geometry=geom, seed=12)
        behind = _win("behind", 200.0, 260.0, 1200.0, 700.0)
        ghostty_fs = _win(
            "ghostty-fs",
            0.0,
            0.0,
            1920.0,
            1080.0,
            is_fullscreen=True,
        )

        # First perch Manu on `behind` while visible
        engine.update_window(behind, visible_windows=(behind,))
        engine.on_drag_start(600.0, 60.0)
        engine.on_drag_end(600.0, 60.0, 0.0, 0.0)
        for _ in range(120):
            engine.tick(1 / 60)
            if engine.state == PetState.PERCHED_IDLE:
                break
        self.assertEqual(engine.perched_window_id, "behind")

        # Ghostty goes fullscreen over `behind` -> Manu drops immediately and cannot perch on `behind`
        engine.update_window(ghostty_fs, visible_windows=(ghostty_fs, behind))
        self.assertEqual(engine.state, PetState.FALLING)
        self.assertFalse(engine._can_perch_on_any_window())
        self.assertFalse(engine.can_jump_to_window)

        # Falling lands on fullscreen floor (1080.0), NEVER back onto `behind` (260.0)
        for _ in range(180):
            engine.tick(1 / 60)
            if engine.state == PetState.SITTING_IDLE:
                break
        self.assertIsNone(engine.perched_window_id)
        self.assertAlmostEqual(engine.foot_y, 1080.0)
        self.assertFalse(engine.jump_to_window_now())


class TestKWinMultiWindowPayload(unittest.TestCase):
    def test_parse_payload_with_z_ordered_windows_and_tracker_getter(self) -> None:
        payload = json.dumps(
            {
                "has_window": True,
                "window_id": "w1",
                "title": "Front",
                "app_class": "konsole",
                "pid": 111,
                "x": 100,
                "y": 300,
                "width": 600,
                "height": 400,
                "is_fullscreen": False,
                "is_maximized": False,
                "is_minimized": False,
                "is_normal": True,
                "work_area": {"x": 0, "y": 0, "width": 1920, "height": 1036},
                "windows": [
                    {
                        "window_id": "w1",
                        "app_class": "konsole",
                        "x": 100,
                        "y": 300,
                        "width": 600,
                        "height": 400,
                        "is_fullscreen": False,
                        "is_maximized": False,
                        "is_minimized": False,
                        "is_normal": True,
                    },
                    {
                        "window_id": "w2",
                        "app_class": "firefox",
                        "x": 900,
                        "y": 420,
                        "width": 700,
                        "height": 480,
                        "is_fullscreen": False,
                        "is_maximized": False,
                        "is_minimized": False,
                        "is_normal": True,
                    },
                ],
            }
        )
        snap, wa, visible = parse_window_payload_with_windows(payload)
        self.assertIsNotNone(snap)
        self.assertIsNotNone(wa)
        self.assertEqual([w.window_id for w in visible], ["w1", "w2"])

        tracker = KWinWindowTracker()
        self.assertTrue(tracker.handle_payload(payload))
        self.assertEqual([w.window_id for w in tracker.get_visible_windows()], ["w1", "w2"])

    def test_tracker_filters_out_own_process_pid_from_visible_windows(self) -> None:
        own_pid = os.getpid()
        payload = json.dumps(
            {
                "has_window": True,
                "window_id": "w1",
                "title": "Ghostty",
                "app_class": "com.mitchellh.ghostty",
                "pid": 4942,
                "x": 200,
                "y": 300,
                "width": 800,
                "height": 600,
                "is_fullscreen": False,
                "is_maximized": False,
                "is_minimized": False,
                "is_normal": True,
                "work_area": {"x": 0, "y": 0, "width": 2560, "height": 1440},
                "windows": [
                    {
                        "window_id": "overlay",
                        "app_class": "python3.14",
                        "pid": own_pid,
                        "x": 0,
                        "y": 0,
                        "width": 2560,
                        "height": 1440,
                        "is_fullscreen": False,
                        "is_maximized": False,
                        "is_minimized": False,
                        "is_normal": True,
                    },
                    {
                        "window_id": "w1",
                        "app_class": "com.mitchellh.ghostty",
                        "pid": 4942,
                        "x": 200,
                        "y": 300,
                        "width": 800,
                        "height": 600,
                        "is_fullscreen": False,
                        "is_maximized": False,
                        "is_minimized": False,
                        "is_normal": True,
                    },
                ],
            }
        )
        tracker = KWinWindowTracker()
        self.assertTrue(tracker.handle_payload(payload))
        self.assertEqual([w.window_id for w in tracker.get_visible_windows()], ["w1"])

    def test_kwin_bridge_excludes_overlay_skip_taskbar_and_zero_opacity_windows(self) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node runtime unavailable")

        js_path = Path(__file__).resolve().parents[1] / "src/manu_buddy/platform/linux/kwin_bridge.js"
        harness = r"""
const fs = require("fs");
const vm = require("vm");

const calls = [];
function makeSignal() {
    const fns = [];
    return {
        connect(fn) { fns.push(fn); },
        disconnect(fn) { const i = fns.indexOf(fn); if (i >= 0) fns.splice(i, 1); },
        emit(...args) { fns.slice().forEach(fn => fn(...args)); }
    };
}
function makeWin(opts) {
    return Object.assign({
        internalId: "w",
        caption: "Win",
        resourceClass: "app",
        resourceName: "app",
        desktopFileName: "",
        pid: 100,
        frameGeometry: { x: 200, y: 300, width: 700, height: 500 },
        fullScreen: false,
        minimized: false,
        normalWindow: true,
        specialWindow: false,
        skipTaskbar: false,
        layer: 2,
        opacity: 1,
        onAllDesktops: true,
        frameGeometryChanged: makeSignal(),
        interactiveMoveResizeFinished: makeSignal(),
        fullScreenChanged: makeSignal(),
        minimizedChanged: makeSignal(),
        closed: makeSignal()
    }, opts);
}

const hiddenBridge = makeWin({ internalId: "xv", resourceClass: "xwaylandvideobridge", skipTaskbar: true, opacity: 0, layer: 1 });
const backWin = makeWin({ internalId: "back", resourceClass: "dolphin", frameGeometry: { x: 900, y: 360, width: 700, height: 500 } });
const frontWin = makeWin({ internalId: "front", resourceClass: "ghostty", frameGeometry: { x: 100, y: 260, width: 700, height: 500 } });
const fsWin = makeWin({ internalId: "fs-ghostty", resourceClass: "ghostty", fullScreen: true, layer: 6, frameGeometry: { x: 0, y: 0, width: 2560, height: 1440 } });
const manuOverlay = makeWin({ internalId: "manu", resourceClass: "python3.14", skipTaskbar: true, layer: 9, frameGeometry: { x: 0, y: 0, width: 2560, height: 1440 } });

const workspace = {
    activeWindow: fsWin,
    activeScreen: 0,
    currentDesktop: 1,
    stackingOrder: [hiddenBridge, backWin, frontWin, fsWin, manuOverlay],
    windowActivated: makeSignal(),
    screensChanged: makeSignal(),
    clientArea() { return { x: 0, y: 0, width: 2560, height: 1440 }; }
};

const sandbox = {
    Date, Math, Number, String, Boolean, JSON,
    KWin: { MaximizeArea: 0 },
    workspace,
    callDBus(_b, _p, _i, _m, payload) { calls.push(JSON.parse(payload)); }
};
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), sandbox);
const last = calls[calls.length - 1];
console.log(JSON.stringify(last.windows.map(w => w.window_id)));
"""
        proc = subprocess.run(
            [node, "-e", harness, str(js_path)],
            capture_output=True,
            text=True,
            check=True,
        )
        ids = json.loads(proc.stdout.strip())
        self.assertEqual(ids, ["fs-ghostty", "front", "back"])

    def test_kwin_bridge_tracks_per_window_stacking_hidden_show_desktop_and_maximize(self) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node runtime unavailable")

        js_path = Path(__file__).resolve().parents[1] / "src/manu_buddy/platform/linux/kwin_bridge.js"
        harness = r"""
const fs = require("fs");
const vm = require("vm");

const calls = [];
function makeSignal() {
    const fns = [];
    return {
        connect(fn) { fns.push(fn); },
        disconnect(fn) { const i = fns.indexOf(fn); if (i >= 0) fns.splice(i, 1); },
        emit(...args) { fns.slice().forEach(fn => fn(...args)); }
    };
}
function makeWin(opts) {
    return Object.assign({
        internalId: "w",
        caption: "Win",
        resourceClass: "app",
        resourceName: "app",
        desktopFileName: "",
        pid: 100,
        frameGeometry: { x: 200, y: 142, width: 1200, height: 800 },
        fullScreen: false,
        minimized: false,
        hidden: false,
        maximizeMode: 0,
        normalWindow: true,
        specialWindow: false,
        skipTaskbar: false,
        layer: 2,
        opacity: 1,
        onAllDesktops: true,
        frameGeometryChanged: makeSignal(),
        interactiveMoveResizeFinished: makeSignal(),
        fullScreenChanged: makeSignal(),
        minimizedChanged: makeSignal(),
        maximizedChanged: makeSignal(),
        tileChanged: makeSignal(),
        quickTileModeChanged: makeSignal(),
        stackingOrderChanged: makeSignal(),
        hiddenChanged: makeSignal(),
        hiddenByShowDesktopChanged: makeSignal(),
        desktopsChanged: makeSignal(),
        closed: makeSignal()
    }, opts);
}

const firefox = makeWin({
    internalId: "firefox",
    resourceClass: "org.mozilla.firefox",
    frameGeometry: { x: 50, y: 0, width: 2510, height: 1440 },
    maximizeMode: 3
});
const ghostty = makeWin({
    internalId: "ghostty",
    resourceClass: "com.mitchellh.ghostty",
    frameGeometry: { x: 249, y: 142, width: 1986, height: 1027 }
});
const keepAbove = makeWin({
    internalId: "pip",
    resourceClass: "pip-window",
    layer: 3,
    frameGeometry: { x: 1800, y: 800, width: 400, height: 240 }
});

const workspace = {
    activeWindow: ghostty,
    activeScreen: 0,
    currentDesktop: 1,
    stackingOrder: [firefox, ghostty, keepAbove],
    windowList() { return [firefox, ghostty, keepAbove]; },
    windowActivated: makeSignal(),
    windowAdded: makeSignal(),
    windowRemoved: makeSignal(),
    screensChanged: makeSignal(),
    clientArea() { return { x: 50, y: 0, width: 2510, height: 1440 }; }
};

const sandbox = {
    Date, Math, Number, String, Boolean, JSON,
    KWin: { MaximizeArea: 0 },
    workspace,
    callDBus(_b, _p, _i, _m, payload) { calls.push(JSON.parse(payload)); }
};
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), sandbox);

// 1. Activate Firefox BEFORE KWin updates stackingOrder: Firefox must be promoted ahead of
// same-layer ghostty immediately while preserving layer-3 keepAbove on top.
workspace.activeWindow = firefox;
workspace.windowActivated.emit(firefox);
const afterActivate = calls[calls.length - 1].windows.map(w => w.window_id);

// 2. KWin raises Firefox via per-window stackingOrderChanged (no workspace.stackingOrderChanged)
workspace.stackingOrder = [ghostty, firefox];
firefox.stackingOrderChanged.emit();
const afterStack = calls[calls.length - 1].windows.map(w => w.window_id);

// 3. KDE Peek at Desktop sets hidden=true and emits hiddenByShowDesktopChanged -> zero windows!
firefox.hidden = true;
ghostty.hidden = true;
firefox.hiddenByShowDesktopChanged.emit();
const afterShowDesktop = calls[calls.length - 1];

console.log(JSON.stringify({
    afterActivate,
    afterStack,
    showDesktopWindows: afterShowDesktop.windows.length,
    showDesktopMinimized: afterShowDesktop.is_minimized
}));
"""
        proc = subprocess.run(
            [node, "-e", harness, str(js_path)],
            capture_output=True,
            text=True,
            check=True,
        )
        res = json.loads(proc.stdout.strip())
        self.assertEqual(res["afterActivate"], ["pip", "firefox", "ghostty"])
        self.assertEqual(res["afterStack"], ["firefox", "ghostty"])
        self.assertEqual(res["showDesktopWindows"], 0)
        self.assertTrue(res["showDesktopMinimized"])

    def test_minimized_or_hidden_all_windows_clears_perch_with_no_ghost_window(self) -> None:
        geom = ScreenGeometry(
            screen=Rect(0.0, 0.0, 2560.0, 1440.0),
            work_area=Rect(50.0, 0.0, 2510.0, 1440.0),
        )
        engine = CoreEngine(geometry=geom, seed=11)
        ghostty = _win("ghostty", 249.0, 220.0, 1986.0, 1027.0)
        engine.update_window(ghostty, visible_windows=(ghostty,))

        # Perch Manu on ghostty
        engine.on_drag_start(600.0, 40.0)
        engine.on_drag_end(600.0, 40.0, 0.0, 0.0)
        for _ in range(120):
            engine.tick(1 / 60)
            if engine.state == PetState.PERCHED_IDLE:
                break
        self.assertEqual(engine.perched_window_id, "ghostty")

        # Maximize Firefox in front of ghostty -> Manu immediately falls off occluded ghostty
        firefox = _win("firefox", 50.0, 0.0, 2510.0, 1440.0, is_maximized=True)
        engine.update_window(firefox, visible_windows=(firefox, ghostty))
        self.assertEqual(engine.state, PetState.FALLING)
        self.assertFalse(engine._can_perch_on_any_window())

        # Explicit empty windows payload with hidden/minimized active window never resurrects a ghost window
        payload = json.dumps(
            {
                "has_window": True,
                "window_id": "ghostty",
                "title": "Ghostty",
                "app_class": "com.mitchellh.ghostty",
                "pid": 100,
                "x": 249,
                "y": 142,
                "width": 1986,
                "height": 1027,
                "is_fullscreen": False,
                "is_maximized": False,
                "is_minimized": True,
                "is_normal": True,
                "work_area": {"x": 50, "y": 0, "width": 2510, "height": 1440},
                "windows": [],
            }
        )
        snap, wa, visible = parse_window_payload_with_windows(payload)
        self.assertEqual(visible, ())
        engine.update_window(snap, wa, visible_windows=visible)
        self.assertFalse(engine._can_perch_on_any_window())


if __name__ == "__main__":
    unittest.main()
