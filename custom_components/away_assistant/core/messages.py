"""Message texts. Kept here so the wording is tested and the same everywhere."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

TICK = "✓"
CROSS = "✗"


def when(dt: datetime | None) -> str:
    return dt.strftime("%a %d %b %H:%M") if dt else "not set"


def temp(value: float | None) -> str:
    return "?" if value is None else f"{value:.1f}"


def arrival(expected: float, below: float, *, usual: bool, hours: int | None = None) -> str:
    """How warm it will be. ``below``: under the usual temperature (``usual``) or the setpoints. ``hours``: a warm-up
    that would get close to it."""
    than = "usual" if usual else "the thermostats are set to"
    text = f"Expect about {temp(expected)} °C on average when you're back, "
    text += f"about {below:.1f} °C below {than}." if below >= 0.25 else f"about what {'is usual' if usual else than}."
    return text + (f" A warm-up of about {hours} h would bring it close." if hours else "")


@dataclass(frozen=True)
class Step:
    """One line of a ✓/✗ report."""

    ok: bool
    text: str

    def line(self) -> str:
        return f"{TICK if self.ok else CROSS} {self.text}"


def report(steps: list[Step], tail: list[str] | None = None) -> str:
    return "\n".join([s.line() for s in steps] + (tail or []))


def all_ok(steps: list[Step]) -> bool:
    return all(s.ok for s in steps)


@dataclass(frozen=True)
class Daily:
    """Inputs for the daily report."""

    coldest: float | None
    warmest: float | None
    outdoor: float | None
    faults: list[str]
    extras: list[str]
    motion_alerts: int
    mode: str
    warm_up_start: datetime | None
    return_at: datetime | None
    arrival: str | None = None


def daily_title(d: Daily) -> str:
    problems = list(d.faults)
    if d.motion_alerts:
        problems.append(f"{d.motion_alerts} motion alert{'s' if d.motion_alerts != 1 else ''}")
    return "House is fine" if not problems else "House report: " + ", ".join(problems)


def daily_message(d: Daily) -> str:
    now = []
    if d.coldest is not None:
        now.append(f"Rooms {temp(d.coldest)}–{temp(d.warmest)} °C")
    if d.outdoor is not None:
        now.append(f"outside {temp(d.outdoor)} °C")
    line = " · ".join(now)
    lines = [line[0].upper() + line[1:]] if line else []
    lines += d.extras
    lines.append(f"Motion alerts since the last report: {d.motion_alerts}")
    if d.mode == "away":
        lines.append(f"Warm-up starts {when(d.warm_up_start)}; back {when(d.return_at)}")
    else:
        lines.append(f"Warming up now; back {when(d.return_at)}")
    if d.arrival:
        lines.append(d.arrival)
    return "\n".join(lines)


def not_reporting(names: list[str], minutes: int) -> tuple[str, str]:
    """Title and message for devices that stopped reporting together."""
    if len(names) == 1:
        return f"{names[0]} stopped reporting", f"Unavailable for {minutes} min, so it can't raise an alert."
    lines = [f"- {name}" for name in names[:10]]
    if len(names) > 10:
        lines.append(f"- and {len(names) - 10} more")
    return (
        f"{len(names)} devices stopped reporting",
        f"Unavailable for {minutes} min, so they can't raise an alert:\n" + "\n".join(lines),
    )


def on_track(
    behind: list[tuple[str, float, float]], unknown: list[str], coldest: float | None, warmest: float | None
) -> tuple[str, str, bool]:
    """Title, message and urgency for the on-track check. ``behind`` is ``(room, now, wants)``; ``unknown`` are the
    rooms that can't be read."""
    if not behind and not unknown:
        return (
            "Warm-up on track",
            f"Every room is close to its usual temperature. Rooms {temp(coldest)}–{temp(warmest)} °C.",
            False,
        )
    parts = []
    if behind:
        lines = [f"- {room} {now:.1f} °C (wants {round(wants, 1):g})" for room, now, wants in behind]
        parts.append("These rooms are cooler than usual:\n" + "\n".join(lines))
    if unknown:
        parts.append("These can't be read, so they weren't checked:\n" + "\n".join(f"- {room}" for room in unknown))
    count = len(behind) or len(unknown)
    title = f"Warm-up behind in {count} room" if behind else f"Warm-up not confirmed in {count} room"
    return title + ("s" if count > 1 else ""), "\n".join(parts), True
