# /// script
# requires-python = ">=3.11"
# dependencies = ["pillow==12.0.0", "numpy==2.3.5"]
# ///
"""Turn raw color/coverage frames into Discord-ready GIFs.

    uv run --script emoji/build_gifs.py RAW_DIR OUT_DIR [name ...]

One square crop and one palette per loop keep the framing and colors steady.
Every frame is stored whole with "restore to background", so nothing trails.
"""
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
from PIL import Image

SIZE, MARGIN, COLORS = 128, 1, 127
LINEAR = ((np.arange(256) / 255.0) ** 2.2).astype(np.float32)
ALL = ["wave", "happy", "excited", "playful", "working", "sad"]


def crop_square(name, masks):
    seen = masks.max(axis=0) > 127
    ys, xs = np.where(seen.any(1))[0], np.where(seen.any(0))[0]
    x0, x1, y0, y1 = xs[0], xs[-1] + 1, ys[0], ys[-1] + 1
    if min(x0, y0) == 0 or x1 == seen.shape[1] or y1 == seen.shape[0]:
        raise SystemExit(f"{name}: model touches the render edge: widen the stage camera")
    side = max(x1 - x0, y1 - y0) * SIZE / (SIZE - 2 * MARGIN)
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    return cx - side / 2, cy - side / 2, cx + side / 2, cy + side / 2


def shrink(channel, box):
    image = Image.fromarray(channel.astype(np.float32), "F")
    return np.asarray(image.resize((SIZE, SIZE), Image.Resampling.BOX, box=box))


def build(name, raw, out):
    folder = raw / name
    meta = json.loads((folder / "meta.json").read_text())
    masks = np.stack([np.asarray(Image.open(p).convert("L")) for p in sorted(folder.glob("mask-*.png"))])
    box = crop_square(name, masks)
    # Work on the used region only; the resize box is relative to it.
    left, top = max(0, int(box[0])), max(0, int(box[1]))
    right, bottom = min(masks.shape[2], int(box[2]) + 1), min(masks.shape[1], int(box[3]) + 1)
    pad = [(max(0, -int(np.floor(box[1]))), max(0, int(np.ceil(box[3])) - masks.shape[1])),
           (max(0, -int(np.floor(box[0]))), max(0, int(np.ceil(box[2])) - masks.shape[2]))]
    dx, dy = left - pad[1][0], top - pad[0][0]
    box = (box[0] - dx, box[1] - dy, box[2] - dx, box[3] - dy)
    frames, alphas = [], []
    for path, mask in zip(sorted(folder.glob("color-*.png")), masks):
        # Average only covered samples (in linear light), so edge pixels take
        # Qubit's own color and never the backdrop's: no fringe on any theme.
        inside = np.pad((mask[top:bottom, left:right] > 127).astype(np.float32), pad)
        color = Image.open(path).convert("RGB").crop((left, top, right, bottom))
        linear = np.pad(LINEAR[np.asarray(color)], [*pad, (0, 0)])
        cover = shrink(inside, box)
        rgb = np.stack([shrink(linear[..., c] * inside, box) for c in range(3)], -1)
        rgb = (rgb / np.maximum(cover, 1e-4)[..., None]).clip(0, 1) ** (1 / 2.2)
        frames.append((rgb * 255).round().astype(np.uint8))
        alphas.append(cover >= 0.5)

    pixels = np.concatenate([f[a] for f, a in zip(frames, alphas)])
    strip = Image.fromarray(pixels[: len(pixels) // 256 * 256].reshape(-1, 256, 3))
    palette = strip.quantize(COLORS, method=Image.Quantize.MEDIANCUT, kmeans=3, dither=Image.Dither.NONE)
    table = palette.getpalette()[: COLORS * 3]
    # Index 0 is transparent; the visible colors follow.
    table = [0, 0, 0] + table + [0] * (COLORS * 3 - len(table))
    images = []
    for rgb, alpha in zip(frames, alphas):
        index = np.asarray(Image.fromarray(rgb).quantize(palette=palette, dither=Image.Dither.NONE)) + 1
        image = Image.fromarray(np.where(alpha, index, 0).astype(np.uint8), "P")
        image.putpalette(table)
        images.append(image)

    delay = meta["seconds"] * 100 / len(images)
    if abs(delay - round(delay)) > 1e-6:
        raise SystemExit(f"{name}: {delay} cs per frame is not a whole GIF delay")
    target = out / f"qubit_{name}.gif"
    images[0].save(target, save_all=True, append_images=images[1:], duration=round(delay) * 10,
                   loop=0, disposal=2, transparency=0, background=0, optimize=False)
    return f"{target.name}: {len(images)} frames, {round(delay) * 10} ms each, {target.stat().st_size:,} bytes"


if __name__ == "__main__":
    raw_dir, out_dir = Path(sys.argv[1]), Path(sys.argv[2])
    out_dir.mkdir(parents=True, exist_ok=True)
    names = sys.argv[3:] or ALL
    with ProcessPoolExecutor(6) as pool:
        for line in pool.map(build, names, [raw_dir] * len(names), [out_dir] * len(names)):
            print(line)
