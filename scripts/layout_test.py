"""
Layout diagnostic for the Twinkly Squares clock.

Stop the clock service first, then run from the repo root:

    sudo systemctl stop twinkly-clock
    venv/bin/python scripts/layout_test.py            # panel test (uses current mapping)
    venv/bin/python scripts/layout_test.py --raw      # raw LED-index test (no mapping)

Writes the device's reported layout to layout_dump.json and holds the test
pattern on the wall until Ctrl+C.

Panel test: the 24x16 logical canvas is split into its six 8x8 panels,
numbered left-to-right, top-to-bottom as the renderer expects them:

    +---+---+---+
    | 1 | 2 | 3 |
    +---+---+---+
    | 4 | 5 | 6 |
    +---+---+---+

Each panel gets its own colour, a white digit, a white top-left pixel and a
brighter top edge. Comparing the photo with the picture above shows where
each panel landed and how it is rotated.

Raw test: LEDs are lit by index with no mapping. Each block of 64 LEDs gets
one colour; its first LED is white and the next 7 fade white->colour, which
shows the chain order and wiring direction.
"""

import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import yaml  # noqa: E402

from fonts import get_glyph  # noqa: E402
from renderer import WIDTH, HEIGHT, create_frame, frame_to_bytes  # noqa: E402
from transport import TwinklyTransport  # noqa: E402

PANEL = 8
COLORS = [
    (255, 0, 0),      # 1 red
    (0, 255, 0),      # 2 green
    (0, 0, 255),      # 3 blue
    (255, 200, 0),    # 4 yellow
    (255, 0, 255),    # 5 magenta
    (0, 255, 255),    # 6 cyan
]


def dim(c, f):
    return tuple(int(v * f) for v in c)


def panel_frame():
    frame = create_frame()
    cols = WIDTH // PANEL
    for p in range((WIDTH // PANEL) * (HEIGHT // PANEL)):
        ox, oy = (p % cols) * PANEL, (p // cols) * PANEL
        color = COLORS[p % len(COLORS)]
        for y in range(PANEL):
            for x in range(PANEL):
                frame[oy + y][ox + x] = dim(color, 0.6 if y == 0 else 0.25)
        frame[oy][ox] = (255, 255, 255)
        glyph = get_glyph(str(p + 1), "5x7")
        for gy, row in enumerate(glyph):
            for gx, on in enumerate(row):
                if on:
                    frame[oy + 1 + gy][ox + 2 + gx] = (255, 255, 255)
    return frame_to_bytes(frame)


def raw_frame(led_count):
    data = bytearray(led_count * 3)
    for i in range(led_count):
        block, pos = divmod(i, PANEL * PANEL)
        color = COLORS[block % len(COLORS)]
        if pos < 8:
            t = pos / 8
            c = tuple(int(255 * (1 - t) + v * t) for v in color)
        else:
            c = dim(color, 0.25)
        data[i * 3:i * 3 + 3] = bytes(c)
    return bytes(data)


def main():
    raw = "--raw" in sys.argv
    seconds = next((float(a.split("=")[1]) for a in sys.argv if a.startswith("--seconds=")), None)
    with open(os.path.join(ROOT, "config", "config.yaml")) as f:
        cfg = yaml.safe_load(f)
    ip = next((a for a in sys.argv[1:] if not a.startswith("--")), cfg["twinkly_ip"])

    t = TwinklyTransport(ip, skip_mapping=raw)
    if not t.connect():
        sys.exit(f"Could not connect to {ip} - check twinkly_ip in config.yaml")

    try:
        layout = t.control.get_led_layout()
        layout = layout.data if hasattr(layout, "data") else layout
        with open(os.path.join(ROOT, "layout_dump.json"), "w") as f:
            json.dump(layout, f, indent=1)
        print("Layout written to layout_dump.json")
    except Exception as e:
        print("Could not dump layout:", e)

    t.set_brightness(60)
    frame = raw_frame(t.led_count) if raw else panel_frame()
    print(("RAW" if raw else "PANEL") + " test showing. Take a photo, then Ctrl+C.")
    end = time.time() + seconds if seconds else None
    try:
        while end is None or time.time() < end:
            t.push_frame(frame)
            time.sleep(0.05)
    except KeyboardInterrupt:
        pass
    if not seconds:
        t.disconnect()  # timed runs leave rt mode on so a running clock resumes


if __name__ == "__main__":
    main()
