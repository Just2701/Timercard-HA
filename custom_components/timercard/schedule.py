"""Pure time calculations for Timercard timers.

A timer has one "on" moment and (optionally) one "off" moment.  The "off"
moment always belongs to the "on" moment of the same day, which makes things
like "on at 22:00, off at 06:00" (over midnight) or "on at sunset, off after
90 minutes" behave the way people expect: the selected weekdays are the days
the timer *starts*.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any

from homeassistant.const import SUN_EVENT_SUNRISE, SUN_EVENT_SUNSET
from homeassistant.core import HomeAssistant
from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.util import dt as dt_util

from .const import (
    ACTION_OFF,
    ACTION_ON,
    ACTION_ON_OFF,
    ALL_DAYS,
    EVENT_OFF,
    EVENT_ON,
    OFF_MODE_DURATION,
    OFF_MODE_NONE,
    TIME_SUNRISE,
    TIME_SUNSET,
)

# Look this many days back/forward when searching for the next moment.
_SEARCH_BACK = 2
_SEARCH_AHEAD = 9


def parse_hhmm(value: str) -> time:
    """Parse a 'HH:MM' string."""
    hours, minutes = value.split(":")[:2]
    return time(int(hours), int(minutes))


def resolve_moment(
    hass: HomeAssistant, spec: dict[str, Any], day: date
) -> datetime | None:
    """Return the moment described by ``spec`` on ``day`` (UTC), or None.

    None is returned when the sun does not rise/set on that day (polar regions).
    """
    kind = spec.get("type", "time")
    if kind in (TIME_SUNRISE, TIME_SUNSET):
        event = SUN_EVENT_SUNRISE if kind == TIME_SUNRISE else SUN_EVENT_SUNSET
        sun_moment = get_astral_event_date(hass, event, day)
        if sun_moment is None:
            return None
        return dt_util.as_utc(sun_moment) + timedelta(minutes=spec.get("offset", 0))

    local = datetime.combine(
        day, parse_hhmm(spec.get("time", "00:00")), tzinfo=dt_util.get_default_time_zone()
    )
    return dt_util.as_utc(local)


def group_periods(group: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any] | None]]:
    """Return the time slots of a group of days as (on, off) pairs.

    A group (the main times or one override) has either ``periods`` (one or
    more time slots per day) or, as before 1.6, a single ``on`` / ``off``.
    """
    periods = group.get("periods")
    if periods:
        return [(period["on"], period.get("off")) for period in periods]
    if group.get("on") is None:
        return []
    return [(group["on"], group.get("off"))]


def specs_for_weekday(
    timer: dict[str, Any], weekday: int
) -> list[tuple[dict[str, Any], dict[str, Any] | None]] | None:
    """Return the time slots (on, off) used on ``weekday``, or None if it is off.

    A timer has main times for its ``days`` and optionally ``overrides``: other
    times for other days (for example later in the weekend).
    """
    for override in timer.get("overrides") or []:
        if weekday in (override.get("days") or []):
            return group_periods(override)
    if weekday in (timer.get("days") or ALL_DAYS):
        return group_periods(timer)
    return None


def _slot_moments(
    hass: HomeAssistant,
    action: str,
    on_spec: dict[str, Any],
    off: dict[str, Any] | None,
    day: date,
) -> tuple[datetime | None, datetime | None] | None:
    """Return (on, off) moments of one time slot that starts on ``day``."""
    off = off or {"mode": OFF_MODE_NONE}

    if action == ACTION_OFF:
        # Only an off moment, on its own (a time or sunrise/sunset).
        return None, resolve_moment(hass, off, day)

    on_moment = resolve_moment(hass, on_spec, day)
    if on_moment is None:
        return None

    mode = off.get("mode", OFF_MODE_NONE)
    if action == ACTION_ON or mode == OFF_MODE_NONE:
        return on_moment, None
    if mode == OFF_MODE_DURATION:
        return on_moment, on_moment + timedelta(minutes=max(1, int(off.get("duration", 1))))

    off_moment = resolve_moment(hass, off, day)
    if off_moment is not None and off_moment <= on_moment:
        # Off time is earlier than on time: it means the next day (over midnight).
        off_moment = resolve_moment(hass, off, day + timedelta(days=1))
    return on_moment, off_moment


def periods_for_day(
    hass: HomeAssistant, timer: dict[str, Any], day: date
) -> list[tuple[datetime | None, datetime | None]]:
    """Return the (on, off) moments of every time slot that starts on ``day``.

    Either moment is None when the timer does not do that part
    ("only turn on" / "only turn off"). Empty when the timer does not run on
    that day.
    """
    slots = specs_for_weekday(timer, day.weekday())
    if not slots:
        return []
    action = timer.get("action", ACTION_ON_OFF)
    result = []
    for on_spec, off in slots:
        moments = _slot_moments(hass, action, on_spec, off, day)
        if moments is not None:
            result.append(moments)
    return result


def next_moment(
    hass: HomeAssistant, timer: dict[str, Any], event: str, now: datetime
) -> datetime | None:
    """Return the next moment (UTC, strictly after ``now``) for ``event``."""
    today = dt_util.as_local(now).date()
    best: datetime | None = None
    for delta in range(-_SEARCH_BACK, _SEARCH_AHEAD):
        for on_moment, off_moment in periods_for_day(hass, timer, today + timedelta(days=delta)):
            moment = on_moment if event == EVENT_ON else off_moment
            if moment is not None and moment > now and (best is None or moment < best):
                best = moment
    return best


def is_active(hass: HomeAssistant, timer: dict[str, Any], now: datetime) -> bool:
    """Return True when ``now`` lies inside one of the time slots."""
    today = dt_util.as_local(now).date()
    for delta in range(-_SEARCH_BACK, 1):
        for on_moment, off_moment in periods_for_day(hass, timer, today + timedelta(days=delta)):
            if on_moment is None or off_moment is None:
                continue
            if on_moment <= now < off_moment:
                return True
    return False


def describe_next(
    hass: HomeAssistant, timer: dict[str, Any], now: datetime
) -> dict[str, Any]:
    """Return a dict with next on/off moments (ISO strings) and active state."""
    def _iso(moment: datetime | None) -> str | None:
        return moment.isoformat() if moment else None

    action = timer.get("action", ACTION_ON_OFF)

    def _next(sub: dict[str, Any]) -> dict[str, Any]:
        sub = {**sub, "action": action}
        return {
            "next_on": _iso(next_moment(hass, sub, EVENT_ON, now)),
            "next_off": _iso(next_moment(hass, sub, EVENT_OFF, now)),
        }

    # Next moments per group of days (main times first, then each override)
    # and per time slot, so the card can show e.g. the sunset time of every
    # slot of the weekend group.
    groups = []
    for group in [timer, *(timer.get("overrides") or [])]:
        days = group.get("days")
        slots = group_periods(group)
        info = _next({"days": days, "periods": [{"on": on, "off": off} for on, off in slots]})
        info["periods"] = [
            _next({"days": days, "periods": [{"on": on, "off": off}]}) for on, off in slots
        ]
        groups.append(info)

    return {
        "next_on": _iso(next_moment(hass, timer, EVENT_ON, now)),
        "next_off": _iso(next_moment(hass, timer, EVENT_OFF, now)),
        "active": is_active(hass, timer, now),
        "groups": groups,
    }


# ---------------------------------------------------------------- validation
def _fixed_minutes(spec: dict[str, Any]) -> int | None:
    """Minutes after midnight of a fixed time, None for sunrise/sunset."""
    if spec.get("type", "time") != "time":
        return None
    moment = parse_hhmm(spec.get("time", "00:00"))
    return moment.hour * 60 + moment.minute


def slots_overlap(
    action: str, slots: list[tuple[dict[str, Any], dict[str, Any] | None]]
) -> tuple[str, str] | None:
    """Return two overlapping time slots as "HH:MM–HH:MM" texts, or None.

    Only slots with fixed times are checked: sunrise/sunset moves through the
    year. Only the last slot of the day may run past midnight.
    """
    def _fmt(minutes: int) -> str:
        minutes %= 24 * 60
        return f"{minutes // 60:02d}:{minutes % 60:02d}"

    ranges: list[tuple[int, int]] = []
    for on_spec, off in slots:
        off = off or {"mode": OFF_MODE_NONE}
        if action == ACTION_OFF:
            point = _fixed_minutes(off)
            if point is not None:
                ranges.append((point, point))
            continue
        start = _fixed_minutes(on_spec)
        if start is None:
            continue
        mode = off.get("mode", OFF_MODE_NONE)
        if action == ACTION_ON or mode == OFF_MODE_NONE:
            ranges.append((start, start))
        elif mode == OFF_MODE_DURATION:
            ranges.append((start, start + max(1, int(off.get("duration", 1)))))
        else:
            end = _fixed_minutes(off)
            if end is None:
                continue
            ranges.append((start, end if end > start else end + 24 * 60))

    ranges.sort()
    texts = [f"{_fmt(a)}–{_fmt(b)}" if a != b else _fmt(a) for a, b in ranges]
    for index in range(len(ranges) - 1):
        (start, end), (next_start, _next_end) = ranges[index], ranges[index + 1]
        if next_start == start or next_start < end:
            return texts[index], texts[index + 1]
    if len(ranges) > 1:
        # The last slot may run past midnight, but not into the first one.
        (first_start, _), (last_start, last_end) = ranges[0], ranges[-1]
        if last_end > 24 * 60 and last_end - 24 * 60 > first_start:
            return texts[-1], texts[0]
    return None
