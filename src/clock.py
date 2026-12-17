"""
Main loop for the Twinkly Squares wall clock.
Connects to the device and continuously renders/pushes clock frames.
"""

import logging
import os
import signal
import sys
import time
from datetime import datetime

import yaml

from brightness import BrightnessPlanner, BrightnessController
from renderer import render_clock_frame, frame_to_bytes
from themes import get_theme, list_themes, hex_to_rgb
from transport import TwinklyTransport

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("clock")

DEFAULT_CONFIG = {
    "twinkly_ip": "192.168.1.100",
    "theme": "ocean_drift",
    "brightness": 80,
    "fps": 10,
    "night_brightness": 20,
    "night_start": 22,           # 10 PM
    "location": {
        "name": "Greenwich",
        "region": "UK",
        "latitude": 51.4934,
        "longitude": 0.0,
        "timezone": "UTC",
    },
    "brightness_schedule": {8: 80, 20: 50},
}


def _config_color(value):
    """Parse an optional "#RRGGBB" colour from config, or None."""
    if not value:
        return None
    try:
        return hex_to_rgb(str(value))
    except (ValueError, TypeError):
        logger.warning("Ignoring invalid colour in config: %r", value)
        return None


def load_config():
    """Load config from YAML, falling back to defaults."""
    for path in [
        "/app/config/config.yaml",
        os.path.join(os.path.dirname(__file__), "..", "config", "config.yaml"),
    ]:
        try:
            with open(path, "r") as f:
                user_config = yaml.safe_load(f) or {}
                logger.info("Config loaded from %s", path)
                return {**DEFAULT_CONFIG, **user_config}
        except FileNotFoundError:
            continue
    logger.info("No config file found, using defaults")
    return dict(DEFAULT_CONFIG)


class ClockRunner:
    """Runs the clock display loop with graceful shutdown."""

    def __init__(self):
        self.running = True
        self.transport = None

    def handle_signal(self, signum, _frame):
        logger.info("Received signal %d, shutting down...", signum)
        self.running = False

    def run(self):
        signal.signal(signal.SIGTERM, self.handle_signal)
        signal.signal(signal.SIGINT, self.handle_signal)

        config = load_config()
        logger.info("Theme: %s | Target: %s | FPS: %d",
                     config["theme"], config["twinkly_ip"], config["fps"])
        logger.info("Available themes: %s", [t[0] for t in list_themes()])

        try:
            theme = get_theme(config["theme"])
        except ValueError as e:
            logger.error(str(e))
            sys.exit(1)

        self.transport = TwinklyTransport(
            config["twinkly_ip"],
            skip_mapping=config.get("skip_mapping", False),
        )

        retry_delay = 5
        while self.running and not self.transport.connect():
            logger.warning("Retrying in %ds...", retry_delay)
            time.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 60)

        if not self.running:
            return

        logger.info("Clock running!")
        brightness = BrightnessController(BrightnessPlanner(config), self.transport)

        tick_count = 0
        frame_interval = 1.0 / config["fps"]

        while self.running:
            loop_start = time.monotonic()
            try:
                now = datetime.now()

                brightness.tick(loop_start)

                # Hot-reload theme from config every 60 seconds
                if tick_count > 0 and tick_count % (config["fps"] * 60) == 0:
                    new_config = load_config()
                    if new_config["theme"] != config["theme"]:
                        try:
                            theme = get_theme(new_config["theme"])
                            config = new_config
                            logger.info("Theme switched to: %s", config["theme"])
                        except ValueError as e:
                            logger.warning("Invalid theme: %s", e)

                font = config.get("font", "5x7")
                frame = render_clock_frame(
                    theme, now=now, tick_count=tick_count, font_name=font,
                    seconds_ring=config.get("seconds_ring", "inner"),
                    edge_glow=config.get("edge_glow", False),
                    digit_color=_config_color(config.get("digit_color")),
                    ring_color=_config_color(config.get("ring_color")),
                    edge_glow_level=float(config.get("edge_glow_level", 1.0)),
                )
                self.transport.push_frame(frame_to_bytes(frame))
                tick_count += 1

            except Exception as e:
                logger.error("Render error: %s", e, exc_info=True)

            elapsed = time.monotonic() - loop_start
            sleep_time = frame_interval - elapsed
            if sleep_time > 0:
                time.sleep(sleep_time)

        logger.info("Shutting down...")
        if self.transport:
            self.transport.disconnect()
        logger.info("Goodbye!")


if __name__ == "__main__":
    ClockRunner().run()
