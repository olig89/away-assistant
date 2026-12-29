"""Alerts that must not go quiet, checks that must not reassure without readings, and houses unlike the usual one."""

from copy import deepcopy
from datetime import timedelta

import pytest

from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from custom_components.away_assistant.const import DOMAIN

from .conftest import OPTIONS, THERMOSTATS
from .test_modes import select_mode, setup, target
from .test_safety import away_for_a_week


def options(**sections):
    out = deepcopy(OPTIONS)
    for section, values in sections.items():
        out.setdefault(section, {}).update(values)
    return out


def titles(house, since=0):
    return [m["title"] for m in house.messages[since:]]


async def settle(hass):
    await hass.async_block_till_done(wait_background_tasks=True)


async def durations(hass, manager, *moments):
    for moment in moments:
        manager._check_durations(moment)
        await settle(hass)


def broken_phone(hass, tries):
    async def fail(call):
        tries.append(call.data["title"])
        raise RuntimeError("no internet")

    hass.services.async_register("notify", "phone", fail)


async def cold_house(hass, house, *values, **more):
    sensors = [f"sensor.room_{i}" for i in range(len(values))]
    for entity_id, value in zip(sensors, values, strict=True):
        hass.states.async_set(entity_id, value, {"friendly_name": "Temperature"})
    manager = (await setup(hass, options(heating={"temperature_sensors": sensors}, **more))).runtime_data
    await away_for_a_week(hass, manager)
    return manager


async def test_an_alert_nobody_got_is_sent_again_soon_and_a_lasting_one_every_three_hours(hass, house):
    manager = await cold_house(hass, house, "12")
    tries = []
    broken_phone(hass, tries)
    now = dt_util.now()
    await durations(hass, manager, now, now + timedelta(minutes=31), now + timedelta(minutes=33), now + timedelta(minutes=36))
    assert tries == ["House getting cold: 12.0 °C"] * 2  # not every minute, not never
    hass.services.async_register("notify", "phone", house.notify)
    before = len(house.messages)
    await durations(hass, manager, now + timedelta(minutes=41), now + timedelta(minutes=60), now + timedelta(minutes=200))
    assert len(titles(house, before)) == 1
    await durations(hass, manager, now + timedelta(minutes=222))
    assert titles(house, before) == ["House getting cold: 12.0 °C"] * 2


async def test_a_message_waits_for_a_phone_that_is_off(hass, house):
    await away_for_a_week(hass, (await setup(hass)).runtime_data)
    assert house.messages[-1]["data"]["ttl"] == 86400


async def test_a_cold_room_that_stops_reporting_is_no_all_clear(hass, house):
    manager = await cold_house(hass, house, "12", "20")
    now = dt_util.now()
    await durations(hass, manager, now, now + timedelta(minutes=31))
    before = len(house.messages)
    hass.states.async_set("sensor.room_0", "unavailable")
    await durations(hass, manager, now + timedelta(minutes=32), now + timedelta(minutes=60))
    assert titles(house, before) == []
    assert "cold" in manager.data["alerted"]
    hass.states.async_set("sensor.room_0", "19")
    await durations(hass, manager, now + timedelta(minutes=61))
    assert titles(house, before) == ["All clear: the house is warm enough again"]
    assert "19.0 °C" in house.messages[-1]["message"]


async def test_a_hot_sensor_that_stops_reporting_is_no_all_clear(hass, house):
    hass.states.async_set("sensor.rack", "40", {"friendly_name": "Rack"})
    manager = await cold_house(hass, house, "20", alerts={"hot_sensors": ["sensor.rack"], "hot_threshold": 35})
    now = dt_util.now()
    await durations(hass, manager, now, now + timedelta(hours=1))
    assert titles(house)[-1] == "Rack hot: 40.0 °C"
    before = len(house.messages)
    hass.states.async_set("sensor.rack", "unavailable", {"friendly_name": "Rack"})
    await durations(hass, manager, now + timedelta(minutes=61))
    assert titles(house, before) == []
    hass.states.async_set("sensor.rack", "24", {"friendly_name": "Rack"})
    await durations(hass, manager, now + timedelta(minutes=62))
    assert titles(house, before) == ["All clear: Rack"]


