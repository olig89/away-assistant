"""Presets back later than the heating, the clean before the return, and the recorded day."""

import asyncio
from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch

import pytest

from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from custom_components.away_assistant.const import DOMAIN

from .conftest import OPTIONS, THERMOSTATS
from .test_modes import select_mode, setup, target

VENT = "climate.ventilation"
OFFSET = "input_number.heater_offset"
ROOMS = "input_select.heating_schedule"


def options(**sections):
    out = deepcopy(OPTIONS)
    for name, values in sections.items():
        out.setdefault(name, {}).update(values)
    return out


VENT_OPTIONS = options(while_away={"away_preset_temperature": 18, "numbers": [OFFSET], "number_value": 10})


@pytest.fixture
def ventilation(hass, house):
    async def set_value(call):
        house.calls.append(("input_number.set_value", dict(call.data)))
        if OFFSET not in house.ignore:
            house._update(OFFSET, str(call.data["value"]))

    hass.states.async_set(OFFSET, "5.0", {"friendly_name": "Heater offset"})
    hass.services.async_register("input_number", "set_value", set_value)
    return house


def vent(hass):
    state = hass.states.get(VENT)
    return state.attributes["preset_mode"], state.attributes["temperature"], float(hass.states.get(OFFSET).state)


async def away(hass, opts, hours=200):
    entry = await setup(hass, opts)
    manager = entry.runtime_data
    await manager.async_set_value("return_at", (dt_util.utcnow() + timedelta(hours=hours)).isoformat())
    await select_mode(hass, "away")
    return manager


async def test_presets_go_back_after_the_heating(hass, ventilation):
    manager = await away(hass, VENT_OPTIONS)
    assert vent(hass) == ("holiday", 18, 10)
    assert "✗" not in ventilation.messages[-1]["message"]
    await manager.async_set_value("preset_hours", 4.0)

    await select_mode(hass, "coming_home")
    assert target(hass, "climate.living_room") == 22
    assert vent(hass) == ("holiday", 18, 10)
    message = ventilation.messages[-1]["message"]
    assert "Ventilation on holiday until" in message and "Not put back" not in message

    due = manager.return_at - timedelta(hours=4)
    assert manager.presets_back_at == due
    await manager._check_presets(dt_util.as_local(due - timedelta(minutes=1)))
    assert vent(hass) == ("holiday", 18, 10)
    await manager._check_presets(dt_util.as_local(due + timedelta(minutes=1)))
    assert vent(hass) == ("manual", 21, 5)
    assert manager._presets_left() == []


async def test_presets_go_back_with_the_warm_up_by_default(hass, ventilation):
    await away(hass, VENT_OPTIONS)
    await select_mode(hass, "coming_home")
    assert vent(hass) == ("manual", 21, 5)


async def test_coming_home_early_puts_the_presets_back_at_once(hass, ventilation):
    manager = await away(hass, VENT_OPTIONS)
    await manager.async_set_value("preset_hours", 4.0)
    await select_mode(hass, "coming_home")
    await select_mode(hass, "home")
    assert vent(hass) == ("manual", 21, 5)


async def test_away_again_while_the_presets_wait_keeps_the_home_values(hass, ventilation):
    manager = await away(hass, VENT_OPTIONS)
    await manager.async_set_value("preset_hours", 4.0)
    await select_mode(hass, "coming_home")
    await select_mode(hass, "away")
    assert manager.saved["presets"] == {VENT: "manual"}
    assert manager.saved["preset_temperatures"] == {VENT: 21}
    assert manager.saved["numbers"] == {OFFSET: 5.0}


async def test_a_holiday_timer_that_runs_out_is_set_again(hass, ventilation):
    manager = await away(hass, VENT_OPTIONS)
    ventilation._update(VENT, preset_mode="manual", temperature=21)
    await manager._tick(dt_util.now().replace(minute=15))
    assert vent(hass) == ("holiday", 18, 10)
    assert manager.saved["presets"] == {VENT: "manual"}


async def test_a_number_that_never_takes_is_reported_and_kept(hass, ventilation):
    manager = await away(hass, VENT_OPTIONS)
    ventilation.ignore.add(OFFSET)
    await select_mode(hass, "coming_home")
    assert "Not put back yet: Heater offset" in ventilation.messages[-1]["message"]
    assert manager.saved["numbers"] == {OFFSET: 5.0}


async def test_only_selects_on_the_chosen_option_are_changed(hass, house):
    opts = options(while_away={"select_only_from": "live"})
    manager = await away(hass, opts)
    assert hass.states.get(ROOMS).state == "normal"
    assert manager.saved["selects"] == {}
    assert "✗" not in house.messages[-1]["message"]
    await select_mode(hass, "home")
    assert hass.states.get(ROOMS).state == "normal"


