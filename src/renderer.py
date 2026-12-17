"""
Frame renderer for the Twinkly clock display.
Generates a 24x16 RGB frame (3 panels wide x 2 tall) from the current time.
Includes transition effects on minute and hour changes.
"""

import colorsys
import math
import random
import time
from datetime import datetime

from fonts import get_glyph, measure_text
from themes import scale_color, lerp_color
from effects import apply_effects, get_adaptive_colors, get_adaptive_factor, get_rainbow_colors

# High-contrast colors for the seconds blink indicator
_HIGH_CONTRAST_COLORS = [
    (255, 0, 0),       # Red
    (0, 255, 0),       # Green
    (0, 100, 255),     # Blue
    (255, 255, 0),     # Yellow
    (255, 0, 255),     # Magenta
    (0, 255, 255),     # Cyan
    (255, 128, 0),     # Orange
    (128, 255, 0),     # Lime
    (255, 0, 128),     # Hot pink
    (0, 255, 128),     # Spring green
    (128, 0, 255),     # Purple
    (255, 255, 255),   # White
]

WIDTH = 24
HEIGHT = 16


def _build_seconds_ring(inset):
    """Clockwise ring of (row, col) pixels `inset` lines in from the edge.

    Starts at middle-top and travels clockwise. inset=1 (the original
    "inner" ring) is 68 pixels; inset=0 (the outer edge) is 76.
    """
    lo_x, hi_x = inset, WIDTH - 1 - inset
    lo_y, hi_y = inset, HEIGHT - 1 - inset
    mid = WIDTH // 2
    ring = [(lo_y, x) for x in range(mid, hi_x + 1)]               # top, right half
    ring += [(y, hi_x) for y in range(lo_y + 1, hi_y)]             # right side down
    ring += [(hi_y, x) for x in range(hi_x, lo_x - 1, -1)]         # bottom, right to left
    ring += [(y, lo_x) for y in range(hi_y - 1, lo_y, -1)]         # left side up
    ring += [(lo_y, x) for x in range(lo_x, mid)]                  # top, left half
    return ring


_SECONDS_RINGS = {"inner": _build_seconds_ring(1), "edge": _build_seconds_ring(0)}

# Transition durations (seconds)
MINUTE_TRANSITION = 0.6    # Zoom-pulse on minute change
HOUR_TRANSITION = 1.2      # Burst flash on hour change


class TransitionState:
    """Tracks minute/hour changes and transition progress."""

    def __init__(self):
        self.last_minute = -1
        self.last_hour = -1
        self.minute_change_ts = 0.0  # When the last minute change happened
        self.hour_change_ts = 0.0

    def update(self, now, now_ts):
        """Check for minute/hour changes and record timestamps."""
        if self.last_minute == -1:
            # First frame — initialize without triggering transition
            self.last_minute = now.minute
            self.last_hour = now.hour
            return

        if now.minute != self.last_minute:
            self.minute_change_ts = now_ts
            self.last_minute = now.minute

        if now.hour != self.last_hour:
            self.hour_change_ts = now_ts
            self.last_hour = now.hour

    def get_minute_progress(self, now_ts):
        """Return 0.0-1.0 progress through minute transition, or -1 if inactive."""
        elapsed = now_ts - self.minute_change_ts
        if elapsed < MINUTE_TRANSITION:
            return elapsed / MINUTE_TRANSITION
        return -1

    def get_hour_progress(self, now_ts):
        """Return 0.0-1.0 progress through hour transition, or -1 if inactive."""
        elapsed = now_ts - self.hour_change_ts
        if elapsed < HOUR_TRANSITION:
            return elapsed / HOUR_TRANSITION
        return -1


# Global transition state (persists across frames)
_transition = TransitionState()


def create_frame():
    """Create an empty frame buffer (black)."""
    return [[(0, 0, 0) for _ in range(WIDTH)] for _ in range(HEIGHT)]


