"""Devices with their own ideas, things deleted or changed mid-trip, and promises nothing else checks."""

from datetime import timedelta

import pytest

from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.away_assistant.const import DOMAIN

from .conftest import THERMOSTATS
from .test_modes import select_mode, setup, target
from .test_reliability import durations, options, settle, titles
from .test_safety import away_for_a_week

VENT = "climate.ventilation"


def own_setpoints(hass, house, **by_preset):
    """A device whose presets each bring their own setpoint."""

    async def preset(call):
        house.calls.append(("climate.set_preset_mode", dict(call.data)))
        for entity_id in house._ids(call):
            if entity_id not in house.ignore:
                name = call.data["preset_mode"]
                house._update(entity_id, preset_mode=name, temperature=by_preset[name])

    hass.services.async_register("climate", "set_preset_mode", preset)


async def test_a_presets_own_setpoint_does_not_replace_the_home_one(hass, house):
    own_setpoints(hass, house, holiday=12, manual=20)
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    assert target(hass, VENT) == 12
    assert "✗" not in house.messages[-1]["message"]
    await manager._hold_presets()
    assert target(hass, VENT) == 12  # no away target was chosen, so the preset's stays
    await select_mode(hass, "home")
    assert (hass.states.get(VENT).attributes["preset_mode"], target(hass, VENT)) == ("manual", 21)
    assert not any(manager.saved.values())


async def test_a_schedule_is_put_back_without_a_setpoint_of_ours(hass, house):
    house._update(VENT, preset_mode="schedule", temperature=21)
    own_setpoints(hass, house, holiday=12, schedule=19)
    await away_for_a_week(hass, (await setup(hass)).runtime_data)
    await select_mode(hass, "home")
    assert (hass.states.get(VENT).attributes["preset_mode"], target(hass, VENT)) == ("schedule", 19)


async def test_a_device_in_both_lists_comes_home_right(hass, house):
    house._update("climate.kitchen", preset_mode="schedule")
    own_setpoints(hass, house, holiday=12, schedule=21, manual=21)
    both = {"preset_climates": [VENT, "climate.kitchen"]}
    manager = (await setup(hass, options(while_away=both))).runtime_data
    await away_for_a_week(hass, manager)
    await manager._reconcile_away_setpoints()
    assert target(hass, "climate.kitchen") == 12
    await select_mode(hass, "home")
    assert target(hass, "climate.kitchen") == 25


async def test_a_preset_device_taken_out_of_the_settings_is_only_put_back(hass, house):
    entry = await setup(hass, options(while_away={"away_preset": "eco"}))
    await away_for_a_week(hass, entry.runtime_data)
    assert hass.states.get(VENT).attributes["preset_mode"] == "eco"
    hass.config_entries.async_update_entry(entry, options=options(while_away={"preset_climates": [], "away_preset": None}))
    await settle(hass)
    manager = entry.runtime_data
    await manager._hold_presets()
    assert hass.states.get(VENT).attributes["preset_mode"] == "eco"
    await select_mode(hass, "home")
    assert hass.states.get(VENT).attributes["preset_mode"] == "manual"


@pytest.mark.parametrize(
    ("status", "out"),
    [
        ("OL", False), ("OL CHRG LB", False), ("OB DISCHRG", True), ("OB DISCHRG LB", True), ("LB", True),
        ("Online", False), ("Online, Battery Charging", False), ("Online, Battery Needs Replacement", False),
        ("Online, High Battery", False), ("On Battery, Battery Discharging", True), ("On Battery, Low Battery", True),
        ("ONBATT", True), ("Battery", True), ("unavailable", False),
    ],
)  # fmt: skip
async def test_what_counts_as_a_power_cut(hass, house, status, out):
    hass.states.async_set("sensor.ups", status)
    manager = (await setup(hass, options(alerts={"power_sensor": "sensor.ups"}))).runtime_data
    assert manager._power_out() is out


