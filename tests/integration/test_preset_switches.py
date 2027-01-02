"""Switches that are off while away and go back with the presets: a ventilation unit's own heater."""

from datetime import timedelta

import pytest

from homeassistant.util import dt as dt_util

from .test_modes import select_mode, setup
from .test_return import away, options, vent, ventilation  # noqa: F401 - a fixture
from .test_reliability import settle
from .test_second_audit import at_quarter, later
from .test_safety import away_for_a_week

HEATER = "switch.heater"
WITH_HEATER = options(
    while_away={
        "away_preset_temperature": 18,
        "numbers": ["input_number.heater_offset"],
        "number_value": 10,
        "switches_off_with_presets": [HEATER],
    }
)


@pytest.fixture
def heater(hass, ventilation):  # noqa: F811
    hass.states.async_set(HEATER, "on", {"friendly_name": "Ventilation heater"})
    return ventilation


def state(hass, entity_id=HEATER):
    return hass.states.get(entity_id).state


async def test_it_goes_off_and_comes_back_with_the_presets_not_on_arrival(hass, heater):
    manager = await away(hass, WITH_HEATER)
    assert state(hass) == "off"
    assert "✓ Ventilation heater off" in heater.messages[-1]["message"].replace("\n", " ")
    await manager.async_set_value("preset_hours", 8.0)
    due = manager.return_at - timedelta(hours=8)

    await select_mode(hass, "coming_home")
    assert state(hass) == "off"
    message = heater.messages[-1]["message"]
    assert "Ventilation heater off until" in message and "Not put back" not in message
    await manager._check_presets(dt_util.as_local(due - timedelta(minutes=1)))
    assert state(hass) == "off"
    await manager._check_presets(dt_util.as_local(due + timedelta(minutes=1)))
    assert state(hass) == "on"
    assert vent(hass) == ("manual", 21, 5)
    assert state(hass, "switch.night_mode") == "off"  # the other list still waits for Home
    assert manager.saved["preset_switches"] == {}


async def test_it_comes_back_with_the_warm_up_by_default(hass, heater):
    await away(hass, WITH_HEATER)
    await select_mode(hass, "coming_home")
    assert state(hass) == "on"


async def test_home_early_puts_it_back_at_once(hass, heater):
    manager = await away(hass, WITH_HEATER)
    await manager.async_set_value("preset_hours", 4.0)
    await select_mode(hass, "coming_home")
    await select_mode(hass, "home")
    assert state(hass) == "on"
    assert not any(manager.saved.values())


async def test_it_works_without_any_preset_device(hass, heater):
    manager = await away(hass, options(while_away={"preset_climates": [], "switches_off_with_presets": [HEATER]}))
    await manager.async_set_value("preset_hours", 4.0)
    await select_mode(hass, "coming_home")
    assert state(hass) == "off"
    await manager._check_presets(dt_util.as_local(manager.return_at - timedelta(hours=3)))
    assert state(hass) == "on"


async def test_one_that_was_off_at_home_stays_off(hass, heater):
    hass.states.async_set(HEATER, "off", {"friendly_name": "Ventilation heater"})
    manager = await away(hass, WITH_HEATER)
    assert manager.saved["preset_switches"] == {HEATER: "off"}
    await select_mode(hass, "coming_home")
    await select_mode(hass, "home")
    assert state(hass) == "off"
    assert not [c for c in heater.called("switch.turn_on") if HEATER in str(c)]


@pytest.mark.parametrize("mode", ["away", "coming_home"])
async def test_it_is_held_off_until_then_without_repeating_the_command(hass, heater, mode):
    manager = await away(hass, WITH_HEATER)
    await manager.async_set_value("preset_hours", 4.0)
    if mode == "coming_home":
        await select_mode(hass, mode)
    sent = len(heater.called("switch.turn_off"))
    await manager._tick_devices(at_quarter(), True)
    assert len(heater.called("switch.turn_off")) == sent  # some devices wear out their memory with every write
    heater._update(HEATER, "on")
    await manager._tick_devices(at_quarter(), True)
    assert state(hass) == "off"
    assert manager.saved["preset_switches"] == {HEATER: "on"}


async def test_away_again_while_it_waits_keeps_the_home_state(hass, heater):
    manager = await away(hass, WITH_HEATER)
    await manager.async_set_value("preset_hours", 4.0)
    await select_mode(hass, "coming_home")
    await select_mode(hass, "away")
    assert manager.saved["preset_switches"] == {HEATER: "on"}


