"""What a second audit found: devices with unusual limits, ids that change mid-trip, and messages nobody got."""

from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest

from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from .conftest import THERMOSTATS
from .test_modes import select_mode, setup, target
from .test_reliability import broken_phone, durations, options, settle, titles
from .test_safety import away_for_a_week
from .test_trip_edges import VENT, own_setpoints

NUMBER = "number.offset"


def later(minutes):
    """The clock the integration and its entities' ages are measured with, moved on."""
    return patch("homeassistant.util.dt.utcnow", return_value=dt_util.utcnow() + timedelta(minutes=minutes))


def at_quarter(**ahead):
    return dt_util.now().replace(minute=15) + timedelta(**ahead)


# Setpoints below the device's own minimum


async def test_an_away_preset_below_the_minimum_still_goes_back(hass, house):
    house._update(VENT, min_temp=12)
    own_setpoints(hass, house, holiday=10, manual=20)
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    assert target(hass, VENT) == 10
    await select_mode(hass, "home")
    assert (hass.states.get(VENT).attributes["preset_mode"], target(hass, VENT)) == ("manual", 21)
    assert not any(manager.saved.values())


async def test_an_away_target_replaces_a_preset_below_the_minimum_and_is_held(hass, house):
    house._update(VENT, min_temp=12)
    own_setpoints(hass, house, holiday=10, eco=11, manual=20)
    manager = (await setup(hass, options(while_away={"away_preset_temperature": 14}))).runtime_data
    await away_for_a_week(hass, manager)
    assert target(hass, VENT) == 14
    house._update(VENT, preset_mode="eco", temperature=11)
    await manager._hold_presets()
    assert (hass.states.get(VENT).attributes["preset_mode"], target(hass, VENT)) == ("holiday", 14)


async def test_a_room_set_below_its_minimum_is_warmed_up(hass, house):
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    house._update("climate.kitchen", temperature=4)  # an open window, or frost protection
    await select_mode(hass, "coming_home")
    assert target(hass, "climate.kitchen") == 25


async def test_a_home_preset_below_the_minimum_gets_its_home_setpoint_back(hass, house):
    house._update(VENT, min_temp=12)
    own_setpoints(hass, house, holiday=14, manual=10)
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    await select_mode(hass, "home")
    assert (hass.states.get(VENT).attributes["preset_mode"], target(hass, VENT)) == ("manual", 21)
    assert not any(manager.saved.values())


async def test_a_preset_whose_own_setpoint_is_zero_goes_back(hass, house):
    house._update(VENT, min_temp=12)
    own_setpoints(hass, house, holiday=0, manual=20)
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    await select_mode(hass, "home")
    assert hass.states.get(VENT).attributes["preset_mode"] == "holiday"  # it may only just have started
    with later(61):
        await manager._tick_devices(at_quarter(), True)
    assert (hass.states.get(VENT).attributes["preset_mode"], target(hass, VENT)) == ("manual", 21)


async def test_a_setpoint_that_shows_zero_for_a_moment_is_waited_for(hass, house):
    house._update(VENT, min_temp=12)
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    with later(120):  # up for hours, so its age says nothing
        house._update(VENT, temperature=0)
        assert manager._climate(VENT) is None
    with later(179):
        assert manager._climate(VENT) is None
        house._update(VENT, temperature=14)
        assert manager._climate(VENT)
        house._update(VENT, temperature=0)
    with later(181):
        assert manager._climate(VENT) is None
    with later(242):
        assert manager._climate(VENT)


@pytest.mark.parametrize("while_away", [{}, {"away_preset_temperature": 14}])
async def test_a_home_preset_below_the_minimum_is_turned_down_too(hass, house, while_away):
    house._update(VENT, min_temp=12, preset_mode="eco", temperature=10)
    own_setpoints(hass, house, holiday=14, eco=10)
    manager = (await setup(hass, options(while_away=while_away))).runtime_data
    await away_for_a_week(hass, manager)
    assert hass.states.get(VENT).attributes["preset_mode"] == "holiday"
    assert manager.saved["preset_temperatures"] == {}
    await select_mode(hass, "home")
    assert (hass.states.get(VENT).attributes["preset_mode"], target(hass, VENT)) == ("eco", 10)


async def test_an_own_setpoint_below_the_minimum_waits_until_it_is_right(hass, house):
    house._update(VENT, min_temp=12, temperature=4)
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    assert manager.saved["presets"] == {}
    house._update(VENT, temperature=21)
    manager._save_presets()
    assert (manager.saved["presets"], manager.saved["preset_temperatures"]) == ({VENT: "manual"}, {VENT: 21})


@pytest.mark.parametrize("shown", [0, 4])
async def test_a_thermostat_below_its_minimum_when_leaving_is_not_saved_until_it_is_right(hass, house, shown):
    house._update("climate.kitchen", temperature=shown)
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    assert "climate.kitchen" not in manager.saved["setpoints"]
    assert "Not saved (unavailable): kitchen" in house.messages[-1]["message"]
    await manager._reconcile_away_setpoints()
    assert "climate.kitchen" not in manager.saved["setpoints"]
    house._update("climate.kitchen", temperature=25)
    await manager._reconcile_away_setpoints()
    assert manager.saved["setpoints"]["climate.kitchen"] == 25


# A device chosen both as a thermostat and as a preset device


