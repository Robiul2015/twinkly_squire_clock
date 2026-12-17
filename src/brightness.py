"""
Time-of-day brightness for the Twinkly clock.

Follows the real sun for the configured location:

    before sunrise ............ night_brightness
    sunrise -> +ramp .......... night -> day        (smooth)
    day ....................... brightness
    sunset -> +ramp ........... day -> evening      (smooth)
    evening ................... evening_brightness
    night_start - ramp -> night_start   fade to night_brightness

If the sun times cannot be calculated (bad location, library error), it
falls back to a fixed schedule: night_brightness from night_start until
fallback_sunrise, then brightness_schedule.
"""

import logging
from datetime import datetime, timedelta, date
from zoneinfo import ZoneInfo

from astral import LocationInfo
from astral.sun import sun

logger = logging.getLogger(__name__)


def _smooth(t):
    """Ease-in-out between 0 and 1."""
    t = max(0.0, min(1.0, t))
    return t * t * (3 - 2 * t)


def _ramp(now, start, minutes, frm, to):
    """Value moving smoothly from `frm` to `to` over `minutes` from `start`."""
    if now <= start:
        return frm
    t = (now - start).total_seconds() / (minutes * 60)
    return frm + (to - frm) * _smooth(t)


class BrightnessPlanner:
    """Works out the target brightness for a moment in time."""

    def __init__(self, config):
        self.day = int(config.get("brightness", 80))
        self.evening = int(config.get("evening_brightness", min(self.day, 60)))
        self.night = int(config.get("night_brightness", 20))
        self.night_start = int(config.get("night_start", 22))
        self.ramp = max(1, int(config.get("brightness_ramp_minutes", 60)))
        self.fallback_sunrise = float(config.get("fallback_sunrise", 6.5))
        self.schedule = config.get("brightness_schedule") or {}
        loc = config.get("location", {}) or {}
        self.loc = loc
        try:
            self.tz = ZoneInfo(loc.get("timezone", "UTC"))
        except Exception as e:  # unknown timezone name
            logger.warning("Bad timezone %r (%s); using the system clock", loc.get("timezone"), e)
            self.tz = None
        self._sun_date = None
        self._sun = None

    def local_now(self):
        return datetime.now(self.tz) if self.tz else datetime.now().astimezone()

    def _sun_times(self, day):
        """Sunrise/sunset for `day`, cached; None if they cannot be worked out."""
        if self._sun_date == day:
            return self._sun
        self._sun_date = day
        try:
            city = LocationInfo(
                self.loc.get("name", "Here"), self.loc.get("region", ""),
                self.loc.get("timezone", "UTC"),
                float(self.loc["latitude"]), float(self.loc["longitude"]),
            )
            s = sun(city.observer, date=day, tzinfo=self.tz or city.timezone)
            self._sun = (s["sunrise"], s["sunset"])
            logger.info("Sun today (%s): sunrise %s, sunset %s",
                        self.loc.get("name", "?"),
                        s["sunrise"].strftime("%H:%M"), s["sunset"].strftime("%H:%M"))
        except Exception as e:
            logger.warning("Sun calculation failed (%s); using fixed fallback schedule", e)
            self._sun = None
        return self._sun

    def _bedtime_cap(self, now):
        """Upper limit that fades to night brightness, ending at night_start."""
        night_at = now.replace(hour=self.night_start, minute=0, second=0, microsecond=0)
        fade_from = night_at - timedelta(minutes=self.ramp)
        return _ramp(now, fade_from, self.ramp, self.day, self.night)

    def _fixed_schedule(self, now):
        """Fallback when sun times are unavailable."""
        hour = now.hour + now.minute / 60
        if hour >= self.night_start or hour < self.fallback_sunrise:
            return self.night
        level = self.day
        entries = sorted(((int(h), int(v)) for h, v in self.schedule.items()))
        for h, v in entries:
            if h <= hour:
                level = v
        return level

    def target(self, now=None):
        """Target brightness (0-100) for `now` (local, timezone-aware)."""
        now = now or self.local_now()
        times = self._sun_times(now.date())
        if times is None:
            return int(round(self._fixed_schedule(now)))

        sunrise, sunset = times
        if now < sunrise:
            level = self.night
        elif now < sunset:
            level = _ramp(now, sunrise, self.ramp, self.night, self.day)
        else:
            level = _ramp(now, sunset, self.ramp, self.day, self.evening)
        level = min(level, self._bedtime_cap(now))
        return int(round(level))


class BrightnessController:
    """Applies the planner's target to the device, retrying on failure.

    Checked once a minute. The device is only told when the value changes,
    when the last attempt failed, after a reconnect, or every 10 minutes as a
    safety net in case the device was power-cycled.
    """

    REFRESH = 600

    def __init__(self, planner, transport):
        self.planner = planner
        self.transport = transport
        self._sent = None
        self._sent_at = 0.0
        self._connect_count = None
        self._next_check = 0.0

    def tick(self, mono_now):
        if mono_now < self._next_check:
            return
        self._next_check = mono_now + 60
        try:
            level = self.planner.target()
        except Exception as e:
            logger.warning("Brightness planning failed (%s); keeping current level", e)
            return
        reconnected = self.transport.connect_count != self._connect_count
        stale = mono_now - self._sent_at > self.REFRESH
        if level == self._sent and not reconnected and not stale:
            return
        if self.transport.set_brightness(level):
            if level != self._sent:
                logger.info("Brightness %d%%", level)
            self._sent = level
            self._sent_at = mono_now
            self._connect_count = self.transport.connect_count
        else:
            self._sent = None  # retry next minute


def describe_day(config, day=None):
    """Hourly preview of the brightness plan for one day (for checking)."""
    planner = BrightnessPlanner(config)
    day = day or planner.local_now().date()
    tz = planner.tz
    rows = []
    for h in range(24):
        for m in (0, 30):
            t = datetime(day.year, day.month, day.day, h, m, tzinfo=tz)
            rows.append((t.strftime("%H:%M"), planner.target(t)))
    return planner._sun_times(day), rows