async def test_a_power_cut_is_told_once_and_so_is_the_end(hass, house):
    hass.states.async_set("sensor.ups", "OL")
    await away_for_a_week(hass, (await setup(hass, options(alerts={"power_sensor": "sensor.ups"}))).runtime_data)
    before = len(house.messages)
    for state in ("OB DISCHRG", "OB DISCHRG LB", "OL CHRG LB", "OL CHRG", "OL"):
        hass.states.async_set("sensor.ups", state)
        await settle(hass)
    assert titles(house, before) == ["Power cut", "Power back"]


async def test_what_was_deleted_mid_trip_is_named_once(hass, house):
    entry = await setup(hass)
    await away_for_a_week(hass, entry.runtime_data)
    hass.states.async_remove("climate.kitchen")
    kept = [t for t in THERMOSTATS if t != "climate.kitchen"]
    hass.config_entries.async_update_entry(entry, options=options(heating={"thermostats": kept}))
    await settle(hass)
    await select_mode(hass, "home")
    assert "No longer in Home Assistant, so not put back: climate.kitchen (was 25" in house.messages[-1]["message"]
    assert not any(entry.runtime_data.saved.values())


@pytest.mark.parametrize("why", ["still chosen", "in the registry"])
async def test_what_only_failed_to_load_is_kept(hass, house, why):
    entry = await setup(hass)
    await away_for_a_week(hass, entry.runtime_data)
    hass.states.async_remove("climate.kitchen")
    if why == "in the registry":
        er.async_get(hass).async_get_or_create("climate", "test", "k", suggested_object_id="kitchen")
        kept = [t for t in THERMOSTATS if t != "climate.kitchen"]
        hass.config_entries.async_update_entry(entry, options=options(heating={"thermostats": kept}))
        await settle(hass)
    await select_mode(hass, "home")
    assert entry.runtime_data.saved["setpoints"] == {"climate.kitchen": 25.0}


async def test_home_during_the_clean_leaves_a_shared_switch_on(hass, house):
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    assert hass.states.get("switch.night_mode").state == "off"
    manager.data["clean"] = {"phase": "cleaning", "at": dt_util.now().isoformat(), "switches": {"switch.night_mode": "off"}}
    await select_mode(hass, "home")
    await manager._finish_clean(manager.data["clean"])
    assert hass.states.get("switch.night_mode").state == "on"
    assert "clean" not in manager.data


async def test_stopping_a_recording_leaves_no_write_behind(hass, house, hass_storage):
    entry = await setup(hass)
    manager = entry.runtime_data
    manager.data["recording"] = "today"
    manager.days["recording"] = {"day": "2026-05-14", "lights": {}}
    await manager.async_set_recording("off")
    assert manager.days == {} and manager.day_store._data is not None
    await hass.config_entries.async_unload(entry.entry_id)
    assert manager.day_store._data is None  # nothing left to overwrite a day imported after a reload


async def test_the_options_form_refuses_what_cannot_work_and_has_the_words_for_it(hass, house):
    import json
    from pathlib import Path

    import custom_components.away_assistant as component

    words = json.loads((Path(component.__file__).parent / "strings.json").read_text())
    entry = await setup(hass)
    cases = {
        "climate_twice": {"while_away": {"preset_climates": ["climate.kitchen"]}},
        "switch_twice": {"while_away": {"switches_off_with_presets": ["switch.night_mode"]}},
        "select_option_missing": {"while_away": {"select_option": ""}},
        "preset_missing": {"while_away": {"away_preset": ""}},
        "number_value_missing": {"while_away": {"numbers": ["number.offset"]}},
        "clean_needs_vacuum": {"before_return": {"clean_start": "button.clean"}},
        "unknown_notify": {"basics": {"notify_services": ["notify.nobody"]}},
    }
    from custom_components.away_assistant.config_flow import validate

    for error, change in cases.items():
        assert error in validate(hass, options(**change)).values(), error
        assert error in words["options"]["error"] and error in words["config"]["error"]
    assert validate(hass, options()) == {}
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == "form"
    assert words["options"]["error"] == words["config"]["error"]


# Promises the design makes that nothing else checked.


async def test_what_to_put_back_is_on_disk_before_anything_changes(hass, house, hass_storage):
    entry = await setup(hass)
    seen = []

    async def climate(call):
        if not seen:
            seen.append(hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]["saved"]["setpoints"])
        await house.climate(call)

    hass.services.async_register("climate", "set_temperature", climate)
    await away_for_a_week(hass, entry.runtime_data)
    assert seen == [{k: v[0] for k, v in THERMOSTATS.items()}]


