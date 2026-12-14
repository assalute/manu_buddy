#!/usr/bin/env python3
"""Slice, chroma-key, defringe, normalize, and package Manu sprite sheets.

Processes all 11 ``*_new.{jpeg,jpg,png}`` chroma-green sheets in
``generated_sprite_templates/`` into 12 normalized transparent PNG clips under
``assets/sprites/``, emits ``assets/sprites/manifest.json`` matching
``docs/ARCHITECTURE.md``, and generates animated preview GIFs plus a dark-bg
QA contact sheet in ``assets/previews/``.

Pure Pillow implementation (no NumPy required) and fully idempotent.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import statistics
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from PIL import Image, ImageChops, ImageDraw, ImageFont

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INPUT_DIR = REPO_ROOT / "generated_sprite_templates"
DEFAULT_OUTPUT_DIR = REPO_ROOT / "assets" / "sprites"
DEFAULT_PREVIEWS_DIR = REPO_ROOT / "assets" / "previews"

# Chroma-key thresholds on green_excess = max(0, g - max(r, b))
KEY_LOW_THRESHOLD = 28     # <= this: fully opaque foreground (alpha=255)
KEY_HIGH_THRESHOLD = 145   # >= this: fully transparent background (alpha=0)
ALPHA_CUTOFF_POST = 10     # Snap ultra-faint post-resize alpha noise to 0
DETECTION_EXCESS_MAX = 120 # Threshold for coarse frame segmentation
MIN_FRAME_GAP_PX = 12      # Minimum horizontal background gap at 2720px ref width
MIN_FRAME_WIDTH_PX = 40    # Ignore stray specks narrower than this (at 2720px ref)
MIN_ROW_GAP_PX = 20        # Minimum vertical background gap between sprite rows (at 2720px ref)
MIN_ROW_HEIGHT_PX = 40     # Ignore stray specks shorter than this (at 2720px ref)
REF_SHEET_WIDTH_PX = 2720.0

# Dragged long-cat scale multiplier relative to base_scale (keeps head/shoulders
# consistent with idle_sit without squishing the stretched body to 128px height).
DRAGGED_SCALE_FACTOR = 0.82
DRAGGED_ANCHOR_Y_FRAC = 0.22  # Scruff/collar position (~20-25% from canvas top)

FALLBACKS: dict[str, str] = {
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

ValignMode = Literal["bottom", "sheet_baseline", "torso_bottom", "top_scruff", "center"]
HalignMode = Literal["centroid", "head_centroid"]
ScaleMode = Literal[
    "base",
    "match_idle_height",
    "match_walk_height",
    "match_first_walk_height",
    "match_walk_width",
    "dragged",
]

# Standing-cat height ratios relative to idle_sit (128px):
# - Tail-down standing poses (e.g. playful_roll Frame 1): ~80% of sitting height (~102px)
# - Raised-tail gallop (run): ~90% of sitting height (~115px) so head & body match walk/jump/land
WALK_HEIGHT_TO_IDLE_RATIO = 0.80
RUN_HEIGHT_TO_IDLE_RATIO = 0.90


@dataclass(frozen=True)
class ClipSpec:
    name: str
    source_stem: str
    fps: int
    loop: bool
    directional: bool
    frame_indices: tuple[int, ...] | None  # None = all detected frames
    scale_mode: ScaleMode
    valign: ValignMode
    halign: HalignMode
    optional: bool = False
    cues: tuple[tuple[int, tuple[str, ...]], ...] = ()
    frame_durations: tuple[float, ...] | None = None
    extra_sources: tuple[tuple[str, tuple[int, ...] | None], ...] = ()
    flip_x: bool = False
    flip_frame_indices: tuple[int, ...] = ()


# Linger comfortably in the deep "down" stretch (Frames 5-7) and arched recovery (Frame 9)
STRETCH_FRAME_DURATIONS: tuple[float, ...] = (
    0.12, 0.12, 0.13, 0.15,
    0.40, 0.65, 0.60,
    0.16, 0.26, 0.15, 0.14, 0.14,
)


CLIP_SPECS: tuple[ClipSpec, ...] = (
    ClipSpec("walk", "walking_new", 12, True, True, None, "match_idle_height", "bottom", "centroid"),
    ClipSpec("idle_sit", "sitting_and_idle_new", 5, True, True, None, "base", "bottom", "head_centroid", flip_x=True),
    # Keep original paw-licking sprites (grooming_new) and append behind-ear brushing frames (grooming_ear_new):
    # ready -> lick -> nose/eye wipe -> lick in between -> lift -> behind-ear brush -> sweep down
    ClipSpec(
        "groom",
        "grooming_new",
        7,
        True,
        True,
        (5, 1, 2, 3, 4, 3, 1, 2, 3),
        "match_idle_height",
        "bottom",
        "centroid",
        extra_sources=(("grooming_ear_new", (1, 2, 3, 4)),),
        flip_x=True,
    ),
    ClipSpec("sleep", "sleeping_new", 3, True, True, None, "base", "bottom", "centroid", flip_x=True),
    # Standing -> flop onto back -> playful rolling/pawing -> reversed flop back onto feet (15 frames)
    ClipSpec(
        "playful_roll",
        "playful_new",
        6,
        False,
        True,
        (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 2, 1, 0),
        "match_first_walk_height",
        "torso_bottom",
        "centroid",
    ),
    ClipSpec("jump", "jumping_new", 14, False, True, None, "base", "bottom", "centroid"),
    ClipSpec("meow", "meowing_new", 7, False, True, None, "base", "bottom", "head_centroid", cues=((1, ("meow",)),), flip_x=True),
    ClipSpec("react_happy", "react_happy_new", 7, True, True, None, "base", "bottom", "head_centroid", flip_x=True),
    ClipSpec("react_irritated", "react_irritated_new", 7, True, True, None, "base", "bottom", "head_centroid", flip_x=True),
    ClipSpec("dragged", "dragged_new", 7, True, False, None, "dragged", "top_scruff", "head_centroid"),
    ClipSpec("fall", "falling_and_landing_new", 10, True, True, (0, 1), "base", "center", "centroid"),
    ClipSpec("land", "falling_and_landing_new", 16, False, True, (2, 3, 4, 5), "base", "bottom", "centroid", cues=((0, ("land",)),)),
    ClipSpec(
        "stretch",
        "stretching_new",
        10,
        False,
        True,
        None,
        "match_idle_height",
        "bottom",
        "centroid",
        frame_durations=STRETCH_FRAME_DURATIONS,
        flip_x=True,
    ),
    ClipSpec("yawn", "yawning_new", 10, False, True, None, "match_idle_height", "bottom", "head_centroid", flip_x=True),
    ClipSpec("run", "running_new", 18, True, True, None, "match_walk_height", "bottom", "centroid"),
    # Optional pose-transition clips (played forward & reversed by CoreEngine when present)
    ClipSpec(
        "transition_stand_to_sit",
        "transition_stand_to_sit_new",
        14,
        False,
        True,
        None,
        "base",
        "bottom",
        "centroid",
        optional=True,
        flip_frame_indices=(4, 5),
    ),
    ClipSpec("transition_sit_to_sleep", "transition_sit_to_sleep_new", 14, False, True, None, "base", "bottom", "head_centroid", optional=True, flip_x=True),
    ClipSpec("transition_sit_to_roll", "transition_sit_to_roll_new", 14, False, True, None, "base", "torso_bottom", "centroid", optional=True, flip_x=True),
)


@dataclass
class ExtractedFrame:
    """Single chroma-keyed frame cropped tightly from its source sheet."""

    image: Image.Image  # RGBA, defringed at native source resolution
    src_x: int          # Left X on original sheet
    src_y: int          # Top Y on original sheet
    src_w: int
    src_h: int
    anchor_local_x: float  # Horizontal reference (centroid or head centroid) within crop
    torso_bottom_local_y: float  # Torso/back bottom Y within crop (for playful_roll)
    row_index: int = 0
    row_ground_y: int = 0
    sheet_width: int = 2720

    @property
    def src_bottom(self) -> int:
        return self.src_y + self.src_h


def _build_alpha_lut() -> list[int]:
    lut: list[int] = []
    span = KEY_HIGH_THRESHOLD - KEY_LOW_THRESHOLD
    for exc in range(256):
        if exc <= KEY_LOW_THRESHOLD:
            lut.append(255)
        elif exc >= KEY_HIGH_THRESHOLD:
            lut.append(0)
        else:
            lut.append(round(255 * (KEY_HIGH_THRESHOLD - exc) / span))
    return lut


_ALPHA_LUT = _build_alpha_lut()


def find_source_sheet(input_dir: Path, stem: str) -> Path:
    for ext in (".jpeg", ".jpg", ".png"):
        candidate = input_dir / f"{stem}{ext}"
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(f"Missing sprite sheet for '{stem}' in {input_dir}")


def chroma_key_and_defringe(crop_rgb: Image.Image) -> Image.Image:
    """Remove #00FF00 background and eliminate green spill on edge pixels.

    Manu's palette contains zero pure-green hues (fur/outline/pink have R >= G,
    white has R ~= G ~= B, blue eyes have B > G). Therefore any positive
    ``green_excess = G - max(R, B)`` comes purely from the chroma-green backdrop
    or JPEG ringing around it.
    """
    r_band, g_band, b_band = crop_rgb.split()
    max_rb = ImageChops.lighter(r_band, b_band)
    green_excess = ImageChops.subtract(g_band, max_rb)
    alpha_band = green_excess.point(_ALPHA_LUT)

    # Fast C-level despill for opaque pixels; semi-transparent edge pixels are
    # un-premultiplied in Python so white whiskers and dark outlines retain
    # exact brightness with zero green halo.
    w, h = crop_rgb.size
    r_bytes = r_band.tobytes()
    g_bytes = g_band.tobytes()
    b_bytes = b_band.tobytes()
    exc_bytes = green_excess.tobytes()
    a_bytes = alpha_band.tobytes()

    out = bytearray(w * h * 4)
    for i in range(w * h):
        a = a_bytes[i]
        if a == 0:
            continue  # Leave RGBA as (0, 0, 0, 0)
        r = r_bytes[i]
        g = g_bytes[i]
        b = b_bytes[i]
        exc = exc_bytes[i]
        idx = i * 4
        if exc == 0:
            out[idx] = r
            out[idx + 1] = g
            out[idx + 2] = b
            out[idx + 3] = a
        elif a == 255:
            # Opaque pixel with mild JPEG green ringing: clamp G cleanly into warm/neutral range
            if r >= b:
                g_target = (85 * r + 15 * b) // 100 if (r - b) > 6 else r
                g_clean = g if g < g_target else g_target
            else:
                g_clean = g if g < b else b
            out[idx] = r
            out[idx + 1] = g_clean
            out[idx + 2] = b
            out[idx + 3] = 255
        else:
            # Semi-transparent edge pixel: undo linear blend with (0, 255, 0)
            # Observed R = a_phys * R_f, B = a_phys * B_f, G ~= a_phys * G_f + (1 - a_phys) * 255
            a_phys = max(0.30, 1.0 - exc / 255.0)
            r_f = min(255, round(r / a_phys))
            b_f = min(255, round(b / a_phys))
            if r_f >= b_f:
                g_f = (85 * r_f + 15 * b_f) // 100 if (r_f - b_f) > 8 else r_f
            else:
                g_f = min(g, b_f)
            out[idx] = r_f
            out[idx + 1] = min(g_f, max(r_f, b_f))
            out[idx + 2] = b_f
            out[idx + 3] = a

    return Image.frombytes("RGBA", (w, h), bytes(out))


def _compute_x_centroid(alpha: Image.Image, y_start: int = 0, y_end: int | None = None) -> float:
    w, h = alpha.size
    sub = alpha.crop((0, y_start, w, h if y_end is None else max(y_start + 1, y_end)))
    col_proj = sub.resize((w, 1), Image.Resampling.BOX)
    vals = col_proj.tobytes()
    total = sum(vals)
    if total == 0:
        return w / 2.0
    return sum(x * v for x, v in enumerate(vals)) / total


def _compute_torso_bottom_y(alpha: Image.Image) -> float:
    """Estimate bottom baseline of Manu's torso/back (middle 50% width), ignoring curled tail tips."""
    w, h = alpha.size
    x0 = int(w * 0.25)
    x1 = max(x0 + 1, int(w * 0.75))
    a_bytes = alpha.tobytes()
    bottoms: list[int] = []
    for x in range(x0, x1):
        for y in range(h - 1, -1, -1):
            if a_bytes[y * w + x] >= 128:
                bottoms.append(y + 1)
                break
    if not bottoms:
        return float(h)
    return float(statistics.median(bottoms))


