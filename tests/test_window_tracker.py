"""Unit tests for KWinWindowTracker payload parsing and script lifecycle."""

from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path
from typing import Any

from gi.repository import GLib

from manu_buddy.core.menu import MenuAction, MenuActionKind, MenuState
from manu_buddy.core.models import Rect, WindowSnapshot
from manu_buddy.platform.linux.tray_linux import (
    MENU_INTERFACE,
    MENU_OBJECT_PATH,
    SNI_INTERFACE,
    SNI_OBJECT_PATH,
    LinuxTrayIcon,
)
from manu_buddy.platform.linux.window_tracker_kwin import (
    KWIN_PLUGIN_NAME,
    OBJECT_PATH,
    KWinWindowTracker,
    parse_window_payload,
)


class _FakeDBusBus:
    def __init__(self) -> None:
        self.registered: list[tuple[str, Any]] = []
        self.unregistered: list[int] = []
        self.method_handler = None

    def register_object(self, object_path, interface_info, method_call_closure, _get_prop, _set_prop) -> int:
        self.registered.append((object_path, interface_info.name))
        self.method_handler = method_call_closure
        return 101

    def unregister_object(self, reg_id: int) -> bool:
        self.unregistered.append(reg_id)
        return True


class _FakeInvocation:
    def __init__(self) -> None:
        self.returned: list[Any] = []
        self.errors: list[tuple[str, str]] = []

    def return_value(self, value: Any) -> None:
        self.returned.append(value)

    def return_dbus_error(self, name: str, msg: str) -> None:
        self.errors.append((name, msg))


class TestKWinPayloadParsing(unittest.TestCase):
    def test_parse_valid_window_and_work_area(self) -> None:
        payload = json.dumps(
            {
                "has_window": True,
                "window_id": "{1234-abcd}",
                "title": "Konsole",
                "app_class": "org.kde.konsole",
                "pid": 12345,
                "x": 420,
                "y": 240,
                "width": 1100,
                "height": 720,
                "is_fullscreen": False,
                "is_maximized": False,
                "is_minimized": False,
                "is_normal": True,
                "work_area": {"x": 0, "y": 0, "width": 2560, "height": 1396},
            }
        )
        snapshot, work_area = parse_window_payload(payload)
        self.assertEqual(
            snapshot,
            WindowSnapshot(
                window_id="{1234-abcd}",
                title="Konsole",
                app_class="org.kde.konsole",
                pid=12345,
                frame=Rect(420.0, 240.0, 1100.0, 720.0),
                is_fullscreen=False,
                is_maximized=False,
                is_minimized=False,
                is_normal=True,
            ),
        )
        self.assertEqual(work_area, Rect(0.0, 0.0, 2560.0, 1396.0))

    def test_parse_no_active_window(self) -> None:
        payload = json.dumps(
            {
                "has_window": False,
                "work_area": {"x": 0, "y": 0, "width": 1920, "height": 1036},
            }
        )
        snapshot, work_area = parse_window_payload(payload)
        self.assertIsNone(snapshot)
        self.assertEqual(work_area, Rect(0.0, 0.0, 1920.0, 1036.0))

    def test_malformed_payloads_rejected_cleanly(self) -> None:
        for bad in ("not json {", "[]", "42", '"hello"'):
            with self.assertRaises(ValueError):
                parse_window_payload(bad)

        # Invalid work_area / bad numeric fields degrade safely instead of crashing
        payload = json.dumps(
            {
                "has_window": True,
                "window_id": "w1",
                "title": "App",
                "app_class": "app",
                "pid": "not-an-int",
                "x": "nan",
                "y": 100,
                "width": -50,
                "height": 400,
                "work_area": {"x": 0, "y": 0, "width": 0, "height": 100},
            }
        )
        snapshot, work_area = parse_window_payload(payload)
        self.assertIsNotNone(snapshot)
        assert snapshot is not None
        self.assertEqual(snapshot.pid, 0)
        self.assertEqual(snapshot.frame, Rect(0.0, 100.0, 0.0, 400.0))
        self.assertIsNone(work_area)


