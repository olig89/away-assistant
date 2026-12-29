from datetime import datetime, timedelta, timezone

import pytest

from custom_components.away_assistant.core import clean, day
from custom_components.away_assistant.core.replay import Action, Actual, Change, plan_actions, state_at

MIDNIGHT = datetime(2026, 5, 14)
END = MIDNIGHT + timedelta(days=1)


def at(hours: float) -> datetime:
    return MIDNIGHT + timedelta(hours=hours)


def test_flicks_taps_and_radio_blips_are_dropped():
    changes = [
        Change(at(0), "off"),
        Change(at(8), "on", 100),
        Change(at(8.5), "off"),
        Change(at(8.5) + timedelta(seconds=60), "on", 120),  # off for a minute: a motion light flicking
        Change(at(9), "unavailable"),
        Change(at(9) + timedelta(seconds=30), "on", 120),  # a radio blip
        Change(at(10), "off"),
        Change(at(12), "on", 200),
        Change(at(12) + timedelta(seconds=20), "off"),  # tapped on and off
    ]
    tidy = day.tidy(changes, END)
    assert state_at(tidy, at(8.51)).state == "on"
    assert state_at(tidy, at(9.001)).state == "on"
    assert state_at(tidy, at(11)).state == "off"
    assert state_at(tidy, at(12) + timedelta(seconds=10)).state == "off"


def test_switched_off_at_the_wall_counts_as_off():
    tidy = day.tidy([Change(at(0), "on", 80), Change(at(13), "unavailable")], END)
    assert state_at(tidy, at(12)).state == "on"
    assert state_at(tidy, at(14)).state == "off"


def test_a_light_only_tapped_on_starts_the_day_off():
    tidy = day.tidy([Change(at(0), "on", 80), Change(at(0) + timedelta(seconds=5), "off")], END)
    assert state_at(tidy, at(0)).state == "off"


def test_the_day_wraps_round_at_midnight():
    assert day.moment("2026-05-14", datetime(2026, 7, 1, 0, 3), -5) == datetime(2026, 5, 14, 23, 58)
    assert day.moment("2026-05-14", datetime(2026, 7, 1, 23, 58), 5) == datetime(2026, 5, 14, 0, 3)
    assert day.moment("2026-05-14", datetime(2026, 7, 1, 18, 0), 0) == datetime(2026, 5, 14, 18, 0)


def test_an_import_becomes_rows_in_local_time():
    plus3 = timezone(timedelta(hours=3))
    stored = day.parse_import(
        "2026-05-14",
        {"light.a": [["2026-05-14T00:00:00+03:00", "off", None, 0], ["2026-05-14T15:30:00+00:00", "on", 180, [30, 60]]]},
        lambda d: d.astimezone(plus3),
    )
    assert stored == {"day": "2026-05-14", "lights": {"light.a": [[0.0, "off", None, None], [18.5 * 3600, "on", 180, [30, 60]]]}}
    evening = state_at(day.timelines(stored)["light.a"], at(19))
    assert (evening.state, evening.brightness, evening.hs, evening.color_temp_kelvin) == ("on", 180, (30.0, 60.0), None)


@pytest.mark.parametrize(
    "lights",
    [{}, {"light.a": [["2026-05-14T00:00:00", "on"]]}, {"light.a": [["2026-05-15T00:00:01", "on", 1, None]]}, {"light.a": [["noon", "on", 1, None]]}, {"light.a": [["2026-05-14T00:00:00", "on", "180", None]]}, {"light.a": [["2026-05-14T00:00:00", "on", 180, "red"]]}],
)
def test_a_broken_import_is_refused(lights):
    with pytest.raises(ValueError):
        day.parse_import("2026-05-14", lights, lambda d: d)


def test_colours_are_compared_and_replayed():
    wanted = {"light.a": Change(at(0), "on", 100, None, (30, 60))}
    assert plan_actions(wanted, {"light.a": Actual("off")}) == [Action("light.a", True, 100, None, (30, 60))]
    assert plan_actions(wanted, {"light.a": Actual("on", 100, None, (33, 62))}) == []
    assert plan_actions(wanted, {"light.a": Actual("on", 100, None, (120, 60))}) == [Action("light.a", True, None, None, (30, 60))]
    # 355 and 5 degrees are close; hue is meaningless on near-white.
    red = {"light.a": Change(at(0), "on", 100, None, (355, 90))}
    assert plan_actions(red, {"light.a": Actual("on", 100, None, (2, 90))}) == []
    white = {"light.a": Change(at(0), "on", 100, None, (10, 2))}
    assert plan_actions(white, {"light.a": Actual("on", 100, None, (200, 4))}) == []


def test_a_colour_only_light_is_not_resent_for_its_temperature():
    wanted = {"light.a": Change(at(0), "on", 100, 2700)}
    assert plan_actions(wanted, {"light.a": Actual("on", 100, None, (30, 60), has_color_temp=False)}) == []
    assert len(plan_actions(wanted, {"light.a": Actual("on", 100, None)})) == 1


@pytest.mark.parametrize(
    ("phase", "minutes", "cleaning", "error", "stopped", "result"),
    [
        (clean.STARTING, 1, False, False, None, None),
        (clean.STARTING, 1, True, False, None, clean.STARTED),
        (clean.STARTING, 10, False, False, None, clean.NOT_STARTED),
        (clean.STARTING, 1, False, True, None, clean.FAILED),
        (clean.CLEANING, 60, True, False, None, None),
        (clean.CLEANING, 60, False, False, 4, None),
        (clean.CLEANING, 60, False, False, 5, clean.FINISHED),
        (clean.CLEANING, 60, False, True, 1, clean.FAILED),
        (clean.CLEANING, 360, True, False, None, clean.OVERRUN),
    ],
)
def test_what_a_reading_of_the_robot_means(phase, minutes, cleaning, error, stopped, result):
    assert clean.outcome(phase, minutes, cleaning, error, stopped) == result
    if result:
        assert clean.message(result, "docked")[0]


def test_import_takes_yaml_booleans_and_refuses_other_states():
    from custom_components.away_assistant.core.day import parse_import

    rows = [["2026-05-14T18:00:00", True, 100, None], ["2026-05-14T23:00:00", False, None, None]]
    day = parse_import("2026-05-14", {"light.a": rows}, lambda at: at)
    assert [r[1] for r in day["lights"]["light.a"]] == ["on", "off"]
    for bad in ("True", "open", 1, None):
        with pytest.raises(ValueError):
            parse_import("2026-05-14", {"light.a": [["2026-05-14T18:00:00", bad, None, None]]}, lambda at: at)


def test_a_clean_without_a_vacuum_chosen_has_no_question_mark():
    from custom_components.away_assistant.core.clean import NOT_STARTED, OVERRUN, message

    assert "?" not in message(NOT_STARTED, None)[1] and "robot says" not in message(OVERRUN, None)[1]
    assert "(the robot says: docked)" in message(NOT_STARTED, "docked")[1]
