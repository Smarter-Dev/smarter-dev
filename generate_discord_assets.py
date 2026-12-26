#!/usr/bin/env python3
"""
Discord Banner + Animated Server Icon Generator

Generates:
  1. resources/discord-banner.png  (960x540 static PNG)
  2. resources/discord-icon.gif    (256x256 looping GIF)

Uses the hex grid animation style from the sudo teaser video with the
Smarter Dev brand identity (SD brain logo, Bungee Hairline + Bruno Ace SC
fonts, cyan/dark color palette).
"""

import math
import random
from pathlib import Path
from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageFilter

BANNER_SEED = 56
ICON_SEED = 42

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).parent.resolve()
RESOURCE_DIR = PROJECT_ROOT / "resources"
FONT_DIR = RESOURCE_DIR / "fonts"

BRAIN_GLOW_PATH = RESOURCE_DIR / "smarter-dev-brain.png"
BRAIN_NO_GLOW_PATH = RESOURCE_DIR / "smarter-dev-brain-no-glow.png"
FONT_BUNGEE = str(FONT_DIR / "Bungee Hairline" / "BungeeHairline-Regular.ttf")
FONT_BRUNO = str(FONT_DIR / "Bruno_Ace_SC" / "BrunoAceSC-Regular.ttf")

BANNER_OUTPUT = RESOURCE_DIR / "discord-banner.png"
ICON_OUTPUT = RESOURCE_DIR / "discord-icon.gif"

# ---------------------------------------------------------------------------
# Brand colors
# ---------------------------------------------------------------------------
BG_COLOR = (2, 4, 8)          # --bg  #020408
CYAN = (0, 212, 255)          # --cyan #00d4ff
PRIMARY_CYAN = (0, 225, 255)  # #00E1FF (used for "Dev" text)
WHITE = (212, 224, 236)       # --white #d4e0ec

# ---------------------------------------------------------------------------
# Hex grid constants (matching sudo teaser)
# ---------------------------------------------------------------------------
BANNER_HEX_SIZE = 36
BANNER_H_SPACING = BANNER_HEX_SIZE * math.sqrt(3)
BANNER_V_SPACING = BANNER_HEX_SIZE * 1.5
BANNER_PATH_COUNT = 25
PATH_SPEED = 1.2
TURN_CHANCE = 0.2
SEGMENT_FADE = 0.001
SEGMENT_PEAK_ALPHA = 0.12
AMBIENT_AMPLITUDE = 1.0
AMBIENT_SPEED = 0.0008


def _hex_verts(hex_size):
    """Pre-compute hex vertex offsets (pointy-top)."""
    verts = []
    for i in range(6):
        angle = math.radians(60 * i - 30)
        verts.append((hex_size * math.cos(angle), hex_size * math.sin(angle)))
    return verts


# ===================================================================
# Banner Hex Grid (adapted from sudo teaser — dots + outlines + traces)
# ===================================================================

class BannerHexGrid:
    """Full hex grid with dots, outlines, and flowing traces for the banner."""

    def __init__(self, width, height, hex_size=BANNER_HEX_SIZE,
                 path_count=BANNER_PATH_COUNT):
        self.width = width
        self.height = height
        self.hex_size = hex_size
        self.h_spacing = hex_size * math.sqrt(3)
        self.v_spacing = hex_size * 1.5
        self.hex_verts = _hex_verts(hex_size)
        self.path_count = path_count

        self.cols = int(math.ceil(width / self.h_spacing)) + 3
        self.rows = int(math.ceil(height / self.v_spacing)) + 3
        self.dots = []
        self.traces = []
        self.recent_spawn_cols: list[int] = []

        for row in range(self.rows):
            for col in range(self.cols):
                is_odd = row % 2 == 1
                bx = col * self.h_spacing + (self.h_spacing * 0.5 if is_odd else 0) - self.h_spacing
                by = row * self.v_spacing - self.v_spacing
                self.dots.append({
                    "baseX": bx, "baseY": by,
                    "offsetX": 0.0, "offsetY": 0.0,
                    "col": col, "row": row,
                    "phaseX": random.random() * math.pi * 2,
                    "phaseY": random.random() * math.pi * 2,
                })

        self._init_traces()

    def _get_dot(self, row, col):
        if 0 <= row < self.rows and 0 <= col < self.cols:
            return self.dots[row * self.cols + col]
        return None

    def _down_neighbors(self, row, col):
        if row % 2 == 1:
            return [(row + 1, col), (row + 1, col + 1)]
        return [(row + 1, col - 1), (row + 1, col)]

    def _build_route(self, start_col):
        route = []
        col = start_col
        for row in range(self.rows):
            route.append((row, col))
            if random.random() < TURN_CHANCE and row < self.rows - 1:
                d = random.choice([-1, 1])
                nc = col + d
                if 0 <= nc < self.cols:
                    route.append((row, nc))
                    col = nc
            if row < self.rows - 1:
                dns = self._down_neighbors(row, col)
                pick = dns[random.randint(0, 1)]
                if 0 <= pick[1] < self.cols:
                    col = pick[1]
                else:
                    col = dns[0][1] if 0 <= dns[0][1] < self.cols else dns[1][1]
        return route

    def _pick_spawn_col(self):
        MIN_DIST = 8
        for _ in range(200):
            col = random.randint(0, self.cols - 1)
            if not any(abs(col - p) < MIN_DIST for p in self.recent_spawn_cols):
                self.recent_spawn_cols.append(col)
                if len(self.recent_spawn_cols) > 3:
                    self.recent_spawn_cols.pop(0)
                return col
        col = random.randint(0, self.cols - 1)
        self.recent_spawn_cols.append(col)
        if len(self.recent_spawn_cols) > 3:
            self.recent_spawn_cols.pop(0)
        return col

    def _spawn_trace(self):
        col = self._pick_spawn_col()
        return {
            "route": self._build_route(col),
            "step": 0,
            "progress": 0.0,
            "speed": PATH_SPEED * (0.5 + random.random() * 0.8),
            "segments": [],
        }

    def _init_traces(self):
        self.recent_spawn_cols = []
        self.traces = []
        for _ in range(self.path_count):
            t = self._spawn_trace()
            t["step"] = random.randint(0, int(len(t["route"]) * 0.8))
            self.traces.append(t)

    def update(self, time_ms):
        for dot in self.dots:
            ax = math.sin(time_ms * AMBIENT_SPEED + dot["phaseX"]) * AMBIENT_AMPLITUDE
            ay = math.cos(time_ms * AMBIENT_SPEED * 0.7 + dot["phaseY"]) * AMBIENT_AMPLITUDE
            dot["offsetX"] += (ax - dot["offsetX"]) * 0.08
            dot["offsetY"] += (ay - dot["offsetY"]) * 0.08

        for i in range(len(self.traces)):
            t = self.traces[i]
            if t["step"] < len(t["route"]) - 1:
                fr = t["route"][t["step"]]
                to = t["route"][t["step"] + 1]
                d1 = self._get_dot(fr[0], fr[1])
                d2 = self._get_dot(to[0], to[1])
                step_dist = self.h_spacing
                if d1 and d2:
                    dx = d2["baseX"] - d1["baseX"]
                    dy = d2["baseY"] - d1["baseY"]
                    step_dist = math.sqrt(dx * dx + dy * dy) or self.h_spacing
                t["progress"] += t["speed"] / step_dist
                if t["progress"] >= 1:
                    t["segments"].append({
                        "fromRow": fr[0], "fromCol": fr[1],
                        "toRow": to[0], "toCol": to[1],
                        "alpha": SEGMENT_PEAK_ALPHA,
                    })
                    t["progress"] -= 1
                    t["step"] += 1
            else:
                self.traces[i] = self._spawn_trace()
                t = self.traces[i]

            j = len(t["segments"]) - 1
            while j >= 0:
                t["segments"][j]["alpha"] -= SEGMENT_FADE
                if t["segments"][j]["alpha"] <= 0:
                    t["segments"].pop(j)
                j -= 1

    def draw(self, img, trace_color=CYAN, brightness_mult=1.0, trace_colors=None):
        draw = ImageDraw.Draw(img)
        tr, tg, tb = trace_color[:3]
        br, bg_g, bb = BG_COLOR

        # Hex outlines and center dots
        base_hex_alpha = 0.025
        base_dot_alpha = 0.12
        for dot in self.dots:
            x = dot["baseX"] + dot["offsetX"]
            y = dot["baseY"] + dot["offsetY"]

            ha = base_hex_alpha
            hex_color = (
                int(br + (tr - br) * ha),
                int(bg_g + (tg - bg_g) * ha),
                int(bb + (tb - bb) * ha), 255,
            )
            pts = [(x + vx, y + vy) for vx, vy in self.hex_verts]
            draw.polygon(pts, outline=hex_color)

            da = base_dot_alpha
            dot_color = (
                int(br + (tr - br) * da),
                int(bg_g + (tg - bg_g) * da),
                int(bb + (tb - bb) * da), 255,
            )
            dr_ = 1.5
            draw.ellipse([x - dr_, y - dr_, x + dr_, y + dr_], fill=dot_color)

        # Build per-trace point lists with alpha for gradient drawing.
        # Each trace becomes [(x, y, alpha), ...] ordered tail to head.
        trace_paths = []  # (max_alpha, [(x, y, a), ...])

        for t_idx, t in enumerate(self.traces):
            points = []
            for seg in t["segments"]:
                d1 = self._get_dot(seg["fromRow"], seg["fromCol"])
                d2 = self._get_dot(seg["toRow"], seg["toCol"])
                if not d1 or not d2:
                    continue
                a = min(1.0, seg["alpha"] * brightness_mult)
                x1 = d1["baseX"] + d1["offsetX"]
                y1 = d1["baseY"] + d1["offsetY"]
                x2 = d2["baseX"] + d2["offsetX"]
                y2 = d2["baseY"] + d2["offsetY"]
                if not points:
                    points.append((x1, y1, a))
                points.append((x2, y2, a))

            if t["step"] < len(t["route"]) - 1:
                fr = t["route"][t["step"]]
                to = t["route"][t["step"] + 1]
                d1 = self._get_dot(fr[0], fr[1])
                d2 = self._get_dot(to[0], to[1])
                if d1 and d2:
                    x1 = d1["baseX"] + d1["offsetX"]
                    y1 = d1["baseY"] + d1["offsetY"]
                    x2 = d2["baseX"] + d2["offsetX"]
                    y2 = d2["baseY"] + d2["offsetY"]
                    px = x1 + (x2 - x1) * t["progress"]
                    py = y1 + (y2 - y1) * t["progress"]
                    a = min(1.0, SEGMENT_PEAK_ALPHA * brightness_mult)
                    if not points:
                        points.append((x1, y1, a))
                    points.append((px, py, a))

            if len(points) >= 2:
                max_a = max(p[2] for p in points)
                trace_paths.append((max_a, points, t_idx))

        # Collect ALL gradient sub-segments across all traces,
        # then sort globally by alpha so dim pieces always draw before bright.
        all_subseg = []  # (alpha, sx1, sy1, sx2, sy2)
        num_subs = 8
        for _max_a, points, t_idx in trace_paths:
            for i in range(1, len(points)):
                x1, y1, a1 = points[i - 1]
                x2, y2, a2 = points[i]
                for s in range(num_subs):
                    t0 = s / num_subs
                    t1 = (s + 1) / num_subs
                    sx1 = x1 + (x2 - x1) * t0
                    sy1 = y1 + (y2 - y1) * t0
                    sx2 = x1 + (x2 - x1) * t1
                    sy2 = y1 + (y2 - y1) * t1
                    sa = a1 + (a2 - a1) * (t0 + t1) / 2
                    all_subseg.append((sa, sx1, sy1, sx2, sy2, t_idx))

        all_subseg.sort(key=lambda s: s[0])

        for sa, sx1, sy1, sx2, sy2, t_idx in all_subseg:
            if trace_colors is not None:
                tr, tg, tb = trace_colors[t_idx % len(trace_colors)][:3]
            vis_a = min(1.0, sa * 3)
            seg_color = (
                int(br + (tr - br) * vis_a),
                int(bg_g + (tg - bg_g) * vis_a),
                int(bb + (tb - bb) * vis_a), 255,
            )
            draw.line([(sx1, sy1), (sx2, sy2)], fill=seg_color, width=8)


