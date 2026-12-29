"""One recorded lived-in day, replayed on every day away.

A day is stored as rows per entity, ``[seconds since midnight, state, brightness, colour]``, where colour is a
kelvin value, ``[hue, saturation]`` or ``None``. Times are wall-clock times without a time zone: 18:00 on the
recorded day is replayed at 18:00, whatever the clocks did in between.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from .replay import OFF, ON, UNAVAILABLE, Change

DAY_S = 24 * 3600
MERGE_GAP_S = 120  # an off gap shorter than this is a motion light flicking off and on
MIN_ON_S = 60  # an on spell shorter than this is a light tapped on and straight off
UNAVAILABLE_OFF_S = 300  # unavailable for longer than this: switched off at the wall


def row(seconds: float, state: str, brightness: int | None, colour: Any) -> list[Any]:
    return [round(min(max(seconds, 0.0), DAY_S), 1), state, brightness, colour or None]


def to_changes(rows: list[list[Any]], midnight: datetime) -> list[Change]:
    out = []
    for seconds, state, brightness, colour in rows:
        kelvin = int(colour) if isinstance(colour, (int, float)) and colour else None
        hs = (float(colour[0]), float(colour[1])) if isinstance(colour, (list, tuple)) and len(colour) == 2 else None
        # Brightness 0 while on is a fade starting, not a level to replay.
        out.append(Change(midnight + timedelta(seconds=seconds), state, brightness or None, kelvin, hs))
    return sorted(out, key=lambda c: c.at)


def tidy(changes: list[Change], end: datetime) -> list[Change]:
    """The day without radio blips, flicking motion lights and lights tapped on and straight off."""
    known: list[Change] = []
    for i, change in enumerate(changes):
        if change.state not in UNAVAILABLE:
            known.append(change)
            continue
        back = next((c.at for c in changes[i + 1 :] if c.state not in UNAVAILABLE), end)
        if (back - change.at).total_seconds() > UNAVAILABLE_OFF_S:
            known.append(Change(change.at, OFF))

    merged: list[Change] = []
    for i, change in enumerate(known):
        if change.state != ON and merged and merged[-1].state == ON:
            back = next((c.at for c in known[i + 1 :] if c.state == ON), None)
            if back is not None and (back - change.at).total_seconds() < MERGE_GAP_S:
                continue
        merged.append(change)

    out: list[Change] = []
    i = 0
    while i < len(merged):
        if merged[i].state != ON:
            out.append(merged[i])
            i += 1
            continue
        stop = i
        while stop < len(merged) and merged[stop].state == ON:
            stop += 1
        until = merged[stop].at if stop < len(merged) else end
        if (until - merged[i].at).total_seconds() >= MIN_ON_S:
            out.extend(merged[i:stop])
        elif not out:
            out.append(Change(merged[i].at, OFF))
        i = stop
    return out


def timelines(day: dict[str, Any]) -> dict[str, list[Change]]:
    midnight = datetime.fromisoformat(day["day"])
    end = midnight + timedelta(days=1)
    return {entity_id: tidy(to_changes(rows, midnight), end) for entity_id, rows in day["lights"].items()}


def moment(day: str, now_local: datetime, shift_minutes: int) -> datetime:
    """The moment of the recorded day to show now. The day wraps round: a shift past midnight reads the other
    end of the same day."""
    midnight = datetime.fromisoformat(day)
    wall = now_local.replace(tzinfo=None)
    seconds = (wall - wall.replace(hour=0, minute=0, second=0, microsecond=0)).total_seconds()
    return midnight + timedelta(seconds=(seconds + shift_minutes * 60) % DAY_S)


def _numbers(values: Any) -> bool:
    return all(isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 100_000 for v in values)


def _check_level(entity_id: str, brightness: Any, colour: Any) -> None:
    if brightness is not None and not (_numbers([brightness]) and brightness <= 255):
        raise ValueError(f"{entity_id}: brightness must be a number from 0 to 255")
    if colour is None or isinstance(colour, (int, float)) and _numbers([colour]):
        return
    if not (isinstance(colour, (list, tuple)) and len(colour) == 2 and _numbers(colour) and colour[0] <= 360 and colour[1] <= 100):
        raise ValueError(f"{entity_id}: colour must be a kelvin value, or hue and saturation")


def parse_import(day: str, lights: dict[str, Any], to_local: Any) -> dict[str, Any]:
    """Rows exported elsewhere, ``[ISO time, state, brightness, colour]``, as a stored day.

    ``to_local`` turns an aware datetime into the house's local time. Raises ``ValueError`` on anything that
    isn't a usable day.
    """
    midnight = datetime.fromisoformat(day)
    if midnight != midnight.replace(hour=0, minute=0, second=0, microsecond=0) or midnight.tzinfo:
        raise ValueError("day must be a date")
    out: dict[str, list[list[Any]]] = {}
    for entity_id, rows in lights.items():
        parsed = []
        for item in rows:
            if not isinstance(item, (list, tuple)) or len(item) != 4:
                raise ValueError(f"{entity_id}: each row needs time, state, brightness and colour")
            _check_level(entity_id, item[2], item[3])
            at = datetime.fromisoformat(str(item[0]))
            if at.tzinfo:
                at = to_local(at).replace(tzinfo=None)
            seconds = (at - midnight).total_seconds()
            if seconds >= DAY_S:
                raise ValueError(f"{entity_id}: {item[0]} is after the day")
            parsed.append(row(seconds, str(item[1]), item[2], item[3]))
        if parsed:
            out[entity_id] = parsed
    if not out:
        raise ValueError("no lights in the day")
    return {"day": midnight.date().isoformat(), "lights": out}
