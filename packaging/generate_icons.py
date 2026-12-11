#!/usr/bin/env python3
"""Generate square hicolor application icons from Manu's sliced idle sprite."""

from __future__ import annotations

from pathlib import Path
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SRC = REPO_ROOT / "assets" / "sprites" / "idle_sit" / "frame_01.png"
DEFAULT_OUT_DIR = REPO_ROOT / "packaging" / "icons"
ICON_SIZES = (64, 128, 256)
ICO_SIZES = ((16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256))


def _render_square_icon(src: Image.Image, size: int) -> Image.Image:
    sw, sh = src.size
    pad = max(2, round(size * 0.06))
    avail = size - pad * 2
    scale = min(avail / sw, avail / sh)
    tw = max(1, round(sw * scale))
    th = max(1, round(sh * scale))
    resample = Image.Resampling.NEAREST if scale >= 1.5 else Image.Resampling.LANCZOS
    resized = src.resize((tw, th), resample)

    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    px = (size - tw) // 2
    py = (size - th) // 2
    canvas.paste(resized, (px, py), resized)
    return canvas


def generate_icons(src_path: Path = DEFAULT_SRC, out_dir: Path = DEFAULT_OUT_DIR) -> list[Path]:
    src = Image.open(src_path).convert("RGBA")
    bbox = src.getchannel("A").getbbox()
    if bbox is not None:
        src = src.crop(bbox)

    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    largest_canvas: Image.Image | None = None
    for size in ICON_SIZES:
        canvas = _render_square_icon(src, size)
        if size == 256:
            largest_canvas = canvas
        dest = out_dir / f"manu-buddy-{size}.png"
        canvas.save(dest, format="PNG", optimize=True)
        written.append(dest)

    ico_src = largest_canvas if largest_canvas is not None else _render_square_icon(src, 256)
    ico_dest = out_dir / "manu-buddy.ico"
    ico_src.save(ico_dest, format="ICO", sizes=list(ICO_SIZES))
    written.append(ico_dest)
    return written


if __name__ == "__main__":
    paths = generate_icons()
    for p in paths:
        print(f"Generated {p}")