async def both_lists(hass, house, **heating):
    house._update("climate.kitchen", preset_mode="schedule")
    own_setpoints(hass, house, holiday=12, schedule=21, manual=21)
    chosen = options(while_away={"preset_climates": [VENT, "climate.kitchen"]}, heating=heating)
    manager = (await setup(hass, chosen)).runtime_data
    await manager.async_set_value("preset_hours", 4.0)
    await away_for_a_week(hass, manager)
    return manager


async def test_a_room_with_presets_warms_up_with_the_other_rooms(hass, house):
    manager = await both_lists(hass, house)
    await select_mode(hass, "coming_home")
    assert target(hass, "climate.kitchen") == 25
    assert hass.states.get(VENT).attributes["preset_mode"] == "holiday"
    assert "Ventilation on holiday until" in house.messages[-1]["message"]
    assert "kitchen" not in house.messages[-1]["message"].split("Ventilation on")[1]
    await manager._tick_devices(at_quarter(), True)
    assert (target(hass, "climate.kitchen"), target(hass, VENT)) == (25, 12)
    assert list(manager.saved["presets"]) == [VENT]


async def test_a_room_with_presets_that_missed_the_warm_up_is_tried_again_and_shows(hass, house):
    manager = await both_lists(hass, house)
    house._update("climate.kitchen", current_temperature=12)
    house.ignore.add("climate.kitchen")
    await select_mode(hass, "coming_home")
    assert "Not put back yet: kitchen" in house.messages[-1]["message"]
    manager.data["warmup_started"] = (dt_util.utcnow() - timedelta(days=3)).isoformat()
    await manager._check_on_track(manager.return_at - timedelta(hours=1))
    assert "kitchen 12.0 °C (wants 25)" in house.messages[-1]["message"]
    house.ignore.clear()
    await manager._tick_devices(at_quarter(), True)
    assert target(hass, "climate.kitchen") == 25


async def test_a_room_with_presets_counts_in_the_warm_up_plan(hass, house):
    manager = await both_lists(hass, house)
    house._update("climate.kitchen", current_temperature=12)
    assert manager._largest_shortfall() == (12, 24)


async def test_a_room_with_presets_is_not_held_at_the_away_target_while_warming_up(hass, house):
    house._update("climate.kitchen", preset_mode="schedule")
    own_setpoints(hass, house, holiday=12, schedule=21, manual=21)
    chosen = {"preset_climates": [VENT, "climate.kitchen"], "away_preset_temperature": 14}
    manager = (await setup(hass, options(while_away=chosen))).runtime_data
    await manager.async_set_value("preset_hours", 4.0)
    await away_for_a_week(hass, manager)
    assert target(hass, "climate.kitchen") == 14
    assert "climate.kitchen" not in manager.saved["setpoints"]
    await manager._reconcile_away_setpoints()
    assert "climate.kitchen" not in manager.saved["setpoints"]  # one away temperature, not two

    async def lost(call):
        house.calls.append(("lost", dict(call.data)))

    hass.services.async_register("climate", "set_temperature", lost)
    await select_mode(hass, "coming_home")
    house.calls.clear()
    await manager._tick_devices(at_quarter(), True)
    assert [d["temperature"] for name, d in house.calls if name == "lost" and d["entity_id"] == "climate.kitchen"] == [25]


# Ids that change during the trip


async def test_a_renamed_thermostat_keeps_its_home_setpoint(hass, house):
    reg = er.async_get(hass)
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    state = hass.states.get("climate.kitchen")
    hass.states.async_remove("climate.kitchen")
    reg.async_get_or_create("climate", "test", "k", suggested_object_id="kitchen")
    reg.async_update_entity("climate.kitchen", new_entity_id="climate.cooking")
    hass.states.async_set("climate.cooking", state.state, state.attributes)
    await settle(hass)
    assert manager.saved["setpoints"]["climate.cooking"] == manager.data["home_setpoints"]["climate.cooking"] == 25
    assert "climate.kitchen" not in manager.saved["setpoints"]
    await select_mode(hass, "home")
    assert target(hass, "climate.cooking") == 25
    assert not any(manager.saved.values())


async def test_what_is_renamed_without_being_kept_changes_nothing(hass, house):
    reg = er.async_get(hass)
    reg.async_get_or_create("sensor", "test", "x", suggested_object_id="x")
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    before = {kind: dict(values) for kind, values in manager.saved.items()}
    reg.async_update_entity("sensor.x", new_entity_id="sensor.y")
    await settle(hass)
    assert manager.saved == before


async def replaced(hass, entry, *, temperature=None, gone=("climate.kitchen",)):
    state = hass.states.get("climate.kitchen")
    for entity_id in gone:
        hass.states.async_remove(entity_id)
    attrs = {**state.attributes, **({"temperature": temperature} if temperature else {})}
    hass.states.async_set("climate.new", state.state, attrs)
    kept = [t for t in THERMOSTATS if t not in gone]
    hass.config_entries.async_update_entry(entry, options=options(heating={"thermostats": [*kept, "climate.new"]}))
    await settle(hass)
    await entry.runtime_data._reconcile_away_setpoints()
    return entry.runtime_data.saved["setpoints"]