# ===================================================================
# Icon Hex Grid (traces only, fixed routes for perfect looping)
# ===================================================================

ICON_SIZE = 256
ICON_HEX_SIZE = 20
ICON_TRACE_COUNT = 12    # more traces visible
ICON_SPEED = 9.0         # pixels per frame
ICON_TRAIL_PX = 120      # visible trail length in pixels
ICON_FPS = 10
ICON_TURN_CHANCE = 0.35


class IconTraceSystem:
    """Simple trace system for the icon — few large traces, no wrapping glitches."""

    def __init__(self):
        self.size = ICON_SIZE
        self.h_spacing = ICON_HEX_SIZE * math.sqrt(3)
        self.v_spacing = ICON_HEX_SIZE * 1.5
        self.cols = int(math.ceil(self.size / self.h_spacing)) + 3
        self.rows = int(math.ceil(self.size / self.v_spacing)) + 3

        # Build grid positions
        self.grid = []  # grid[row][col] = (x, y)
        for row in range(self.rows):
            row_pos = []
            for col in range(self.cols):
                is_odd = row % 2 == 1
                x = col * self.h_spacing + (self.h_spacing * 0.5 if is_odd else 0) - self.h_spacing
                y = row * self.v_spacing - self.v_spacing
                row_pos.append((x, y))
            self.grid.append(row_pos)

        # Build routes as pixel paths (top to bottom through the hex grid)
        self.routes = []
        self.route_cum_dists = []  # cumulative distances for each route
        for _ in range(ICON_TRACE_COUNT):
            route = self._build_route()
            self.routes.append(route)
            # Compute cumulative distance
            cum = [0.0]
            for j in range(1, len(route)):
                dx = route[j][0] - route[j - 1][0]
                dy = route[j][1] - route[j - 1][1]
                cum.append(cum[-1] + math.sqrt(dx * dx + dy * dy))
            self.route_cum_dists.append(cum)

        # All routes have the same length (top-to-bottom through same # of rows)
        # so use the max for the loop period
        self.route_length = max(c[-1] for c in self.route_cum_dists)

        # Total frames = time for a trace to travel the full route + trail
        travel_dist = self.route_length + ICON_TRAIL_PX
        self.total_frames = int(travel_dist / ICON_SPEED)

        # Stagger offsets evenly so traces are spread across the loop
        self.offsets = [i * self.total_frames / ICON_TRACE_COUNT
                        for i in range(ICON_TRACE_COUNT)]

    def _down_neighbors(self, row, col):
        if row % 2 == 1:
            return [(row + 1, col), (row + 1, col + 1)]
        return [(row + 1, col - 1), (row + 1, col)]

    def _build_route(self):
        """Build a pixel-coordinate route top-to-bottom."""
        col = random.randint(0, self.cols - 1)
        indices = []
        for row in range(self.rows):
            indices.append((row, col))
            if random.random() < ICON_TURN_CHANCE and row < self.rows - 1:
                d = random.choice([-1, 1])
                nc = col + d
                if 0 <= nc < self.cols:
                    indices.append((row, nc))
                    col = nc
            if row < self.rows - 1:
                dns = self._down_neighbors(row, col)
                pick = dns[random.randint(0, 1)]
                if 0 <= pick[1] < self.cols:
                    col = pick[1]
                else:
                    col = dns[0][1] if 0 <= dns[0][1] < self.cols else dns[1][1]
        # Convert to pixel positions
        return [self.grid[r][c] for r, c in indices
                if 0 <= r < self.rows and 0 <= c < self.cols]

    def _point_at_distance(self, route_idx, dist):
        """Interpolate point along a route. Returns None if dist is out of range."""
        route = self.routes[route_idx]
        cum = self.route_cum_dists[route_idx]
        total = cum[-1]

        if dist < 0 or dist > total:
            return None

        # Find segment
        for i in range(1, len(route)):
            if cum[i] >= dist:
                seg_len = cum[i] - cum[i - 1]
                t = (dist - cum[i - 1]) / seg_len if seg_len > 0 else 0
                x = route[i - 1][0] + (route[i][0] - route[i - 1][0]) * t
                y = route[i - 1][1] + (route[i][1] - route[i - 1][1]) * t
                return (x, y)
        return route[-1]

    def draw_frame(self, img, frame_num, trace_color=CYAN, trace_colors=None,
                   trace_alpha=0.5):
        """Draw traces for a single frame."""
        draw = ImageDraw.Draw(img)
        br, bg_g, bb = BG_COLOR
        tr, tg, tb = trace_color[:3]

        # Sort traces so the most-faded (furthest along) draw first,
        # and the freshest (just appeared) draw last on top.
        # "progress" = how far along the route the head is (0..1)
        trace_order = []
        for i in range(ICON_TRACE_COUNT):
            raw_frame = (frame_num + self.offsets[i]) % self.total_frames
            progress = raw_frame / self.total_frames
            trace_order.append((progress, i))
        trace_order.sort(reverse=True)  # most progressed (fading) first

        for _progress, i in trace_order:
            if trace_colors is not None:
                tr, tg, tb = trace_colors[i % len(trace_colors)][:3]
            raw_frame = (frame_num + self.offsets[i]) % self.total_frames
            head_dist = raw_frame * ICON_SPEED - ICON_TRAIL_PX

            # Draw trail as series of short segments with fade
            num_segs = 16
            seg_step = ICON_TRAIL_PX / num_segs
            prev_pt = None
            for s in range(num_segs + 1):
                d = head_dist + ICON_TRAIL_PX - s * seg_step
                pt = self._point_at_distance(i, d)

                if pt is not None and prev_pt is not None:
                    alpha = (1.0 - s / num_segs) * trace_alpha
                    color = (
                        int(br + (tr - br) * alpha),
                        int(bg_g + (tg - bg_g) * alpha),
                        int(bb + (tb - bb) * alpha),
                        255,
                    )
                    draw.line([prev_pt, pt], fill=color, width=5)

                prev_pt = pt