async def test_everything_dropping_out_is_one_message_and_never_a_fine_house(hass, house):
    manager = await cold_house(hass, house, "20", "21", alerts={"fault_sensors": ["binary_sensor.fault"]})
    now = dt_util.now()
    watched = manager._watched()
    assert len(watched) == 2 + 3 + 1 + 2  # rooms, thermostats, the fault, movement and door
    for entity_id in watched:
        hass.states.async_set(entity_id, "unavailable")
    before = len(house.messages)
    await durations(hass, manager, now, now + timedelta(minutes=59), now + timedelta(minutes=61), now + timedelta(minutes=90))
    assert titles(house, before) == ["8 devices stopped reporting"]
    manager.data["away_since"] = (dt_util.utcnow() - timedelta(days=1)).isoformat()
    await manager._check_daily_report((now + timedelta(days=1)).replace(hour=9, minute=1))
    assert titles(house)[-1] == "House report: 8 devices not reporting"
    assert "?" not in house.messages[-1]["message"]
    for entity_id in watched:
        hass.states.async_set(entity_id, "20" if entity_id.startswith("sensor.") else "off")
    await durations(hass, manager, now + timedelta(minutes=95))
    assert not [k for k in (*manager.data["since"], *manager.data["alerted"]) if k.startswith("gone:")]


async def test_on_track_never_reassures_about_rooms_it_cannot_read(hass, house):
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    await select_mode(hass, "coming_home")
    manager.data["warmup_started"] = (dt_util.utcnow() - timedelta(days=3)).isoformat()
    for entity_id in THERMOSTATS:
        hass.states.async_set(entity_id, "unavailable")
    await manager._check_on_track(manager.return_at - timedelta(hours=1))
    assert titles(house)[-1] == "Warm-up not confirmed in 3 rooms"
    assert manager.on_track is False


async def test_on_track_waits_for_a_return_time_ahead_and_needs_thermostats(hass, house):
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    await select_mode(hass, "coming_home")
    before = len(house.messages)
    manager.data["return_at"] = (dt_util.utcnow() - timedelta(hours=1)).isoformat()
    await manager._check_on_track(dt_util.now())
    assert titles(house, before) == []


async def test_no_on_track_message_without_heating(hass, house):
    bare = options()
    bare["heating"] = {}
    manager = (await setup(hass, bare)).runtime_data
    await away_for_a_week(hass, manager)
    assert "Rooms" not in house.messages[-1]["message"]
    await select_mode(hass, "coming_home")
    assert "Setpoints" not in house.messages[-1]["message"] and "?" not in house.messages[-1]["message"]
    manager.data["warmup_started"] = (dt_util.utcnow() - timedelta(days=3)).isoformat()
    before = len(house.messages)
    await manager._check_on_track(manager.return_at - timedelta(minutes=1))
    assert titles(house, before) == []


async def test_movement_right_after_a_restart_alerts_but_not_while_the_robot_is_out(hass, house):
    hass.states.async_set("vacuum.robot", "docked")
    manager = (await setup(hass, options(alerts={"vacuum": "vacuum.robot"}))).runtime_data
    await away_for_a_week(hass, manager)
    now = dt_util.now()
    assert not manager._vacuum_quiet(now)  # it only just showed up as docked; it wasn't out
    hass.states.async_set("vacuum.robot", "unavailable")
    await settle(hass)
    assert not manager._vacuum_quiet(now)
    hass.states.async_set("vacuum.robot", "cleaning")
    await settle(hass)
    assert manager._vacuum_quiet(dt_util.now())
    hass.states.async_set("vacuum.robot", "unavailable")  # out of reach in the far corner
    await settle(hass)
    assert manager._vacuum_quiet(dt_util.now() + timedelta(minutes=80))
    assert not manager._vacuum_quiet(dt_util.now() + timedelta(minutes=91))
    hass.states.async_set("vacuum.robot", "docked")
    await settle(hass)
    assert manager._vacuum_quiet(dt_util.now() + timedelta(minutes=9))
    assert not manager._vacuum_quiet(dt_util.now() + timedelta(minutes=11))