async def test_one_that_does_not_answer_is_named_kept_and_tried_again(hass, heater):
    manager = await away(hass, WITH_HEATER)

    async def lost(call):
        pass

    hass.services.async_register("switch", "turn_on", lost)
    await select_mode(hass, "coming_home")
    assert "Not put back yet: Ventilation heater" in heater.messages[-1]["message"]
    assert manager.saved["preset_switches"] == {HEATER: "on"}
    hass.services.async_register("switch", "turn_on", heater.switch)
    await manager._tick_devices(at_quarter(), True)
    assert state(hass) == "on"
    assert manager.saved["preset_switches"] == {}


async def test_unavailable_when_due_it_is_put_back_once_it_reports(hass, heater):
    manager = await away(hass, WITH_HEATER)
    hass.states.async_set(HEATER, "unavailable")
    await select_mode(hass, "coming_home")
    assert manager.saved["preset_switches"] == {HEATER: "on"}
    hass.states.async_set(HEATER, "off")
    await manager._tick_devices(at_quarter(), True)
    assert state(hass) == "on"


async def test_what_is_saved_survives_a_restart(hass, heater):
    manager = await away(hass, WITH_HEATER)
    entry = manager.entry
    await hass.config_entries.async_reload(entry.entry_id)
    await settle(hass)
    assert entry.runtime_data.saved["preset_switches"] == {HEATER: "on"}
    await select_mode(hass, "coming_home")
    assert state(hass) == "on"


async def test_one_chosen_during_the_trip_is_saved_and_turned_off(hass, heater):
    manager = await away(hass, options())
    entry = manager.entry
    assert state(hass) == "on"
    hass.config_entries.async_update_entry(entry, options=WITH_HEATER)
    await settle(hass)
    manager = entry.runtime_data
    with later(3):
        await manager._tick_devices(at_quarter(), True)
    assert state(hass) == "off"
    assert manager.saved["preset_switches"] == {HEATER: "on"}


async def test_one_chosen_during_the_trip_and_off_already_is_not_guessed(hass, heater):
    manager = await away(hass, options())
    entry = manager.entry
    heater._update(HEATER, "off")
    hass.config_entries.async_update_entry(entry, options=WITH_HEATER)
    await settle(hass)
    manager = entry.runtime_data
    with later(3):
        await manager._tick_devices(at_quarter(), True)
    assert HEATER not in manager.saved["preset_switches"]
    assert manager._home_unknown() == [HEATER]
    assert "Ventilation heater" in heater.messages[-1]["message"]
    heater._update(HEATER, "on")  # what the message asks for
    assert manager._home_unknown() == []
    with later(6):
        await manager._tick_devices(at_quarter(), True)
    assert manager.saved["preset_switches"] == {HEATER: "on"}
    assert state(hass) == "off"


@pytest.mark.parametrize("to", ["with_presets", "on_home"])
async def test_one_moved_between_the_lists_keeps_its_home_state(hass, heater, to):
    lists = [{"switches_off": [HEATER]}, {"switches_off": [], "switches_off_with_presets": [HEATER]}]
    before, after = lists if to == "with_presets" else lists[::-1]
    manager = await away(hass, options(while_away=before))
    entry = manager.entry
    await manager.async_set_value("preset_hours", 4.0)
    hass.config_entries.async_update_entry(entry, options=options(while_away=after))
    await settle(hass)
    manager = entry.runtime_data
    await manager._tick_devices(at_quarter(), True)
    await select_mode(hass, "coming_home")
    await select_mode(hass, "away")
    kind = "preset_switches" if to == "with_presets" else "switches"
    assert manager.saved[kind] == {HEATER: "on"}
    assert state(hass) == "off"
    await select_mode(hass, "home")
    assert state(hass) == "on"
    assert not any(manager.saved.values())


async def test_the_clean_does_not_turn_it_off_again(hass, heater):
    manager = await away(hass, WITH_HEATER)
    manager.data["clean"] = {"phase": "cleaning", "at": dt_util.now().isoformat(), "switches": {HEATER: "off"}}
    await select_mode(hass, "coming_home")
    await manager._finish_clean(manager.data["clean"])
    assert state(hass) == "on"


async def test_it_is_not_replayed(hass, heater):
    opts = options(while_away={"switches_off_with_presets": [HEATER]}, lived_in={"replay_entities": ["light.lamp", HEATER]})
    manager = (await setup(hass, opts)).runtime_data
    await away_for_a_week(hass, manager)
    assert manager.replay_entities() == ["light.lamp"]