@pytest.mark.parametrize("colder", [False, True])
async def test_an_away_setpoint_is_never_saved_as_the_home_one(hass, house, colder):
    entry = await setup(hass)
    await away_for_a_week(hass, entry.runtime_data)
    if colder:  # turned down to 17 before, 15 is asked for now
        kitchen = hass.states.get("climate.kitchen")
        hass.states.async_set("climate.kitchen", "unavailable")
        await entry.runtime_data.async_set_value("away_temperature", 15.0)
        hass.states.async_set("climate.kitchen", kitchen.state, kitchen.attributes)
    assert "climate.new" not in await replaced(hass, entry)
    manager = entry.runtime_data
    before = len(house.messages)
    for _ in range(2):
        await manager._tick_devices(at_quarter(), True)
    assert titles(house, before) == ["Away Assistant: home setting not known"]  # once
    assert "kitchen" in house.messages[-1]["message"] and "climate.kitchen (25" in house.messages[-1]["message"]
    await select_mode(hass, "coming_home")
    assert "home setting isn't known: kitchen" in house.messages[-1]["message"]
    assert "kitchen (home setting not known)" in (await on_track(hass, house, manager))["message"]
    await select_mode(hass, "away")
    assert "climate.new" not in manager.saved["setpoints"]
    await select_mode(hass, "home")
    assert "home setting isn't known: kitchen" in house.messages[-1]["message"]
    assert "home_unknown" not in manager.data


async def test_an_unknown_home_setpoint_is_saved_once_someone_sets_it(hass, house):
    entry = await setup(hass)
    await away_for_a_week(hass, entry.runtime_data)
    await replaced(hass, entry)
    manager = entry.runtime_data
    house._update("climate.new", temperature=24)
    await manager._tick_devices(at_quarter(), True)
    assert (manager.saved["setpoints"]["climate.new"], target(hass, "climate.new")) == (24, 17)
    assert manager._home_unknown() == []
    await select_mode(hass, "home")
    assert target(hass, "climate.new") == 24


async def test_an_unknown_home_setpoint_set_during_the_warm_up_is_known(hass, house):
    entry = await setup(hass)
    await away_for_a_week(hass, entry.runtime_data)
    await replaced(hass, entry)
    await select_mode(hass, "coming_home")
    house._update("climate.new", temperature=24)
    assert entry.runtime_data._home_unknown() == []
    await select_mode(hass, "home")
    assert "isn't known" not in house.messages[-1]["message"]


async def test_the_away_temperatures_of_an_earlier_trip_do_not_count(hass, house):
    entry = await setup(hass)
    manager = entry.runtime_data
    await manager.async_set_value("away_temperature", 19.0)
    await away_for_a_week(hass, manager)
    await manager.async_set_value("away_temperature", 17.0)
    await select_mode(hass, "home")
    await away_for_a_week(hass, manager)
    assert (await replaced(hass, entry, temperature=19))["climate.new"] == 19


async def test_what_is_at_its_away_value_when_leaving_is_known(hass, house):
    house._update(VENT, preset_mode="holiday")
    manager = await offset_house(hass, house, "9")
    assert (manager.saved["presets"], manager.saved["numbers"]) == ({VENT: "holiday"}, {NUMBER: 9})
    assert manager._home_unknown() == []


async def test_the_unknown_ones_are_told_again_if_nobody_got_it(hass, house):
    entry = await setup(hass)
    await away_for_a_week(hass, entry.runtime_data)
    await replaced(hass, entry)
    manager = entry.runtime_data
    with patch.object(manager, "async_notify", AsyncMock(return_value=False)):
        await manager._tick_devices(at_quarter(), True)
    before = len(house.messages)
    await manager._tick_devices(at_quarter(), True)
    assert titles(house, before) == ["Away Assistant: home setting not known"]


async def test_a_new_thermostat_at_a_setpoint_of_its_own_is_turned_down(hass, house):
    entry = await setup(hass)
    await away_for_a_week(hass, entry.runtime_data)
    saved = await replaced(hass, entry, temperature=19)
    assert (saved["climate.new"], saved["climate.kitchen"]) == (19, 25)
    assert target(hass, "climate.new") == 17


async def test_away_again_keeps_a_home_setpoint_that_equals_the_away_one(hass, house):
    house._update("climate.kitchen", temperature=17)
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    await select_mode(hass, "coming_home")
    await select_mode(hass, "away")
    assert manager.saved["setpoints"]["climate.kitchen"] == 17
    assert manager._home_unknown() == []


async def test_a_preset_device_already_on_the_away_preset_is_not_saved(hass, house):
    entry = await setup(hass)
    await away_for_a_week(hass, entry.runtime_data)
    state = hass.states.get(VENT)
    hass.states.async_remove(VENT)
    hass.states.async_set("climate.air", state.state, state.attributes)
    hass.config_entries.async_update_entry(entry, options=options(while_away={"preset_climates": ["climate.air"]}))
    await settle(hass)
    manager = entry.runtime_data
    await manager._tick_devices(at_quarter(), True)
    assert "climate.air" not in manager.saved["presets"]
    assert titles(house)[-1] == "Away Assistant: home setting not known"
    await select_mode(hass, "coming_home")
    await select_mode(hass, "away")
    assert "climate.air" not in manager.saved["presets"]


async def test_a_number_already_at_the_away_value_is_not_saved(hass, house):
    manager = await offset_house(hass, house, "3")
    manager.saved["numbers"].clear()  # as if it had another id when we left
    with later(3):
        assert manager._save_presets() == ([], False)
    assert manager._home_unknown() == [NUMBER]


async def rename(hass, old, new, *, unique):
    """Rename through the registry, as the settings page does."""
    state = hass.states.get(old)
    hass.states.async_remove(old)
    er.async_get(hass).async_get_or_create("climate", "test", unique, suggested_object_id=old.split(".")[1])
    er.async_get(hass).async_update_entity(old, new_entity_id=new)
    await settle(hass)
    if state:
        hass.states.async_set(new, state.state, state.attributes)


