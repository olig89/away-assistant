"""Loading replay timelines through Home Assistant's history API."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from homeassistant.components.recorder import get_instance, history
from homeassistant.core import HomeAssistant, State
from homeassistant.util import dt as dt_util

from .core.replay import Change, clean

COLOUR_MODES = ("hs", "xy", "rgb", "rgbw", "rgbww")


def light_level(attrs: Mapping[str, Any]) -> tuple[int | None, int | None, tuple[float, float] | None]:
    """Brightness, and the colour as kelvin or as hue and saturation (whichever the light was using)."""
    brightness = attrs.get("brightness")
    temp = attrs.get("color_temp_kelvin")
    hs = attrs.get("hs_color")
    kelvin = int(temp) if isinstance(temp, (int, float)) else None
    colour = None
    if kelvin is None and attrs.get("color_mode") in COLOUR_MODES and isinstance(hs, (list, tuple)) and len(hs) == 2:
        colour = (float(hs[0]), float(hs[1]))
    return int(brightness) if isinstance(brightness, (int, float)) else None, kelvin, colour


def _change(state: State) -> Change:
    brightness, kelvin, colour = light_level(state.attributes)
    return Change(
        at=state.last_changed if state.last_updated is None else state.last_updated,
        state=state.state,
        brightness=brightness,
        color_temp_kelvin=kelvin,
        hs=colour,
    )


async def async_load_timelines(
    hass: HomeAssistant, entity_ids: list[str], start: datetime, end: datetime
) -> dict[str, list[Change]]:
    """Each entity's state at ``start`` plus every change (attribute changes too) until ``end``.

    Runs in the recorder's executor, never on the event loop. An entity missing from the result has no
    history in the window: the replay leaves it alone.
    """
    start_utc = dt_util.as_utc(start)
    end_utc = dt_util.as_utc(end)
    result = await get_instance(hass).async_add_executor_job(
        lambda: history.get_significant_states(
            hass,
            start_utc,
            end_utc,
            entity_ids,
            None,  # filters
            True,  # include_start_time_state
            False,  # significant_changes_only: brightness-only changes matter
            False,  # minimal_response
            False,  # no_attributes
        )
    )
    timelines: dict[str, list[Change]] = {}
    for entity_id, states in result.items():
        timelines[entity_id] = clean([_change(s) for s in states if isinstance(s, State)], end_utc)
    return timelines


def recorder_keep_days(hass: HomeAssistant) -> int | None:
    """How many days the recorder keeps, if it's running."""
    try:
        return int(get_instance(hass).keep_days)
    except Exception:  # noqa: BLE001 - recorder not loaded
        return None
