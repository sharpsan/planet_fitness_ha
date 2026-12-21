"""Insights: schedule horizon and exact-time edges, quietest time, day profile, trend span, frozen results."""

from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.planet_fitness import insights
from custom_components.planet_fitness.api import Club, CrowdProfile, DayHours, Holiday, HolidayDate

from .conftest import load

TZ = ZoneInfo("America/Chicago")
HOME = Club.from_api(load("home_club"))  # 24/7
REGULAR = Club.from_api(load("club_other"))  # Mon-Fri 05-23, Sat-Sun 07-19


def at(*args: int) -> datetime:
    return datetime(*args, tzinfo=TZ)


def closed_on(day: date) -> Holiday:
    return Holiday("Closure", (), (HolidayDate(day, None, None, "closed", None),))


def open_on(day: date) -> Holiday:
    return Holiday("Special", (), (HolidayDate(day, 0, 1440, "open", None),))


def test_a_club_is_open_at_its_opening_minute_and_closed_at_its_closing_minute() -> None:
    opening = insights.open_state(REGULAR, at(2026, 11, 7, 7, 0), TZ)  # Saturday 07-19
    assert opening is not None and opening.is_open
    assert opening.next_close == at(2026, 11, 7, 19, 0)

    closing = insights.open_state(REGULAR, at(2026, 11, 7, 19, 0), TZ)
    assert closing is not None and not closing.is_open
    assert closing.next_open == at(2026, 11, 8, 7, 0)
    assert closing.next_close == at(2026, 11, 8, 19, 0)

    before = insights.open_state(REGULAR, at(2026, 11, 7, 6, 59), TZ)
    assert before is not None and not before.is_open and before.next_open == at(2026, 11, 7, 7, 0)


def test_a_closure_beyond_the_scanned_days_is_not_reported() -> None:
    today = date(2026, 11, 7)
    beyond = replace(HOME, holidays=(closed_on(today + timedelta(days=32)),))
    state = insights.open_state(beyond, at(2026, 11, 7, 12, 0), TZ)
    assert state is not None and state.is_open
    assert state.next_close is None and state.next_open is None

    within = replace(HOME, holidays=(closed_on(today + timedelta(days=31)),))
    state = insights.open_state(within, at(2026, 11, 7, 12, 0), TZ)
    assert state is not None and state.next_close == at(2026, 12, 8, 0, 0)
    assert state.next_open is None


def test_an_opening_whose_end_is_at_the_edge_of_the_known_hours_has_no_closing_time() -> None:
    week = tuple(DayHours(day, None, None, "closed") for day in range(1, 8))
    club = replace(REGULAR, hours=week, holidays=(open_on(date(2026, 12, 8)),))
    state = insights.open_state(club, at(2026, 11, 7, 12, 0), TZ)
    assert state is not None and not state.is_open
    assert state.next_open == at(2026, 12, 8, 0, 0)
    assert state.next_close is None

    earlier = replace(club, holidays=(open_on(date(2026, 12, 7)),))
    state = insights.open_state(earlier, at(2026, 11, 7, 12, 0), TZ)
    assert state is not None and state.next_open == at(2026, 12, 7, 0, 0)
    assert state.next_close == at(2026, 12, 8, 0, 0)


def test_a_club_with_only_holiday_overrides_still_has_opening_intervals() -> None:
    club = replace(REGULAR, hours=(), holidays=(open_on(date(2026, 11, 9)),))
    intervals = insights.open_intervals(club, at(2026, 11, 7, 12, 0), TZ)
    assert intervals == [(at(2026, 11, 9, 0, 0), at(2026, 11, 10, 0, 0))]


def test_a_club_with_neither_hours_nor_holidays_has_no_intervals() -> None:
    club = replace(REGULAR, hours=(), holidays=())
    assert insights.open_intervals(club, at(2026, 11, 7, 12, 0), TZ) == []


def test_the_quietest_time_can_be_the_hour_a_club_opens() -> None:
    visits = {(5, hour): 50.0 for hour in range(24)}
    visits[(5, 7)] = 1.0  # Saturday, opening hour
    best = insights.quietest_time_today(CrowdProfile(100, visits), REGULAR, at(2026, 11, 7, 6, 30), TZ)
    assert best == at(2026, 11, 7, 7, 0)


def test_the_quietest_time_is_never_after_midnight() -> None:
    visits = {(5, hour): 50.0 for hour in range(24)}
    visits[(6, 24)] = 0.0
    best = insights.quietest_time_today(CrowdProfile(100, visits), HOME, at(2026, 11, 7, 20, 30), TZ)
    assert best == at(2026, 11, 7, 21, 0)


def test_the_quietest_time_for_a_club_without_hours_considers_every_remaining_hour() -> None:
    visits = {(5, hour): 50.0 for hour in range(24)}
    visits[(5, 23)] = 2.0
    club = replace(REGULAR, hours=())
    assert insights.quietest_time_today(CrowdProfile(100, visits), club, at(2026, 11, 7, 20, 30), TZ) == at(
        2026, 11, 7, 23, 0
    )


def test_the_day_profile_is_rounded_to_one_decimal() -> None:
    profile = CrowdProfile(300, {(2, 9): 100.0, (2, 10): 50.0, (2, 11): 3.0})
    day = insights.day_profile(profile, 2)
    assert day[9] == 33.3 and day[10] == 16.7 and day[11] == 1.0
    assert day[0] is None


def test_a_trend_needs_samples_at_least_fifteen_minutes_apart() -> None:
    now = at(2026, 11, 7, 18, 0)
    assert insights.crowd_trend([(now - timedelta(minutes=15), 20), (now, 30)], now) == "rising"
    assert insights.crowd_trend([(now - timedelta(minutes=14), 20), (now, 30)], now) is None


def test_results_are_frozen_and_carry_no_per_instance_dictionary() -> None:
    state = insights.OpenState(True, None, None)
    stats = insights.check_in_stats([], date(2026, 11, 7))
    for result, field in ((state, "is_open"), (stats, "total")):
        with pytest.raises(FrozenInstanceError):
            setattr(result, field, 5)
        assert not hasattr(result, "__dict__")