@pytest.mark.parametrize("how", ["renamed", "created"])
@pytest.mark.parametrize("twice", [False, True])
async def test_a_device_that_takes_the_old_id_gets_what_was_saved(hass, house, how, twice):
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    down = {e: hass.states.get(e) for e in ("climate.kitchen", VENT)}
    for entity_id, state in down.items():
        await rename(hass, entity_id, f"{entity_id}_old", unique=entity_id)
        if twice:
            await rename(hass, f"{entity_id}_old", f"{entity_id}_older", unique=entity_id)
        if how == "renamed":
            await rename(hass, f"{entity_id}_new", entity_id, unique=f"new {entity_id}")
        else:
            er.async_get(hass).async_get_or_create("climate", "test", f"new {entity_id}", suggested_object_id=entity_id.split(".")[1])
            await settle(hass)
        hass.states.async_set(entity_id, state.state, state.attributes)
    await manager._tick_devices(at_quarter(), True)
    assert manager.saved["setpoints"]["climate.kitchen"] == manager.data["home_setpoints"]["climate.kitchen"] == 25
    await select_mode(hass, "home")
    assert target(hass, "climate.kitchen") == 25
    assert hass.states.get(VENT).attributes["preset_mode"] == "manual"
    assert not any(manager.saved.values())


async def test_two_thermostats_that_swap_ids_swap_what_was_saved(hass, house):
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    await rename(hass, "climate.kitchen", "climate.spare", unique="k")
    await rename(hass, "climate.bedroom", "climate.kitchen", unique="b")
    await rename(hass, "climate.spare", "climate.bedroom", unique="k")
    saved = manager.saved["setpoints"]
    assert (saved["climate.kitchen"], saved["climate.bedroom"]) == (20, 25)
    assert "climate.spare" not in saved


async def test_a_renamed_thermostat_that_is_chosen_keeps_its_setpoint_when_the_old_id_is_taken(hass, house):
    entry = await setup(hass)
    await away_for_a_week(hass, entry.runtime_data)
    await rename(hass, "climate.kitchen", "climate.cooking", unique="k")
    both = options(heating={"thermostats": [*THERMOSTATS, "climate.cooking"]})
    hass.config_entries.async_update_entry(entry, options=both)
    await settle(hass)
    er.async_get(hass).async_get_or_create("climate", "test", "other", suggested_object_id="kitchen")
    await settle(hass)
    saved = entry.runtime_data.saved["setpoints"]
    assert saved["climate.cooking"] == 25 and "climate.kitchen" not in saved


async def test_a_rename_never_replaces_what_is_saved_under_the_new_id(hass, house):
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    hass.states.async_remove("climate.kitchen")
    await rename(hass, "climate.bedroom", "climate.kitchen", unique="b")
    assert manager.saved["setpoints"]["climate.kitchen"] == 25


# Devices moved between the two lists during the trip


@pytest.mark.parametrize("preset", ["none", "schedule", "holiday"])
async def test_a_thermostat_made_a_preset_device_keeps_its_home_setpoint(hass, house, preset):
    house._update("climate.kitchen", preset_mode=preset)
    entry = await setup(hass)
    await away_for_a_week(hass, entry.runtime_data)
    rooms = [t for t in THERMOSTATS if t != "climate.kitchen"]
    moved = options(heating={"thermostats": rooms}, while_away={"preset_climates": [VENT, "climate.kitchen"]})
    hass.config_entries.async_update_entry(entry, options=moved)
    await settle(hass)
    manager = entry.runtime_data
    await manager._tick_devices(at_quarter(), True)
    assert "climate.kitchen" not in manager.saved["setpoints"]  # one of the two holds it, not both
    assert manager._home_unknown() == []
    assert hass.states.get("climate.kitchen").attributes["preset_mode"] == "holiday"
    await select_mode(hass, "home")
    kitchen = hass.states.get("climate.kitchen").attributes
    assert (kitchen["preset_mode"], kitchen["temperature"]) == (preset, 25)


async def test_a_room_no_longer_a_preset_device_keeps_its_home_setpoint(hass, house):
    house._update("climate.kitchen", preset_mode="schedule")
    own_setpoints(hass, house, holiday=12, schedule=21, manual=21)
    entry = await setup(hass, options(while_away={"preset_climates": [VENT, "climate.kitchen"]}))
    await entry.runtime_data.async_set_value("preset_hours", 4.0)
    await away_for_a_week(hass, entry.runtime_data)
    hass.config_entries.async_update_entry(entry, options=options())
    await settle(hass)
    manager = entry.runtime_data
    await manager._tick_devices(at_quarter(), True)
    assert "climate.kitchen" not in manager.saved["setpoints"]
    await select_mode(hass, "coming_home")  # with the rooms, not hours later with the ventilation
    kitchen = hass.states.get("climate.kitchen").attributes
    assert (kitchen["preset_mode"], kitchen["temperature"]) == ("schedule", 25)


# Numbers that show a placeholder after a restart


async def offset_house(hass, house, home):
    hass.states.async_set(NUMBER, home, {"friendly_name": "Offset"})

    async def set_value(call):
        house.calls.append(("number.set_value", dict(call.data)))
        for entity_id in house._ids(call):
            house._update(entity_id, str(call.data["value"]))

    hass.services.async_register("number", "set_value", set_value)
    manager = (await setup(hass, options(while_away={"numbers": [NUMBER], "number_value": 9}))).runtime_data
    await away_for_a_week(hass, manager)
    return manager