def _find_runs(proj: bytes, min_gap: int, min_span: int) -> list[tuple[int, int]]:
    runs: list[tuple[int, int]] = []
    in_run = False
    run_start = 0
    gap = 0
    for idx, val in enumerate(proj):
        if val > 0:
            if not in_run:
                run_start = idx
                in_run = True
            gap = 0
        elif in_run:
            gap += 1
            if gap > min_gap:
                end = idx - gap
                if (end - run_start + 1) >= min_span:
                    runs.append((run_start, end))
                in_run = False
    if in_run:
        end = len(proj) - 1
        if (end - run_start + 1) >= min_span:
            runs.append((run_start, end))
    return runs


def extract_sheet_frames(sheet_path: Path, halign: HalignMode) -> list[ExtractedFrame]:
    """Locate, chroma-key, and measure all frames in a 1-row or multi-row sprite sheet.

    Supports both single horizontal strips (e.g. 1x6) and multi-row grids
    (e.g. 2x4 = 8 frames, 2x6 = 12 frames), read top-to-bottom, left-to-right.
    """
    sheet = Image.open(sheet_path).convert("RGB")
    w, h = sheet.size

    # Fast C-level coarse foreground mask for frame segmentation
    r_band, g_band, b_band = sheet.split()
    green_excess = ImageChops.subtract(g_band, ImageChops.lighter(r_band, b_band))
    coarse_mask = green_excess.point(lambda v: 255 if v < DETECTION_EXCESS_MAX else 0)

    res_scale = w / REF_SHEET_WIDTH_PX
    min_row_gap = max(4, round(MIN_ROW_GAP_PX * res_scale))
    min_row_height = max(16, round(MIN_ROW_HEIGHT_PX * res_scale))
    min_frame_gap = max(3, round(MIN_FRAME_GAP_PX * res_scale))
    min_frame_width = max(16, round(MIN_FRAME_WIDTH_PX * res_scale))

    # First segment horizontal rows (top-to-bottom)
    row_proj = coarse_mask.resize((1, h), Image.Resampling.BILINEAR).tobytes()
    row_runs = _find_runs(row_proj, min_row_gap, min_row_height)
    if not row_runs:
        raise RuntimeError(f"No sprite rows found in {sheet_path.name}")

    frames: list[ExtractedFrame] = []
    pad = max(2, min(8, round(8 * res_scale)))
    for row_idx, (ry0, ry1) in enumerate(row_runs):
        row_mask = coarse_mask.crop((0, ry0, w, ry1 + 1))
        col_proj = row_mask.resize((w, 1), Image.Resampling.BILINEAR).tobytes()
        col_runs = _find_runs(col_proj, min_frame_gap, min_frame_width)

        row_min_y = 0 if row_idx == 0 else (row_runs[row_idx - 1][1] + ry0) // 2
        row_max_y = h if row_idx + 1 == len(row_runs) else (ry1 + row_runs[row_idx + 1][0]) // 2

        row_frames: list[ExtractedFrame] = []
        for col_idx, (x0, x1) in enumerate(col_runs):
            cell_mask = coarse_mask.crop((x0, ry0, x1 + 1, ry1 + 1))
            cell_bb = cell_mask.getbbox()
            if cell_bb is None:
                continue
            col_min_x = 0 if col_idx == 0 else (col_runs[col_idx - 1][1] + x0) // 2
            col_max_x = w if col_idx + 1 == len(col_runs) else (x1 + col_runs[col_idx + 1][0]) // 2
            cx0 = max(col_min_x, x0 + cell_bb[0] - pad)
            cy0 = max(row_min_y, ry0 + cell_bb[1] - pad)
            cx1 = min(col_max_x, x0 + cell_bb[2] + pad)
            cy1 = min(row_max_y, ry0 + cell_bb[3] + pad)

            keyed = chroma_key_and_defringe(sheet.crop((cx0, cy0, cx1, cy1)))
            alpha = keyed.getchannel("A")
            tight_bb = alpha.getbbox()
            if tight_bb is None:
                continue
            keyed_tight = keyed.crop(tight_bb)
            alpha_tight = keyed_tight.getchannel("A")
            tw, th = keyed_tight.size

            if halign == "head_centroid":
                # Top 32% captures Manu's head/ears (prevents wagging tail from shifting body)
                head_end = max(1, int(th * (0.24 if th > 500 else 0.34)))
                anchor_local_x = _compute_x_centroid(alpha_tight, 0, head_end)
            else:
                anchor_local_x = _compute_x_centroid(alpha_tight)

            torso_bottom = _compute_torso_bottom_y(alpha_tight)
            row_frames.append(
                ExtractedFrame(
                    image=keyed_tight,
                    src_x=cx0 + tight_bb[0],
                    src_y=cy0 + tight_bb[1],
                    src_w=tw,
                    src_h=th,
                    anchor_local_x=anchor_local_x,
                    torso_bottom_local_y=torso_bottom,
                    row_index=row_idx,
                    sheet_width=w,
                )
            )

        if row_frames:
            row_ground = max(fr.src_bottom for fr in row_frames)
            for fr in row_frames:
                fr.row_ground_y = row_ground
            frames.extend(row_frames)

    if len(frames) < 2:
        raise RuntimeError(f"Expected >= 2 frames in {sheet_path.name}, found {len(frames)}")
    return frames