async def test_every_message_can_be_high_priority(hass, house):
    await away(hass, options(basics={"high_priority": True}))
    assert house.messages[-1]["data"]["priority"] == "high"


# ---------------------------------------------------------------- the clean

CLEAN = options(
    before_return={"clean_start": "button.deep_clean", "clean_sensor": "binary_sensor.cleaning", "clean_switches_off": ["switch.dnd"]},
    alerts={"vacuum": "vacuum.robot"},
)


@pytest.fixture
def robot(hass, house):
    async def press(call):
        house.calls.append(("button.press", dict(call.data)))

    hass.states.async_set("button.deep_clean", "unknown")
    hass.states.async_set("binary_sensor.cleaning", "off")
    hass.states.async_set("switch.dnd", "on", {"friendly_name": "Do not disturb"})
    hass.states.async_set("vacuum.robot", "docked", {"friendly_name": "Robot"})
    hass.services.async_register("button", "press", press)
    return house


async def test_the_clean_runs_once_and_puts_do_not_disturb_back(hass, robot):
    manager = await away(hass, CLEAN)
    assert robot.called("button.press") == []
    await select_mode(hass, "coming_home")
    assert len(robot.called("button.press")) == 1
    assert hass.states.get("switch.dnd").state == "off"
    now = dt_util.now()
    hass.states.async_set("binary_sensor.cleaning", "on")
    await manager._check_clean(now)
    assert robot.messages[-1]["title"] == "Clean started"
    # A restart: nothing reports, which isn't the same as finished.
    hass.states.async_set("binary_sensor.cleaning", "unavailable")
    await manager._check_clean(now + timedelta(minutes=20))
    await manager._check_clean(now + timedelta(minutes=30))
    assert robot.messages[-1]["title"] == "Clean started"
    hass.states.async_set("binary_sensor.cleaning", "off")
    await manager._check_clean(now + timedelta(minutes=60))
    assert hass.states.get("switch.dnd").state == "off"
    await manager._check_clean(now + timedelta(minutes=66))
    assert robot.messages[-1]["title"] == "Clean finished"
    assert hass.states.get("switch.dnd").state == "on"
    assert "clean" not in manager.data


async def test_a_clean_that_never_starts_is_urgent(hass, robot):
    manager = await away(hass, CLEAN)
    await select_mode(hass, "coming_home")
    await manager._check_clean(dt_util.now() + timedelta(minutes=11))
    assert robot.messages[-1]["title"] == "The clean didn't start"
    assert robot.messages[-1]["data"]["priority"] == "high"
    assert hass.states.get("switch.dnd").state == "on"


@pytest.mark.parametrize("why", ["off", "home", "out"])
async def test_no_clean_when_switched_off_someone_is_home_or_the_robot_is_out(hass, robot, why):
    manager = await away(hass, CLEAN)
    if why == "off":
        await manager.async_set_value("clean_before_return", False)
    elif why == "home":
        hass.states.async_set("person.alex", "home")
    else:
        hass.states.async_set("vacuum.robot", "error")
    await select_mode(hass, "coming_home")
    assert robot.called("button.press") == []
    assert hass.states.get("switch.dnd").state == "on"


# ---------------------------------------------------------------- the recorded day

LAMP = "light.lamp"


async def import_day(hass, rows):
    return await hass.services.async_call(
        DOMAIN, "import_day", {"day": "2026-05-14", "lights": {LAMP: rows}}, blocking=True, return_response=True
    )


async def test_an_imported_day_is_replayed_with_its_colours_and_survives_a_reload(hass, house):
    entry = await setup(hass, options(lived_in={"replay_shift_minutes": 0}))
    result = await import_day(
        hass, [["2026-05-14T00:00:00", "off", None, None], ["2026-05-14T18:00:00", "on", 90, 2700], ["2026-05-14T23:00:00", "off", None, None]]
    )
    assert result == {"day": "2026-05-14", "lights": 1, "not_chosen_in_settings": [], "chosen_but_not_in_day": []}
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    manager = entry.runtime_data
    assert (manager.recorded_day, manager.replay_source) == ("2026-05-14", "recorded_day")
    await manager.async_set_value("return_at", (dt_util.utcnow() + timedelta(days=9)).isoformat())
    await select_mode(hass, "away")
    await manager.async_set_value("lived_in", "on")
    await manager.async_replay(dt_util.now().replace(hour=19, minute=0))
    lamp = hass.states.get(LAMP)
    assert (lamp.state, lamp.attributes["brightness"], lamp.attributes["color_temp_kelvin"]) == ("on", 90, 2700)
    await manager.async_replay(dt_util.now().replace(hour=23, minute=30))
    assert hass.states.get(LAMP).state == "off"


