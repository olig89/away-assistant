import pytest

from custom_components.away_assistant.core import comfort
from custom_components.away_assistant.core.comfort import Room, arrival, at_start, fit_stretch, goal, hours_for, left, usual

# A real warm-up of a house with floor heating: the mean gap to usual, every 4 h.
RECORDED = [4.66, 4.11, 3.5, 2.74, 2.31, 1.69, 1.36, 1.48, 1.5, 1.59, 1.34, 1.24, 1.09, 0.97, 0.84, 0.72, 0.58, 0.51, 0.68]


def days(*means, count=24):
    return {f"2027-02-{i + 1:02d}": [m, count] for i, m in enumerate(means)}


def test_usual_needs_three_days_and_ignores_an_odd_one():
    assert usual({}) is None
    assert usual(days(22, 22)) is None
    assert usual(days(22, 22.2, 29)) == 22.2
    assert usual({**days(22, 22.2), "2027-02-09": [22.1, 3]}) is None  # too few readings that day


def test_readings_are_averaged_per_day_and_old_days_go():
    kept = {}
    for day in range(1, 21):
        for value in (20, 22):
            comfort.add_reading(kept, f"2027-02-{day:02d}", value)
    assert len(kept) == comfort.USUAL_DAYS and min(kept) == "2027-02-07"
    assert kept["2027-02-20"] == [21, 2]


@pytest.mark.parametrize(
    ("setpoint", "usually", "expected"),
    [(21, None, 21), (21, 24, 23.5), (25, 24, 23.5), (21, 29, 25), (21, 12, 19)],
)
def test_the_goal_is_usual_less_people_within_reason(setpoint, usually, expected):
    assert goal(setpoint, usually) == expected


@pytest.mark.parametrize("kind", comfort.KINDS)
def test_the_gap_shrinks_and_short_trips_recover_sooner(kind):
    assert left(kind, 0, 7) == pytest.approx(1)
    assert left(kind, 12, 7) > left(kind, 24, 7) > left(kind, 72, 7) > 0
    assert left(kind, 24, 1) < left(kind, 24, 10)


def test_a_recorded_warm_up_is_predicted_from_its_first_day():
    readings = [(i * 4.0, gap) for i, gap in enumerate(RECORDED)]
    hourly = [(float(h), readings[h // 4][1] + (readings[h // 4 + 1][1] - readings[h // 4][1]) * (h % 4) / 4) for h in range(25)]
    stretch = fit_stretch(hourly, comfort.FLOOR, 7)
    assert 1 < stretch < 1.6
    predicted = RECORDED[0] * left(comfort.FLOOR, 72, 7, stretch)
    assert predicted == pytest.approx(RECORDED[-1], abs=0.3)


def test_stretch_stays_put_without_enough_to_go_by():
    assert fit_stretch([], comfort.FLOOR, 7) == 1
    assert fit_stretch([(0, 4), (1, 3.9), (2, 3.8)], comfort.FLOOR, 7) == 1
    assert fit_stretch([(h, 0.5) for h in range(20)], comfort.FLOOR, 7) == 1


def test_a_house_slower_than_the_shape_gets_a_longer_stretch():
    slow = [(h, 5 * left(comfort.FLOOR, h, 7, 2.0)) for h in range(30)]
    assert fit_stretch(slow, comfort.FLOOR, 7) == pytest.approx(2, abs=0.25)


def test_cooling_goes_on_to_the_away_temperature():
    assert at_start(20, -0.05, 20, 17) == 19
    assert at_start(20, -0.05, 200, 17) == 17
    assert at_start(16, -0.05, 20, 17) == 16  # below it already: held
    assert at_start(20, 0.2, 20, 17) == 20  # a sunny day isn't a trend


def test_arrival():
    cold = Room(17, 22)
    assert 17 < arrival(cold, comfort.FLOOR, 7, since=0, until=24) < arrival(cold, comfort.FLOOR, 7, since=0, until=72) < 22
    assert arrival(Room(23, 22), comfort.FLOOR, 7, since=0, until=24) == 23
    # Half-way there, the rest of the way is what the shape says.
    gap = 5 * left(comfort.FLOOR, 24, 7)
    late = arrival(Room(22 - gap, 22), comfort.FLOOR, 7, since=24, until=72)
    assert late == pytest.approx(arrival(cold, comfort.FLOOR, 7, since=0, until=72))


def test_hours_for():
    assert hours_for(0.4, comfort.FLOOR, 7) == 0
    assert 50 < hours_for(5, comfort.FLOOR, 7) < 120
    assert hours_for(5, comfort.AIR, 7) < hours_for(5, comfort.RADIATORS, 7) < hours_for(5, comfort.FLOOR, 7)
    assert hours_for(60, comfort.FLOOR, 30, stretch=3) is None
