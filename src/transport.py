"""
Transport layer for Twinkly Squares over the local network.
Handles connection, authentication, LED layout mapping, and UDP frame pushing.
"""

import logging
import time
from io import BytesIO

import xled

logger = logging.getLogger(__name__)

AUTH_REFRESH_INTERVAL = 3600  # Re-authenticate every hour
MAX_FAILURES = 5
FAILURE_BACKOFF = 30  # Seconds to wait after repeated failures


PANEL = 8  # Twinkly Squares panels are 8x8 LEDs, 64 per panel in chain order


def _snap_to_grid(coords, width, height):
    """Snap each LED's (x, y) to a grid cell (row, col), or None if unclear.

    Coordinates from a camera-scanned layout are noisy and may contain wild
    outliers, so the grid bounds come from the 2nd/98th percentiles rather
    than min/max. Y=0 is the physical bottom (confirmed by diagnostic).
    """
    xs = sorted(c["x"] for c in coords)
    ys = sorted(c["y"] for c in coords)

    def pct(v, f):
        return v[int(f * (len(v) - 1))]

    x0, x1 = pct(xs, 0.02), pct(xs, 0.98)
    y0, y1 = pct(ys, 0.02), pct(ys, 0.98)
    if x1 <= x0 or y1 <= y0:
        return [None] * len(coords)

    cells = []
    for c in coords:
        fx = (c["x"] - x0) / (x1 - x0) * (width - 1)
        fy = (c["y"] - y0) / (y1 - y0) * (height - 1)
        col, r = round(fx), round(fy)
        if abs(fx - col) > 0.35 or abs(fy - r) > 0.35 or not (0 <= col < width and 0 <= r < height):
            cells.append(None)
        else:
            cells.append((height - 1 - r, col))
    return cells


def _panel_local(k):
    """Panel-local (u, v) of the k-th LED in a panel: zig-zag, 8 per line."""
    u, v = divmod(k, PANEL)
    return u, (v if u % 2 == 0 else PANEL - 1 - v)


# The 8 ways a square panel can be rotated/mirrored
_TRANSFORMS = [
    lambda u, v: (u, v), lambda u, v: (v, u),
    lambda u, v: (7 - u, v), lambda u, v: (v, 7 - u),
    lambda u, v: (u, 7 - v), lambda u, v: (7 - v, u),
    lambda u, v: (7 - u, 7 - v), lambda u, v: (7 - v, 7 - u),
]