async def test_a_broken_import_is_refused_and_changes_nothing(hass, house):
    entry = await setup(hass)
    with pytest.raises(ServiceValidationError):
        await import_day(hass, [["2026-05-14T00:00:00", "off"]])
    assert entry.runtime_data.recorded_day is None
    with pytest.raises(ServiceValidationError):
        await entry.runtime_data.async_set_replay_source("recorded_day")


async def test_recording_a_day_from_midnight_to_midnight(hass, house, freezer):
    midnight = dt_util.start_of_local_day() + timedelta(days=1)
    freezer.move_to(midnight - timedelta(hours=2))
    entry = await setup(hass)
    manager = entry.runtime_data
    await manager.async_set_recording("tomorrow")
    await manager._check_recording(dt_util.now())
    assert manager.recording == "tomorrow"
    freezer.move_to(midnight + timedelta(seconds=20))
    await manager._check_recording(dt_util.now())
    assert manager.recording == "today"

    async def until(end):
        while (at := dt_util.now() + timedelta(minutes=5)) < end:
            freezer.move_to(at.replace(second=20))
            await manager._check_recording(dt_util.now())
        freezer.move_to(end)

    await until(midnight + timedelta(hours=7))
    hass.states.async_set(LAMP, "off")
    await hass.async_block_till_done()
    await until(midnight + timedelta(hours=18))
    hass.states.async_set(LAMP, "on", {"brightness": 77, "color_mode": "hs", "hs_color": (30, 60)})
    await hass.async_block_till_done()
    await until(midnight + timedelta(days=1, seconds=20))
    await manager._check_recording(dt_util.now())
    assert manager.recording == "off"
    assert manager.recorded_day == midnight.date().isoformat()
    rows = manager.days["replay"]["lights"][LAMP]
    assert [r[1:] for r in rows] == [["on", 200, None], ["off", None, None], ["on", 77, [30.0, 60.0]]]
    assert [r[0] for r in rows] == [0, 7 * 3600, 18 * 3600]
    assert manager.replay_source == "recorded_day"


async def test_leaving_stops_a_recording(hass, house):
    entry = await setup(hass)
    manager = entry.runtime_data
    await manager.async_set_recording("tomorrow")
    await manager.async_set_value("return_at", (dt_util.utcnow() + timedelta(days=9)).isoformat())
    await select_mode(hass, "away")
    assert manager.recording == "off"
    with pytest.raises(ServiceValidationError):
        await manager.async_set_recording("tomorrow")


async def test_a_day_spent_away_steps_back_another_week(hass, house):
    manager = await away(hass, options(lived_in={"replay_shift_minutes": 0}))
    now = dt_util.now()
    manager.data["away_since"] = (now - timedelta(days=8)).isoformat()
    with patch("custom_components.away_assistant.manager.recorder_keep_days", return_value=30):
        assert (now - manager._days_ago_moment(now, 0)).days == 14
    with patch("custom_components.away_assistant.manager.recorder_keep_days", return_value=10):
        assert (now - manager._days_ago_moment(now, 0)).days == 7  # nothing older is kept


async def test_a_day_with_a_gap_is_dropped_and_the_old_one_kept(hass, house, freezer):
    midnight = dt_util.start_of_local_day() + timedelta(days=1)
    freezer.move_to(midnight - timedelta(hours=2))
    entry = await setup(hass)
    manager = entry.runtime_data
    await import_day(hass, [["2026-05-14T00:00:00", "on", 90, 2700]])
    await manager.async_set_recording("tomorrow")
    freezer.move_to(midnight + timedelta(seconds=20))
    await manager._check_recording(dt_util.now())
    freezer.move_to(midnight + timedelta(days=1, minutes=3))  # down since just after midnight
    await manager._check_recording(dt_util.now())
    assert (manager.recording, manager.recorded_day) == ("off", "2026-05-14")
    assert "wasn't recorded" in house.messages[-1]["title"]


# ---------------------------------------------------------------- a person changing the mode at a bad moment