# ===================================================================
# Font loading helper
# ===================================================================

def load_font(path, size):
    try:
        return ImageFont.truetype(path, size)
    except Exception:
        print(f"  Warning: Could not load font {path}, using default")
        return ImageFont.load_default()


# ===================================================================
# Banner generation
# ===================================================================

def generate_banner(theme=None):
    """Generate the 960x540 Discord banner PNG (optionally themed)."""
    random.seed(BANNER_SEED)
    W, H = 960, 540
    print("Generating banner (960x540)...")

    # 1. Background
    img = Image.new("RGBA", (W, H), BG_COLOR + (255,))

    # 2. Hex grid — warm up 300 frames, render one
    print("  Building hex grid and warming up 300 frames...")
    grid = BannerHexGrid(W, H)
    dt = 33  # ~30fps timestep in ms
    for frame in range(300):
        grid.update(frame * dt)
    if theme is None:
        grid.draw(img, trace_color=CYAN, brightness_mult=1.0)
    else:
        grid.draw(img, trace_color=theme["grid_tint"],
                  brightness_mult=theme["trace_brightness"],
                  trace_colors=theme["trace_colors"])

    # 3. Load brain logo — smaller, 65% opacity
    brain = Image.open(BRAIN_GLOW_PATH).convert("RGBA")
    brain_h = 150
    aspect = brain.width / brain.height
    brain_w = int(brain_h * aspect)
    brain = brain.resize((brain_w, brain_h), Image.Resampling.LANCZOS)
    # Apply 65% opacity
    r, g, b, a = brain.split()
    a = a.point(lambda x: int(x * 0.50))
    brain = Image.merge("RGBA", (r, g, b, a))

    brain_x = 80
    brain_y = (H - brain_h) // 2
    img.paste(brain, (brain_x, brain_y), brain)
    if theme is not None:
        img = theme_banner_hat(img, brain_x, brain_y, brain)

    # 4. Render text
    text_x = brain_x + brain_w + 30

    # "Smarter" — Bungee Hairline, white with glow
    smarter_size = 72
    font_smarter = load_font(FONT_BUNGEE, smarter_size)

    # "Dev" — Bruno Ace SC, scaled down to visually match hairline weight
    dev_size = 57
    font_dev = load_font(FONT_BRUNO, dev_size)

    # Measure both words' bounding boxes (getbbox returns (left, top, right, bottom)
    # relative to the (0,0) origin passed to draw.text)
    s_bbox = font_smarter.getbbox("Smarter")  # (left, top, right, bottom)
    d_bbox = font_dev.getbbox("Dev")
    gap = 16  # horizontal gap between words

    # Align by visual vertical center of each word.
    # Visual center of "Smarter" glyphs = midpoint of its bbox top/bottom
    s_vcenter = (s_bbox[1] + s_bbox[3]) / 2
    d_vcenter = (d_bbox[1] + d_bbox[3]) / 2
    # dev_y offset so both visual centers match
    dev_y_offset = s_vcenter - d_vcenter

    # Combined visual bounds (with dev offset applied)
    combined_top = min(s_bbox[1], d_bbox[1] + dev_y_offset)
    combined_bottom = max(s_bbox[3], d_bbox[3] + dev_y_offset)
    combined_h = combined_bottom - combined_top

    # Local Y positions within the combined block
    smarter_local_y = -combined_top
    dev_local_y = dev_y_offset - combined_top

    # dev X position (after smarter)
    dev_local_x = s_bbox[2] + gap

    # Place the combined text block vertically centered on the banner
    block_top_y = (H - combined_h) / 2

    smarter_y = int(block_top_y + smarter_local_y)
    dev_y = int(block_top_y + dev_local_y) - 3

    dev_x = text_x + dev_local_x

    # Dark BG glow behind both text words to mask traces underneath
    dark_glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    dark_draw = ImageDraw.Draw(dark_glow)
    dark_color = BG_COLOR + (180,)
    for ox in range(-6, 7):
        for oy in range(-6, 7):
            dark_draw.text((text_x + ox, smarter_y + oy), "Smarter",
                           font=font_smarter, fill=dark_color)
            dark_draw.text((dev_x + ox, dev_y + oy), "Dev",
                           font=font_dev, fill=dark_color)
    dark_glow = dark_glow.filter(ImageFilter.GaussianBlur(radius=10))
    img = Image.alpha_composite(img, dark_glow)
    if theme is not None:
        # keep traces out of the wordmark: soft dark plate over the whole text box
        plate = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        dev_w = font_dev.getbbox("Dev")[2]
        ImageDraw.Draw(plate).rounded_rectangle(
            [text_x - 24, block_top_y - 16, dev_x + dev_w + 24,
             block_top_y + combined_h + 16], radius=30, fill=BG_COLOR + (245,))
        img = Image.alpha_composite(img, plate.filter(ImageFilter.GaussianBlur(12)))

    # White glow behind "Smarter"
    glow_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    glow_draw = ImageDraw.Draw(glow_layer)
    glow_color = WHITE + (60,)
    for ox in range(-2, 3):
        for oy in range(-2, 3):
            glow_draw.text((text_x + ox, smarter_y + oy), "Smarter",
                           font=font_smarter, fill=glow_color)
    glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(radius=4))
    img = Image.alpha_composite(img, glow_layer)

    # Draw "Smarter"
    main_draw = ImageDraw.Draw(img)
    main_draw.text((text_x, smarter_y), "Smarter",
                   font=font_smarter, fill=WHITE + (255,))

    # Draw "Dev" — cyan at 75% opacity
    dev_color = (PRIMARY_CYAN if theme is None else theme["dev"]) + (int(255 * 0.75),)
    dev_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    dev_draw = ImageDraw.Draw(dev_layer)
    dev_draw.text((dev_x, dev_y), "Dev", font=font_dev, fill=dev_color)
    img = Image.alpha_composite(img, dev_layer)

    if theme is not None:
        return theme_banner_finish(img)

    # 5. Save
    img = img.convert("RGB")
    img.save(BANNER_OUTPUT, "PNG")
    print(f"  Saved banner: {BANNER_OUTPUT}")
    print(f"  Size: {BANNER_OUTPUT.stat().st_size / 1024:.1f} KB")


# ===================================================================
# Icon GIF generation
# ===================================================================

def generate_icon(theme=None):
    """Generate the 256x256 animated Discord icon GIF (optionally themed)."""
    random.seed(ICON_SEED)
    print("Generating icon GIF (256x256)...")

    # Build trace system
    traces = IconTraceSystem()
    total_frames = traces.total_frames
    print(f"  Route length: {traces.route_length:.0f}px, "
          f"frames: {total_frames}, traces: {ICON_TRACE_COUNT}")

    # Load brain logo (with glow) — 85% of icon size, 80% opacity
    brain = Image.open(BRAIN_GLOW_PATH).convert("RGBA")
    brain_size = int(ICON_SIZE * (0.85 if theme is None else theme["icon_brain_scale"]))
    brain = brain.resize((brain_size, brain_size), Image.Resampling.LANCZOS)
    # Apply 80% opacity
    r, g, b, a = brain.split()
    a = a.point(lambda x: int(x * 0.90))
    brain = Image.merge("RGBA", (r, g, b, a))
    brain_layer = Image.new("RGBA", (ICON_SIZE, ICON_SIZE), (0, 0, 0, 0))
    bx = (ICON_SIZE - brain_size) // 2
    by = (ICON_SIZE - brain_size) // 2
    if theme is not None:
        by += theme["icon_brain_dy"]
    brain_layer.paste(brain, (bx, by), brain)

    if theme is not None:
        # same hat as the banner; it is part of the logo layer so it holds still
        # while traces and snow animate
        brain_layer = theme_banner_hat(brain_layer, 0, 0, brain_layer,
                                       dx=theme["icon_hat_dx"],
                                       scale=theme["icon_hat_scale"])
        return theme_icon_finish(traces, brain_layer, theme)

    # Render frames
    frames = []
    for f in range(total_frames):
        frame = Image.new("RGBA", (ICON_SIZE, ICON_SIZE), BG_COLOR + (255,))
        traces.draw_frame(frame, f, trace_color=CYAN)
        frame = Image.alpha_composite(frame, brain_layer)
        frames.append(frame.convert("RGB"))
        if (f + 1) % 20 == 0 or f == total_frames - 1:
            print(f"  Frame {f + 1}/{total_frames}")

    # Quantize frames to a reduced palette for smaller file size
    quantized = [fr.quantize(colors=64, method=Image.Quantize.MEDIANCUT)
                 for fr in frames]

    # Save GIF
    frame_duration = int(1000 / ICON_FPS)
    quantized[0].save(
        ICON_OUTPUT,
        save_all=True,
        append_images=quantized[1:],
        duration=frame_duration,
        loop=0,
        optimize=True,
    )
    print(f"  Saved icon: {ICON_OUTPUT}")
    print(f"  Size: {ICON_OUTPUT.stat().st_size / 1024:.1f} KB")


# ===================================================================
# Christmas theme (python generate_discord_assets.py --theme christmas)
# Red / green / white in place of the electric blue, plus snow.
# Decorations use their own seeded RNG so the base generator's random
# stream (and therefore the default outputs) is untouched.
# ===================================================================

