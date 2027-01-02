"""The usual temperature, how warm it will be on arrival, and a return that moves during the warm-up."""

from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

import pytest

from homeassistant.util import dt as dt_util

from .test_modes import select_mode, setup, target
from .test_reliability import options, settle, titles

ROOMS = {"climate.living_room": 24.5, "climate.kitchen": 25.1, "climate.bedroom": 21.0}


def learned(manager, **usual):
    """As after three days at home."""
    days = [(dt_util.now() - timedelta(days=d)).date().isoformat() for d in (2, 3, 4)]
    manager.data["usual_days"] = {
        e: {day: [usual.get(e.split(".")[1], t), 24] for day in days} for e, t in ROOMS.items()
    }


def reads(house, **temps):
    for name, value in temps.items():
        house._update(f"climate.{name}", current_temperature=value)


@contextmanager
def clock(**ahead):
    at = dt_util.now() + timedelta(**ahead)
    with patch("homeassistant.util.dt.utcnow", return_value=dt_util.as_utc(at)), patch("homeassistant.util.dt.now", return_value=at):
        yield


async def away(hass, house, *, hours=216.0, warm_up=72.0, usual=True):
    manager = (await setup(hass)).runtime_data
    if usual:
        learned(manager)
    await manager.async_set_value("warmup_hours", warm_up)
    await manager.async_set_value("return_at", (dt_util.utcnow() + timedelta(hours=hours)).isoformat())
    await select_mode(hass, "away")
    return manager


async def test_the_usual_temperature_is_learned_at_home_only(hass, house):
    manager = (await setup(hass)).runtime_data
    start = dt_util.now().replace(hour=0, minute=0, second=0, microsecond=0)
    for hour in range(72):
        manager._learn_usual(start + timedelta(hours=hour))
    assert manager.usual("climate.living_room") == 24.5
    before = manager.data["usual_days"]["climate.living_room"].copy()
    await select_mode(hass, "away")
    reads(house, living_room=17)
    await manager._tick(dt_util.now().replace(minute=0))
    await select_mode(hass, "home")
    await manager._tick(dt_util.now().replace(minute=0))  # just back: the house is still catching up
    assert manager.data["usual_days"]["climate.living_room"] == before
    manager._learn_usual(dt_util.now() + timedelta(hours=49))
    assert manager.data["usual_days"]["climate.living_room"] != before


async def test_what_was_learned_follows_a_rename_and_forgets_a_room_taken_out(hass, house):
    from .test_second_audit import rename

    manager = (await setup(hass)).runtime_data
    learned(manager)
    await rename(hass, "climate.kitchen", "climate.cook", unique="k")
    assert manager.usual("climate.cook") == 25.1 and manager.usual("climate.kitchen") is None
    manager._learn_usual(dt_util.now())
    assert "climate.cook" not in manager.data["usual_days"]  # not in the settings


async def test_a_room_at_its_setpoint_but_cooler_than_usual_is_behind(hass, house):
    manager = await away(hass, house)
    await select_mode(hass, "coming_home")
    reads(house, living_room=21.5, kitchen=24.5, bedroom=20.5)  # setpoints 22, 25 and 20
    await manager._check_on_track(manager.return_at - timedelta(hours=1))
    message = house.messages[-1]
    assert message["title"] == "Warm-up behind in 1 room"
    assert "living_room 21.5 °C (wants 24)" in message["message"] and "kitchen" not in message["message"]


async def test_the_setpoint_is_the_goal_until_the_usual_is_known(hass, house):
    manager = await away(hass, house, usual=False)
    await select_mode(hass, "coming_home")
    reads(house, living_room=21.5, kitchen=24.5, bedroom=20.5)
    await manager._check_on_track(manager.return_at - timedelta(hours=1))
    assert house.messages[-1]["title"] == "Warm-up on track"
    assert manager.arrival.usual is False


async def test_a_calculated_warm_up_aims_at_the_usual_temperature(hass, house):
    manager = await away(hass, house)
    reads(house, living_room=17, kitchen=20, bedroom=18)
    assert manager._largest_shortfall() == (17, 23)  # usual 24.5, less 0.5 for people and the tolerance of 1


async def test_a_short_warm_up_says_what_to_expect_and_what_would_do(hass, house):
    manager = await away(hass, house, warm_up=24)
    message = house.messages[-1]["message"]
    assert "Expect about" in message and "below usual" in message and "would bring it close" in message
    short = manager.arrival
    assert short.hours_needed > 24
    await manager.async_set_value("warmup_hours", float(short.hours_needed))
    await settle(hass)
    enough = manager.arrival
    assert enough.expected > short.expected and enough.hours_needed is None and enough.short <= 0.55
    state = hass.states.get("sensor.away_assistant_expected_on_arrival")
    assert float(state.state) == pytest.approx(enough.expected, abs=0.1)
    assert state.attributes["compared_with"] == "usual" and len(state.attributes["rooms"]) == 3


async def test_nothing_is_expected_at_home_or_without_a_return_time(hass, house):
    manager = (await setup(hass)).runtime_data
    assert manager.arrival is None
    await select_mode(hass, "away")
    assert manager.arrival is None and manager._arrival_line() is None
    assert hass.states.get("sensor.away_assistant_expected_on_arrival").state == "unknown"


