#!/usr/bin/env python3
"""Rough sketches of three 2027 New Year server icons (Build task #619).

    python scripts/newyear_icon_sketches.py OUTPUT_DIR

Writes three looping GIFs and compare.png. Nothing under resources/ is written.
"""

import math
import random
import sys
from pathlib import Path

from PIL import Image
from PIL import ImageDraw
from PIL import ImageFilter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import generate_discord_assets as g  # noqa: E402

S = g.ICON_SIZE
BG = g.BG_COLOR + (255,)
GOLD = (255, 196, 64)
PALE_GOLD = (255, 232, 165)
CYAN = g.CYAN
WHITE = (240, 246, 255)


def blank():
    return Image.new("RGBA", (S, S), (0, 0, 0, 0))


def trace_system():
    random.seed(g.ICON_SEED)
    return g.IconTraceSystem()


def brain(glyph_h, top, cx=S / 2):
    """Logo at its own aspect ratio, its glyph `glyph_h` tall with top at `top`."""
    src = Image.open(g.BRAIN_GLOW_PATH).convert("RGBA")
    box = src.split()[3].point(lambda v: 255 if v > 110 else 0).getbbox()
    k = glyph_h / (box[3] - box[1])
    im = src.resize((round(src.width * k), round(src.height * k)), Image.Resampling.LANCZOS)
    layer = blank()
    layer.paste(im, (round(cx - (box[0] + box[2]) / 2 * k), round(top - box[1] * k)), im)
    return layer