async def test_our_own_clean_is_quiet_with_only_a_cleaning_sensor(hass, house):
    manager = (await setup(hass)).runtime_data
    manager.data["clean"] = {"phase": "cleaning", "at": dt_util.now().isoformat(), "switches": {}}
    assert manager._vacuum_quiet(dt_util.now())


async def test_a_placeholder_setpoint_is_neither_saved_nor_taken_as_put_back(hass, house):
    vent = "climate.ventilation"
    placeholder = {"preset_mode": "manual", "temperature": 0, "min_temp": 12, "friendly_name": "Ventilation"}
    hass.states.async_set(vent, "heat", placeholder)
    manager = (await setup(hass, options(while_away={"away_preset_temperature": 18}))).runtime_data
    await away_for_a_week(hass, manager)
    assert manager.saved["presets"] == {} and manager.saved["preset_temperatures"] == {}
    hass.states.async_set(vent, "heat", {**placeholder, "temperature": 21})
    manager._save_presets()
    assert manager.saved["preset_temperatures"] == {vent: 21}
    await manager._hold_presets()
    hass.states.async_set(vent, "heat", placeholder)  # a restart just before the presets are due
    manager.data["mode"] = "coming_home"
    await manager._restore_presets(wait=False)
    assert manager.saved["presets"] == {vent: "manual"}
    hass.states.async_set(vent, "heat", {**placeholder, "preset_mode": "holiday", "temperature": 18})
    await manager._restore_presets(wait=False)
    assert hass.states.get(vent).attributes["preset_mode"] == "manual"
    assert hass.states.get(vent).attributes["temperature"] == 21
    assert manager.saved["presets"] == {}


async def test_a_cover_opened_during_a_restart_is_closed(hass, house):
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    hass.states.async_set("cover.skylight", "unavailable")
    await settle(hass)
    hass.states.async_set("cover.skylight", "open", {"friendly_name": "Skylight"})
    await settle(hass)
    assert "Skylight open" in manager._current_faults()
    manager._check_covers()
    await settle(hass)
    assert hass.states.get("cover.skylight").state == "closed"
    assert titles(house)[-1] == "Skylight opened"


async def test_past_the_return_time_it_asks_once_and_the_replay_stops(hass, house):
    manager = (await setup(hass)).runtime_data
    await manager.async_use_day({"day": "2026-05-14", "lights": {"light.lamp": [[0, "off", None, None]]}})
    await away_for_a_week(hass, manager)
    await manager.async_set_value("lived_in", "on")
    await select_mode(hass, "coming_home")
    before = len(house.messages)
    due = dt_util.as_local(manager.return_at)
    hass.states.async_set("light.lamp", "on", {"brightness": 200})  # someone is in, whatever the phones say
    await manager.async_replay(due + timedelta(minutes=1))
    assert hass.states.get("light.lamp").state == "on"
    await manager.async_replay(due - timedelta(minutes=1))
    assert hass.states.get("light.lamp").state == "off"
    for minutes in (30, 61, 90, 600):
        await manager._check_late(due + timedelta(minutes=minutes))
    assert titles(house, before) == ["Away Assistant: are you home?"]
    assert house.messages[-1]["data"]["actions"][0]["action"] == "AWAY_ASSISTANT_HOME"


async def test_the_replay_gets_there_once_a_light_answers_again(hass, house):
    manager = (await setup(hass, options(lived_in={"replay_shift_minutes": 0}))).runtime_data
    await manager.async_use_day({"day": "2026-05-14", "lights": {"light.lamp": [[0, "off", None, None]]}})
    await away_for_a_week(hass, manager)
    await manager.async_set_value("lived_in", "on")
    hass.states.async_set("light.lamp", "on", {"brightness": 90})
    calls = []

    async def dead(call):
        calls.append(call)

    hass.services.async_register("light", "turn_off", dead)
    start = dt_util.now().replace(hour=20, minute=1, second=5)
    for minute in range(10):
        await manager.async_replay(start + timedelta(minutes=minute))
    assert len(calls) == 3
    hass.services.async_register("light", "turn_off", house.light)
    for minute in range(10, 16):
        await manager.async_replay(start + timedelta(minutes=minute))
    assert hass.states.get("light.lamp").state == "off"