def draw_char(frame, glyph, x, y, color):
    """Draw a single character glyph onto the frame at position (x, y)."""
    for row_idx, row in enumerate(glyph):
        py = y + row_idx
        if py < 0 or py >= HEIGHT:
            continue
        for col_idx, val in enumerate(row):
            px = x + col_idx
            if px < 0 or px >= WIDTH:
                continue
            if val:
                frame[py][px] = color


def draw_char_scaled(frame, glyph, cx, cy, color, scale):
    """Draw a glyph scaled around center point (cx, cy).

    scale=1.0 is normal, >1.0 is zoomed in, <1.0 is zoomed out.
    """
    glyph_h = len(glyph)
    glyph_w = len(glyph[0]) if glyph else 0

    for py in range(HEIGHT):
        for px in range(WIDTH):
            # Map display pixel back to glyph space
            gx = (px - cx) / scale + glyph_w / 2
            gy = (py - cy) / scale + glyph_h / 2
            gi = int(gy)
            gj = int(gx)
            if 0 <= gi < glyph_h and 0 <= gj < glyph_w:
                if glyph[gi][gj]:
                    frame[py][px] = color


def draw_text(frame, text, x, y, color, font_name="3x5", spacing=1):
    """Draw a string of text onto the frame."""
    cursor_x = x
    for ch in text:
        glyph = get_glyph(ch, font_name)
        draw_char(frame, glyph, cursor_x, y, color)
        cursor_x += len(glyph[0]) + spacing


def draw_text_centered(frame, text, y, color, font_name="3x5", spacing=1):
    """Draw text horizontally centered on the display."""
    w, _ = measure_text(text, font_name, spacing)
    x = (WIDTH - w) // 2
    draw_text(frame, text, x, y, color, font_name, spacing)


def _apply_minute_zoom(frame, progress):
    """Zoom-pulse effect: digits briefly scale up then back to normal.

    progress: 0.0 (start) to 1.0 (end)
    Phase 1 (0.0-0.4): scale from 1.0 to 1.4 (zoom in)
    Phase 2 (0.4-1.0): scale from 1.4 back to 1.0 (zoom out)
    Also adds a brief brightness boost.
    """
    if progress < 0.4:
        t = progress / 0.4
        scale = 1.0 + 0.4 * t
        bright = 1.0 + 0.5 * t
    else:
        t = (progress - 0.4) / 0.6
        scale = 1.4 - 0.4 * t
        bright = 1.5 - 0.5 * t

    cx = WIDTH / 2
    cy = HEIGHT / 2

    # Scale existing lit pixels outward from center
    original = [row[:] for row in frame]
    for y in range(HEIGHT):
        for x in range(WIDTH):
            frame[y][x] = (0, 0, 0)

    for y in range(HEIGHT):
        for x in range(WIDTH):
            # Map back to source
            sx = int((x - cx) / scale + cx + 0.5)
            sy = int((y - cy) / scale + cy + 0.5)
            if 0 <= sy < HEIGHT and 0 <= sx < WIDTH:
                src = original[sy][sx]
                if src != (0, 0, 0):
                    frame[y][x] = scale_color(src, min(bright, 2.0))