async def test_a_number_that_just_came_back_is_not_saved_yet(hass, house):
    manager = await offset_house(hass, house, "unavailable")
    house._update(NUMBER, "0")
    assert manager._save_presets() == (["Offset"], False)
    house._update(NUMBER, "3")
    with later(3):
        assert manager._save_presets() == ([], True)
    await manager._hold_presets()
    assert float(hass.states.get(NUMBER).state) == 9
    await select_mode(hass, "home")
    assert float(hass.states.get(NUMBER).state) == 3


async def test_a_number_showing_a_placeholder_is_not_taken_as_put_back(hass, house):
    manager = await offset_house(hass, house, "0")
    manager.data["mode"] = "coming_home"
    house._update(NUMBER, "0")
    await manager._restore_presets(wait=False)
    assert manager.saved["numbers"] == {NUMBER: 0}
    house._update(NUMBER, "9")
    await manager._restore_presets(wait=False)
    assert float(hass.states.get(NUMBER).state) == 0
    assert manager.saved["numbers"] == {}


async def test_nothing_is_sent_to_a_device_that_shows_a_placeholder(hass, house):
    """It isn't ready, so it would lose the command while its state says it took it."""
    house._update(VENT, min_temp=12)
    manager = await offset_house(hass, house, "3")
    manager.data["mode"] = "coming_home"
    house._update(NUMBER, "0")
    house._update(VENT, temperature=0)
    house._update("climate.kitchen", temperature=0)
    sent = len(house.calls)
    await manager._hold_presets(presets=False)
    held = [data for _, data in house.calls[sent:]]
    assert held == [{"entity_id": NUMBER, "value": 9.0}]  # that one is held again at every look, so it can't be lost
    house._update(NUMBER, "0")
    sent = len(house.calls)
    await manager._restore_presets(wait=False)
    await manager._restore_heating(wait=False)
    assert not [d for _, d in house.calls[sent:] if d["entity_id"] in (VENT, NUMBER, "climate.kitchen")]
    house._update(NUMBER, "9")
    house._update(VENT, temperature=18)
    house._update("climate.kitchen", temperature=17)
    await manager._restore_presets(wait=False)
    await manager._restore_heating(wait=False)
    assert (float(hass.states.get(NUMBER).state), target(hass, VENT), target(hass, "climate.kitchen")) == (3, 21, 25)
    assert not (manager.saved["numbers"] or manager.saved["presets"] or manager.saved["setpoints"])


async def test_a_number_that_was_put_back_by_hand_leaves_the_store(hass, house):
    manager = await offset_house(hass, house, "0")
    manager.data["mode"] = "coming_home"
    house._update(NUMBER, "0")
    with later(3):
        await manager._restore_presets(wait=False)
    assert manager.saved["numbers"] == {}


# Cooling


async def test_a_cooling_thermostat_needs_no_warm_up(hass, house):
    for entity_id in THERMOSTATS:
        house._update(entity_id, temperature=21, current_temperature=22)
    house._update("climate.kitchen", "cool", temperature=26)
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    assert manager._largest_shortfall() == (22, 20)
    manager._sample(dt_util.now())
    assert "climate.kitchen" not in manager.data["samples"][-1][2]
    await select_mode(hass, "coming_home")
    manager.data["warmup_started"] = (dt_util.utcnow() - timedelta(days=3)).isoformat()
    await manager._check_on_track(manager.return_at - timedelta(hours=1))
    assert titles(house)[-1] == "Warm-up on track"


async def test_a_thermostat_switched_to_cooling_during_the_trip_is_not_turned_down(hass, house):
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    house._update("climate.kitchen", "cool", temperature=26)
    await manager._reconcile_away_setpoints()
    assert target(hass, "climate.kitchen") == 26


async def test_a_thermostat_that_starts_cooling_after_it_was_turned_down_is_put_back(hass, house):
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    house._update("climate.kitchen", "cool")
    await manager._reconcile_away_setpoints()
    assert target(hass, "climate.kitchen") == 25  # not cooling the room to 17
    house._update("climate.kitchen", "heat")
    await manager._reconcile_away_setpoints()
    assert target(hass, "climate.kitchen") == 17


async def test_a_cooling_thermostat_is_never_saved(hass, house):
    house._update("climate.kitchen", "cool", temperature=26)
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    await manager._reconcile_away_setpoints()
    assert "climate.kitchen" not in manager.saved["setpoints"]


async def test_one_trip_cannot_raise_the_cooling_time_by_more_than_half(hass, house):
    manager = (await setup(hass, options(heating={"time_constant_guess": 100}))).runtime_data
    await away_for_a_week(hass, manager)
    start = dt_util.now()
    for hour in range(48):
        for entity_id in THERMOSTATS:
            house._update(entity_id, current_temperature=round(3 + 22 * 2.718281828 ** (-hour / 500), 3))
        manager._sample(start + timedelta(hours=hour))
    assert manager.tau == 150


# The on-track check


async def on_track(hass, house, manager):
    manager.data["warmup_started"] = (dt_util.utcnow() - timedelta(days=3)).isoformat()
    await manager._check_on_track(manager.return_at - timedelta(hours=1))
    return house.messages[-1]