def post_resize_clean(img: Image.Image) -> Image.Image:
    """Eliminate any Lanczos ringing green excess or faint alpha noise after downscale."""
    r, g, b, a = img.split()
    max_rb = ImageChops.lighter(r, b)
    g_clean = ImageChops.darker(g, max_rb)
    a_clean = a.point(lambda v: 0 if v < ALPHA_CUTOFF_POST else v)

    # Zero RGB on fully transparent pixels so PNG compresses cleanly with zero color leakage
    zero_mask = a_clean.point(lambda v: 255 if v > 0 else 0)
    r_clean = ImageChops.darker(r, zero_mask)
    g_clean = ImageChops.darker(g_clean, zero_mask)
    b_clean = ImageChops.darker(b, zero_mask)
    return Image.merge("RGBA", (r_clean, g_clean, b_clean, a_clean))


def compose_clip_frames(
    frames: list[ExtractedFrame],
    scale: float | list[float],
    valign: ValignMode,
) -> tuple[list[Image.Image], int, int, int, int]:
    """Scale and align frames onto a uniform transparent canvas.

    Returns ``(canvas_frames, canvas_width, canvas_height, anchor_x, anchor_y)``.
    """
    scales = [float(scale)] * len(frames) if isinstance(scale, (int, float)) else list(scale)
    scaled_items: list[tuple[Image.Image, float, float, ExtractedFrame]] = []
    for fr, fr_scale in zip(frames, scales):
        sw = max(1, round(fr.src_w * fr_scale))
        sh = max(1, round(fr.src_h * fr_scale))
        resized = post_resize_clean(fr.image.resize((sw, sh), Image.Resampling.LANCZOS))
        scaled_ax = fr.anchor_local_x * (sw / fr.src_w)
        scaled_torso_y = fr.torso_bottom_local_y * (sh / fr.src_h)
        scaled_items.append((resized, scaled_ax, scaled_torso_y, fr))

    # Horizontal canvas sizing around aligned anchor_x
    pad_x = 2
    max_left = max(ax for _, ax, _, _ in scaled_items)
    max_right = max(img.width - ax for img, ax, _, _ in scaled_items)
    raw_width = math.ceil(max_left + max_right) + pad_x * 2
    canvas_width = raw_width + (raw_width % 2)  # Even width for clean integer centering
    # Shift anchor_x so sprite sits symmetrically centered with equal breathing room
    left_slack = (canvas_width - (max_left + max_right)) / 2.0
    anchor_x = round(left_slack + max_left)

    # Vertical canvas sizing and per-frame Y placement
    pad_top = 2
    placements_y: list[int] = []
    if valign == "bottom":
        max_h = max(img.height for img, _, _, _ in scaled_items)
        canvas_height = max_h + pad_top
        if canvas_height % 2:
            canvas_height += 1
        anchor_y = canvas_height
        for img, _, _, _ in scaled_items:
            placements_y.append(canvas_height - img.height)

    elif valign == "sheet_baseline":
        # Preserve vertical lift above each row's ground baseline (works for 1-row and 2-row jump sheets)
        lifts = [
            round(max(0, (fr.row_ground_y or fr.src_bottom) - fr.src_bottom) * fr_scale)
            for (_, _, _, fr), fr_scale in zip(scaled_items, scales)
        ]
        max_total_h = max(img.height + lift for (img, _, _, _), lift in zip(scaled_items, lifts))
        canvas_height = max_total_h + pad_top
        if canvas_height % 2:
            canvas_height += 1
        anchor_y = canvas_height
        for (img, _, _, _), lift in zip(scaled_items, lifts):
            placements_y.append(canvas_height - lift - img.height)

    elif valign == "torso_bottom":
        # Align Manu's back/torso baseline across all frames; allow curled tail overhang cleanly below
        max_above = max(ty for _, _, ty, _ in scaled_items)
        max_below = max(img.height - ty for img, _, ty, _ in scaled_items)
        pad_bottom = 2
        torso_line_y = math.ceil(max_above) + pad_top
        canvas_height = torso_line_y + math.ceil(max_below) + pad_bottom
        if canvas_height % 2:
            canvas_height += 1
            torso_line_y += 1
        # Anchor on the first frame's standing paw/bottom edge so standing start/end frames sit
        # flush on the floor/window baseline while curled tail tips overhang cleanly below.
        first_bottom = round(torso_line_y + (scaled_items[0][0].height - scaled_items[0][2]))
        anchor_y = min(canvas_height, first_bottom)
        for _, _, ty, _ in scaled_items:
            placements_y.append(round(torso_line_y - ty))

    elif valign == "top_scruff":
        # Align all frames by their top (head/scruff) edge so Frame 5 (y=528) matches Frames 1-4,6 (y=504)
        max_h = max(img.height for img, _, _, _ in scaled_items)
        pad_bottom = 2
        canvas_height = max_h + pad_top + pad_bottom
        if canvas_height % 2:
            canvas_height += 1
        anchor_y = round(canvas_height * DRAGGED_ANCHOR_Y_FRAC)
        for _ in scaled_items:
            placements_y.append(pad_top)

    elif valign == "center":
        max_h = max(img.height for img, _, _, _ in scaled_items)
        pad_bottom = 2
        canvas_height = max_h + pad_top + pad_bottom
        if canvas_height % 2:
            canvas_height += 1
        anchor_y = canvas_height
        for img, _, _, _ in scaled_items:
            placements_y.append((canvas_height - img.height) // 2)

    else:
        raise ValueError(f"Unknown valign mode: {valign}")

    canvas_frames: list[Image.Image] = []
    body_centroids_x: list[float] = []
    for (img, ax, _, _), py in zip(scaled_items, placements_y):
        canvas = Image.new("RGBA", (canvas_width, canvas_height), (0, 0, 0, 0))
        px = round(anchor_x - ax)
        # Clamp strictly within canvas bounds
        px = max(0, min(canvas_width - img.width, px))
        py = max(0, min(canvas_height - img.height, py))
        canvas.paste(img, (px, py))
        canvas_frames.append(canvas)
        body_centroids_x.append(px + _compute_x_centroid(img.getchannel("A")))

    # Export head/scruff anchor_x for dragged; median body centroid X for all other clips
    # so sitting/grooming/walking clips share a consistent horizontal body center.
    export_anchor_x = anchor_x if valign == "top_scruff" else round(statistics.median(body_centroids_x))
    return canvas_frames, canvas_width, canvas_height, export_anchor_x, anchor_y


def save_preview_gif(
    frames: list[Image.Image],
    fps: int,
    out_path: Path,
    frame_durations: tuple[float, ...] | None = None,
) -> None:
    """Write a crisp transparent animated GIF preview with clean frame disposal."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if frame_durations is not None and len(frame_durations) == len(frames):
        duration_ms: int | list[int] = [max(20, round(d * 1000)) for d in frame_durations]
    else:
        duration_ms = max(20, round(1000 / max(1, fps)))
    palette_frames: list[Image.Image] = []

    for fr in frames:
        # Composite semi-transparent edges over dark slate for clean GIF antialiasing,
        # while keeping pixels with alpha < 110 fully transparent (index 255).
        bg = Image.new("RGBA", fr.size, (30, 31, 41, 255))
        comp = Image.alpha_composite(bg, fr).convert("RGB")
        quant = comp.quantize(colors=255, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE)
        alpha = fr.getchannel("A")
        transparent_mask = alpha.point(lambda v: 255 if v < 110 else 0)
        quant.paste(255, mask=transparent_mask)
        palette_frames.append(quant)

    palette_frames[0].save(
        out_path,
        save_all=True,
        append_images=palette_frames[1:],
        duration=duration_ms,
        loop=0,
        transparency=255,
        disposal=2,
        optimize=False,
    )


def build_contact_sheet(
    clip_outputs: dict[str, tuple[list[Image.Image], dict]],
    out_path: Path,
) -> None:
    """Render a dark-background QA contact sheet showing all frames of all 12 clips."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    bg_color = (26, 28, 38, 255)
    card_bg = (36, 39, 52, 255)
    border_color = (64, 69, 92, 255)
    baseline_color = (95, 165, 255, 160)
    anchor_color = (255, 105, 135, 220)
    text_color = (228, 232, 245, 255)
    sub_color = (160, 168, 194, 255)

    label_w = 210
    cell_gap = 12
    row_pad_y = 14
    margin = 20
    header_h = 46

    max_frames = max(len(frames) for frames, _ in clip_outputs.values())
    max_frame_w = max(meta["canvas_width"] for _, meta in clip_outputs.values())
    row_heights = [max(meta["canvas_height"] + 16, 108) for _, meta in clip_outputs.values()]

    total_w = margin * 2 + label_w + max_frames * (max_frame_w + cell_gap)
    total_h = margin * 2 + header_h + sum(rh + row_pad_y for rh in row_heights)

    sheet = Image.new("RGBA", (total_w, total_h), bg_color)
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default()

    draw.text(
        (margin, margin),
        f"Manu Desktop Buddy - Sliced Sprite QA Contact Sheet ({len(clip_outputs)} Clips, Dark BG, Anchor Guides)",
        fill=text_color,
        font=font,
    )
    draw.text(
        (margin, margin + 18),
        "Blue dashed line = anchor_y baseline | Pink cross = (anchor_x, anchor_y) | Zero green fringe check",
        fill=sub_color,
        font=font,
    )

    cur_y = margin + header_h
    for clip_name, (frames, meta) in clip_outputs.items():
        cw = meta["canvas_width"]
        ch = meta["canvas_height"]
        ax = meta["anchor_x"]
        ay = meta["anchor_y"]
        row_h = max(ch + 16, 108)

        # Row container
        draw.rounded_rectangle(
            (margin, cur_y, total_w - margin, cur_y + row_h),
            radius=8,
            fill=card_bg,
            outline=border_color,
            width=1,
        )

        # Label column
        lx = margin + 12
        ly = cur_y + 14
        draw.text((lx, ly), clip_name, fill=text_color, font=font)
        draw.text((lx, ly + 18), f"{cw}x{ch}px  ({len(frames)} frames)", fill=sub_color, font=font)
        draw.text((lx, ly + 34), f"fps={meta['fps']} loop={meta['loop']}", fill=sub_color, font=font)
        draw.text((lx, ly + 50), f"dir={meta['directional']}", fill=sub_color, font=font)
        draw.text((lx, ly + 66), f"anchor=({ax}, {ay})", fill=sub_color, font=font)

        # Render each frame vertically centered within the row
        frame_top = cur_y + (row_h - ch) // 2
        anchor_line_y = min(cur_y + row_h - 2, frame_top + ay)
        for idx, fr in enumerate(frames):
            fx = margin + label_w + idx * (max_frame_w + cell_gap) + (max_frame_w - cw) // 2
            # Subtle frame box outline
            draw.rectangle(
                (fx - 1, frame_top - 1, fx + cw, frame_top + ch),
                outline=(52, 56, 74, 255),
                width=1,
            )
            # Baseline guide
            draw.line((fx, anchor_line_y, fx + cw, anchor_line_y), fill=baseline_color, width=1)
            sheet.alpha_composite(fr, (fx, frame_top))
            # Anchor crosshair on first frame
            if idx == 0:
                cx = fx + ax
                cy = anchor_line_y
                draw.line((cx - 4, cy, cx + 4, cy), fill=anchor_color, width=1)
                draw.line((cx, cy - 4, cx, cy + 4), fill=anchor_color, width=1)

        cur_y += row_h + row_pad_y

    sheet.convert("RGB").save(out_path, format="PNG", optimize=True)


def run_pipeline(
    input_dir: Path,
    output_dir: Path,
    previews_dir: Path,
    base_height_px: int = 128,
    drop_walk_tail_dip: bool = False,
    contact_sheet_copy: Path | None = None,
    pack_id: str = "default",
    display_name: str = "Manu (Default)",
    render_filter: str = "nearest",
) -> dict:
    """Slice all sprite sheets, write PNGs + manifest + preview GIFs + contact sheet."""
    output_dir.mkdir(parents=True, exist_ok=True)
    previews_dir.mkdir(parents=True, exist_ok=True)

    # Cache extracted frames per (source_stem, halign) so falling_and_landing_new is read once
    extracted_cache: dict[tuple[str, HalignMode], list[ExtractedFrame]] = {}

    def get_frames(spec: ClipSpec) -> list[ExtractedFrame]:
        key = (spec.source_stem, spec.halign)
        if key not in extracted_cache:
            sheet_path = find_source_sheet(input_dir, spec.source_stem)
            extracted_cache[key] = extract_sheet_frames(sheet_path, spec.halign)
        return extracted_cache[key]

    # Compute unified base_scale from idle_sit median source height
    idle_spec = next(s for s in CLIP_SPECS if s.name == "idle_sit")
    idle_frames = get_frames(idle_spec)
    idle_median_h = float(statistics.median(fr.src_h for fr in idle_frames))
    base_scale = base_height_px / idle_median_h

    # Reference standing-cat rendered width from walk (for clips with tall raised tails like stretch)
    walk_spec = next(s for s in CLIP_SPECS if s.name == "walk")
    walk_frames = get_frames(walk_spec)
    walk_median_h = float(statistics.median(fr.src_h for fr in walk_frames))
    walk_median_w = float(statistics.median(fr.src_w for fr in walk_frames))
    walk_target_w = walk_median_w * base_scale * ((idle_median_h * WALK_HEIGHT_TO_IDLE_RATIO) / walk_median_h)

    manifest_clips: dict[str, dict] = {}
    clip_outputs: dict[str, tuple[list[Image.Image], dict]] = {}

    for spec in CLIP_SPECS:
        if spec.optional:
            try:
                find_source_sheet(input_dir, spec.source_stem)
            except FileNotFoundError:
                continue

        raw_frames = get_frames(spec)
        if spec.name == "fall" and len(raw_frames) != 6:
            split_at = max(2, len(raw_frames) // 3)
            selected = list(raw_frames[:split_at])
        elif spec.name == "land" and len(raw_frames) != 6:
            split_at = max(2, len(raw_frames) // 3)
            selected = list(raw_frames[split_at:])
        elif spec.frame_indices is not None:
            selected = [raw_frames[i] for i in spec.frame_indices if i < len(raw_frames)]
        elif spec.name == "walk" and drop_walk_tail_dip and len(raw_frames) == 6:
            selected = [raw_frames[i] for i in (0, 1, 2, 4, 5)]
        else:
            selected = list(raw_frames)

        effective_fps = spec.fps

        if spec.scale_mode == "base":
            scale = base_scale
        elif spec.scale_mode == "match_idle_height":
            clip_median_h = float(statistics.median(fr.src_h for fr in selected))
            scale = base_scale * (idle_median_h / clip_median_h)
        elif spec.scale_mode == "match_walk_height":
            clip_median_h = float(statistics.median(fr.src_h for fr in selected))
            scale = base_scale * ((idle_median_h * RUN_HEIGHT_TO_IDLE_RATIO) / clip_median_h)
        elif spec.scale_mode == "match_first_walk_height":
            scale = base_scale * ((idle_median_h * WALK_HEIGHT_TO_IDLE_RATIO) / float(selected[0].src_h))
        elif spec.scale_mode == "match_walk_width":
            clip_median_w = float(statistics.median(fr.src_w for fr in selected))
            scale = walk_target_w / clip_median_w
        elif spec.scale_mode == "dragged":
            scale = base_scale * DRAGGED_SCALE_FACTOR
        else:
            raise ValueError(f"Unknown scale_mode: {spec.scale_mode}")

        frame_scales: list[float] = [scale] * len(selected)
        if spec.extra_sources:
            primary_sheet_w = float(selected[0].sheet_width)
            for extra_stem, extra_indices in spec.extra_sources:
                extra_key = (extra_stem, spec.halign)
                if extra_key not in extracted_cache:
                    extra_path = find_source_sheet(input_dir, extra_stem)
                    extracted_cache[extra_key] = extract_sheet_frames(extra_path, spec.halign)
                extra_raw = extracted_cache[extra_key]
                extra_sel = (
                    [extra_raw[i] for i in extra_indices if i < len(extra_raw)]
                    if extra_indices is not None
                    else list(extra_raw)
                )
                if extra_sel:
                    ext_sheet_w = float(extra_sel[0].sheet_width)
                    ext_scale = scale * (primary_sheet_w / ext_sheet_w)
                    selected.extend(extra_sel)
                    frame_scales.extend([ext_scale] * len(extra_sel))

        if spec.flip_x or spec.flip_frame_indices:
            flip_set = set(spec.flip_frame_indices)
            selected = [
                ExtractedFrame(
                    image=fr.image.transpose(Image.Transpose.FLIP_LEFT_RIGHT),
                    src_x=fr.src_x,
                    src_y=fr.src_y,
                    src_w=fr.src_w,
                    src_h=fr.src_h,
                    anchor_local_x=fr.src_w - fr.anchor_local_x,
                    torso_bottom_local_y=fr.torso_bottom_local_y,
                    row_index=fr.row_index,
                    row_ground_y=fr.row_ground_y,
                    sheet_width=fr.sheet_width,
                )
                if (spec.flip_x or idx in flip_set)
                else fr
                for idx, fr in enumerate(selected)
            ]

        canvas_frames, cw, ch, ax, ay = compose_clip_frames(selected, frame_scales, spec.valign)

        # Write transparent PNG frames idempotently (clean stale files first)
        clip_dir = output_dir / spec.name
        clip_dir.mkdir(parents=True, exist_ok=True)
        for stale in clip_dir.glob("frame_*.png"):
            stale.unlink()

        rel_paths: list[str] = []
        for idx, fr_img in enumerate(canvas_frames, start=1):
            filename = f"frame_{idx:02d}.png"
            fr_img.save(clip_dir / filename, format="PNG", optimize=True)
            rel_paths.append(f"{spec.name}/{filename}")

        meta: dict[str, object] = {
            "frames": rel_paths,
            "fps": effective_fps,
            "loop": spec.loop,
            "directional": spec.directional,
            "canvas_width": cw,
            "canvas_height": ch,
            "anchor_x": ax,
            "anchor_y": ay,
        }
        if spec.cues:
            meta["cues"] = {str(frame_idx): list(names) for frame_idx, names in spec.cues}
        if spec.frame_durations is not None and len(spec.frame_durations) == len(rel_paths):
            meta["frame_durations"] = list(spec.frame_durations)
        manifest_clips[spec.name] = meta
        clip_outputs[spec.name] = (canvas_frames, meta)

        # Animated GIF preview
        save_preview_gif(
            canvas_frames,
            effective_fps,
            previews_dir / f"{spec.name}.gif",
            frame_durations=spec.frame_durations,
        )

    manifest = {
        "version": 2,
        "pack_id": pack_id,
        "display_name": display_name,
        "render_filter": render_filter,
        "base_height_px": base_height_px,
        "clips": manifest_clips,
        "fallbacks": dict(FALLBACKS),
    }
    manifest_path = output_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    contact_sheet_path = previews_dir / "contact_sheet.png"
    build_contact_sheet(clip_outputs, contact_sheet_path)
    if contact_sheet_copy is not None:
        contact_sheet_copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(contact_sheet_path, contact_sheet_copy)

    return manifest


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Slice Manu chroma-green sprite sheets.")
    parser.add_argument("--input-dir", type=Path, default=DEFAULT_INPUT_DIR)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--previews-dir", type=Path, default=DEFAULT_PREVIEWS_DIR)
    parser.add_argument("--base-height", type=int, default=128)
    parser.add_argument(
        "--drop-walk-tail-dip",
        action="store_true",
        help="Skip walk frame 4 (tail-dip frame) for a tighter 5-frame loop.",
    )
    parser.add_argument(
        "--contact-sheet-copy",
        type=Path,
        default=None,
        help="Optional extra path to copy the QA contact sheet PNG.",
    )
    parser.add_argument("--pack-id", type=str, default="default")
    parser.add_argument("--display-name", type=str, default="Manu (Default)")
    parser.add_argument(
        "--render-filter",
        type=str,
        choices=("nearest", "smooth"),
        default="nearest",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    manifest = run_pipeline(
        input_dir=args.input_dir,
        output_dir=args.output_dir,
        previews_dir=args.previews_dir,
        base_height_px=args.base_height,
        drop_walk_tail_dip=args.drop_walk_tail_dip,
        contact_sheet_copy=args.contact_sheet_copy,
        pack_id=args.pack_id,
        display_name=args.display_name,
        render_filter=args.render_filter,
    )
    print(f"Sliced {len(manifest['clips'])} clips into {args.output_dir}")
    for name, meta in manifest["clips"].items():
        print(
            f"  {name:16s} {len(meta['frames'])} frames  "
            f"{meta['canvas_width']:3d}x{meta['canvas_height']:3d}  "
            f"anchor=({meta['anchor_x']:3d},{meta['anchor_y']:3d})  "
            f"fps={meta['fps']:2d}  loop={str(meta['loop']):5s}  dir={meta['directional']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
