"""How warm the house usually is, and how warm it will be on arrival.

A room often sits well above its setpoint in normal life (sun, people, a floor that keeps giving), and some never
quite reach it. So the goal of a warm-up is the room's *usual* temperature, learned at home, not the setpoint.

A house warms up in two parts: the air and furnishings soon, the floors and walls slowly. The part of the gap to
the goal that is still left after ``h`` hours is::

    left(h) = (1 - w) * exp(-h / fast) + w * exp(-h / slow)

with starting shapes per kind of heating. ``w`` is smaller after a short trip, when the walls have hardly cooled.
During a warm-up one number, ``stretch``, is fitted: how slow this house is compared with that shape.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from statistics import median

USUAL_DAYS = 14  # the days at home that count
USUAL_MIN_DAYS = 3
USUAL_MIN_READINGS = 6  # in a day, for it to count
# An empty house settles a little below a lived-in one: no people, no cooking. No earlier start changes that.
EMPTY_HOUSE_K = 0.5
# A heatwave or a stove mustn't become the goal, nor a week with the heating off.
ABOVE_SETPOINT_K = 4.0
BELOW_SETPOINT_K = 2.0
GOOD_ENOUGH_K = 0.5  # the house this close to the goal counts as warm
LONGEST_H = 168

FLOOR = "floor"
RADIATORS = "radiators"
AIR = "air"
KINDS = (FLOOR, RADIATORS, AIR)
# hours for the fast part, hours for the slow part, size of the slow part after a long trip
SHAPES: dict[str, tuple[float, float, float]] = {FLOOR: (10.0, 55.0, 0.45), RADIATORS: (2.5, 30.0, 0.30), AIR: (1.5, 15.0, 0.25)}
SLOW_PART_DAYS = 3.0  # how soon the walls and floors have cooled along
STRETCH = [math.exp(i / 20) for i in range(-24, 25)]  # 0.3 to 3.3
STRETCH_SPREAD = 0.6  # how far a house may be from the starting shape (in logarithms)
READING_K = 0.15
MIN_FIT_GAP_K = 1.0


@dataclass(frozen=True)
class Room:
    """One room of a forecast: what it reads now and its goal."""

    now: float
    goal: float


def add_reading(days: dict[str, list[float]], day: str, value: float) -> None:
    """Add to that day's ``[mean, count]``, and keep the last ``USUAL_DAYS`` days."""
    mean, count = days.get(day, [0.0, 0])
    days[day] = [round((mean * count + value) / (count + 1), 3), count + 1]
    for old in sorted(days)[:-USUAL_DAYS]:
        del days[old]


def usual(days: dict[str, list[float]]) -> float | None:
    """The median of the daily means. ``None`` until there are enough days."""
    means = [mean for mean, count in days.values() if count >= USUAL_MIN_READINGS]
    return round(median(means), 2) if len(means) >= USUAL_MIN_DAYS else None


def goal(setpoint: float, usually: float | None) -> float:
    """What a room should reach before anyone is home: its usual temperature, less what people add."""
    if usually is None:
        return setpoint
    return min(max(usually - EMPTY_HOUSE_K, setpoint - BELOW_SETPOINT_K), setpoint + ABOVE_SETPOINT_K)


def left(kind: str, hours: float, days_away: float, stretch: float = 1.0) -> float:
    """The part of the gap to the goal that is left after ``hours`` of warming up."""
    fast, slow, share = SHAPES.get(kind, SHAPES[FLOOR])
    share *= 1 - math.exp(-max(0.0, days_away) / SLOW_PART_DAYS)
    h = max(0.0, hours) / stretch
    return (1 - share) * math.exp(-h / fast) + share * math.exp(-h / slow)


def fit_stretch(readings: list[tuple[float, float]], kind: str, days_away: float) -> float:
    """``stretch`` from this warm-up's ``(hours since the start, mean gap to the goal)``. 1.0 while there is too
    little to go by; a few hours move it only a little."""
    ordered = sorted(readings)
    if len(ordered) < 4 or (first := ordered[0][1]) < MIN_FIT_GAP_K:
        return 1.0
    weight = min(len(ordered) / 12, 4.0) / READING_K**2

    def cost(stretch: float) -> float:
        errors = [(gap - first * left(kind, hours, days_away, stretch)) ** 2 for hours, gap in ordered]
        return weight * sum(errors) / len(errors) + (math.log(stretch) / STRETCH_SPREAD) ** 2

    return min(STRETCH, key=cost)


def at_start(now: float, per_hour: float, hours: float, floor: float) -> float:
    """A room's temperature when the warm-up starts: it goes on cooling as it did, and is held at ``floor``."""
    return max(now + min(0.0, per_hour) * max(0.0, hours), min(now, floor))


def arrival(room: Room, kind: str, days_away: float, *, since: float, until: float, stretch: float = 1.0) -> float:
    """A room's temperature ``until`` hours after the start, from what it reads ``since`` hours after it."""
    gap = room.goal - room.now
    if gap <= 0:
        return room.now
    part = left(kind, until, days_away, stretch) / left(kind, since, days_away, stretch)
    return room.goal - gap * min(1.0, part)


def hours_for(gap: float, kind: str, days_away: float, stretch: float = 1.0) -> int | None:
    """Hours of warming up until the gap to the goal is good enough. ``None`` if a week isn't."""
    return next((h for h in range(LONGEST_H + 1) if gap * left(kind, h, days_away, stretch) <= GOOD_ENOUGH_K), None)