async def test_a_warm_room_whose_setpoint_was_not_taken_is_behind(hass, house):
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    house.ignore.add("climate.kitchen")
    await select_mode(hass, "coming_home")
    assert "kitchen 25.1 °C (wants 25)" in (await on_track(hass, house, manager))["message"]


async def test_a_room_showing_a_placeholder_is_not_confirmed(hass, house):
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    await select_mode(hass, "coming_home")
    house._update("climate.kitchen", temperature=0)
    assert (await on_track(hass, house, manager))["title"] == "Warm-up not confirmed in 1 room"


# Lived-in lights


async def lit(hass, house):
    manager = (await setup(hass)).runtime_data
    await manager.async_use_day({"day": "2026-05-14", "lights": {"light.lamp": [[0, "on", 90, None]]}})
    await away_for_a_week(hass, manager)
    await manager.async_set_value("lived_in", "on")
    await select_mode(hass, "coming_home")
    due = dt_util.as_local(manager.return_at)
    await manager.async_replay(due - timedelta(minutes=30))
    assert manager.data["replay_on"] == ["light.lamp"]
    return manager, due


async def test_a_light_switched_at_the_wall_is_theirs(hass, house):
    manager, due = await lit(hass, house)
    for state in ("off", "on"):  # nobody seen home, and a wall switch doesn't say who used it
        house._update("light.lamp", state)
        await settle(hass)
    await manager.async_replay(due + timedelta(hours=1))
    assert hass.states.get("light.lamp").state == "on"


@pytest.mark.parametrize("why", ["unavailable", "call fails"])
@pytest.mark.parametrize("switched_off", [False, True])
async def test_a_light_that_does_not_answer_is_turned_off_later(hass, house, why, switched_off):
    manager, due = await lit(hass, house)
    lamp = hass.states.get("light.lamp")
    if why == "unavailable":
        hass.states.async_set("light.lamp", "unavailable")
    else:
        hass.services.async_register("light", "turn_off", AsyncMock(side_effect=RuntimeError("radio")))
    if switched_off:
        await manager.async_set_value("lived_in", "off")
        await settle(hass)
    else:
        await manager.async_replay(due + timedelta(hours=1))
    assert manager.data["replay_on"] == ["light.lamp"]
    hass.states.async_set("light.lamp", lamp.state, lamp.attributes)
    hass.services.async_register("light", "turn_off", house.light)
    await (manager._tick(dt_util.now()) if switched_off else manager.async_replay(due + timedelta(minutes=61)))
    assert hass.states.get("light.lamp").state == "off"
    assert manager.data["replay_on"] == []


async def test_a_light_the_replay_turned_off_itself_is_not_its_to_turn_off_later(hass, house):
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    await manager.async_set_value("lived_in", "on")
    for state in ("on", "off"):
        await manager.async_use_day({"day": "2026-05-14", "lights": {"light.lamp": [[0, state, None, None]]}})
        await manager.async_replay(dt_util.now())
        await settle(hass)
        assert hass.states.get("light.lamp").state == state
    assert manager.data["replay_on"] == []


async def test_going_away_again_starts_with_a_clean_slate(hass, house):
    manager = (await setup(hass)).runtime_data
    manager.data.update(replay_on=["light.lamp"], cold_rooms=["climate.kitchen"], late_for="2026-05-14", clean_pending=True)
    await away_for_a_week(hass, manager)
    assert not {"replay_on", "cold_rooms", "late_for", "clean_pending"} & set(manager.data)


async def test_a_lamp_switched_off_at_the_wall_until_the_end_of_the_hour_is_off(hass, house):
    from homeassistant.core import State

    from custom_components.away_assistant import history

    start = dt_util.utcnow() - timedelta(hours=2)
    states = [State("light.lamp", "on", last_changed=start, last_updated=start)]
    gone = start + timedelta(minutes=20)
    states.append(State("light.lamp", "unavailable", last_changed=gone, last_updated=gone))
    with patch.object(history.history, "get_significant_states", return_value={"light.lamp": states}):
        loaded = await history.async_load_timelines(hass, ["light.lamp"], start, start + timedelta(hours=1))
    assert [c.state for c in loaded["light.lamp"]] == ["on", "off"]


@pytest.mark.parametrize("who", ["nobody", "someone"])
async def test_an_hour_past_the_return_time_the_replays_lights_go_off_once(hass, house, who):
    manager = (await setup(hass)).runtime_data
    await manager.async_use_day({"day": "2026-05-14", "lights": {"light.lamp": [[0, "on", 90, None]]}})
    await away_for_a_week(hass, manager)
    await manager.async_set_value("lived_in", "on")
    await select_mode(hass, "coming_home")
    due = dt_util.as_local(manager.return_at)
    await manager.async_replay(due - timedelta(minutes=30))
    hass.states.async_set("light.porch", "on")  # not the replay's
    await manager.async_replay(due + timedelta(minutes=59))
    assert hass.states.get("light.lamp").state == "on"  # they may be at the door
    if who == "someone":
        manager.data["seen_away"] = {"person.alex": dt_util.now().isoformat()}
        hass.states.async_set("person.alex", "home")
    await manager.async_replay(due + timedelta(minutes=60))
    assert hass.states.get("light.lamp").state == ("off" if who == "nobody" else "on")
    assert hass.states.get("light.porch").state == "on"
    hass.states.async_set("light.lamp", "on")
    await manager.async_replay(due + timedelta(hours=3))
    assert hass.states.get("light.lamp").state == "on"


