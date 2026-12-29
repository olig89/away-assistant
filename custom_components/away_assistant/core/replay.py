"""Lived-in lights: put each entity in the state it had N days ago.

The HA layer loads history into ``Change`` timelines; this module works out what each entity should be now
and which changes that needs. It only ever compares wanted with actual, so a missed minute or a restart just
catches up on the next pass.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timedelta
import random

ON = "on"
OFF = "off"
UNAVAILABLE = ("unavailable", "unknown")

# Differences smaller than these are left alone, so a light that drifts a little isn't nudged every minute.
BRIGHTNESS_TOLERANCE = 26  # of 255, about 10 %
COLOR_TEMP_TOLERANCE_K = 200
HUE_TOLERANCE = 10  # degrees
SATURATION_TOLERANCE = 10  # percent


@dataclass(frozen=True)
class Change:
    """One recorded state: when it began, on/off, and the light attributes worth replaying."""

    at: datetime
    state: str
    brightness: int | None = None
    color_temp_kelvin: int | None = None
    hs: tuple[float, float] | None = None


@dataclass(frozen=True)
class Actual:
    """An entity's state now."""

    state: str
    brightness: int | None = None
    color_temp_kelvin: int | None = None
    hs: tuple[float, float] | None = None
    has_color_temp: bool = True  # a colour-only light never reports a colour temperature back


@dataclass(frozen=True)
class Action:
    """One service call the replay needs."""

    entity_id: str
    turn_on: bool
    brightness: int | None = None
    color_temp_kelvin: int | None = None
    hs: tuple[float, float] | None = None

    def describe(self) -> str:
        if not self.turn_on:
            return f"{self.entity_id} off"
        extra = []
        if self.brightness is not None:
            extra.append(f"{round(self.brightness / 2.55)} %")
        if self.color_temp_kelvin is not None:
            extra.append(f"{self.color_temp_kelvin} K")
        if self.hs is not None:
            extra.append(f"hue {self.hs[0]:.0f}, {self.hs[1]:.0f} %")
        return f"{self.entity_id} on" + (f" ({', '.join(extra)})" if extra else "")


UNAVAILABLE_OFF_S = 300  # unavailable for longer than this: switched off at the wall


def clean(timeline: list[Change], end: datetime | None = None) -> list[Change]:
    """Sorted, without ``unavailable``/``unknown`` blips (restarts, radio dropouts): the state before a blip
    carries on through it, so the replay doesn't flick lights at the moments the house was rebooting. A longer
    one is a lamp switched off at the wall. ``end`` is where the timeline stops."""
    ordered = sorted(timeline, key=lambda c: c.at)
    known: list[Change] = []
    for i, change in enumerate(ordered):
        if change.state not in UNAVAILABLE:
            known.append(change)
            continue
        back = next((c.at for c in ordered[i + 1 :] if c.state not in UNAVAILABLE), end)
        if back and (back - change.at).total_seconds() > UNAVAILABLE_OFF_S:
            known.append(Change(change.at, OFF))
    return known


def state_at(timeline: list[Change], when: datetime) -> Change | None:
    """The change in force at ``when`` (the last one at or before it). ``timeline`` must be sorted."""
    index = bisect_right([c.at for c in timeline], when)
    return timeline[index - 1] if index else None


def normalise(state: str, unavailable_as_off: bool = True) -> str | None:
    """Reduce a recorded state to on/off. ``None`` means "don't know, leave it alone"."""
    if state == ON:
        return ON
    if state == OFF:
        return OFF
    if state in UNAVAILABLE:
        return OFF if unavailable_as_off else None
    return None


def hs_differs(want: tuple[float, float], now: tuple[float, float] | None) -> bool:
    if now is None:
        return True
    hue = abs(want[0] - now[0]) % 360
    # Hue means little on a colour that is nearly white.
    hue_off = min(hue, 360 - hue) > HUE_TOLERANCE and max(want[1], now[1]) > SATURATION_TOLERANCE
    return hue_off or abs(want[1] - now[1]) > SATURATION_TOLERANCE


def plan_actions(
    wanted: dict[str, Change | None],
    actual: dict[str, Actual],
    *,
    unavailable_as_off: bool = True,
) -> list[Action]:
    """The service calls that bring ``actual`` to ``wanted``.

    Entities with no history at the replayed moment, or whose actual state is unavailable (can't be switched),
    are left alone. Light attributes are only sent when the recorded state had them.
    """
    actions: list[Action] = []
    for entity_id in sorted(wanted):
        change = wanted[entity_id]
        now = actual.get(entity_id)
        if change is None or now is None or now.state in UNAVAILABLE:
            continue
        want = normalise(change.state, unavailable_as_off)
        if want is None:
            continue
        if want == OFF:
            if now.state == ON:
                actions.append(Action(entity_id, turn_on=False))
            continue
        if now.state != ON:
            actions.append(Action(entity_id, True, change.brightness, change.color_temp_kelvin, change.hs))
            continue
        bright = change.brightness
        temp = change.color_temp_kelvin
        bright_off = bright is not None and (
            now.brightness is None or abs(now.brightness - bright) > BRIGHTNESS_TOLERANCE
        )
        temp_off = (
            temp is not None
            and now.has_color_temp
            and (now.color_temp_kelvin is None or abs(now.color_temp_kelvin - temp) > COLOR_TEMP_TOLERANCE_K)
        )
        hs_off = change.hs is not None and hs_differs(change.hs, now.hs)
        if bright_off or temp_off or hs_off:
            actions.append(
                Action(
                    entity_id,
                    True,
                    bright if bright_off else None,
                    temp if temp_off else None,
                    change.hs if hs_off else None,
                )
            )
    return actions


SHIFT_CHANGES_AT_HOUR = 4  # the daily shift switches in the quiet of the night, not at midnight


def replay_moment(now_local: datetime, days: int, shift_minutes: int) -> datetime:
    """The moment being replayed: the same wall-clock time ``days`` ago, moved by the day's shift.

    ``now_local`` must carry the house's time zone. Python subtracts days on the wall clock for zone-aware
    datetimes, so across a DST change 18:00 still replays 18:00, not 17:00.
    """
    tz = now_local.tzinfo
    wall = now_local.replace(tzinfo=None) - timedelta(days=days) + timedelta(minutes=shift_minutes)
    return wall.replace(tzinfo=tz)


def shift_day_key(now_local: datetime) -> str:
    """Which day's shift applies: days run from 04:00 to 04:00."""
    return (now_local - timedelta(hours=SHIFT_CHANGES_AT_HOUR)).date().isoformat()


def day_shift(day_key: str, max_minutes: int, seed: str = "") -> int:
    """A shift in minutes for one day, the same all day (and across restarts) but different each day.

    Deterministic from the day and a per-install seed, so a restart at 20:00 doesn't jump the replay.
    """
    if max_minutes <= 0:
        return 0
    rng = random.Random(f"{seed}:{day_key}")
    return rng.randint(-max_minutes, max_minutes)