def build_permutation(coords, width, height):
    """Build raster_pos -> led_index from the device's reported layout.

    Each block of 64 consecutive LEDs is one 8x8 panel with a fixed internal
    zig-zag wiring. Rather than trusting every (noisy) coordinate, each panel
    is fitted as a whole: we pick the panel slot and rotation that agree with
    the most snapped LED positions. A few bad points from the camera scan
    therefore cannot scramble the picture. Extra LEDs beyond the panels (some
    controllers report one) are ignored.
    """
    cells = _snap_to_grid(coords, width, height)
    n_panels = min(len(coords) // (PANEL * PANEL), (width // PANEL) * (height // PANEL))
    slots = [(sr * PANEL, sc * PANEL)
             for sr in range(height // PANEL) for sc in range(width // PANEL)]

    candidates = []
    for p in range(n_panels):
        base = p * PANEL * PANEL
        for s, (r0, c0) in enumerate(slots):
            for t, tf in enumerate(_TRANSFORMS):
                score = 0
                for k in range(PANEL * PANEL):
                    dr, dc = tf(*_panel_local(k))
                    if cells[base + k] == (r0 + dr, c0 + dc):
                        score += 1
                candidates.append((score, p, s, t))

    candidates.sort(reverse=True)
    used_panels, used_slots, placement = set(), set(), {}
    for score, p, s, t in candidates:
        if p in used_panels or s in used_slots:
            continue
        used_panels.add(p)
        used_slots.add(s)
        placement[p] = (s, t, score)

    raster_to_led = list(range(width * height))
    for p, (s, t, score) in sorted(placement.items()):
        r0, c0 = slots[s]
        logger.info("Panel %d -> slot %d (row %d, col %d), orientation %d, %d/64 LEDs agree",
                    p, s, r0 // PANEL, c0 // PANEL, t, score)
        if score < 32:
            logger.warning("Panel %d fit is weak (%d/64) - layout may be wrong", p, score)
        for k in range(PANEL * PANEL):
            dr, dc = _TRANSFORMS[t](*_panel_local(k))
            raster_to_led[(r0 + dr) * width + (c0 + dc)] = p * PANEL * PANEL + k

    logger.info("Layout: %d LEDs reported, %d panels fitted", len(coords), len(placement))
    return raster_to_led


class TwinklyTransport:
    """Manages the connection to a Twinkly device and pushes frames."""

    def __init__(self, ip_address, skip_mapping=False):
        self.ip_address = ip_address
        self.skip_mapping = skip_mapping
        self.control = None
        self.led_count = 0
        self.permutation_map = None
        self._last_auth_time = 0
        self._consecutive_failures = 0
        self.connect_count = 0  # bumped on each successful connect

    def connect(self):
        """Authenticate, read device info and layout, set real-time mode."""
        try:
            logger.info("Connecting to Twinkly at %s", self.ip_address)
            # hw_address=None skips challenge-response validation
            # which fails on newer Twinkly firmware
            self.control = xled.ControlInterface(self.ip_address)

            info = self.control.get_device_info()
            info_data = info.data if hasattr(info, "data") else info
            if isinstance(info_data, dict):
                self.led_count = info_data.get("number_of_led", 384)
                product = info_data.get("product_code", "unknown")
                fw = info_data.get("fw_version", "unknown")
            else:
                self.led_count = 384
                product = fw = "unknown"

            logger.info("Connected: %s, fw %s, %d LEDs", product, fw, self.led_count)

            if self.skip_mapping:
                logger.info("skip_mapping=True, using identity mapping")
                self.permutation_map = list(range(self.led_count))
            else:
                self._read_layout()

            self.control.set_mode("rt")
            self._last_auth_time = time.time()
            self._consecutive_failures = 0
            self.connect_count += 1
            logger.info("Real-time mode active")
            return True

        except Exception as e:
            logger.error("Failed to connect: %s", e)
            self.control = None
            return False

    def _read_layout(self):
        """Read LED layout coordinates and build the pixel permutation map."""
        try:
            layout_resp = self.control.get_led_layout()
            layout_data = layout_resp.data if hasattr(layout_resp, "data") else layout_resp
            coords = layout_data.get("coordinates", []) if isinstance(layout_data, dict) else []

            if not coords:
                logger.warning("No layout coordinates. Using identity mapping.")
                self.permutation_map = list(range(self.led_count))
                return

            from renderer import WIDTH, HEIGHT

            self.permutation_map = build_permutation(coords, WIDTH, HEIGHT)

        except Exception as e:
            logger.warning("Could not read layout: %s. Using identity.", e)
            self.permutation_map = list(range(self.led_count))

    def push_frame(self, raster_bytes):
        """Push a single RGB frame to the device via UDP."""
        if self.control is None:
            return False

        if time.time() - self._last_auth_time > AUTH_REFRESH_INTERVAL:
            logger.info("Refreshing auth token")
            try:
                self.control.set_mode("rt")
                self._last_auth_time = time.time()
            except Exception:
                if not self.connect():
                    return False

        try:
            if self.permutation_map:
                permuted = bytearray(self.led_count * 3)
                for raster_pos in range(min(len(self.permutation_map), self.led_count)):
                    led_idx = self.permutation_map[raster_pos]
                    src = raster_pos * 3
                    dst = led_idx * 3
                    if src + 3 <= len(raster_bytes) and dst + 3 <= len(permuted):
                        permuted[dst:dst + 3] = raster_bytes[src:src + 3]
                frame_data = bytes(permuted)
            else:
                frame_data = raster_bytes

            self.control.set_rt_frame_socket(
                BytesIO(frame_data), version=3, leds_number=self.led_count
            )
            self._consecutive_failures = 0
            return True

        except Exception as e:
            self._consecutive_failures += 1
            logger.warning("Frame push failed (%d/%d): %s",
                           self._consecutive_failures, MAX_FAILURES, e)
            if self._consecutive_failures >= MAX_FAILURES:
                logger.error("Too many failures, reconnecting in %ds", FAILURE_BACKOFF)
                time.sleep(FAILURE_BACKOFF)
                self.connect()
            return False

    def set_brightness(self, value):
        """Set device brightness (0-100). Returns True on success."""
        if self.control is None:
            return False
        try:
            self.control.set_brightness(value)
            logger.debug("Brightness set to %d%%", value)
            return True
        except Exception as e:
            logger.warning("Failed to set brightness: %s", e)
            return False

    def disconnect(self):
        """Set device back to movie mode and disconnect."""
        if self.control is None:
            return
        try:
            self.control.set_mode("movie")
            logger.info("Device set back to movie mode")
        except Exception as e:
            logger.warning("Disconnect cleanup failed: %s", e)
        self.control = None