async def test_home_while_the_rooms_are_being_held_keeps_the_home_setpoints(hass, house):
    """The tick is turning a room down again when someone picks Home: nothing may be turned down after it."""
    manager = await away(hass, OPTIONS)
    house._update("climate.living_room", temperature=19)
    started, go = asyncio.Event(), asyncio.Event()
    real = manager._set_away_setpoint

    async def slow(entity_id):
        started.set()
        await go.wait()
        await real(entity_id)

    with patch.object(manager, "_set_away_setpoint", slow):
        tick = hass.async_create_task(manager._tick(dt_util.now().replace(minute=15)))
        await started.wait()
        home = hass.async_create_task(manager.async_set_mode("home"))
        await asyncio.sleep(0)
        go.set()
        await asyncio.gather(tick, home)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert manager.mode == "home"
    assert [target(hass, e) for e in THERMOSTATS] == [v[0] for v in THERMOSTATS.values()]
    assert not any(manager.saved.values())


async def test_a_plan_overtaken_by_a_new_return_time_is_dropped(hass, house):
    manager = await away(hass, OPTIONS, hours=10)
    manager.data["warmup_mode"] = "calculated"
    started, go = asyncio.Event(), asyncio.Event()

    async def forecast(now, until):
        if not started.is_set():
            started.set()
            await go.wait()
        return 3.0

    with patch.object(manager, "_forecast_mean", forecast):
        old = hass.async_create_task(manager.async_plan())
        await started.wait()
        later = dt_util.utcnow() + timedelta(hours=500)
        await manager.async_set_value("return_at", later.isoformat())
        start = manager.plan.start
        go.set()
        await old
    assert manager.plan.start == start > dt_util.utcnow() + timedelta(hours=300)


async def test_away_again_during_the_warm_up_stays_away_until_a_new_return_time(hass, house):
    manager = await away(hass, OPTIONS, hours=10)  # within the 48 h warm-up
    await manager._tick(dt_util.now())
    await hass.async_block_till_done(wait_background_tasks=True)
    assert manager.mode == "coming_home"
    await select_mode(hass, "away")
    assert "set a new return time" in house.messages[-1]["message"]
    await manager._tick(dt_util.now())
    await hass.async_block_till_done(wait_background_tasks=True)
    assert manager.mode == "away"
    await manager.async_set_value("return_at", (dt_util.utcnow() + timedelta(hours=20)).isoformat())
    await manager._tick(dt_util.now())
    await hass.async_block_till_done(wait_background_tasks=True)
    assert manager.mode == "coming_home"


async def test_what_cannot_be_saved_is_left_alone_and_named(hass, ventilation):
    hass.states.async_set("switch.night_mode", "unknown", {"friendly_name": "Night mode"})
    hass.states.async_set(VENT, "unavailable", {"friendly_name": "Ventilation"})
    manager = await away(hass, VENT_OPTIONS)
    assert hass.states.get("switch.night_mode").state == "unknown"
    assert "Not saved (unavailable): Ventilation, Night mode" in ventilation.messages[-1]["message"]
    # Back mid-trip: saved, then set.
    hass.states.async_set(VENT, "heat", {"preset_mode": "manual", "temperature": 21, "friendly_name": "Ventilation"})
    await manager._tick(dt_util.now().replace(minute=15))
    assert vent(hass) == ("holiday", 18, 10)
    await select_mode(hass, "home")
    assert vent(hass) == ("manual", 21, 5)


async def test_a_restart_while_the_clean_starts_says_nothing(hass, robot):
    manager = await away(hass, CLEAN)
    await select_mode(hass, "coming_home")
    hass.states.async_set("binary_sensor.cleaning", "unavailable")
    before = len(robot.messages)
    await manager._check_clean(dt_util.now() + timedelta(minutes=15))
    assert len(robot.messages) == before and "clean" in manager.data
    assert hass.states.get("switch.dnd").state == "off"


async def test_a_long_preview_does_not_use_up_the_attempts(hass, house):
    entry = await setup(hass, options(lived_in={"replay_shift_minutes": 0}))
    await import_day(hass, [["2026-05-14T00:00:00", "on", 90, 2700]])
    manager = entry.runtime_data
    await manager.async_set_value("return_at", (dt_util.utcnow() + timedelta(days=9)).isoformat())
    await select_mode(hass, "away")
    await manager.async_set_value("lived_in", "preview")
    for _ in range(5):
        await manager.async_replay(dt_util.now())
    assert hass.states.get(LAMP).state == "off"
    await manager.async_set_value("lived_in", "on")
    await manager.async_replay(dt_util.now())
    assert hass.states.get(LAMP).state == "on"


async def test_removing_it_mid_clean_names_the_switch_to_put_back(hass, robot):
    await away(hass, CLEAN)
    await select_mode(hass, "coming_home")
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    with patch("homeassistant.components.persistent_notification.async_create") as note:
        await hass.config_entries.async_remove(entry.entry_id)
    assert "switch.dnd → on" in note.call_args[0][1]