async def test_the_measured_cooling_gives_the_temperature_at_the_start(hass, house):
    manager = await away(hass, house, hours=100, warm_up=72)
    now = dt_util.utcnow()
    manager.data["samples"] = [
        [(now - timedelta(hours=24 - h)).isoformat(), 0.0, {e: 20 - 0.05 * h for e in ROOMS}] for h in range(25)
    ]
    assert manager._when_warming_starts("climate.living_room", 18.8, 20) == pytest.approx(17.8)
    assert manager._when_warming_starts("climate.living_room", 18.8, 200) == 17


async def test_no_heat_is_told_once(hass, house):
    manager = await away(hass, house)
    reads(house, living_room=18, kitchen=18, bedroom=17)
    await select_mode(hass, "coming_home")
    with clock(hours=5):
        await manager._check_progress(dt_util.now())
    assert titles(house)[-1] == "Away Assistant: warming up"
    with clock(hours=6.5):
        await manager._check_progress(dt_util.now())
        await manager._check_progress(dt_util.now())
    assert titles(house).count("The house isn't warming up") == 1


async def test_rooms_that_rise_are_fine(hass, house):
    manager = await away(hass, house)
    reads(house, living_room=18, kitchen=18, bedroom=17)
    await select_mode(hass, "coming_home")
    reads(house, living_room=19, kitchen=19, bedroom=18)
    with clock(hours=6.5):
        await manager._check_progress(dt_util.now())
    assert "The house isn't warming up" not in titles(house)


async def test_a_slow_warm_up_is_told_when_it_gets_worse(hass, house):
    manager = await away(hass, house, hours=48)
    reads(house, living_room=18, kitchen=18, bedroom=17)
    await select_mode(hass, "coming_home")
    told = manager.data["arrival_told"]
    start = dt_util.utcnow()
    manager.data["warmup_samples"] = [
        [(start + timedelta(hours=h)).isoformat(), 0.0, {"climate.living_room": 18 + h * 0.05, "climate.kitchen": 18 + h * 0.05, "climate.bedroom": 17 + h * 0.05}]
        for h in range(13)
    ]
    reads(house, living_room=18.6, kitchen=18.6, bedroom=17.6)
    with clock(hours=12.5):
        await manager._check_progress(dt_util.now())
        assert titles(house)[-1] == "The warm-up is slower than expected"
        assert manager.data["arrival_told"] > told + 0.5
        sent = len(house.messages)
        await manager._check_progress(dt_util.now())
    assert len(house.messages) == sent


async def moved(hass, manager, **by):
    await manager.async_set_value("return_at", (manager.return_at + timedelta(**by)).isoformat())
    await manager._check_return_moved(dt_util.now())
    assert "return_moved" in manager.data  # not before it has settled
    with clock(minutes=3):
        await manager._check_return_moved(dt_util.now())
        await settle(hass)


async def test_back_much_later_turns_the_heating_down_again(hass, house):
    manager = await away(hass, house, hours=72)
    await select_mode(hass, "coming_home")
    assert target(hass, "climate.living_room") == 22
    await moved(hass, manager, days=5)
    assert manager.mode == "away"
    assert target(hass, "climate.living_room") == 17
    assert manager.saved["setpoints"]["climate.living_room"] == 22
    assert "Away Assistant: you're back later" in titles(house)
    assert manager.plan.start - dt_util.utcnow() > timedelta(days=4)
    await select_mode(hass, "home")
    assert target(hass, "climate.living_room") == 22


async def test_back_a_little_later_stays_warm_and_says_so(hass, house):
    manager = await away(hass, house, hours=72)
    await select_mode(hass, "coming_home")
    await moved(hass, manager, days=1)
    assert manager.mode == "coming_home" and target(hass, "climate.living_room") == 22
    assert "The heating stays on" in house.messages[-1]["message"]


async def test_back_sooner_says_what_to_expect(hass, house):
    manager = await away(hass, house, hours=72)
    reads(house, living_room=18, kitchen=18, bedroom=17)
    await select_mode(hass, "coming_home")
    await moved(hass, manager, hours=-48)
    assert manager.mode == "coming_home"
    message = house.messages[-1]
    assert message["title"] == "Away Assistant: return time changed"
    assert "stays on" not in message["message"] and "Expect about" in message["message"]


async def test_a_return_put_back_as_it_was_changes_nothing(hass, house):
    manager = await away(hass, house, hours=72)
    await select_mode(hass, "coming_home")
    sent, was = len(house.messages), manager.return_at
    await manager.async_set_value("return_at", (was + timedelta(days=9)).isoformat())
    await manager.async_set_value("return_at", was.isoformat())
    with clock(minutes=3):
        await manager._check_return_moved(dt_util.now())
        await settle(hass)
    assert manager.mode == "coming_home" and len(house.messages) == sent


async def test_someone_who_is_home_already_keeps_the_heating_on(hass, house):
    manager = await away(hass, house, hours=72)
    await select_mode(hass, "coming_home")
    with patch.object(type(manager), "anyone_home", return_value=True):
        await moved(hass, manager, days=9)
    assert manager.mode == "coming_home"


async def test_the_kind_of_heating_has_words_for_every_choice(hass, house):
    import json
    from pathlib import Path

    import custom_components.away_assistant as component
    from custom_components.away_assistant.core import comfort

    words = json.loads((Path(component.__file__).parent / "strings.json").read_text())
    assert set(words["selector"]["heating_kind"]["options"]) == set(comfort.KINDS)
    await away(hass, house)
    with_air = options(heating={"heating_kind": "air"})
    assert with_air["heating"]["heating_kind"] == "air"