class TestKWinWindowTrackerLifecycle(unittest.TestCase):
    def test_script_load_dispatch_and_clean_unload(self) -> None:
        fake_bus = _FakeDBusBus()
        kwin_calls: list[tuple[str, Any]] = []

        def fake_kwin(method: str, params: GLib.Variant | None) -> Any:
            unpacked = params.unpack() if params is not None else None
            kwin_calls.append((method, unpacked))
            if method == "loadScript":
                return GLib.Variant("(i)", (7,))
            if method == "unloadScript":
                return GLib.Variant("(b)", (True,))
            return None

        received: list[tuple[WindowSnapshot | None, Rect | None]] = []
        tracker = KWinWindowTracker(bus=fake_bus, kwin_scripting_call=fake_kwin)
        tracker.start(lambda win, area: received.append((win, area)))

        self.assertTrue(tracker.is_script_loaded)
        self.assertEqual(fake_bus.registered, [(OBJECT_PATH, "dev.manubuddy.WindowTracker")])

        # Verify expected KWin scripting sequence: stale unload -> loadScript -> start
        self.assertEqual([c[0] for c in kwin_calls], ["unloadScript", "loadScript", "start"])
        self.assertEqual(kwin_calls[0][1], (KWIN_PLUGIN_NAME,))
        loaded_path, loaded_plugin = kwin_calls[1][1]
        self.assertTrue(Path(loaded_path).name == "kwin_bridge.js")
        self.assertTrue(Path(loaded_path).is_file())
        self.assertEqual(loaded_plugin, KWIN_PLUGIN_NAME)

        # Simulate D-Bus OnWindowChanged method invocation
        payload = json.dumps(
            {
                "has_window": True,
                "window_id": "abc",
                "title": "Firefox",
                "app_class": "firefox",
                "pid": 999,
                "x": 100,
                "y": 150,
                "width": 1200,
                "height": 800,
                "is_fullscreen": False,
                "is_maximized": False,
                "is_minimized": False,
                "is_normal": True,
                "work_area": {"x": 0, "y": 0, "width": 2560, "height": 1400},
            }
        )
        inv = _FakeInvocation()
        assert fake_bus.method_handler is not None
        fake_bus.method_handler(
            fake_bus,
            ":1.50",
            OBJECT_PATH,
            "dev.manubuddy.WindowTracker",
            "OnWindowChanged",
            GLib.Variant("(s)", (payload,)),
            inv,
        )
        self.assertEqual(inv.errors, [])
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0][0].app_class, "firefox")  # type: ignore[union-attr]
        self.assertEqual(received[0][1], Rect(0.0, 0.0, 2560.0, 1400.0))

        # Malformed D-Bus payload must not crash or fire callback
        self.assertFalse(tracker.handle_payload("{bad-json"))
        self.assertEqual(len(received), 1)

        # Clean stop unloads script and unregisters D-Bus object (and is idempotent)
        tracker.stop()
        self.assertFalse(tracker.is_script_loaded)
        self.assertEqual(kwin_calls[-1], ("unloadScript", (KWIN_PLUGIN_NAME,)))
        self.assertEqual(fake_bus.unregistered, [101])

        count_before = len(kwin_calls)
        tracker.stop()
        self.assertEqual(len(kwin_calls), count_before)

    def test_graceful_fallback_when_kwin_unavailable(self) -> None:
        fake_bus = _FakeDBusBus()

        def failing_kwin(method: str, _params: GLib.Variant | None) -> Any:
            raise RuntimeError(f"org.kde.KWin unavailable during {method}")

        tracker = KWinWindowTracker(bus=fake_bus, kwin_scripting_call=failing_kwin)
        tracker.start(lambda _w, _a: None)
        self.assertFalse(tracker.is_script_loaded)
        tracker.stop()
        self.assertEqual(fake_bus.unregistered, [101])

    def test_start_failure_after_load_still_unloads_on_stop(self) -> None:
        fake_bus = _FakeDBusBus()
        kwin_calls: list[str] = []

        def flaky_kwin(method: str, _params: GLib.Variant | None) -> Any:
            kwin_calls.append(method)
            if method == "loadScript":
                return GLib.Variant("(i)", (3,))
            if method == "start":
                raise RuntimeError("KWin start failed")
            return GLib.Variant("(b)", (True,))

        tracker = KWinWindowTracker(bus=fake_bus, kwin_scripting_call=flaky_kwin)
        tracker.start(lambda _w, _a: None)
        self.assertTrue(tracker.is_script_loaded)

        tracker.stop()
        self.assertFalse(tracker.is_script_loaded)
        self.assertEqual(kwin_calls, ["unloadScript", "loadScript", "start", "unloadScript"])

    def test_name_acquired_callback_loads_only_when_started(self) -> None:
        kwin_calls: list[str] = []

        def fake_kwin(method: str, _params: GLib.Variant | None) -> Any:
            kwin_calls.append(method)
            if method == "loadScript":
                return GLib.Variant("(i)", (5,))
            return GLib.Variant("(b)", (True,))

        tracker = KWinWindowTracker(kwin_scripting_call=fake_kwin)
        # Before start(), name_acquired must be ignored
        tracker._on_name_acquired(None, "dev.manubuddy.Bridge")
        self.assertEqual(kwin_calls, [])
        self.assertFalse(tracker.is_script_loaded)

        # When started, name_acquired loads the script cleanly once
        tracker._started = True
        tracker._on_name_acquired(None, "dev.manubuddy.Bridge")
        self.assertTrue(tracker.is_script_loaded)
        self.assertEqual(kwin_calls, ["unloadScript", "loadScript", "start"])

        tracker.stop()
        self.assertFalse(tracker.is_script_loaded)
        self.assertEqual(kwin_calls[-1], "unloadScript")

    def test_kwin_bridge_js_contract(self) -> None:
        js_path = Path(__file__).resolve().parents[1] / "src/manu_buddy/platform/linux/kwin_bridge.js"
        text = js_path.read_text(encoding="utf-8")
        for token in (
            "workspace.windowActivated",
            "frameGeometryChanged",
            "fullScreenChanged",
            "minimizedChanged",
            "closed",
            "KWin.MaximizeArea",
            "callDBus(",
            '"dev.manubuddy.Bridge"',
            '"/WindowTracker"',
            '"dev.manubuddy.WindowTracker"',
            '"OnWindowChanged"',
            "Date.now()",
            "GEOMETRY_THROTTLE_MS",
            "Math.round",
            "resourceClass",
            "resourceName",
            "desktopFileName",
        ):
            self.assertIn(token, text, f"Missing expected KWin 6 bridge token: {token}")

    def test_kwin_bridge_js_throttle_coalesce_and_fallback_behavior(self) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node runtime unavailable")

        js_path = Path(__file__).resolve().parents[1] / "src/manu_buddy/platform/linux/kwin_bridge.js"
        harness = r"""
const fs = require("fs");
const vm = require("vm");

let nowMs = 1000;
const calls = [];

function makeSignal() {
    const fns = [];
    return {
        connect(fn) { fns.push(fn); },
        disconnect(fn) {
            const idx = fns.indexOf(fn);
            if (idx >= 0) fns.splice(idx, 1);
        },
        emit(...args) { fns.slice().forEach(fn => fn(...args)); }
    };
}

function makeWin(opts) {
    return Object.assign({
        internalId: "w1",
        caption: "Win",
        resourceClass: "",
        resourceName: "",
        desktopFileName: "",
        pid: 100,
        frameGeometry: { x: 10, y: 20, width: 800, height: 600 },
        fullScreen: false,
        minimized: false,
        normalWindow: true,
        frameGeometryChanged: makeSignal(),
        interactiveMoveResizeFinished: makeSignal(),
        fullScreenChanged: makeSignal(),
        minimizedChanged: makeSignal(),
        closed: makeSignal()
    }, opts);
}

const win1 = makeWin({ internalId: "w1", resourceClass: "", resourceName: "wine-game", desktopFileName: "ignored.desktop" });
const win2 = makeWin({ internalId: "w2", resourceClass: "", resourceName: "", desktopFileName: "org.flatpak.Game" });

const workspace = {
    activeWindow: win1,
    activeScreen: 0,
    currentDesktop: 1,
    windowActivated: makeSignal(),
    screensChanged: makeSignal(),
    clientArea() { return { x: 0, y: 0, width: 1920, height: 1040 }; }
};

const FakeDate = Object.assign(function() { return new Date(nowMs); }, {
    now() { return nowMs; }
});

const sandbox = {
    Date: FakeDate,
    Math,
    Number,
    String,
    Boolean,
    JSON,
    KWin: { MaximizeArea: 0 },
    workspace,
    callDBus(_bus, _path, _iface, _method, payloadJson) {
        calls.push(JSON.parse(payloadJson));
    }
};

const code = fs.readFileSync(process.argv[1], "utf8");
vm.runInNewContext(code, sandbox);

// 1. Initial bind emitted win1 with resourceName fallback
if (calls.length !== 1 || calls[0].app_class !== "wine-game") {
    throw new Error("Expected resourceName fallback on initial emit: " + JSON.stringify(calls));
}

// 2. Duplicate state (subpixel jitter rounding to same ints) is coalesced
nowMs += 100;
win1.frameGeometry = { x: 10.2, y: 19.8, width: 800.1, height: 599.9 };
win1.frameGeometryChanged.emit();
if (calls.length !== 1) {
    throw new Error("Expected duplicate rounded geometry to be coalesced: " + calls.length);
}

// 3. Geometry change after >=33ms emits, rapid burst within <33ms is throttled
nowMs += 50;
win1.frameGeometry = { x: 50, y: 20, width: 800, height: 600 };
win1.frameGeometryChanged.emit();
if (calls.length !== 2 || calls[1].x !== 50) {
    throw new Error("Expected geometry change to emit after >=33ms");
}

nowMs += 10;
win1.frameGeometry = { x: 60, y: 20, width: 800, height: 600 };
win1.frameGeometryChanged.emit();
if (calls.length !== 2) {
    throw new Error("Expected rapid geometry burst (<33ms) to be throttled");
}

// 4. Fullscreen change emits IMMEDIATELY even within <33ms of last emit
nowMs += 5;
win1.fullScreen = true;
win1.fullScreenChanged.emit();
if (calls.length !== 3 || calls[2].is_fullscreen !== true) {
    throw new Error("Expected fullScreenChanged to bypass throttle");
}

// 5. Minimize change emits IMMEDIATELY even within <33ms
nowMs += 5;
win1.minimized = true;
win1.minimizedChanged.emit();
if (calls.length !== 4 || calls[3].is_minimized !== true) {
    throw new Error("Expected minimizedChanged to bypass throttle");
}

// 6. Window activation emits IMMEDIATELY and uses desktopFileName fallback
nowMs += 5;
workspace.activeWindow = win2;
workspace.windowActivated.emit(win2);
if (calls.length !== 5 || calls[4].app_class !== "org.flatpak.Game") {
    throw new Error("Expected windowActivated + desktopFileName fallback: " + JSON.stringify(calls[4]));
}

// 7. Window close emits IMMEDIATELY even within <33ms
nowMs += 5;
workspace.activeWindow = null;
win2.closed.emit();
if (calls.length !== 6 || calls[5].has_window !== false) {
    throw new Error("Expected closed to emit immediately with has_window=false");
}
"""
        proc = subprocess.run(
            [node, "-e", harness, str(js_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"kwin_bridge.js node test failed:\n{proc.stderr}\n{proc.stdout}")


class _FakeTrayDBusBus:
    def __init__(self) -> None:
        self.registered: dict[str, tuple[Any, Any]] = {}
        self.unregistered: list[int] = []
        self.emitted_signals: list[tuple[str, str, str, Any]] = []
        self.watcher_calls: list[str] = []
        self._next_reg = 1

    def register_object(self, object_path, _interface_info, method_cb, get_prop_cb, _set_prop_cb) -> int:
        reg_id = self._next_reg
        self._next_reg += 1
        self.registered[object_path] = (method_cb, get_prop_cb)
        return reg_id

    def unregister_object(self, reg_id: int) -> bool:
        self.unregistered.append(reg_id)
        return True

    def call_sync(self, _bus_name, _obj_path, _iface, method_name, *_rest) -> None:
        self.watcher_calls.append(method_name)

    def emit_signal(self, _dest, object_path, interface_name, signal_name, parameters) -> None:
        self.emitted_signals.append((object_path, interface_name, signal_name, parameters))


class TestLinuxTrayIcon(unittest.TestCase):
    def test_tray_tooltip_remaining_time_and_signals(self) -> None:
        bus = _FakeTrayDBusBus()
        tray = LinuxTrayIcon(icon_path=None, bus=bus)
        tray.start()

        def get_tooltip_subtitle() -> str:
            _method_cb, get_prop_cb = bus.registered[SNI_OBJECT_PATH]
            variant = get_prop_cb(bus, ":1.1", SNI_OBJECT_PATH, SNI_INTERFACE, "ToolTip")
            _icon_name, _pixmap, _title, subtitle = variant.unpack()
            return subtitle

        self.assertEqual(get_tooltip_subtitle(), "Manu desktop pet")

        # Enter snooze with ~12 min remaining
        tray.set_menu_state(MenuState(is_snoozing=True, snooze_remaining_seconds=720.0))
        self.assertEqual(get_tooltip_subtitle(), "Manu is snoozing (~12 min left)")
        self.assertEqual(
            [(s[0], s[2]) for s in bus.emitted_signals],
            [(SNI_OBJECT_PATH, "NewToolTip"), (MENU_OBJECT_PATH, "LayoutUpdated")],
        )

        # Updating remaining seconds across minute boundary emits NewToolTip only
        bus.emitted_signals.clear()
        tray.set_menu_state(MenuState(is_snoozing=True, snooze_remaining_seconds=660.0))
        self.assertEqual(get_tooltip_subtitle(), "Manu is snoozing (~11 min left)")
        self.assertEqual([(s[0], s[2]) for s in bus.emitted_signals], [(SNI_OBJECT_PATH, "NewToolTip")])

        # Same rounded minute emits no redundant signals
        bus.emitted_signals.clear()
        tray.set_menu_state(MenuState(is_snoozing=True, snooze_remaining_seconds=655.0))
        self.assertEqual(bus.emitted_signals, [])

        # Under 60 seconds shows (<1 min left)
        tray.set_menu_state(MenuState(is_snoozing=True, snooze_remaining_seconds=42.0))
        self.assertEqual(get_tooltip_subtitle(), "Manu is snoozing (<1 min left)")
        self.assertEqual([(s[0], s[2]) for s in bus.emitted_signals], [(SNI_OBJECT_PATH, "NewToolTip")])

        # Snoozing with no remaining time falls back to plain message
        tray.set_menu_state(MenuState(is_snoozing=True, snooze_remaining_seconds=0.0))
        self.assertEqual(get_tooltip_subtitle(), "Manu is snoozing")

        # Waking clears remaining time and updates both tooltip and menu layout
        bus.emitted_signals.clear()
        tray.set_menu_state(MenuState(is_snoozing=False, snooze_remaining_seconds=0.0))
        self.assertEqual(get_tooltip_subtitle(), "Manu desktop pet")
        self.assertEqual(
            [(s[0], s[2]) for s in bus.emitted_signals],
            [(SNI_OBJECT_PATH, "NewToolTip"), (MENU_OBJECT_PATH, "LayoutUpdated")],
        )

        tray.stop()

    def test_tray_snooze_custom_menu_item_and_event_trigger(self) -> None:
        bus = _FakeTrayDBusBus()
        tray = LinuxTrayIcon(icon_path=None, snooze_presets=(15, 30), bus=bus)
        custom_triggered: list[MenuAction] = []
        tray.set_on_menu_action(custom_triggered.append)
        tray.start()

        menu_method_cb, _menu_get_prop_cb = bus.registered[MENU_OBJECT_PATH]

        # Inspect DBusMenu GetLayout to locate "Snooze Custom..."
        layout_inv = _FakeInvocation()
        menu_method_cb(
            bus,
            ":1.2",
            MENU_OBJECT_PATH,
            MENU_INTERFACE,
            "GetLayout",
            GLib.Variant("(iias)", (0, -1, [])),
            layout_inv,
        )
        self.assertEqual(layout_inv.errors, [])
        self.assertEqual(len(layout_inv.returned), 1)
        _rev, (_root_id, _root_props, children) = layout_inv.returned[0].unpack()

        custom_id = None
        for item_id, props, _sub in children:
            if props.get("label") == "Snooze Custom...":
                custom_id = item_id
                self.assertTrue(props.get("enabled"))
                self.assertTrue(props.get("visible"))
                break
        self.assertIsNotNone(custom_id, "Expected 'Snooze Custom...' item in tray DBusMenu")

        # Trigger DBusMenu Event("clicked") for Snooze Custom...
        event_inv = _FakeInvocation()
        menu_method_cb(
            bus,
            ":1.2",
            MENU_OBJECT_PATH,
            MENU_INTERFACE,
            "Event",
            GLib.Variant("(isvu)", (custom_id, "clicked", GLib.Variant("s", ""), 0)),
            event_inv,
        )
        self.assertEqual(event_inv.errors, [])
        self.assertEqual(custom_triggered, [MenuAction(MenuActionKind.SNOOZE_CUSTOM)])

        tray.stop()


if __name__ == "__main__":
    unittest.main()
