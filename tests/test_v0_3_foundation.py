"""Tests for v0.3 technical foundation: Manifest v2, packs, events, AnimationGraph, declarative menus, and auto-save."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from PIL import Image

from manu_buddy.app import ManuBuddyApp
from manu_buddy.core.animation_graph import AnimationGraph, resolve_render_filter
from manu_buddy.core.animator import (
    Animator,
    SpriteManifest,
    discover_sprite_packs,
    parse_manifest_dict,
)
from manu_buddy.core.config import (
    AppConfig,
    load_config,
    render_default_config_toml,
    save_config_updates,
)
from manu_buddy.core.events import EventBus, EventKind, PetEvent
from manu_buddy.core.menu import (
    MenuAction,
    MenuActionKind,
    MenuState,
    build_menu,
    index_menu_actions,
)
from manu_buddy.core.models import (
    Facing,
    MonitorInfo,
    PetState,
    Rect,
    RenderFrame,
    ScreenGeometry,
    WindowSnapshot,
)
from manu_buddy.core.state_machine import CoreEngine
from manu_buddy.platform import PlatformBackends
from manu_buddy.platform.linux.game_detector_linux import LinuxGameDetector
from manu_buddy.platform.windows.overlay_win32 import WindowsOverlayBackend


def _geom() -> ScreenGeometry:
    return ScreenGeometry(
        screen=Rect(0.0, 0.0, 1920.0, 1080.0),
        work_area=Rect(0.0, 0.0, 1920.0, 1032.0),
        scale_factor=1.0,
    )


def _write_dummy_png(path: Path, size: tuple[int, int] = (32, 32), color=(200, 140, 90, 255)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGBA", size, color)
    img.save(path, format="PNG")


class TestManifestV2AndAnimator(unittest.TestCase):
    def test_v1_manifest_remains_backward_compatible(self) -> None:
        v1 = {
            "version": 1,
            "base_height_px": 128,
            "clips": {
                "idle_sit": {
                    "frames": ["idle_sit/frame_01.png", "idle_sit/frame_02.png"],
                    "fps": 5,
                    "loop": True,
                    "directional": False,
                    "canvas_width": 136,
                    "canvas_height": 134,
                    "anchor_x": 68,
                    "anchor_y": 134,
                }
            },
            "fallbacks": {"meow": "idle_sit"},
        }
        manifest = parse_manifest_dict(v1)
        self.assertEqual(manifest.version, 1)
        self.assertEqual(manifest.pack_id, "default")
        self.assertEqual(manifest.display_name, "Manu (Default)")
        self.assertEqual(manifest.render_filter, "nearest")
        self.assertEqual(manifest.resolve_clip("meow").name, "idle_sit")

    def test_v2_manifest_parses_frame_durations_cues_variants_and_transitions(self) -> None:
        v2 = {
            "version": 2,
            "pack_id": "cozy_winter",
            "display_name": "Cozy Winter Manu",
            "render_filter": "nearest",
            "base_height_px": 128,
            "clips": {
                "idle_sit": {
                    "frames": ["idle/f1.png", "idle/f2.png", "idle/f3.png"],
                    "fps": 5,
                    "loop": True,
                    "directional": False,
                    "canvas_width": 140,
                    "canvas_height": 130,
                    "anchor_x": 70,
                    "anchor_y": 114,  # 16px overhang below ledge!
                    "frame_durations": [0.1, 0.4, 0.1],
                    "cues": {"1": ["blink"], "2": ["tail_flick"]},
                    "tags": ["grounded", "calm"],
                },
                "idle_alt": {
                    "frames": ["idle_alt/f1.png"],
                    "fps": 4,
                    "loop": True,
                    "directional": False,
                    "canvas_width": 140,
                    "canvas_height": 130,
                    "anchor_x": 70,
                    "anchor_y": 130,
                },
                "custom_sit_sleep": {
                    "frames": ["tr/f1.png", "tr/f2.png"],
                    "fps": 10,
                    "loop": False,
                    "directional": False,
                    "canvas_width": 140,
                    "canvas_height": 130,
                    "anchor_x": 70,
                    "anchor_y": 130,
                },
            },
            "variants": {
                "idle_sit": [
                    {"clip": "idle_sit", "weight": 1.0},
                    {"clip": "idle_alt", "weight": 3.0},
                ]
            },
            "pose_transitions": {
                "sit->sleep": {"clip": "custom_sit_sleep", "reverse": False},
            },
            "fallbacks": {},
        }
        manifest = parse_manifest_dict(v2)
        self.assertEqual(manifest.pack_id, "cozy_winter")
        self.assertEqual(manifest.display_name, "Cozy Winter Manu")
        idle = manifest.clips["idle_sit"]
        self.assertAlmostEqual(idle.duration, 0.6)
        self.assertEqual(idle.tags, ("grounded", "calm"))

        # Variable frame durations + cues fire on exact frame entry without double-firing
        anim = Animator(manifest, initial_clip="idle_sit")
        self.assertEqual(anim.drain_cues(), ())
        anim.advance(0.05)  # still frame 0 (dur 0.1)
        self.assertEqual(anim.frame_index, 0)
        self.assertEqual(anim.drain_cues(), ())

        anim.advance(0.06)  # enters frame 1 (dur 0.4) -> fires "blink"
        self.assertEqual(anim.frame_index, 1)
        self.assertEqual(anim.drain_cues(), ("blink",))

        anim.advance(0.20)  # still in frame 1 -> no duplicate cue
        self.assertEqual(anim.frame_index, 1)
        self.assertEqual(anim.drain_cues(), ())

        anim.advance(0.25)  # enters frame 2 -> fires "tail_flick"
        self.assertEqual(anim.frame_index, 2)
        self.assertEqual(anim.drain_cues(), ("tail_flick",))

        # AnimationGraph picks manifest variants & custom pose transition
        graph = AnimationGraph(manifest)
        self.assertEqual(
            graph.resolve_transition(PetState.SITTING_IDLE, PetState.SLEEPING),
            ("custom_sit_sleep", False),
        )
        import random

        rng = random.Random(123)
        picks = {graph.pick_clip_for_state(PetState.SITTING_IDLE, rng) for _ in range(25)}
        self.assertEqual(picks, {"idle_sit", "idle_alt"})

    def test_anchor_y_overhang_positions_anchor_at_foot_y(self) -> None:
        manifest = parse_manifest_dict(
            {
                "version": 2,
                "clips": {
                    "idle_sit": {
                        "frames": ["idle_sit/f1.png"],
                        "fps": 5,
                        "loop": True,
                        "directional": False,
                        "canvas_width": 120,
                        "canvas_height": 140,
                        "anchor_x": 60,
                        "anchor_y": 120,  # 20px dangling paws below foot_y
                    }
                },
            }
        )
        engine = CoreEngine(_geom(), manifest=manifest, config=AppConfig(sprite_scale=1.0), seed=1)
        frame = engine.get_render_frame()
        # render_y must equal foot_y - anchor_y (NOT foot_y - height)
        self.assertAlmostEqual(frame.y, engine.foot_y - 120.0)
        self.assertAlmostEqual(frame.y + frame.height, engine.foot_y + 20.0)

    def test_render_filter_policy_avoids_uneven_pixel_widths_at_fractional_scales(self) -> None:
        # "auto" + pixel-art manifest -> nearest at integer scales, smooth at fractional scales
        self.assertEqual(resolve_render_filter("auto", "nearest", 1.0), "nearest")
        self.assertEqual(resolve_render_filter("auto", "nearest", 2.0), "nearest")
        self.assertEqual(resolve_render_filter("auto", "nearest", 0.75), "smooth")
        self.assertEqual(resolve_render_filter("auto", "nearest", 1.25), "smooth")
        # Smooth manifest stays smooth under "auto"
        self.assertEqual(resolve_render_filter("auto", "smooth", 1.0), "smooth")
        # Explicit config overrides always win
        self.assertEqual(resolve_render_filter("nearest", "smooth", 1.25), "nearest")
        self.assertEqual(resolve_render_filter("smooth", "nearest", 1.0), "smooth")


class TestCoreEventsAndEventBus(unittest.TestCase):
    def test_core_engine_emits_typed_events_and_cues(self) -> None:
        engine = CoreEngine(_geom(), seed=42)
        seen: list[PetEvent] = []
        bus = EventBus()
        bus.subscribe(seen.append)

        # Clicking Manu emits STATE_CHANGED + INTERACTION(pet_happy)
        engine.on_click(engine.foot_x, engine.foot_y - 40.0)
        bus.publish(engine.drain_events())
        kinds = [(e.kind, e.name) for e in seen]
        self.assertIn((EventKind.STATE_CHANGED, "react_happy"), kinds)
        self.assertIn((EventKind.INTERACTION, "pet_happy"), kinds)

        # Dropping Manu emits LANDED + ANIMATION_CUE("land") from default_manifest
        seen.clear()
        engine.on_drag_start(500.0, 200.0)
        engine.on_drag_end(500.0, 200.0, 0.0, 0.0)
        for _ in range(120):
            engine.tick(1 / 60)
            bus.publish(engine.drain_events())
            if engine.state == PetState.LANDING:
                break
        kinds = [(e.kind, e.name) for e in seen]
        self.assertIn((EventKind.LANDED, "floor"), kinds)
        self.assertIn((EventKind.ANIMATION_CUE, "land"), kinds)

    def test_event_bus_isolates_subscriber_exceptions(self) -> None:
        bus = EventBus()
        received: list[str] = []

        def bad_listener(_ev: PetEvent) -> None:
            raise RuntimeError("boom")

        bus.subscribe(bad_listener)
        bus.subscribe(lambda ev: received.append(ev.name))
        ev = PetEvent(EventKind.INTERACTION, "pet_happy", 1.0, PetState.REACT_HAPPY, 0.0, 0.0)
        bus.publish((ev,))
        self.assertEqual(received, ["pet_happy"])


class TestConfigAutoSaveAndSpritePacks(unittest.TestCase):
    def test_save_config_updates_preserves_comments_and_table_sections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                "# Custom user comment\n"
                "sprite_scale = 1.0  # inline note\n"
                "enable_perching = true\n"
                "\n"
                "[game_detection]\n"
                "restore_debounce_seconds = 2.5\n",
                encoding="utf-8",
            )
            save_config_updates(
                {
                    "sprite_scale": 1.25,
                    "enable_perching": False,
                    "monitor_index": 1,
                    "sprite_pack": "winter",
                },
                path=cfg_path,
            )
            raw = cfg_path.read_text(encoding="utf-8")
            self.assertIn("# Custom user comment", raw)
            self.assertIn("# inline note", raw)
            self.assertIn("[game_detection]", raw)

            loaded = load_config(cfg_path)
            self.assertAlmostEqual(loaded.sprite_scale, 1.25)
            self.assertFalse(loaded.enable_perching)
            self.assertEqual(loaded.monitor_index, 1)
            self.assertEqual(loaded.sprite_pack, "winter")
            self.assertAlmostEqual(loaded.game_detection.restore_debounce_seconds, 2.5)

    def test_default_config_roundtrip_includes_v03_fields(self) -> None:
        rendered = render_default_config_toml()
        self.assertIn('sprite_pack = "default"', rendered)
        self.assertIn('render_filter = "auto"', rendered)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "config.toml"
            p.write_text(rendered, encoding="utf-8")
            self.assertEqual(load_config(p), AppConfig())

    def test_discover_and_live_switch_sprite_packs_with_app(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            default_manifest = root / "default" / "manifest.json"
            _write_dummy_png(default_manifest.parent / "idle_sit" / "frame_01.png")
            default_manifest.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "pack_id": "default",
                        "display_name": "Manu (Default)",
                        "clips": {
                            "idle_sit": {
                                "frames": ["idle_sit/frame_01.png"],
                                "fps": 5,
                                "loop": True,
                                "directional": False,
                                "canvas_width": 32,
                                "canvas_height": 32,
                                "anchor_x": 16,
                                "anchor_y": 32,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            packs_dir = root / "user_packs"
            alt_manifest = packs_dir / "tuxedo" / "manifest.json"
            _write_dummy_png(alt_manifest.parent / "idle_sit" / "frame_01.png", color=(40, 40, 45, 255))
            alt_manifest.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "pack_id": "tuxedo",
                        "display_name": "Tuxedo Manu",
                        "clips": {
                            "idle_sit": {
                                "frames": ["idle_sit/frame_01.png"],
                                "fps": 5,
                                "loop": True,
                                "directional": False,
                                "canvas_width": 40,
                                "canvas_height": 40,
                                "anchor_x": 20,
                                "anchor_y": 40,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            packs = discover_sprite_packs(default_manifest, extra_dirs=(packs_dir,))
            self.assertEqual([p.pack_id for p in packs], ["default", "tuxedo"])

            # Verify declarative menu exposes Sprite Pack submenu when >1 pack exists
            menu_one = build_menu(MenuState(available_packs=(("default", "Manu (Default)"),)))
            self.assertFalse(any(i.label == "Sprite Pack" for i in menu_one))
            menu_two = build_menu(
                MenuState(
                    available_packs=(("default", "Manu (Default)"), ("tuxedo", "Tuxedo Manu")),
                    active_pack="default",
                )
            )
            self.assertTrue(any(i.label == "Sprite Pack" for i in menu_two))
            actions = index_menu_actions(menu_two)
            self.assertIn(MenuAction(MenuActionKind.SELECT_PACK, "tuxedo"), actions.values())

            # End-to-end hot-reload through ManuBuddyApp + auto-save to config.toml
            cfg_file = root / "config.toml"
            cfg_file.write_text('sprite_pack = "default"\n', encoding="utf-8")

            loaded_manifests: list[str] = []
            seen_events: list[PetEvent] = []

            class _Overlay:
                def __init__(self) -> None:
                    self.on_menu_action = None
                    self.last_state: MenuState | None = None

                def load_manifest(self, p: str) -> None:
                    loaded_manifests.append(p)

                def render(self, _f: RenderFrame) -> None:
                    pass

                def get_screen_geometry(self) -> ScreenGeometry:
                    return _geom()

                def list_monitors(self) -> list[MonitorInfo]:
                    return []

                def get_selected_monitor_index(self) -> int:
                    return 0

                def set_monitor(self, _idx: int) -> ScreenGeometry:
                    return _geom()

                def set_work_area(self, _wa) -> None:
                    pass

                def set_menu_state(self, state: MenuState) -> None:
                    self.last_state = state

                def set_on_menu_action(self, cb) -> None:
                    self.on_menu_action = cb

                def show_custom_snooze_dialog(self) -> None:
                    pass

                def set_on_click(self, _cb) -> None:
                    pass

                def set_on_drag_start(self, _cb) -> None:
                    pass

                def set_on_drag_move(self, _cb) -> None:
                    pass

                def set_on_drag_end(self, _cb) -> None:
                    pass

                def set_on_geometry_changed(self, _cb) -> None:
                    pass

                def close(self) -> None:
                    pass

            class _Noop:
                def start(self, *_a) -> None:
                    pass

                def stop(self) -> None:
                    pass

                def get_visible_windows(self) -> tuple[WindowSnapshot, ...]:
                    return ()

                def update_active_window(self, _w) -> None:
                    pass

                def update_config(self, _c) -> None:
                    pass

                def is_gaming(self) -> bool:
                    return False

            ov = _Overlay()
            app = ManuBuddyApp(
                config_path=cfg_file,
                manifest_path=default_manifest,
                packs_dirs=(packs_dir,),
                backends=PlatformBackends(overlay=ov, window_tracker=_Noop(), game_detector=_Noop(), tray=None),
                enable_tray=False,
                schedule_ms=lambda _ms, _cb: 1,
                schedule_seconds=lambda _s, _cb: 2,
                cancel_source=lambda _id: None,
                seed=5,
            )
            app.events.subscribe(seen_events.append)
            app.start()
            self.assertEqual(app.active_pack_id, "default")
            assert ov.on_menu_action is not None

            ov.on_menu_action(MenuAction(MenuActionKind.SELECT_PACK, "tuxedo"))
            self.assertEqual(app.active_pack_id, "tuxedo")
            self.assertEqual(loaded_manifests[-1], str(alt_manifest.resolve()))
            self.assertEqual(load_config(cfg_file).sprite_pack, "tuxedo")
            self.assertTrue(
                any(e.kind == EventKind.PACK_CHANGED and e.name == "tuxedo" for e in seen_events)
            )
            app.shutdown()


class TestPlatformHardening(unittest.TestCase):
    def test_win32_overlay_guards_missing_frames_and_evicts_cache_on_filter_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_dummy_png(root / "idle_sit" / "frame_01.png", size=(32, 32))
            manifest = root / "manifest.json"
            manifest.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "clips": {
                            "idle_sit": {
                                "frames": ["idle_sit/frame_01.png", "idle_sit/missing.png"],
                                "fps": 5,
                                "loop": True,
                                "directional": False,
                                "canvas_width": 32,
                                "canvas_height": 32,
                                "anchor_x": 16,
                                "anchor_y": 32,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            ov = WindowsOverlayBackend()
            ov.load_manifest(str(manifest))
            self.assertIn("idle_sit", ov._clips)
            self.assertEqual(len(ov._clips["idle_sit"].rgba_normal), 1)

            b1 = ov._get_premultiplied_bgra("idle_sit", 0, Facing.RIGHT, 64, 64, "nearest")
            self.assertIsNotNone(b1)
            self.assertEqual(len(ov._bgra_cache), 1)

            # Switching render_filter evicts stale cache entries cleanly
            b2 = ov._get_premultiplied_bgra("idle_sit", 0, Facing.RIGHT, 64, 64, "smooth")
            self.assertIsNotNone(b2)
            self.assertEqual(len(ov._bgra_cache), 1)

    def test_linux_game_detector_toggles_gamemode_dbus_on_reload(self) -> None:
        class _FakeBus:
            def __init__(self) -> None:
                self.subs = 0
                self.unsubs = 0

            def signal_subscribe(self, *_args) -> int:
                self.subs += 1
                return self.subs

            def signal_unsubscribe(self, _sub_id: int) -> None:
                self.unsubs += 1

        bus = _FakeBus()
        gd = LinuxGameDetector(enable_gamemode_dbus=True, bus=bus)
        gd.start(lambda _g: None)
        self.assertEqual(bus.subs, 1)
        self.assertEqual(bus.unsubs, 0)

        # Disable GameMode via live config reload -> unsubscribes
        gd.update_config({"enable_gamemode_dbus": False})
        self.assertEqual(bus.unsubs, 1)

        # Re-enable GameMode -> subscribes again
        gd.update_config({"enable_gamemode_dbus": True})
        self.assertEqual(bus.subs, 2)
        gd.stop()

    def test_declarative_menu_do_trick_submenu_and_app_dispatch(self) -> None:
        # Both overlay and tray menus expose the Do Trick submenu with stretch, yawn, run
        for surface in ("overlay", "tray"):
            items = build_menu(MenuState(is_snoozing=False), surface=surface)
            trick_menu = next((i for i in items if i.label == "Do Trick"), None)
            self.assertIsNotNone(trick_menu)
            assert trick_menu is not None
            self.assertTrue(trick_menu.enabled)
            actions = index_menu_actions(items)
            for trick_id in ("stretch", "yawn", "run", "playful_roll", "meow", "groom"):
                self.assertIn(MenuAction(MenuActionKind.DO_TRICK, trick_id), actions.values())

        # Disabled while snoozing
        snooze_items = build_menu(MenuState(is_snoozing=True), surface="tray")
        snooze_trick = next(i for i in snooze_items if i.label == "Do Trick")
        self.assertFalse(snooze_trick.enabled)


if __name__ == "__main__":
    unittest.main()