XMAS_RED = (255, 64, 80)
XMAS_GREEN = (70, 255, 140)
XMAS_WHITE = (232, 238, 247)
XMAS_GOLD = (255, 214, 120)

CHRISTMAS = {
    "trace_colors": [XMAS_RED, XMAS_GREEN, XMAS_WHITE],
    "grid_tint": XMAS_GREEN,
    "trace_brightness": 1.7,
    "dev": PRIMARY_CYAN,
    "icon_brain_scale": 0.67,
    "icon_brain_dy": 0,
    # the hat is worn off to the right: the tilted brim covers the glyph's top
    # right corner and the top edge up to it, and stops short of the top-left
    # corner (banner placement is dx=0, scale=1.0)
    "icon_hat_dx": 13,
    "icon_hat_scale": 0.9,
    "icon_trace_alpha": 0.85,
}

CHRISTMAS_ICON_OUTPUT = RESOURCE_DIR / "discord-icon-christmas.gif"
CHRISTMAS_BANNER_OUTPUT = RESOURCE_DIR / "discord-banner-christmas.png"
CHRISTMAS_BANNER_GIF_OUTPUT = RESOURCE_DIR / "discord-banner-christmas.gif"
CHRISTMAS_SEED = 1225
BANNER_GIF_FRAMES = 60
BANNER_GIF_FPS = 12