async def test_never_above_a_rooms_own_setpoint_nor_below_what_it_accepts(hass, house):
    house._update("climate.bedroom", temperature=15)
    house._update("climate.kitchen", min_temp=18)
    await away_for_a_week(hass, (await setup(hass)).runtime_data)
    assert [target(hass, t) for t in THERMOSTATS] == [17, 18, 15]


async def test_switches_and_selects_leave_the_store_only_once_they_are_back_and_are_retried(hass, house):
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)

    async def lost(call):
        house.calls.append(("lost", dict(call.data)))

    hass.services.async_register("switch", "turn_on", lost)
    hass.services.async_register("input_select", "select_option", lost)
    house.ignore.add("climate.kitchen")
    await select_mode(hass, "home")
    assert manager.saved["switches"] == {"switch.night_mode": "on"}
    assert manager.saved["selects"] == {"input_select.heating_schedule": "normal"}
    assert "Not put back yet" in house.messages[-1]["message"]
    hass.services.async_register("switch", "turn_on", house.switch)
    hass.services.async_register("input_select", "select_option", house.select)
    house.ignore.clear()
    await manager._tick_devices(dt_util.now(), False)
    assert target(hass, "climate.kitchen") == 17
    await manager._tick_devices(dt_util.now(), True)
    assert hass.states.get("switch.night_mode").state == "on"
    assert hass.states.get("input_select.heating_schedule").state == "normal"
    assert target(hass, "climate.kitchen") == 25
    assert not any(manager.saved.values())


async def test_a_room_that_missed_the_warm_up_is_tried_again(hass, house):
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    house.ignore.add("climate.kitchen")
    await select_mode(hass, "coming_home")
    house.ignore.clear()
    await manager._tick_devices(dt_util.now(), True)
    assert target(hass, "climate.kitchen") == 25


async def test_the_robot_silences_movement_but_never_a_door(hass, house):
    hass.states.async_set("vacuum.robot", "docked")
    await away_for_a_week(hass, (await setup(hass, options(alerts={"vacuum": "vacuum.robot"}))).runtime_data)
    hass.states.async_set("vacuum.robot", "cleaning")
    await settle(hass)
    before = len(house.messages)
    hass.states.async_set("binary_sensor.hall_motion", "on", {"friendly_name": "Hall motion"})
    await settle(hass)
    assert titles(house, before) == []
    hass.states.async_set("binary_sensor.front_door", "on", {"friendly_name": "Front door"})
    await settle(hass)
    assert titles(house, before) == ["A door opened"]


async def test_a_lasting_fault_and_a_lost_connection_alert(hass, house):
    hass.states.async_set("binary_sensor.heat_pump", "off", {"friendly_name": "Heat pump"})
    hass.states.async_set("binary_sensor.bridge", "on", {"friendly_name": "Bridge"})
    alerts = {"fault_sensors": ["binary_sensor.heat_pump"], "connectivity_sensors": ["binary_sensor.bridge"]}
    manager = (await setup(hass, options(alerts=alerts))).runtime_data
    await away_for_a_week(hass, manager)
    hass.states.async_set("binary_sensor.heat_pump", "on", {"friendly_name": "Heat pump"})
    hass.states.async_set("binary_sensor.bridge", "off", {"friendly_name": "Bridge"})
    before, now = len(house.messages), dt_util.now()
    await durations(hass, manager, now, now + timedelta(minutes=4))
    assert titles(house, before) == []
    await durations(hass, manager, now + timedelta(minutes=6), now + timedelta(minutes=16))
    assert titles(house, before) == ["Heat pump: fault", "Bridge offline"]


async def test_a_return_time_that_passes_without_a_warm_up_is_told_once(hass, house):
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    manager.plan = None
    before, late = len(house.messages), manager.return_at + timedelta(minutes=1)
    await manager._check_warm_up_due(late)
    await manager._check_warm_up_due(late + timedelta(minutes=1))
    assert titles(house, before) == ["Away Assistant: return time passed"]