async def test_a_light_someone_else_changed_is_not_the_replays_any_more(hass, house):
    from homeassistant.core import Context

    manager = (await setup(hass)).runtime_data
    await manager.async_use_day({"day": "2026-05-14", "lights": {"light.lamp": [[0, "on", 90, None]]}})
    await away_for_a_week(hass, manager)
    await manager.async_set_value("lived_in", "on")
    await manager.async_replay(dt_util.now())
    assert manager.data["replay_on"] == ["light.lamp"]
    hass.states.async_set("light.lamp", "on", {"brightness": 20}, context=Context(user_id="someone"))
    await settle(hass)
    assert manager.data["replay_on"] == []
    await manager.async_set_value("lived_in", "off")
    await settle(hass)
    assert hass.states.get("light.lamp").state == "on"


# Messages


async def test_devices_that_stopped_reporting_are_told_again_if_nobody_got_it(hass, house):
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    tries = []
    broken_phone(hass, tries)
    for entity_id in ("climate.kitchen", "climate.bedroom"):
        hass.states.async_set(entity_id, "unavailable")
    now = dt_util.now()
    await durations(hass, manager, now, now + timedelta(minutes=61), now + timedelta(minutes=63), now + timedelta(minutes=67))
    assert tries == ["2 devices stopped reporting"] * 2
    hass.services.async_register("notify", "phone", house.notify)
    before = len(house.messages)
    await durations(hass, manager, now + timedelta(minutes=73), now + timedelta(minutes=90), now + timedelta(hours=9))
    assert titles(house, before) == ["2 devices stopped reporting"]


async def test_a_house_in_fahrenheit_that_is_already_away_is_told_once(hass, house):
    entry = await setup(hass)
    await away_for_a_week(hass, entry.runtime_data)
    before = len(house.messages)
    await hass.config_entries.async_reload(entry.entry_id)
    await settle(hass)
    assert titles(house, before) == []
    hass.config.units = US_CUSTOMARY_SYSTEM
    for _ in range(2):
        await hass.config_entries.async_reload(entry.entry_id)
        await settle(hass)
    assert titles(house, before) == ["Away Assistant: check your heating"]
    await select_mode(hass, "home")
    assert target(hass, "climate.kitchen") == 25


@pytest.mark.parametrize(
    ("setting", "bad", "good", "key"),
    [("fault_sensors", "on", "off", "fault"), ("connectivity_sensors", "off", "on", "conn")],
)
async def test_a_fault_that_stops_reporting_is_not_over(hass, house, setting, bad, good, key):
    hass.states.async_set("binary_sensor.x", bad)
    manager = (await setup(hass, options(alerts={setting: ["binary_sensor.x"]}))).runtime_data
    await away_for_a_week(hass, manager)
    now, before = dt_util.now(), len(house.messages)
    await durations(hass, manager, now, now + timedelta(minutes=20))
    assert len(titles(house, before)) == 1
    hass.states.async_set("binary_sensor.x", "unavailable")
    await durations(hass, manager, now + timedelta(minutes=21))
    assert f"{key}:binary_sensor.x" in manager.data["alerted"]
    hass.states.async_set("binary_sensor.x", bad)
    await durations(hass, manager, now + timedelta(minutes=22), now + timedelta(minutes=60))
    assert len(titles(house, before)) == 1  # the same fault, not a new one
    hass.states.async_set("binary_sensor.x", good)
    await durations(hass, manager, now + timedelta(minutes=61))
    assert f"{key}:binary_sensor.x" not in manager.data["alerted"]


async def test_a_cold_room_taken_out_of_the_settings_does_not_stay_cold(hass, house):
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    manager.data["cold_rooms"] = ["climate.old"]
    manager._stamps("alerted")["cold"] = dt_util.now().isoformat()
    await durations(hass, manager, dt_util.now())
    assert titles(house)[-1] == "All clear: the house is warm enough again"


async def test_the_power_and_backup_heater_sensors_are_missed_too(hass, house):
    alerts = {"power_sensor": "sensor.ups", "backup_heater_energy": "sensor.backup"}
    manager = (await setup(hass, options(alerts=alerts))).runtime_data
    assert manager._not_reporting() == ["sensor.backup", "sensor.ups"]


@pytest.mark.parametrize(("entity_id", "urgent"), [("binary_sensor.hall_motion", False), ("climate.kitchen", True)])
async def test_only_what_guards_the_house_itself_is_urgent_when_it_stops_reporting(hass, house, entity_id, urgent):
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    hass.states.async_set(entity_id, "unavailable")
    now = dt_util.now()
    await durations(hass, manager, now, now + timedelta(minutes=61))
    assert house.messages[-1]["title"].endswith("stopped reporting")
    assert (house.messages[-1]["data"]["priority"] == "high") is urgent


async def test_without_a_hold_the_message_does_not_mention_one(hass, house):
    manager = (await setup(hass, options(alerts={"alert_hold_minutes": 0}))).runtime_data
    await away_for_a_week(hass, manager)
    hass.states.async_set("binary_sensor.front_door", "on", {"friendly_name": "Front door"})
    await settle(hass)
    assert titles(house)[-1] == "A door opened"
    assert "held" not in house.messages[-1]["message"]


# The robot


async def test_a_robot_already_out_when_home_assistant_starts_is_out(hass, house):
    hass.states.async_set("vacuum.robot", "cleaning")
    manager = (await setup(hass, options(alerts={"vacuum": "vacuum.robot"}))).runtime_data
    assert manager._vacuum_quiet(dt_util.now())