def _apply_hour_burst(frame, progress):
    """Burst flash: bright ring expands outward from center then fades.

    progress: 0.0 (start) to 1.0 (end)
    """
    cx = WIDTH / 2
    cy = HEIGHT / 2
    max_radius = max(WIDTH, HEIGHT)

    # Ring expands outward
    ring_radius = progress * max_radius
    ring_width = 2.5

    # Flash brightness fades out
    flash_bright = 1.0 - progress * 0.8

    # Brief full-screen white flash at the very start
    if progress < 0.08:
        flash_alpha = 1.0 - (progress / 0.08)
        for y in range(HEIGHT):
            for x in range(WIDTH):
                r, g, b = frame[y][x]
                w = int(255 * flash_alpha * 0.6)
                frame[y][x] = (min(255, r + w), min(255, g + w), min(255, b + w))
        return

    # Expanding ring
    for y in range(HEIGHT):
        for x in range(WIDTH):
            dist = math.sqrt((x - cx) ** 2 + (y - cy) ** 2)
            ring_dist = abs(dist - ring_radius)
            if ring_dist < ring_width:
                intensity = (1.0 - ring_dist / ring_width) * flash_bright
                if intensity > 0:
                    r, g, b = frame[y][x]
                    boost = int(200 * intensity)
                    frame[y][x] = (min(255, r + boost), min(255, g + boost), min(255, b + boost))

    # Also boost all existing digit pixels briefly
    if progress < 0.3:
        digit_boost = 1.0 + (1.0 - progress / 0.3) * 0.8
        for y in range(HEIGHT):
            for x in range(WIDTH):
                if frame[y][x] != (0, 0, 0):
                    frame[y][x] = scale_color(frame[y][x], min(digit_boost, 2.0))


_EDGE = _build_seconds_ring(0)  # outermost pixels, clockwise from middle-top


def _comet(i, head, n, tail):
    """Brightness of edge pixel i for a comet whose head is at `head`.

    The tail trails behind the direction of travel (sign of `tail`) and fades
    out over abs(tail) pixels.
    """
    behind = ((head - i) if tail > 0 else (i - head)) % n
    if behind < 0.5:
        return 1.0
    return max(0.0, 1.0 - behind / abs(tail)) ** 1.6


def _vivid(color, min_saturation=0.9):
    """Return `color`'s hue at full brightness and at least `min_saturation`."""
    h, sat, _ = colorsys.rgb_to_hsv(*(c / 255 for c in color))
    r, g, b = colorsys.hsv_to_rgb(h, max(sat, min_saturation), 1.0)
    return (int(r * 255), int(g * 255), int(b * 255))


def _shift_hue(color, degrees):
    """Rotate `color`'s hue by `degrees`."""
    h, sat, v = colorsys.rgb_to_hsv(*(c / 255 for c in color))
    r, g, b = colorsys.hsv_to_rgb((h + degrees / 360) % 1.0, sat, v)
    return (int(r * 255), int(g * 255), int(b * 255))


def _apply_edge_glow(frame, base, accent, now_ts, level_scale=1.0):
    """Living glow on the outermost pixels.

    A breathing base glow in the theme colour, two comets travelling round the
    edge in opposite directions that brighten towards a lighter accent tint,
    and the odd sparkle.
    """
    # Use the theme's hue at full strength and saturation; adaptive themes
    # pre-dim their colours (muddy glow) and pale tints read as white.
    base = _vivid(base)
    accent = _vivid(accent)
    n = len(_EDGE)
    head_a = (now_ts * 9.0) % n               # clockwise, quicker
    head_b = (n / 2 - now_ts * 5.5) % n       # anticlockwise, slower
    sparkle_tick = int(now_ts * 6)
    for i, (y, x) in enumerate(_EDGE):
        if frame[y][x] != (0, 0, 0):
            continue
        breathe = 0.5 + 0.5 * math.sin(now_ts * 0.8 + i * 0.35)
        level = 0.22 + 0.20 * breathe
        hot = max(_comet(i, head_a, n, 10), 0.8 * _comet(i, head_b, n, -7))
        rng = random.Random(sparkle_tick * 131 + i)
        if rng.random() < 0.012:
            hot = max(hot, 0.9)
        color = lerp_color(base, accent, hot)
        bright = max(level, 0.35 + 0.65 * hot) if hot > 0.05 else level
        frame[y][x] = scale_color(color, bright * level_scale)