@pytest.mark.parametrize("option", ["off", "preview"])
async def test_switching_the_replay_off_turns_off_what_it_turned_on(hass, house, option):
    hass.states.async_set("light.porch", "on")
    manager = (await setup(hass)).runtime_data
    await manager.async_use_day({"day": "2026-05-14", "lights": {"light.lamp": [[0, "on", 90, None]]}})
    await away_for_a_week(hass, manager)
    hass.states.async_set("light.porch", "on")  # not the replay's
    await manager.async_set_value("lived_in", "on")
    await manager.async_replay(dt_util.now())
    assert hass.states.get("light.lamp").state == "on"
    await manager.async_set_value("lived_in", option)
    await settle(hass)
    assert hass.states.get("light.lamp").state == "off"
    assert hass.states.get("light.porch").state == "on"


async def test_a_house_in_fahrenheit_is_refused_and_left_alone(hass, house):
    manager = (await setup(hass)).runtime_data
    hass.config.units = US_CUSTOMARY_SYSTEM
    calls = len(house.calls)
    with pytest.raises(ServiceValidationError):
        await manager.async_set_mode("away")
    assert manager.mode == "home" and len(house.calls) == calls


async def test_a_new_install_in_fahrenheit_is_refused(hass, house):
    hass.config.units = US_CUSTOMARY_SYSTEM
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert (result["type"], result["reason"]) == ("abort", "celsius_only")


async def test_a_thermostat_that_can_cool_is_left_alone(hass, house):
    attrs = dict(hass.states.get("climate.kitchen").attributes)
    hass.states.async_set("climate.kitchen", "cool", {**attrs, "temperature": 25})
    hass.states.async_set("climate.bedroom", "auto", {**attrs, "temperature": 24, "hvac_modes": ["auto", "cool", "heat"]})
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    assert (target(hass, "climate.living_room"), target(hass, "climate.kitchen"), target(hass, "climate.bedroom")) == (17, 25, 24)
    assert "because they can cool: " in house.messages[-1]["message"]
    await manager._reconcile_away_setpoints()
    assert (target(hass, "climate.kitchen"), target(hass, "climate.bedroom")) == (25, 24)


async def test_the_clean_waits_until_everyone_is_out(hass, house, monkeypatch):
    hass.states.async_set("binary_sensor.robot", "off")
    manager = (await setup(hass, options(before_return={"clean_start": "button.clean", "clean_sensor": "binary_sensor.robot"}))).runtime_data
    await away_for_a_week(hass, manager)
    hass.states.async_set("person.alex", "home")
    await select_mode(hass, "coming_home")
    assert manager.data.get("clean") is None and manager.data["clean_pending"]
    now = dt_util.now()
    await manager._check_clean(now)
    assert manager.data.get("clean") is None
    hass.states.async_set("person.alex", "not_home")
    await manager._check_clean(now + timedelta(minutes=5))
    assert manager.data.get("clean") is None  # a moment out isn't gone
    await manager._check_clean(now + timedelta(minutes=12))
    assert manager.data["clean"]["phase"] == "starting"
    assert "clean_pending" not in manager.data


async def test_a_clean_switch_that_is_gone_does_not_block_later_cleans(hass, house):
    manager = (await setup(hass)).runtime_data
    manager.data["clean"] = {"phase": "restore", "at": dt_util.now().isoformat(), "switches": {"switch.gone": "on"}}
    await manager._check_clean(dt_util.now())
    assert manager.data["clean"]["switches"] == {"switch.gone": "on"}
    manager.data["clean"]["restore_since"] = (dt_util.now() - timedelta(days=1, minutes=1)).isoformat()
    await manager._check_clean(dt_util.now())
    assert "clean" not in manager.data
    assert titles(house)[-1] == "Not switched back after the clean"


async def test_a_room_being_heated_is_not_a_cooling_sample(hass, house):
    manager = (await setup(hass)).runtime_data
    await away_for_a_week(hass, manager)
    attrs = hass.states.get("climate.kitchen").attributes
    hass.states.async_set("climate.kitchen", "heat", {**attrs, "hvac_action": "heating"})
    manager._sample(dt_util.now())
    assert set(manager.data["samples"][-1][2]) == {"climate.living_room", "climate.bedroom"}
    await manager.async_set_value("away_temperature", 15.0)
    assert manager.data["samples"] == []