def year_text(text, height, color):
    """`text` in Bruno Ace SC, emboldened, drawn 4x, cropped to its ink."""
    font = g.load_font(g.FONT_BRUNO, height * 4)
    im = Image.new("RGBA", (height * 24, height * 8), (0, 0, 0, 0))
    ImageDraw.Draw(im).text((20, 20), text, font=font, fill=color + (255,),
                            stroke_width=height // 7, stroke_fill=color + (255,))
    im = im.crop(im.getbbox())
    return im.resize((round(im.width * height / im.height), height), Image.Resampling.LANCZOS)


def glow(layer, radius=4):
    return Image.alpha_composite(layer.filter(ImageFilter.GaussianBlur(radius)), layer)


def firework(cx, cy, radius, color, age):
    """One burst. `age` 0..1: blooms out, droops and fades; never a hard flash."""
    layer = blank()
    if age >= 1:
        return layer
    d = ImageDraw.Draw(layer)
    reach = 1 - (1 - age) ** 3
    alpha = min(1.0, age / 0.12) * (1 - max(0.0, age - 0.45) / 0.55)
    for i in range(12):
        a = math.tau * i / 12
        r1 = radius * reach * (1 if i % 2 == 0 else 0.72)
        r0 = r1 * (0.35 + 0.45 * age)
        droop = 10 * age * age
        p0 = (cx + r0 * math.cos(a), cy + r0 * math.sin(a) + droop * 0.5)
        p1 = (cx + r1 * math.cos(a), cy + r1 * math.sin(a) + droop)
        d.line([p0, p1], fill=color + (int(255 * alpha),), width=3)
        d.ellipse([p1[0] - 2.5, p1[1] - 2.5, p1[0] + 2.5, p1[1] + 2.5],
                  fill=color + (int(255 * alpha),))
    return glow(layer, 3)


def background(traces, f, colors, alpha):
    frame = Image.new("RGBA", (S, S), BG)
    traces.draw_frame(frame, f, trace_colors=colors, trace_alpha=alpha)
    return frame


def under_plate(box):
    """Soft dark patch so traces and bursts don't muddy what sits on top."""
    layer = blank()
    ImageDraw.Draw(layer).rounded_rectangle(box, radius=20, fill=g.BG_COLOR + (225,))
    return layer.filter(ImageFilter.GaussianBlur(7))


# --- A: fireworks over a big 2027 -------------------------------------------

def fireworks():
    traces = trace_system()
    total = traces.total_frames
    logo = brain(112, 36)
    year = year_text("2027", 46, GOLD)
    if year.width > 188:
        year = year.resize((188, year.height), Image.Resampling.LANCZOS)
    words = blank()
    words.paste(year, ((S - year.width) // 2, 164), year)
    words = glow(words, 5)
    # (x, y, radius, colour, start as a fraction of the loop); ages are offset so
    # the first frame already shows two bursts in bloom
    bursts = [(52, 82, 38, GOLD, 0.72), (204, 70, 40, CYAN, 0.84),
              (210, 130, 30, PALE_GOLD, 0.22), (48, 134, 30, CYAN, 0.45),
              (132, 26, 28, GOLD, 0.12)]
    for f in range(total):
        frame = background(traces, f, [CYAN, GOLD], 0.4)
        for x, y, r, color, start in bursts:
            age = ((f / total - start) % 1.0) / 0.55
            frame.alpha_composite(firework(x, y, r, color, age))
        frame.alpha_composite(under_plate([36, 158, S - 36, 216]))
        frame.alpha_composite(logo)
        frame.alpha_composite(words)
        yield frame


# --- B: a counter rolling 2026 -> 2027 --------------------------------------

TILE_W, TILE_H, TILE_Y, GAP = 45, 60, 154, 3


def tile(char, color, shift=0.0, other=None):
    """A counter window showing `char`, rolled `shift` (0..1) towards `other`."""
    im = Image.new("RGBA", (TILE_W, TILE_H), (0, 0, 0, 0))
    ImageDraw.Draw(im).rounded_rectangle([0, 0, TILE_W - 1, TILE_H - 1], radius=8,
                                         fill=(10, 22, 34, 255), outline=CYAN + (170,), width=2)
    digits = Image.new("RGBA", (TILE_W, TILE_H), (0, 0, 0, 0))
    for c, offset in ((char, -shift), (other, 1 - shift)):
        if c is None:
            continue
        glyph = year_text(c, 40, color)
        digits.alpha_composite(glyph, ((TILE_W - glyph.width) // 2,
                                       round((TILE_H - glyph.height) / 2 + offset * TILE_H)))
    mask = Image.new("L", (TILE_W, TILE_H), 0)
    ImageDraw.Draw(mask).rectangle([2, 3, TILE_W - 3, TILE_H - 4], fill=255)
    im.paste(digits, (0, 0), Image.composite(digits.split()[3], Image.new("L", mask.size, 0), mask))
    return im


def ease(t):
    t = max(0.0, min(1.0, t))
    return t * t * (3 - 2 * t)


def counter():
    traces = trace_system()
    total = traces.total_frames
    logo = brain(108, 32)
    x0 = (S - 4 * TILE_W - 3 * GAP) // 2
    for f in range(total):
        t = f / total
        # 2027 (hold) -> rewinds to 2026 -> hold -> ticks to 2027 -> burst
        roll = 1 - ease((t - 0.30) / 0.12) if t < 0.55 else ease((t - 0.62) / 0.12)
        frame = background(traces, f, [CYAN, GOLD], 0.4)
        for x, y, start in ((48, 80, 0.72), (208, 80, 0.76)):
            frame.alpha_composite(firework(x, y, 36, GOLD, ((t - start) % 1.0) / 0.5))
        frame.alpha_composite(logo)
        for i, c in enumerate("202"):
            frame.alpha_composite(tile(c, GOLD), (x0 + i * (TILE_W + GAP), TILE_Y))
        color = g._lerp(WHITE, GOLD, roll)
        frame.alpha_composite(tile("6", color, roll, "7"), (x0 + 3 * (TILE_W + GAP), TILE_Y))
        yield frame


# --- C: party hat and confetti ----------------------------------------------

def party_hat():
    ss = 4
    w, h = 96, 100
    W, H = w * ss, h * ss
    cone = [(W * 0.5, H * 0.14), (W * 0.92, H * 0.90), (W * 0.08, H * 0.90)]
    mask = Image.new("L", (W, H), 0)
    ImageDraw.Draw(mask).polygon(cone, fill=255)
    body = Image.new("RGBA", (W, H), GOLD + (255,))
    bd = ImageDraw.Draw(body)
    for k in range(3):
        y = H * (0.36 + 0.21 * k)
        bd.line([(0, y + H * 0.1), (W, y - H * 0.1)], fill=CYAN + (255,), width=int(H * 0.08))
    hat = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    hat.paste(body, (0, 0), mask)
    d = ImageDraw.Draw(hat)
    d.rounded_rectangle([W * 0.03, H * 0.86, W * 0.97, H * 0.98], radius=H * 0.06,
                        fill=PALE_GOLD + (255,))
    pr = W * 0.12
    d.ellipse([W * 0.5 - pr, H * 0.14 - pr, W * 0.5 + pr, H * 0.14 + pr], fill=WHITE + (255,))
    return hat.resize((w, h), Image.Resampling.LANCZOS)


def confetti():
    traces = trace_system()
    total = traces.total_frames
    logo = brain(122, 92, cx=S / 2 - 4)
    hat = party_hat().rotate(-18, expand=True, resample=Image.Resampling.BICUBIC)
    logo.alpha_composite(hat, (S // 2 + 14 - hat.width // 2, 104 - int(hat.height * 0.86)))
    rng = random.Random(2027)
    pieces = [(rng.uniform(20, S - 20), rng.uniform(0, S), rng.choice([1, 1, 2]),
               rng.random(), [GOLD, CYAN, PALE_GOLD, WHITE][i % 4]) for i in range(24)]
    for f in range(total):
        t = f / total
        frame = background(traces, f, [CYAN, GOLD], 0.55)
        frame.alpha_composite(logo)
        layer = blank()
        d = ImageDraw.Draw(layer)
        for x, y, wraps, phase, color in pieces:
            px = x + 8 * math.sin(math.tau * (t + phase))
            py = (y + wraps * S * t) % S
            a = math.tau * (t * 2 + phase)
            long, short = 6.5, 1.5 + 2.5 * abs(math.sin(a))
            ux, uy = math.cos(a * 0.5), math.sin(a * 0.5)
            d.polygon([(px + sx * long * ux - sy * short * uy, py + sx * long * uy + sy * short * ux)
                       for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1))], fill=color + (255,))
        frame.alpha_composite(layer)
        yield frame


# --- output ------------------------------------------------------------------

def save_gif(frames, path):
    frames = [f.convert("RGB") for f in frames]
    sheet = Image.new("RGB", (S * 4, S))
    for i in range(4):
        sheet.paste(frames[i * len(frames) // 4], (i * S, 0))
    pal = sheet.quantize(colors=128, method=Image.Quantize.MEDIANCUT)
    quant = [f.quantize(palette=pal, dither=Image.Dither.NONE) for f in frames]
    quant[0].save(path, save_all=True, append_images=quant[1:],
                  duration=int(1000 / g.ICON_FPS), loop=0, optimize=True)


def circle(im, size):
    mask = Image.new("L", (size * 4, size * 4), 0)
    ImageDraw.Draw(mask).ellipse([0, 0, size * 4 - 1, size * 4 - 1], fill=255)
    out = im.resize((size, size), Image.Resampling.LANCZOS).convert("RGBA")
    out.putalpha(mask.resize((size, size), Image.Resampling.LANCZOS))
    return out


def compare(firsts, path):
    col, pad = 300, 22
    sheet = Image.new("RGB", (col * 3, 500), (43, 45, 49))
    d = ImageDraw.Draw(sheet)
    font = g.load_font(g.FONT_BRUNO, 20)
    for i, (name, im) in enumerate(firsts):
        x = i * col + pad
        d.text((x, 16), name, font=font, fill=(255, 255, 255))
        sheet.paste(im.convert("RGB"), (x, 52))
        for j, (label, bg, ink) in enumerate((("dark, 48px", (30, 31, 34), (220, 220, 225)),
                                             ("light, 48px", (227, 229, 232), (40, 40, 45)))):
            y = 330 + j * 82
            d.rectangle([x, y, x + S - 1, y + 74], fill=bg)
            small = circle(im, 48)
            sheet.paste(small, (x + 20, y + 13), small)
            d.text((x + 86, y + 26), label, font=g.load_font(g.FONT_BRUNO, 16), fill=ink)
    sheet.save(path)


def main():
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    firsts = []
    for name, slug, make in (("A  Fireworks", "a-fireworks", fireworks),
                             ("B  Counter", "b-counter", counter),
                             ("C  Party hat", "c-party-hat", confetti)):
        frames = list(make())
        path = out / f"newyear-{slug}.gif"
        save_gif(frames, path)
        firsts.append((name, Image.open(path).convert("RGB")))
        print(path, len(frames), "frames", path.stat().st_size // 1024, "KB")
    compare(firsts, out / "compare.png")


if __name__ == "__main__":
    main()