def render_clock_frame(theme, now=None, tick_count=0, font_name="5x7",
                       seconds_ring="inner", edge_glow=False,
                       digit_color=None, ring_color=None, edge_glow_level=1.0):
    """Render a complete clock frame with transition effects."""
    if now is None:
        now = datetime.now()
    now_ts = time.time()

    # Track minute/hour changes
    _transition.update(now, now_ts)

    colors = theme["colors"]
    if theme.get("effects", {}).get("adaptive"):
        colors = get_adaptive_colors(theme, now.hour)

    # 12-hour format
    hour_12 = now.hour % 12 or 12
    hh_str = f"{hour_12:2d}"
    mm_str = f"{now.minute:02d}"
    colon_visible = (now.microsecond < 500000)

    frame = create_frame()

    # Colors
    rainbow = get_rainbow_colors(theme, now_ts)
    hours_color = rainbow["hours"] if rainbow else colors["hours"]
    minutes_color = rainbow["minutes"] if rainbow else colors["minutes"]
    # Custom colours follow the adaptive theme's phase dimming (e.g. the
    # darker evening phase), just as the theme's own colours do.
    phase = get_adaptive_factor(theme, now.hour)
    if digit_color:
        hours_color = minutes_color = scale_color(digit_color, phase)

    # Colon color: random high-contrast color each second
    rng = random.Random(now.second + now.minute * 60 + now.hour * 3600)
    colon_color = rng.choice(_HIGH_CONTRAST_COLORS)

    # Apply theme background effects first (behind everything)
    apply_effects(frame, WIDTH, HEIGHT, theme, now_ts, tick_count)

    if edge_glow:
        _apply_edge_glow(frame, colors["hours"],
                         _shift_hue(colors["hours"], 25), now_ts, edge_glow_level * phase)

    # Draw seconds ring on top of background effects
    ring = _SECONDS_RINGS.get(seconds_ring, _SECONDS_RINGS["inner"])
    ring_color = scale_color(ring_color or (49, 71, 14), phase)  # default: dark olive
    pixels_lit = min(len(ring), int(len(ring) * (now.second + 1) / 60))
    for i in range(pixels_lit):
        ry, rx = ring[i]
        frame[ry][rx] = ring_color

    # Draw HH:MM on top of effects and ring so digits are never overwritten
    row_y = 5
    two_digit = (hh_str[0] != " ")

    if two_digit:
        # Compact layout: x=1..21, no inter-digit gaps, colon 1px advance
        # Keeps digits clear of border (col 0/23) and fully inside the ring
        x = 1
        draw_char(frame, get_glyph(hh_str[0], font_name), x, row_y, hours_color)
        x += 5
        draw_char(frame, get_glyph(hh_str[1], font_name), x, row_y, hours_color)
        x += 5
        if colon_visible:
            draw_char(frame, get_glyph(":", font_name), x, row_y, colon_color)
        x += 1
        draw_char(frame, get_glyph(mm_str[0], font_name), x, row_y, minutes_color)
        x += 5
        draw_char(frame, get_glyph(mm_str[1], font_name), x, row_y, minutes_color)
    else:
        # Single digit: centered layout (unchanged)
        x = 3
        draw_char(frame, get_glyph(hh_str[1], font_name), x, row_y, hours_color)
        x += 5
        if colon_visible:
            draw_char(frame, get_glyph(":", font_name), x, row_y, colon_color)
        x += 2
        draw_char(frame, get_glyph(mm_str[0], font_name), x, row_y, minutes_color)
        x += 6
        draw_char(frame, get_glyph(mm_str[1], font_name), x, row_y, minutes_color)

    # Apply transition effects last so they affect digits + ring together
    hour_progress = _transition.get_hour_progress(now_ts)
    minute_progress = _transition.get_minute_progress(now_ts)

    if hour_progress >= 0:
        _apply_hour_burst(frame, hour_progress)
    elif minute_progress >= 0:
        _apply_minute_zoom(frame, minute_progress)

    return frame


def frame_to_bytes(frame):
    """Convert a 2D frame buffer to flat RGB bytes in raster order."""
    data = bytearray()
    for row in frame:
        for r, g, b in row:
            data.append(r)
            data.append(g)
            data.append(b)
    return bytes(data)