async def test_a_waiting_clean_is_dropped_at_the_return_time(hass, house):
    chosen = {"clean_start": "button.clean", "clean_sensor": "binary_sensor.robot"}
    manager = (await setup(hass, options(before_return=chosen))).runtime_data
    await away_for_a_week(hass, manager)
    await select_mode(hass, "coming_home")
    manager.data.pop("clean", None)
    manager.data["clean_pending"] = True
    await manager._check_clean(dt_util.as_local(manager.return_at) + timedelta(minutes=1))
    assert "clean_pending" not in manager.data and "clean" not in manager.data


async def test_a_robot_that_was_stuck_for_hours_and_drives_on_is_out_again(hass, house):
    hass.states.async_set("vacuum.robot", "docked")
    manager = (await setup(hass, options(alerts={"vacuum": "vacuum.robot"}))).runtime_data
    await away_for_a_week(hass, manager)
    for state in ("cleaning", "error"):
        hass.states.async_set("vacuum.robot", state)
        await settle(hass)
    left = manager.data["vacuum_out"]
    hass.states.async_set("vacuum.robot", "cleaning")  # stuck for a moment: the same outing, so the limit stays
    await settle(hass)
    assert manager.data["vacuum_out"] == left
    hass.states.async_set("vacuum.robot", "error")
    await settle(hass)
    manager.data["vacuum_out"] = (dt_util.utcnow() - timedelta(hours=5)).isoformat()
    assert not manager._vacuum_quiet(dt_util.now())
    hass.states.async_set("vacuum.robot", "returning")
    await settle(hass)
    assert manager._vacuum_quiet(dt_util.now())


# Covers


async def test_a_slow_cover_is_not_an_opened_one(hass, house):
    house.ignore.add("cover.skylight")  # says "open" until it is shut
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    before = len(house.messages)
    manager._check_covers()
    await settle(hass)
    assert titles(house, before) == []
    with later(6):  # still open: it didn't take
        manager._check_covers()
        await settle(hass)
    assert titles(house, before) == ["Skylight opened"]


async def someone_in(hass, manager):
    await select_mode(hass, "coming_home")
    manager.data["seen_away"] = {"person.alex": dt_util.now().isoformat()}
    hass.states.async_set("person.alex", "home")


async def test_a_cover_opened_by_someone_who_is_home_stays_open(hass, house):
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    await someone_in(hass, manager)
    hass.states.async_set("cover.skylight", "open")
    await settle(hass)
    manager._check_covers()
    await settle(hass)
    assert hass.states.get("cover.skylight").state == "open"


async def test_nobody_is_asked_whether_they_are_home_once_someone_is(hass, house):
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    await someone_in(hass, manager)
    before = len(house.messages)
    await manager._check_late(dt_util.as_local(manager.return_at) + timedelta(hours=2))
    assert titles(house, before) == []


async def test_a_cover_told_to_close_again_gets_time_to_do_it(hass, house):
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)

    async def slow(call):
        house.calls.append(("slow", dict(call.data)))

    hass.services.async_register("cover", "close_cover", slow)
    manager._told_to_close.clear()
    hass.states.async_set("cover.skylight", "open")
    await settle(hass)
    house.calls.clear()
    manager._stamps("cover_tries").clear()
    manager._told_to_close.clear()
    for _ in range(2):
        manager._check_covers()
        await settle(hass)
    assert [name for name, _ in house.calls].count("slow") == 1
    with later(6):
        manager._check_covers()
        await settle(hass)
    assert [name for name, _ in house.calls].count("slow") == 2


# The minute tick calls what nothing else does


async def test_right_after_a_start_there_is_no_daily_report_yet(hass, house):
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    manager._check_daily_report, manager._check_on_track = AsyncMock(), AsyncMock()
    await manager._tick(dt_util.now())
    assert not manager._check_daily_report.called and not manager._check_on_track.called
    manager._started = dt_util.utcnow() - timedelta(minutes=6)
    await manager._tick(dt_util.now())
    assert manager._check_daily_report.called and manager._check_on_track.called


async def ticking(hass, manager):
    manager._started = dt_util.utcnow() - timedelta(hours=1)
    manager.data["last_report"] = dt_util.now().date().isoformat()


async def test_the_tick_closes_a_cover_that_was_left_open_but_not_while_leaving(hass, house):
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    await ticking(hass, manager)
    hass.states.async_set("cover.skylight", "unavailable")
    hass.states.async_set("cover.skylight", "open", {"friendly_name": "Skylight"})
    await settle(hass)
    async with manager._busy:
        await manager._tick(at_quarter())
        await settle(hass)
    assert hass.states.get("cover.skylight").state == "open"
    await manager._tick(at_quarter() + timedelta(minutes=1))
    await settle(hass)
    assert hass.states.get("cover.skylight").state == "open"
    await manager._tick(at_quarter())
    await settle(hass)
    assert hass.states.get("cover.skylight").state == "closed"


async def test_the_tick_asks_whether_you_are_home(hass, house):
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    await select_mode(hass, "coming_home")
    before = len(house.messages)
    manager.data["on_track_for"] = manager.data["return_at"]
    await ticking(hass, manager)
    manager._check_durations = lambda now: None
    manager._check_daily_report = AsyncMock()
    due = dt_util.as_local(manager.return_at)
    await manager._tick(due + timedelta(minutes=58))
    assert titles(house, before) == []
    await manager._tick(due + timedelta(minutes=61))
    assert titles(house, before) == ["Away Assistant: are you home?"]
