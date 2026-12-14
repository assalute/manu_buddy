"""Automated QA tests for sliced Manu sprites, manifest.json, and previews."""

from __future__ import annotations

import json
import statistics
import sys
import unittest
from pathlib import Path

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
SPRITES_DIR = REPO_ROOT / "assets" / "sprites"
PREVIEWS_DIR = REPO_ROOT / "assets" / "previews"
MANIFEST_PATH = SPRITES_DIR / "manifest.json"
TOOLS_DIR = REPO_ROOT / "tools"

EXPECTED_CLIPS: dict[str, dict[str, object]] = {
    "walk": {"count": 12, "fps": 12, "loop": True, "directional": True},
    "idle_sit": {"count": 6, "fps": 5, "loop": True, "directional": False},
    "groom": {"count": 13, "fps": 7, "loop": True, "directional": False},
    "sleep": {"count": 6, "fps": 3, "loop": True, "directional": False},
    "playful_roll": {"count": 15, "fps": 6, "loop": False, "directional": True},
    "jump": {"count": 12, "fps": 14, "loop": False, "directional": True},
    "meow": {"count": 6, "fps": 7, "loop": False, "directional": False},
    "react_happy": {"count": 6, "fps": 7, "loop": True, "directional": False},
    "react_irritated": {"count": 6, "fps": 7, "loop": True, "directional": False},
    "dragged": {"count": 12, "fps": 7, "loop": True, "directional": False},
    "fall": {"count": 4, "fps": 10, "loop": True, "directional": True},
    "land": {"count": 8, "fps": 16, "loop": False, "directional": True},
    "stretch": {"count": 12, "fps": 10, "loop": False, "directional": False},
    "yawn": {"count": 12, "fps": 10, "loop": False, "directional": False},
    "run": {"count": 12, "fps": 18, "loop": True, "directional": True},
    "transition_stand_to_sit": {"count": 6, "fps": 14, "loop": False, "directional": True},
    "transition_sit_to_sleep": {"count": 6, "fps": 14, "loop": False, "directional": False},
    "transition_sit_to_roll": {"count": 6, "fps": 14, "loop": False, "directional": False},
}

EXPECTED_FALLBACKS: dict[str, str] = {
    "jump": "walk",
    "meow": "idle_sit",
    "react_happy": "playful_roll",
    "react_irritated": "idle_sit",
    "dragged": "playful_roll",
    "fall": "walk",
    "land": "idle_sit",
    "stretch": "idle_sit",
    "yawn": "idle_sit",
    "run": "walk",
}


