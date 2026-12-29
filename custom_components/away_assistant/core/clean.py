"""The clean before the return: what a minute's reading of the robot vacuum means."""

from __future__ import annotations

STARTING = "starting"
CLEANING = "cleaning"

START_WITHIN_MIN = 10
DONE_AFTER_MIN = 5  # not cleaning for this long: finished, not just a pause between jobs
GIVE_UP_MIN = 6 * 60

STARTED = "started"
NOT_STARTED = "not_started"
FINISHED = "finished"
FAILED = "failed"
OVERRUN = "overrun"


def outcome(phase: str, minutes: float, cleaning: bool, error: bool, stopped_minutes: float | None) -> str | None:
    """What happened, or ``None`` to keep waiting.

    ``minutes`` counts from the start of the phase; ``stopped_minutes`` is how long it hasn't been cleaning.
    """
    if phase == STARTING:
        if cleaning:
            return STARTED
        if error:
            return FAILED
        return NOT_STARTED if minutes >= START_WITHIN_MIN else None
    if error:
        return FAILED
    if not cleaning and stopped_minutes is not None and stopped_minutes >= DONE_AFTER_MIN:
        return FINISHED
    return OVERRUN if minutes >= GIVE_UP_MIN else None


def message(result: str, state: str | None) -> tuple[str, str, bool]:
    """Title, message and urgency. ``state`` is the robot's own, if one is chosen."""
    says = f" (the robot says: {state})" if state else ""
    return {
        STARTED: ("Clean started", "The robot is cleaning before you're back.", False),
        NOT_STARTED: (
            "The clean didn't start",
            f"The clean before your return was asked for, but it hasn't started after {START_WITHIN_MIN} min"
            f"{says}.",
            True,
        ),
        FINISHED: ("Clean finished", f"The clean before your return is done{says}.", False),
        FAILED: ("The robot needs help", "It stopped with an error during the clean before your return.", True),
        OVERRUN: (
            "The clean is still going",
            f"It has been cleaning for {GIVE_UP_MIN // 60} h and hasn't finished{says}.",
            True,
        ),
    }[result]
