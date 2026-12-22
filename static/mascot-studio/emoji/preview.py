# /// script
# requires-python = ">=3.11"
# dependencies = ["pillow==12.0.0", "numpy==2.3.5"]
# ///
"""Check the finished GIFs and draw previews from their decoded frames.

    uv run --script emoji/preview.py GIF_DIR OUT_DIR

Writes preview.png (every emoji, three sizes, both themes) and filmstrip.png
(evenly spaced frames plus the loop point). Exits non-zero on any failure.
"""
import struct
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

LIMIT = 256 * 1024
NAMES = ["wave", "happy", "excited", "playful", "working", "sad", "fly"]
THEMES = {"dark": "#1a1a1e", "light": "#ffffff"}
KEY_FRAME = {"wave": 0.12, "happy": 0.25, "excited": 0.42, "playful": 0.45, "working": 0.3, "sad": 0.45, "fly": 0.1}


def blocks(data):
    """Parse the GIF itself: (delay, disposal, transparent flag, rect) per frame, and the loop count."""
    pos = 13 + (3 * 2 ** ((data[10] & 7) + 1) if data[10] & 0x80 else 0)
    frames, loops, control = [], None, None

    def skip(p):
        while data[p]:
            p += data[p] + 1
        return p + 1

    while data[pos] != 0x3B:
        if data[pos] == 0x21:
            if data[pos + 1] == 0xF9:
                control = (struct.unpack_from("<H", data, pos + 4)[0], data[pos + 3] >> 2 & 7, data[pos + 3] & 1)
            if data[pos + 1] == 0xFF and data[pos + 3:pos + 14] == b"NETSCAPE2.0":
                loops = struct.unpack_from("<H", data, pos + 16)[0]
            pos = skip(pos + 2)
        elif data[pos] == 0x2C:
            flags = data[pos + 9]
            frames.append((*control, struct.unpack_from("<4H", data, pos + 1)))
            pos = skip(pos + 10 + (3 * 2 ** ((flags & 7) + 1) if flags & 0x80 else 0) + 1)
        else:
            raise SystemExit(f"bad GIF block at {pos}")
    return frames, loops


def decode(path):
    image, frames = Image.open(path), []
    for i in range(image.n_frames):
        image.seek(i)
        frames.append(image.convert("RGBA"))
    return frames


def check(path):
    data, frames = path.read_bytes(), decode(path)
    raw, loops = blocks(data)
    alpha = np.stack([np.asarray(f)[..., 3] for f in frames])
    rgb = np.stack([np.asarray(f)[..., :3] for f in frames]).astype(int)
    border = np.concatenate([alpha[:, 0], alpha[:, -1], alpha[:, :, 0], alpha[:, :, -1]], axis=1)
    both = (alpha == 255) & (np.roll(alpha, -1, 0) == 255)
    # Frames that share no pixels (Qubit gone, then back) have no color step.
    step = [np.abs(np.roll(rgb, -1, 0)[i] - rgb[i])[both[i]].mean() if both[i].any() else 0.0 for i in range(len(frames))]
    delays = {r[0] for r in raw}
    tests = {
        "128x128": all(f.size == (128, 128) for f in frames),
        "under 256 KB": len(data) < LIMIT,
        "loops forever": loops == 0,
        "even timing": len(delays) == 1 and min(delays) >= 2,
        "clears each frame": all(r[1] == 2 and r[2] == 1 for r in raw) and len(raw) == len(frames),
        "one-bit alpha": set(np.unique(alpha)) == {0, 255},
        "transparent corners": not alpha[:, [0, 0, -1, -1], [0, -1, 0, -1]].any(),
        "not cut off": not border.any(),
        "loop step like the others": step[-1] <= 1.25 * max(step[:-1]),
    }
    print(f"{path.name}: {len(frames)} frames x {delays} cs, {len(data):,} bytes, "
          f"loop step {step[-1]:.1f} (others {min(step[:-1]):.1f}-{max(step[:-1]):.1f}); "
          + ("all checks pass" if all(tests.values()) else "FAILED " + ", ".join(k for k, v in tests.items() if not v)))
    return all(tests.values()), frames


def small(frame, size):
    # Premultiplied resize, as browsers do, so hidden pixels cannot bleed in.
    return frame if size == 128 else frame.convert("RGBa").resize((size, size), Image.Resampling.LANCZOS).convert("RGBA")


def main(source, out):
    out.mkdir(parents=True, exist_ok=True)
    font = ImageFont.load_default(15)
    good, loops = True, {}
    for name in NAMES:
        ok, loops[name] = check(source / f"qubit_{name}.gif")
        good &= ok

    column, half = 152, 262
    sheet = Image.new("RGB", (column * len(NAMES) + 16, half * 2))
    draw = ImageDraw.Draw(sheet)
    for t, (theme, color) in enumerate(THEMES.items()):
        ink = "#dbdee1" if theme == "dark" else "#313338"
        draw.rectangle((0, t * half, sheet.width, (t + 1) * half), fill=color)
        for i, name in enumerate(NAMES):
            frame, x, y = loops[name][int(KEY_FRAME[name] * len(loops[name]))], 16 + i * column, t * half + 12
            for size, dx, dy in ((128, 0, 0), (48, 0, 140), (22, 64, 153)):
                image = small(frame, size)
                sheet.paste(image, (x + dx, y + dy), image)
            draw.text((x, y + 204), f":qubit_{name}:", font=font, fill=ink)
    sheet.save(out / "preview.png")

    count = 9
    width = count * (128 + 48 + 22 + 14)
    strip = Image.new("RGB", (width, len(NAMES) * 2 * 132))
    draw = ImageDraw.Draw(strip)
    for i, name in enumerate(NAMES):
        n = len(loops[name])
        # Seven spread through the loop, then the last frame and the first again.
        picks = [round(k * n / 7) for k in range(7)] + [n - 1, 0]
        for t, color in enumerate(THEMES.values()):
            top = (i * 2 + t) * 132
            draw.rectangle((0, top, width, top + 132), fill=color)
            for k, index in enumerate(picks):
                x = k * (width // count)
                for size, dx in ((128, 0), (48, 132), (22, 184)):
                    image = small(loops[name][index], size)
                    strip.paste(image, (x + dx, top + (132 - size) // 2), image)
    strip.save(out / "filmstrip.png")
    return good


if __name__ == "__main__":
    raise SystemExit(0 if main(Path(sys.argv[1]), Path(sys.argv[2])) else 1)