class TestSpriteManifestAndAssets(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not MANIFEST_PATH.is_file():
            raise AssertionError(
                f"Missing {MANIFEST_PATH}; run `python3 tools/slice_sprites.py` first."
            )
        cls.manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))

    def test_manifest_top_level_schema(self) -> None:
        self.assertEqual(self.manifest["version"], 2)
        self.assertEqual(self.manifest["pack_id"], "default")
        self.assertEqual(self.manifest["render_filter"], "nearest")
        self.assertEqual(self.manifest["base_height_px"], 128)
        self.assertEqual(set(self.manifest["clips"].keys()), set(EXPECTED_CLIPS.keys()))
        self.assertEqual(self.manifest["fallbacks"], EXPECTED_FALLBACKS)
        for fallback_target in self.manifest["fallbacks"].values():
            self.assertIn(fallback_target, self.manifest["clips"])
        self.assertEqual(self.manifest["clips"]["meow"]["cues"], {"1": ["meow"]})
        self.assertEqual(self.manifest["clips"]["land"]["cues"], {"0": ["land"]})
        stretch_durs = self.manifest["clips"]["stretch"].get("frame_durations")
        self.assertIsNotNone(stretch_durs)
        self.assertEqual(len(stretch_durs), 12)
        self.assertGreater(sum(stretch_durs), 2.5)

    def test_clip_metadata_and_uniform_dimensions(self) -> None:
        clips = self.manifest["clips"]
        for clip_name, spec in EXPECTED_CLIPS.items():
            with self.subTest(clip=clip_name):
                meta = clips[clip_name]
                self.assertEqual(len(meta["frames"]), spec["count"])
                self.assertEqual(meta["fps"], spec["fps"])
                self.assertEqual(meta["loop"], spec["loop"])
                self.assertEqual(meta["directional"], spec["directional"])

                cw = meta["canvas_width"]
                ch = meta["canvas_height"]
                ax = meta["anchor_x"]
                ay = meta["anchor_y"]
                self.assertIsInstance(cw, int)
                self.assertIsInstance(ch, int)
                self.assertGreater(cw, 32)
                self.assertGreater(ch, 32)
                self.assertTrue(0 <= ax <= cw, f"anchor_x={ax} outside [0, {cw}]")
                self.assertTrue(0 <= ay <= ch, f"anchor_y={ay} outside [0, {ch}]")

                for idx, rel_path in enumerate(meta["frames"], start=1):
                    self.assertEqual(rel_path, f"{clip_name}/frame_{idx:02d}.png")
                    frame_path = SPRITES_DIR / rel_path
                    self.assertTrue(frame_path.is_file(), f"Missing frame {frame_path}")
                    with Image.open(frame_path) as img:
                        self.assertEqual(img.mode, "RGBA")
                        self.assertEqual(img.size, (cw, ch))
                        alpha = img.getchannel("A")
                        self.assertIsNotNone(alpha.getbbox(), f"Empty alpha in {rel_path}")

    def test_clean_alpha_borders_and_zero_green_fringe(self) -> None:
        clips = self.manifest["clips"]
        for clip_name, meta in clips.items():
            for rel_path in meta["frames"]:
                with self.subTest(frame=rel_path):
                    with Image.open(SPRITES_DIR / rel_path) as img:
                        rgba = img.convert("RGBA")
                        w, h = rgba.size
                        px = rgba.load()

                        # All 4 corners must be transparent
                        for cx, cy in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)):
                            self.assertEqual(px[cx, cy][3], 0, f"Opaque corner ({cx},{cy})")

                        # Top, left, and right outer 1px borders must be clean (nothing clipped)
                        for x in range(w):
                            self.assertEqual(px[x, 0][3], 0, f"Clipped top edge at x={x}")
                        for y in range(h):
                            self.assertEqual(px[0, y][3], 0, f"Clipped left edge at y={y}")
                            self.assertEqual(px[w - 1, y][3], 0, f"Clipped right edge at y={y}")
                        if clip_name in ("dragged", "fall"):
                            for x in range(w):
                                self.assertEqual(
                                    px[x, h - 1][3], 0, f"Clipped bottom edge at x={x}"
                                )

                        # Zero green chroma fringe anywhere + zero RGB leakage on transparent px
                        data = rgba.tobytes()
                        for i in range(0, len(data), 4):
                            r, g, b, a = data[i], data[i + 1], data[i + 2], data[i + 3]
                            if a == 0:
                                self.assertEqual((r, g, b), (0, 0, 0))
                            else:
                                green_excess = g - max(r, b)
                                self.assertLessEqual(
                                    green_excess,
                                    0,
                                    f"Green fringe pixel ({r},{g},{b},a={a}) in {rel_path}",
                                )

    def test_scale_normalization_and_alignment_invariants(self) -> None:
        clips = self.manifest["clips"]

        # 1. groom rescaled to match idle_sit height (~0.88x source correction)
        idle_h = clips["idle_sit"]["canvas_height"]
        groom_h = clips["groom"]["canvas_height"]
        self.assertLessEqual(abs(groom_h - idle_h), 6)

        # 2. dragged keeps long-cat vertical proportions (NOT shrunk to 128px) and scruff anchor
        drag_meta = clips["dragged"]
        self.assertGreater(drag_meta["canvas_height"], 180)
        scruff_frac = drag_meta["anchor_y"] / drag_meta["canvas_height"]
        self.assertTrue(0.18 <= scruff_frac <= 0.28, f"Unexpected dragged anchor_y frac: {scruff_frac}")

        drag_tops: list[int] = []
        for rel_path in drag_meta["frames"]:
            with Image.open(SPRITES_DIR / rel_path) as img:
                bbox = img.getchannel("A").getbbox()
                self.assertIsNotNone(bbox)
                drag_tops.append(bbox[1])
        self.assertLessEqual(
            max(drag_tops) - min(drag_tops),
            2,
            f"dragged top/scruff alignment drift across frames: {drag_tops}",
        )

        # 3. playful_roll aligned by torso/back baseline with zero vertical bounce
        torso_bottoms: list[float] = []
        for rel_path in clips["playful_roll"]["frames"]:
            with Image.open(SPRITES_DIR / rel_path) as img:
                alpha = img.getchannel("A")
                w, h = alpha.size
                ab = alpha.tobytes()
                col_bottoms = []
                for x in range(int(w * 0.25), int(w * 0.75)):
                    for y in range(h - 1, -1, -1):
                        if ab[y * w + x] >= 128:
                            col_bottoms.append(y)
                            break
                torso_bottoms.append(statistics.median(col_bottoms))
        self.assertLessEqual(
            max(torso_bottoms) - min(torso_bottoms),
            2.0,
            f"playful_roll torso baseline bounce: {torso_bottoms}",
        )

    def test_preview_gifs_and_contact_sheet(self) -> None:
        for clip_name, spec in EXPECTED_CLIPS.items():
            gif_path = PREVIEWS_DIR / f"{clip_name}.gif"
            with self.subTest(preview=gif_path.name):
                self.assertTrue(gif_path.is_file(), f"Missing preview GIF {gif_path}")
                with Image.open(gif_path) as gif:
                    self.assertEqual(gif.format, "GIF")
                    self.assertEqual(getattr(gif, "n_frames", 1), spec["count"])

        contact_sheet = PREVIEWS_DIR / "contact_sheet.png"
        self.assertTrue(contact_sheet.is_file(), f"Missing {contact_sheet}")
        with Image.open(contact_sheet) as sheet:
            self.assertEqual(sheet.format, "PNG")
            self.assertGreater(sheet.width, 600)
            self.assertGreater(sheet.height, 600)

    def test_chroma_key_defringe_preserves_whiskers_outline_and_blue_eyes(self) -> None:
        if str(TOOLS_DIR) not in sys.path:
            sys.path.insert(0, str(TOOLS_DIR))
        import slice_sprites

        # 5x1 synthetic test strip:
        # 0: pure #00FF00 background -> alpha 0
        # 1: JPEG-blended whisker edge (148, 226, 117) -> warm white, zero green excess
        # 2: JPEG-blended dark outline (31, 123, 24) -> dark warm brown, zero green excess
        # 3: solid blue eye (119, 148, 178) -> untouched opaque blue
        # 4: solid cream fur (232, 214, 190) -> untouched opaque cream
        strip = Image.new("RGB", (5, 1))
        strip.putpixel((0, 0), (0, 255, 0))
        strip.putpixel((1, 0), (148, 226, 117))
        strip.putpixel((2, 0), (31, 123, 24))
        strip.putpixel((3, 0), (119, 148, 178))
        strip.putpixel((4, 0), (232, 214, 190))

        keyed = slice_sprites.chroma_key_and_defringe(strip)
        self.assertEqual(keyed.getpixel((0, 0)), (0, 0, 0, 0))

        wr, wg, wb, wa = keyed.getpixel((1, 0))
        self.assertGreater(wa, 100)
        self.assertGreater(wr, 180)
        self.assertLessEqual(wg, max(wr, wb))

        dr, dg, db, da = keyed.getpixel((2, 0))
        self.assertGreater(da, 80)
        self.assertLess(dr, 90)
        self.assertLessEqual(dg, max(dr, db))

        self.assertEqual(keyed.getpixel((3, 0)), (119, 148, 178, 255))
        self.assertEqual(keyed.getpixel((4, 0)), (232, 214, 190, 255))


if __name__ == "__main__":
    unittest.main()