def _lerp(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def _snow_pile(width, pile_h, seed, base_frac=0.45, ss=4, left_dip=0.0):
    """RGBA snow mound spanning `width` x `pile_h`, drawn supersampled.

    The surface is a sum of a few sines (a soft drift, not a perfect arc),
    shaded from near-white at the crest to a cool blue-grey at the bottom.
    """
    rng = random.Random(seed)
    W, H = width * ss, pile_h * ss
    ph = [rng.random() * math.tau for _ in range(3)]
    top = []
    for x in range(W + 1):
        u = x / W
        h = (base_frac
             + 0.22 * math.sin(u * math.tau * 1.0 + ph[0])
             + 0.10 * math.sin(u * math.tau * 2.3 + ph[1])
             + 0.05 * math.sin(u * math.tau * 4.1 + ph[2])
             - left_dip * max(0.0, 1 - u * 1.6) ** 1.5)
        top.append(H * (1 - max(0.08, min(1.0, h))))
    mask = Image.new("L", (W, H), 0)
    ImageDraw.Draw(mask).polygon(top_pts := [(x, y) for x, y in enumerate(top)]
                                 + [(W, H), (0, H)], fill=255)
    grad = Image.linear_gradient("L").resize((W, H), Image.Resampling.BILINEAR)
    # gradient is black->white downwards; ease so the crest stays bright
    grad = grad.point(lambda v: int(255 * (v / 255) ** 1.4))
    light = Image.new("RGB", (W, H), (248, 251, 255))
    dark = Image.new("RGB", (W, H), (150, 172, 208))
    body = Image.composite(dark, light, grad)
    # thin cool rim-shadow just under the crest gives the mound some volume
    shade = Image.new("L", (W, H), 0)
    ImageDraw.Draw(shade).polygon([(x, y + 7 * ss) for x, y in top_pts[:W + 1]]
                                  + [(W, H), (0, H)], fill=60)
    body = Image.composite(Image.new("RGB", (W, H), (176, 196, 226)), body, shade)
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    layer.paste(body, (0, 0), mask)
    layer = layer.resize((width, pile_h), Image.Resampling.LANCZOS)
    heights = [top[int(x * ss)] / ss for x in range(width)]
    return layer, heights


def _sparkle(draw, x, y, r, color):
    draw.line([(x - r, y), (x + r, y)], fill=color, width=1)
    draw.line([(x, y - r), (x, y + r)], fill=color, width=1)
    draw.point((x, y), fill=(255, 255, 255, 255))


def _make_flakes(rng, n, w, h, size_range, speed_cycles, alpha_range):
    flakes = []
    for _ in range(n):
        flakes.append({
            "x": rng.uniform(0, w), "y": rng.uniform(0, h),
            "r": rng.uniform(*size_range),
            "n": rng.choice(speed_cycles),         # whole wraps per loop
            "amp": rng.uniform(3, 14),
            "m": rng.choice([1, 1, 2]),            # whole sways per loop
            "ph": rng.random(),
            "a": rng.uniform(*alpha_range),
        })
    return flakes


def _draw_flakes(layer_draw, flakes, f, total, w, h, scale=1):
    for fl in flakes:
        t = f / total
        y = (fl["y"] + fl["n"] * h * t) % h
        x = fl["x"] + fl["amp"] * math.sin(math.tau * (fl["m"] * t + fl["ph"]))
        r = fl["r"] * scale
        c = (240, 246, 255, int(255 * fl["a"]))
        for dx in (-w, 0, w):                       # wrap so edges stay seamless
            layer_draw.ellipse([(x + dx) * scale - r, y * scale - r,
                                (x + dx) * scale + r, y * scale + r], fill=c)


def theme_icon_finish(traces, brain_layer, theme):
    """Render + save the Christmas icon. Same traces/motion; snow pile + flakes."""
    total = traces.total_frames
    S = ICON_SIZE
    pile, heights = _snow_pile(S, 76, CHRISTMAS_SEED, base_frac=0.52, left_dip=0.22)
    pile_y = S - 76
    rng = random.Random(CHRISTMAS_SEED + 1)
    flakes = _make_flakes(rng, 8, S, S, (1.8, 2.6), [1, 1, 2], (0.6, 0.95))
    sparkles = [(rng.randint(30, S - 30), rng.random()) for _ in range(7)]

    frames = []
    for f in range(total):
        frame = Image.new("RGBA", (S, S), BG_COLOR + (255,))
        traces.draw_frame(frame, f, trace_colors=theme["trace_colors"],
                          trace_alpha=theme["icon_trace_alpha"])
        flake_layer = Image.new("RGBA", (S, S), (0, 0, 0, 0))
        _draw_flakes(ImageDraw.Draw(flake_layer), flakes, f, total, S, S)
        frame = Image.alpha_composite(frame, brain_layer)
        # snow falls in front of the logo and its hat, as it does on the banner
        frame = Image.alpha_composite(frame, flake_layer)
        frame.alpha_composite(pile, (0, pile_y))
        sp = ImageDraw.Draw(frame)
        for sx, sph in sparkles:               # twinkle on the crest, loops cleanly
            k = math.sin(math.pi * ((f / total) * 2 + sph)) ** 2
            if k > 0.5:
                sy = pile_y + int(heights[sx]) + 4
                _sparkle(sp, sx, sy, 2 if k < 0.85 else 3, (255, 255, 255, 255))
        frames.append(frame.convert("RGB"))
    quant = [fr.quantize(colors=96, method=Image.Quantize.MEDIANCUT) for fr in frames]
    quant[0].save(CHRISTMAS_ICON_OUTPUT, save_all=True, append_images=quant[1:],
                  duration=int(1000 / ICON_FPS), loop=0, optimize=True)
    print(f"  Saved icon: {CHRISTMAS_ICON_OUTPUT} "
          f"({CHRISTMAS_ICON_OUTPUT.stat().st_size / 1024:.1f} KB, {total} frames)")
    return frames


def _santa_hat(size):
    """RGBA santa hat (drawn 4x, returned at `size` wide, tip drooping right)."""
    ss = 4
    W, H = size * ss, int(size * 0.9) * ss
    im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    brim_h = int(H * 0.2)
    base_y = H - brim_h // 2
    # cone: left base -> peak -> drooping tip (quadratic beziers)
    def bez(p0, p1, p2, n=40):
        return [((1 - t) ** 2 * p0[0] + 2 * (1 - t) * t * p1[0] + t * t * p2[0],
                 (1 - t) ** 2 * p0[1] + 2 * (1 - t) * t * p1[1] + t * t * p2[1])
                for t in [i / n for i in range(n + 1)]]
    l, r = (W * 0.08, base_y), (W * 0.92, base_y)
    tip = (W * 0.97, H * 0.36)
    pts = bez(l, (W * 0.12, H * 0.02), (W * 0.62, H * 0.04)) \
        + bez((W * 0.62, H * 0.04), (W * 0.93, H * 0.08), tip)[1:] \
        + bez(tip, (W * 0.80, H * 0.5), r)[1:]
    d.polygon(pts, fill=(214, 32, 52, 255))
    # shading: darker lower-left fold
    shade = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(shade).polygon(
        bez(l, (W * 0.18, H * 0.4), (W * 0.45, H * 0.28)) + [(W * 0.5, base_y)],
        fill=(150, 14, 34, 160))
    shade = Image.composite(shade, Image.new("RGBA", (W, H), (0, 0, 0, 0)),
                            im.split()[3])
    im = Image.alpha_composite(im, shade)
    d = ImageDraw.Draw(im)
    d.rounded_rectangle([0, base_y - brim_h // 2, W, base_y + brim_h // 2],
                        radius=brim_h // 2, fill=(246, 249, 255, 255))
    pr = int(W * 0.085)
    d.ellipse([tip[0] - pr, tip[1] - pr, tip[0] + pr, tip[1] + pr],
              fill=(250, 252, 255, 255))
    return im.resize((size, int(size * 0.9)), Image.Resampling.LANCZOS)


def theme_banner_hat(img, bx, by, brain, dx=0, scale=1.0):
    """Santa hat sized to the logo glyph, brim on its top edge, tilted like it's worn.

    `dx` (px) and `scale` nudge the hat sideways / widen it; the defaults are the
    banner's placement, so the banner output does not depend on them.
    """
    l, t, r, _b = brain.split()[3].point(lambda v: 255 if v > 110 else 0).getbbox()
    gw = r - l
    hat = _santa_hat(int(gw * scale)).rotate(-10, expand=True,
                                             resample=Image.Resampling.BICUBIC)
    # brim sits ~85% of the way down the hat image; overlap the glyph top by a few px
    x = bx + l + gw // 2 - hat.width // 2 + 3 + dx
    y = by + t - int(hat.height * 0.80) + 10
    img.alpha_composite(hat, (x, y))
    return img


def _candy_cane(height, seed):
    """RGBA candy cane (vertical, hook at top curving left), drawn 4x."""
    ss = 4
    w, h = int(height * 0.62), height
    W, H = w * ss, h * ss
    thick = int(height * 0.13) * ss
    rad = int(height * 0.22) * ss
    cx, top = W - thick, thick // 2
    path = [(cx, H)]
    path += [(cx, top + rad)]
    for i in range(0, 181, 4):                      # hook: semicircle over the top
        a = math.radians(i)
        path.append((cx - rad + rad * math.cos(a), top + rad - rad * math.sin(a)))
    mask = Image.new("L", (W, H), 0)
    md = ImageDraw.Draw(mask)
    md.line(path, fill=255, width=thick, joint="curve")
    for x, y in (path[0], path[-1]):
        md.ellipse([x - thick // 2, y - thick // 2, x + thick // 2, y + thick // 2],
                   fill=255)
    stripes = Image.new("RGBA", (W, H), (248, 250, 255, 255))
    sd = ImageDraw.Draw(stripes)
    # walk the path, laying a diagonal red band every `pitch` px of arc length
    pitch, acc, prev = thick * 1.25, 0.0, path[0]
    dense = []
    for a, b in zip(path, path[1:]):
        n = max(1, int(math.dist(a, b) / 2))
        dense += [(a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n)
                  for i in range(n)]
    for k in range(1, len(dense)):
        acc += math.dist(dense[k], dense[k - 1])
        if acc >= pitch:
            acc = 0.0
            x, y = dense[k]
            tx, ty = dense[k][0] - dense[k - 1][0], dense[k][1] - dense[k - 1][1]
            ang = math.atan2(ty, tx) + math.radians(55)
            ex, ey = math.cos(ang) * thick, math.sin(ang) * thick
            sd.line([(x - ex, y - ey), (x + ex, y + ey)],
                    fill=(222, 34, 54, 255), width=int(pitch * 0.5))
    out = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    out.paste(stripes, (0, 0), mask)
    return out.resize((w, h), Image.Resampling.LANCZOS)


def _snowman(height):
    """Small snowman (scarf, carrot nose, top hat), drawn 4x."""
    ss = 4
    w, h = int(height * 0.7), height
    W, H = w * ss, h * ss
    im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    cx = W // 2
    def ball(cy, r, col=(240, 246, 255, 255), edge=(170, 190, 222, 255)):
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=edge)
        d.ellipse([cx - r + 3 * ss, cy - r, cx + r - 2 * ss, cy + r - 3 * ss], fill=col)
    ball(int(H * 0.80), int(W * 0.40))
    ball(int(H * 0.52), int(W * 0.30))
    hy = int(H * 0.30)
    ball(hy, int(W * 0.21))
    # scarf: a band along the head's lower outline between the two notch points
    # where the head and body circles cross, clipped to the snowman's silhouette
    r_h, r_b = int(W * 0.21), int(W * 0.30)
    by_c = int(H * 0.52)
    dd = by_c - hy
    a = (dd * dd + r_h * r_h - r_b * r_b) / (2 * dd)
    half = math.sqrt(r_h * r_h - a * a)
    th0 = math.degrees(math.atan2(a, half))          # notch angle on the head circle
    arc_pts = [(cx + r_h * math.cos(math.radians(t)), hy + r_h * math.sin(math.radians(t)))
               for t in [th0 + (180 - 2 * th0) * k / 60 for k in range(61)]]
    sw = int(H * 0.075)
    red = (222, 34, 54, 255)
    scarf = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    sd = ImageDraw.Draw(scarf)
    sd.line(arc_pts, fill=red, width=sw, joint="curve")
    tx = cx + int(W * 0.06)
    sd.rectangle([tx, hy + int(r_h * 0.85), tx + int(W * 0.11), int(H * 0.60)], fill=red)
    sil = Image.new("L", (W, H), 0)
    sl = ImageDraw.Draw(sil)
    sl.ellipse([cx - r_h, hy - r_h, cx + r_h, hy + r_h], fill=255)
    sl.ellipse([cx - r_b, by_c - r_b, cx + r_b, by_c + r_b], fill=255)
    im.paste(scarf, (0, 0), ImageChops.multiply(scarf.split()[3], sil))
    d = ImageDraw.Draw(im)
    d.polygon([(cx + 1 * ss, hy + 2 * ss), (cx + W * 0.26, hy + 6 * ss), (cx + 1 * ss, hy + 9 * ss)],
              fill=(255, 140, 40, 255))
    for ex in (-0.08, 0.08):
        d.ellipse([cx + W * ex - 2 * ss, hy - 7 * ss, cx + W * ex + 2 * ss, hy - 3 * ss],
                  fill=(30, 34, 44, 255))
    d.rectangle([cx - W * 0.26, hy - int(W * 0.17), cx + W * 0.26, hy - int(W * 0.14)],
                fill=(36, 40, 52, 255))
    d.rectangle([cx - W * 0.16, hy - int(W * 0.42), cx + W * 0.16, hy - int(W * 0.14)],
                fill=(36, 40, 52, 255))
    d.rectangle([cx - W * 0.16, hy - int(W * 0.24), cx + W * 0.16, hy - int(W * 0.19)],
                fill=(222, 34, 54, 255))
    return im.resize((w, h), Image.Resampling.LANCZOS)


def _light_string(W):
    """Wire + bulb positions for a swagged string of lights across the top."""
    anchors = list(range(-20, W + 60, 170))
    wire, bulbs = [], []
    for a, b in zip(anchors, anchors[1:]):
        sag = 34
        for i in range(0, 41):
            t = i / 40
            x = a + (b - a) * t
            y = 22 + sag * 4 * t * (1 - t)
            wire.append((x, y))
    # bulbs evenly along the wire by arc length
    acc, step, k = 0.0, 40.0, 0
    for p, q in zip(wire, wire[1:]):
        acc += math.dist(p, q)
        if acc >= step:
            acc = 0.0
            bulbs.append((q[0], q[1], k))
            k += 1
    return wire, bulbs


BULB_COLORS = [XMAS_RED, XMAS_GREEN, XMAS_WHITE, XMAS_GOLD]


def _banner_overlay(f, total, banner_w, banner_h, static):
    """Animated top layer for frame f: flakes + bulbs. `static` holds cached art."""
    W, H = banner_w, banner_h
    t = f / total
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    # bulb glows
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    bulbs = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    bd = ImageDraw.Draw(bulbs)
    for x, y, k in static["bulbs"]:
        col = BULB_COLORS[k % len(BULB_COLORS)]
        lit = 0.62 + 0.38 * math.sin(math.pi * (t * 2 + k * 0.25)) ** 2
        by = y + 12
        gd.ellipse([x - 20, by - 20, x + 20, by + 20],
                   fill=col + (int(120 * lit),))
        bd.ellipse([x - 5, by - 8, x + 5, by + 8],
                   fill=_lerp((30, 30, 36), col, lit) + (255,))
        bd.ellipse([x - 2, by - 5, x, by - 2], fill=(255, 255, 255, int(200 * lit)))
    glow = glow.filter(ImageFilter.GaussianBlur(9))
    layer = Image.alpha_composite(layer, glow)
    layer = Image.alpha_composite(layer, bulbs)
    # flakes: far (small), mid, near (large, soft)
    for fl_set, scale, blur in static["flake_sets"]:
        fl_layer = Image.new("RGBA", (W * 2, H * 2), (0, 0, 0, 0))
        _draw_flakes(ImageDraw.Draw(fl_layer), fl_set, f, total, W, H, scale=2)
        fl_layer = fl_layer.resize((W, H), Image.Resampling.LANCZOS)
        if blur:
            fl_layer = fl_layer.filter(ImageFilter.GaussianBlur(blur))
        layer = Image.alpha_composite(layer, fl_layer)
    return layer


def _banner_static(base_img):
    """Static decoration (wire, drift, cane) drawn onto `base_img`; returns cache."""
    W, H = base_img.size
    rng = random.Random(CHRISTMAS_SEED + 2)
    cache = {}
    # string of lights wire
    wire, bulbs = _light_string(W)
    wd = ImageDraw.Draw(base_img)
    wd.line(wire, fill=(54, 64, 58, 255), width=2)
    for x, y, _k in bulbs:
        wd.rectangle([x - 3, y, x + 3, y + 6], fill=(60, 66, 72, 255))
    cache["bulbs"] = bulbs
    # candy canes poking out of the drift
    cane = _candy_cane(150, 1)
    base_img.alpha_composite(cane.rotate(8, expand=True, resample=Image.Resampling.BICUBIC),
                             (W - 235, H - 215))
    cane2 = _candy_cane(96, 2).transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    base_img.alpha_composite(cane2.rotate(-14, expand=True, resample=Image.Resampling.BICUBIC),
                             (W - 360, H - 150))
    snowman = _snowman(96)
    base_img.alpha_composite(snowman, (190, H - 84 - 30 - snowman.height + 72))
    # snow drift across the bottom (two layers for depth)
    back, _ = _snow_pile(W, 110, CHRISTMAS_SEED + 5, base_frac=0.42)
    shaded = Image.alpha_composite(back, Image.new("RGBA", back.size, (96, 118, 168, 110)))
    back = Image.composite(shaded, back, back.split()[3].point(lambda v: 255 if v else 0))
    back.putalpha(back.split()[3])
    base_img.alpha_composite(back, (0, H - 118))
    front, heights = _snow_pile(W, 84, CHRISTMAS_SEED + 9, base_frac=0.40)
    base_img.alpha_composite(front, (0, H - 84))
    # a few sparkles on the crest
    sd = ImageDraw.Draw(base_img)
    for _ in range(14):
        x = rng.randint(20, W - 20)
        _sparkle(sd, x, H - 84 + int(heights[x]) + 5, rng.choice([2, 3]),
                 (255, 255, 255, 255))
    # flakes
    cache["flake_sets"] = [
        (_make_flakes(rng, 60, W, H, (1.0, 1.6), [1, 2], (0.35, 0.7)), 2, 0),
        (_make_flakes(rng, 34, W, H, (1.8, 3.0), [1, 2], (0.55, 0.95)), 2, 0),
    ]
    return cache


def theme_banner_finish(img):
    """Add lights/drift/canes/snow to the themed banner; save PNG + looping GIF."""
    W, H = img.size
    static = _banner_static(img)
    base = img.copy()
    total = BANNER_GIF_FRAMES
    poster = Image.alpha_composite(base, _banner_overlay(18, total, W, H, static))
    poster.convert("RGB").save(CHRISTMAS_BANNER_OUTPUT, "PNG", optimize=True)
    print(f"  Saved banner: {CHRISTMAS_BANNER_OUTPUT} "
          f"({CHRISTMAS_BANNER_OUTPUT.stat().st_size / 1024:.1f} KB)")

    frames = [Image.alpha_composite(base, _banner_overlay(f, total, W, H, static))
              .convert("RGB") for f in range(total)]
    # one shared palette keeps the file small and the colours steady frame to frame
    sheet = Image.new("RGB", (W, H * 3))
    for i, fi in enumerate((0, total // 3, 2 * total // 3)):
        sheet.paste(frames[fi], (0, i * H))
    # small, rare accent colours (carrot nose, bulbs) would be merged away by a
    # population-weighted palette, so give them a swatch strip with real weight
    strip = Image.new("RGB", (W, 60))
    sw_d = ImageDraw.Draw(strip)
    accents = [(255, 140, 40), (222, 34, 54), (255, 64, 80), XMAS_GREEN, XMAS_GOLD,
               XMAS_WHITE, (36, 40, 52), (176, 196, 226)]
    for k, c in enumerate(accents):
        sw_d.rectangle([k * W // len(accents), 0, (k + 1) * W // len(accents), 60], fill=c)
    full = Image.new("RGB", (W, H * 3 + 60))
    full.paste(sheet, (0, 0))
    full.paste(strip, (0, H * 3))
    pal = full.quantize(colors=255, method=Image.Quantize.MEDIANCUT)
    quant = [fr.quantize(palette=pal, dither=Image.Dither.NONE) for fr in frames]
    quant[0].save(CHRISTMAS_BANNER_GIF_OUTPUT, save_all=True, append_images=quant[1:],
                  duration=int(1000 / BANNER_GIF_FPS), loop=0, optimize=True)
    print(f"  Saved banner GIF: {CHRISTMAS_BANNER_GIF_OUTPUT} "
          f"({CHRISTMAS_BANNER_GIF_OUTPUT.stat().st_size / 1024 / 1024:.2f} MB)")
    return img


def generate_christmas():
    generate_icon(CHRISTMAS)
    print()
    generate_banner(CHRISTMAS)
    print("\nDone! Christmas assets written under resources/.")


# ===================================================================
# New Year 2027 theme (python generate_discord_assets.py --theme newyear)
# The hex traces run upwards as rockets and burst into fireworks, the logo
# wears a brimmed top hat, and a big gold 2027 sits underneath.
# ===================================================================

NY_GOLD = (255, 196, 64)
NY_PALE_GOLD = (255, 232, 165)
NY_ICON_OUTPUT = RESOURCE_DIR / "discord-icon-newyear.gif"
NY_STILL_OUTPUT = RESOURCE_DIR / "discord-icon-newyear.png"
NY_SEED = 2027
NY_FRAMES = 64            # 6.4 s loop at ICON_FPS
NY_BURST_FRAMES = 22
# Discord shows frame one as the still picture, so the loop starts where two
# bursts are bright and no rocket crosses the year
NY_FIRST_FRAME = 53
NY_TRAIL_PX = 80
NY_GLYPH_H = 100          # logo glyph height and top edge
NY_GLYPH_TOP = 58
# (x, y, radius, colour) of each burst, in launch order, alternating sides
NY_BURSTS = [
    (76, 46, 28, NY_GOLD), (212, 138, 28, CYAN), (46, 98, 34, CYAN),
    (210, 68, 28, NY_GOLD), (44, 142, 28, NY_PALE_GOLD), (90, 34, 24, CYAN),
    (58, 68, 30, NY_GOLD), (212, 100, 32, NY_PALE_GOLD),
]


def _ny_logo():
    """Brain logo at its own aspect ratio, placed by its glyph."""
    src = Image.open(BRAIN_GLOW_PATH).convert("RGBA")
    box = src.split()[3].point(lambda v: 255 if v > 110 else 0).getbbox()
    k = NY_GLYPH_H / (box[3] - box[1])
    logo = src.resize((round(src.width * k), round(src.height * k)),
                      Image.Resampling.LANCZOS)
    layer = Image.new("RGBA", (ICON_SIZE, ICON_SIZE), (0, 0, 0, 0))
    layer.paste(logo, (round(ICON_SIZE / 2 - (box[0] + box[2]) / 2 * k),
                       round(NY_GLYPH_TOP - box[1] * k)), logo)
    return layer


def _ny_hat(scale=1.0):
    """Brimmed top hat, tilted to the right, drawn 4x in icon coordinates.

    The brim and crown hide both corners of the logo's top edge and its lower
    top-right corner; the lower top-left corner stays visible. `scale` resizes
    the whole layer for the banner.
    """
    ss = 4
    cx, cy, tilt = 141, 68, math.radians(12)

    def at(u, v):
        """Point `u` along the brim and `v` below it, in supersampled pixels."""
        return ((cx + u * math.cos(tilt) - v * math.sin(tilt)) * ss,
                (cy + u * math.sin(tilt) + v * math.cos(tilt)) * ss)

    im = Image.new("RGBA", (ICON_SIZE * ss, ICON_SIZE * ss), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.polygon([at(-24, 0), at(-28, -48), at(28, -48), at(24, 0)], fill=NY_GOLD)
    d.polygon([at(-24, 0), at(-28, -48), at(-16, -48), at(-13, 0)],
              fill=(222, 156, 34))
    d.polygon([at(-25, -18), at(-26, -30), at(26, -30), at(25, -18)], fill=CYAN)
    d.line([at(-28, -48), at(28, -48)], fill=NY_PALE_GOLD, width=5 * ss)
    half, thick = 38, 14
    d.line([at(-half, 0), at(half, 0)], fill=NY_PALE_GOLD, width=thick * ss)
    for u in (-half, half):
        x, y = at(u, 0)
        r = thick / 2 * ss
        d.ellipse([x - r, y - r, x + r, y + r], fill=NY_PALE_GOLD)
    side = round(ICON_SIZE * scale)
    return im.resize((side, side), Image.Resampling.LANCZOS)


def _ny_digits(height, max_width, text="2027"):
    """Heavy gold `text`, `height` px tall, on a transparent image."""
    font = load_font(FONT_BRUNO, height * 4)
    ink = Image.new("RGBA", (height * 24, height * 8), (0, 0, 0, 0))
    ImageDraw.Draw(ink).text((20, 20), text, font=font, fill=NY_GOLD,
                             stroke_width=height // 7, stroke_fill=NY_GOLD)
    ink = ink.crop(ink.getbbox())
    width = min(max_width, round(ink.width * height / ink.height))
    return ink.resize((width, height), Image.Resampling.LANCZOS)


def _ny_year():
    """The "2027" lettering with a soft glow, plus the dark patch behind it."""
    height = 44
    ink = _ny_digits(height, 186)
    width = ink.width
    words = Image.new("RGBA", (ICON_SIZE, ICON_SIZE), (0, 0, 0, 0))
    words.paste(ink, ((ICON_SIZE - width) // 2, 169), ink)
    words = Image.alpha_composite(words.filter(ImageFilter.GaussianBlur(5)), words)
    plate = Image.new("RGBA", words.size, (0, 0, 0, 0))
    ImageDraw.Draw(plate).rounded_rectangle([36, 163, ICON_SIZE - 36, 219],
                                            radius=20, fill=BG_COLOR + (225,))
    return Image.alpha_composite(plate.filter(ImageFilter.GaussianBlur(7)), words)


def _ny_rockets():
    """An IconTraceSystem whose routes climb from below the icon to each burst."""
    random.seed(NY_SEED)
    traces = IconTraceSystem()
    traces.routes, traces.route_cum_dists = [], []
    for x, y, _radius, _color in NY_BURSTS:
        row, col = min(
            ((r, c) for r in range(traces.rows) for c in range(traces.cols)),
            key=lambda rc: math.dist(traces.grid[rc[0]][rc[1]], (x, y)))
        # walk down from the burst, then reverse so the trace flies upwards
        route = [traces.grid[row][col]]
        while row < traces.rows - 1 and route[-1][1] < ICON_SIZE:
            options = [c for r, c in traces._down_neighbors(row, col)
                       if 0 <= c < traces.cols]
            row, col = row + 1, random.choice(options)
            route.append(traces.grid[row][col])
        route.reverse()
        traces.routes.append(route)
        cum = [0.0]
        for a, b in zip(route, route[1:]):
            cum.append(cum[-1] + math.dist(a, b))
        traces.route_cum_dists.append(cum)
    return traces


def _ny_trail(draw, traces, index, head_dist, color, tail=NY_TRAIL_PX, width=5):
    """Fading tail ending at `head_dist`; it drains into the burst after arrival."""
    num_segs = 16
    prev = None
    for s in range(num_segs + 1):
        point = traces._point_at_distance(index, head_dist - s * tail / num_segs)
        if point is not None and prev is not None:
            draw.line([prev, point], fill=_lerp(BG_COLOR, color, 1 - (s - 1) / num_segs),
                      width=width)
        prev = point


def _ny_burst(center, radius, color, age, size=(ICON_SIZE, ICON_SIZE), scale=1.0):
    """One firework. `age` 0..1: blooms outwards, droops and fades."""
    layer = Image.new("RGBA", size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    cx, cy = center
    reach = 1 - (1 - age) ** 3
    alpha = min(1.0, 0.4 + age / 0.2) * (1 - max(0.0, age - 0.45) / 0.55)
    ink = color + (int(255 * alpha),)
    for i in range(12):
        a = math.tau * i / 12
        r1 = 5 * scale + (radius - 5 * scale) * reach * (1 if i % 2 == 0 else 0.72)
        r0 = r1 * (0.3 + 0.5 * age)
        droop = 8 * scale * age * age
        p0 = (cx + r0 * math.cos(a), cy + r0 * math.sin(a) + droop * 0.5)
        p1 = (cx + r1 * math.cos(a), cy + r1 * math.sin(a) + droop)
        dot = 2.5 * scale
        draw.line([p0, p1], fill=ink, width=round(3 * scale))
        draw.ellipse([p1[0] - dot, p1[1] - dot, p1[0] + dot, p1[1] + dot], fill=ink)
    glow = layer.filter(ImageFilter.GaussianBlur(3 * scale))
    return Image.alpha_composite(glow, layer)


NY_BANNER_OUTPUT = RESOURCE_DIR / "discord-banner-newyear.png"
# The banner has no wordmark: Discord already writes the server name over it
NY_BANNER_SIZE = (960, 540)
NY_BANNER_GLYPH_H = 136     # logo glyph height and top edge
NY_BANNER_GLYPH_TOP = 190
NY_BANNER_2027 = (480, 360, 72)  # centre x, top, height
# (x, y, radius, colour) of each firework
NY_BANNER_BURSTS = [
    (828, 112, 56, NY_GOLD), (150, 160, 46, CYAN), (868, 366, 54, CYAN),
    (112, 392, 52, NY_GOLD), (640, 66, 34, CYAN),
]
# (x, y, colour, length) of each rocket still climbing: where its head is
NY_BANNER_STREAKS = [
    (320, 58, NY_GOLD, 170), (930, 214, NY_PALE_GOLD, 150), (48, 262, CYAN, 160),
    (712, 262, NY_GOLD, 140), (262, 330, CYAN, 130),
]


def _ny_banner_routes(points):
    """Routes up the banner's hex grid from below the bottom edge to each point."""
    random.seed(NY_SEED)
    width, height = NY_BANNER_SIZE
    grid = BannerHexGrid(width, height, path_count=0)
    traces = IconTraceSystem()
    traces.routes, traces.route_cum_dists = [], []

    def at(row, col):
        dot = grid._get_dot(row, col)
        return dot["baseX"], dot["baseY"]

    for point in points:
        row, col = min(((d["row"], d["col"]) for d in grid.dots),
                       key=lambda rc: math.dist(at(*rc), point))
        route = [at(row, col)]
        while row < grid.rows - 1 and route[-1][1] < height:
            options = [c for r, c in grid._down_neighbors(row, col)
                       if 0 <= c < grid.cols]
            row, col = row + 1, random.choice(options)
            route.append(at(row, col))
        route.reverse()
        cum = [0.0]
        for a, b in zip(route, route[1:]):
            cum.append(cum[-1] + math.dist(a, b))
        traces.routes.append(route)
        traces.route_cum_dists.append(cum)
    return traces


def _ny_banner():
    """Write the still New Year banner: hat logo and 2027 among fireworks."""
    size = NY_BANNER_SIZE
    print("Generating New Year banner (960x540)...")
    heads = [burst[:2] for burst in NY_BANNER_BURSTS]
    heads += [streak[:2] for streak in NY_BANNER_STREAKS]
    traces = _ny_banner_routes(heads)

    img = Image.new("RGBA", size, BG_COLOR + (255,))
    random.seed(BANNER_SEED)
    BannerHexGrid(*size, path_count=0).draw(img, trace_color=CYAN)

    sky = Image.new("RGBA", size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(sky)
    trails = [(color, 150) for _x, _y, _r, color in NY_BANNER_BURSTS]
    trails += [(color, length) for _x, _y, color, length in NY_BANNER_STREAKS]
    for i, (color, length) in enumerate(trails):
        _ny_trail(draw, traces, i, traces.route_cum_dists[i][-1], color,
                  tail=length, width=7)
        if i >= len(NY_BANNER_BURSTS):      # bright head on a climbing rocket
            x, y = traces.routes[i][-1]
            draw.ellipse([x - 6, y - 6, x + 6, y + 6], fill=color)
    sky = Image.alpha_composite(sky.filter(ImageFilter.GaussianBlur(5)), sky)
    for i, (_x, _y, radius, color) in enumerate(NY_BANNER_BURSTS):
        sky.alpha_composite(_ny_burst(traces.routes[i][-1], radius, color,
                                      0.34, size, scale=1.8))

    # the sky fades out behind the logo and the year
    cx, top, height = NY_BANNER_2027
    ink = _ny_digits(height, 420)
    keep = Image.new("L", size, 255)
    mask = ImageDraw.Draw(keep)
    mask.rounded_rectangle([cx - 92, 132, cx + 92, 338], radius=50, fill=0)
    mask.rounded_rectangle([cx - ink.width // 2 - 14, top - 10,
                            cx + ink.width // 2 + 14, top + height + 10],
                           radius=30, fill=0)
    keep = keep.filter(ImageFilter.GaussianBlur(12))
    sky.putalpha(ImageChops.multiply(sky.getchannel("A"), keep))
    img = Image.alpha_composite(img, sky)

    src = Image.open(BRAIN_GLOW_PATH).convert("RGBA")
    solid = src.split()[3].point(lambda v: 255 if v > 110 else 0).getbbox()
    k = NY_BANNER_GLYPH_H / (solid[3] - solid[1])
    brain = src.resize((round(src.width * k), round(src.height * k)),
                       Image.Resampling.LANCZOS)
    bx = round(cx - (solid[0] + solid[2]) / 2 * k)
    by = round(NY_BANNER_GLYPH_TOP - solid[1] * k)
    logo = Image.new("RGBA", size, (0, 0, 0, 0))
    logo.paste(brain, (bx, by), brain)
    img = Image.alpha_composite(img, logo)
    img = _ny_banner_hat(img, bx, by, brain)

    words = Image.new("RGBA", size, (0, 0, 0, 0))
    words.paste(ink, (cx - ink.width // 2, top), ink)
    glow = words.filter(ImageFilter.GaussianBlur(10))
    img = Image.alpha_composite(Image.alpha_composite(img, glow), words)

    img.convert("RGB").save(NY_BANNER_OUTPUT, "PNG", optimize=True)
    print(f"  Saved banner: {NY_BANNER_OUTPUT} "
          f"({NY_BANNER_OUTPUT.stat().st_size / 1024:.1f} KB)")


def _ny_banner_hat(img, bx, by, brain):
    """The icon's top hat, scaled and placed on the banner logo the same way."""
    left, top, right, bottom = brain.split()[3].point(
        lambda v: 255 if v > 110 else 0).getbbox()
    k = (bottom - top) / NY_GLYPH_H
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    layer.paste(_ny_hat(k), (round(bx + (left + right) / 2 - ICON_SIZE / 2 * k),
                             round(by + top - NY_GLYPH_TOP * k)))
    return Image.alpha_composite(img, layer)


NY_PROMO_OUTPUT = RESOURCE_DIR / "discord-promo-newyear.png"
# Picture for Discord's public server page. The page shows only the middle 4:1
# strip and covers its bottom centre with the server icon. In the banner's
# 960x540 coordinates that is y 150-390, with the icon at x 440-520 from y 341,
# so the logo and year sit side by side inside the strip and above the icon.
NY_PROMO_SCALE = 2          # 1920x1080
NY_PROMO_GLYPH = (215, 114)  # logo glyph top edge and height
NY_PROMO_YEAR = (230, 84, 74)  # top, height, gap from centre to each half
# (x, y, radius, colour) of each firework: whole in the strip or outside it
NY_PROMO_BURSTS = [
    (828, 58, 50, NY_GOLD), (112, 230, 50, CYAN), (850, 270, 54, CYAN),
    (150, 474, 50, NY_GOLD), (610, 58, 34, CYAN), (740, 474, 44, NY_GOLD),
]
NY_PROMO_STREAKS = [
    (290, 58, NY_GOLD, 150), (930, 190, NY_PALE_GOLD, 130), (170, 330, NY_GOLD, 130),
    (770, 330, NY_GOLD, 120), (360, 440, CYAN, 120),
]


def _ny_promo():
    """Write the New Year picture for the public server page, drawn 2x oversize."""
    k = NY_PROMO_SCALE * 2
    size = tuple(v * k for v in NY_BANNER_SIZE)
    cx = size[0] // 2
    print("Generating New Year promo picture (1920x1080)...")
    items = NY_PROMO_BURSTS + NY_PROMO_STREAKS
    traces = _ny_banner_routes([item[:2] for item in items])
    traces.routes = [[(x * k, y * k) for x, y in route] for route in traces.routes]
    traces.route_cum_dists = [[d * k for d in cum] for cum in traces.route_cum_dists]

    grid = Image.new("RGBA", NY_BANNER_SIZE, BG_COLOR + (255,))
    random.seed(BANNER_SEED)
    BannerHexGrid(*NY_BANNER_SIZE, path_count=0).draw(grid, trace_color=CYAN)
    img = grid.resize(size, Image.Resampling.BICUBIC)

    sky = Image.new("RGBA", size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(sky)
    trails = [(color, 150) for _x, _y, _r, color in NY_PROMO_BURSTS]
    trails += [(color, length) for _x, _y, color, length in NY_PROMO_STREAKS]
    for i, (color, length) in enumerate(trails):
        _ny_trail(draw, traces, i, traces.route_cum_dists[i][-1], color,
                  tail=length * k, width=6 * k)
        if i >= len(NY_PROMO_BURSTS):       # bright head on a climbing rocket
            x, y = traces.routes[i][-1]
            draw.ellipse([x - 6 * k, y - 6 * k, x + 6 * k, y + 6 * k], fill=color)
    sky = Image.alpha_composite(sky.filter(ImageFilter.GaussianBlur(5 * k)), sky)
    for i, (_x, _y, radius, color) in enumerate(NY_PROMO_BURSTS):
        sky.alpha_composite(_ny_burst(traces.routes[i][-1], radius * k, color,
                                      0.34, size, scale=1.8 * k))
    img = Image.alpha_composite(img, sky)

    glyph_top, glyph_h = NY_PROMO_GLYPH
    src = Image.open(BRAIN_GLOW_PATH).convert("RGBA")
    solid = src.split()[3].point(lambda v: 255 if v > 110 else 0).getbbox()
    zoom = glyph_h * k / (solid[3] - solid[1])
    brain = src.resize((round(src.width * zoom), round(src.height * zoom)),
                       Image.Resampling.LANCZOS)
    bx = round(cx - (solid[0] + solid[2]) / 2 * zoom)
    by = round(glyph_top * k - solid[1] * zoom)
    logo = Image.new("RGBA", size, (0, 0, 0, 0))
    logo.paste(brain, (bx, by), brain)
    img = _ny_banner_hat(Image.alpha_composite(img, logo), bx, by, brain)

    top, height, gap = (v * k for v in NY_PROMO_YEAR)
    left = _ny_digits(height, 240 * k, "20")
    right = _ny_digits(height, 240 * k, "27")
    words = Image.new("RGBA", size, (0, 0, 0, 0))
    words.paste(left, (cx - gap - left.width, top), left)
    words.paste(right, (cx + gap, top), right)
    glow = words.filter(ImageFilter.GaussianBlur(10 * k))
    img = Image.alpha_composite(Image.alpha_composite(img, glow), words)

    img = img.convert("RGB").resize((size[0] // 2, size[1] // 2),
                                    Image.Resampling.LANCZOS)
    img.save(NY_PROMO_OUTPUT, "PNG", optimize=True)
    print(f"  Saved promo picture: {NY_PROMO_OUTPUT} "
          f"({NY_PROMO_OUTPUT.stat().st_size / 1024:.1f} KB)")


def generate_newyear():
    """Write the New Year icon with its still, the banner and the promo picture."""
    _ny_icon()
    print()
    _ny_banner()
    print()
    _ny_promo()


def _ny_icon():
    """Write the looping New Year icon and a PNG of its first frame."""
    print("Generating New Year icon (256x256)...")
    traces = _ny_rockets()
    logo = Image.alpha_composite(_ny_logo(), _ny_hat())
    year = _ny_year()
    spacing = NY_FRAMES // len(NY_BURSTS)

    frames = []
    for f in range(NY_FRAMES):
        frame = Image.new("RGBA", (ICON_SIZE, ICON_SIZE), BG_COLOR + (255,))
        draw = ImageDraw.Draw(frame)
        bursts = []
        for i, (_x, _y, radius, color) in enumerate(NY_BURSTS):
            # frames since this rocket arrived; negative while it is still flying.
            # The offset staggers the launches against the loop.
            since = (f - i * spacing + 7) % NY_FRAMES
            if since >= NY_BURST_FRAMES:
                since -= NY_FRAMES
            length = traces.route_cum_dists[i][-1]
            _ny_trail(draw, traces, i, length + since * ICON_SPEED, color)
            if since >= 0:
                bursts.append(_ny_burst(traces.routes[i][-1], radius, color,
                                        since / NY_BURST_FRAMES))
        for burst in bursts:
            frame.alpha_composite(burst)
        frame.alpha_composite(year)
        frame.alpha_composite(logo)
        frames.append(frame.convert("RGB"))

    # one shared palette keeps colours steady frame to frame
    sheet = Image.new("RGB", (ICON_SIZE * 8, ICON_SIZE * 2))
    for i in range(16):
        sheet.paste(frames[i * NY_FRAMES // 16],
                    ((i % 8) * ICON_SIZE, (i // 8) * ICON_SIZE))
    palette = sheet.quantize(colors=128, method=Image.Quantize.MEDIANCUT)
    quant = [fr.quantize(palette=palette, dither=Image.Dither.NONE) for fr in frames]
    quant = quant[NY_FIRST_FRAME:] + quant[:NY_FIRST_FRAME]
    quant[0].save(NY_ICON_OUTPUT, save_all=True, append_images=quant[1:],
                  duration=int(1000 / ICON_FPS), loop=0, optimize=True)
    quant[0].convert("RGB").save(NY_STILL_OUTPUT, "PNG", optimize=True)
    print(f"  Saved icon: {NY_ICON_OUTPUT} "
          f"({NY_ICON_OUTPUT.stat().st_size / 1024:.1f} KB, {NY_FRAMES} frames)")
    print(f"  Saved still: {NY_STILL_OUTPUT}")


# ===================================================================
# Main
# ===================================================================

def main():
    import argparse
    ap = argparse.ArgumentParser(description="Smarter Dev Discord asset generator")
    ap.add_argument("--theme", choices=["default", "christmas", "newyear"], default="default",
                    help="default rewrites the standard assets; christmas writes "
                         "the *-christmas files and newyear the *-newyear files; "
                         "both leave the standard ones alone")
    args = ap.parse_args()

    print("=== Discord Asset Generator ===\n")
    RESOURCE_DIR.mkdir(parents=True, exist_ok=True)

    if args.theme == "christmas":
        generate_christmas()
        return
    if args.theme == "newyear":
        generate_newyear()
        return

    generate_banner()
    print()
    generate_icon()

    print("\nDone! Generated:")
    print(f"  Banner: {BANNER_OUTPUT}")
    print(f"  Icon:   {ICON_OUTPUT}")


if __name__ == "__main__":
    main()
