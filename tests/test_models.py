"""Parsing of API payloads into models."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import date, datetime
from typing import Any

import pytest

from custom_components.planet_fitness.api import (
    Balance,
    CheckIn,
    Club,
    ClubSummary,
    CrowdProfile,
    FeeSchedule,
    MembershipInfo,
)
from custom_components.planet_fitness.api.models import (
    WEEKDAYS,
    DayHours,
    Holiday,
    HolidayDate,
    _date,
    _minutes,
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("00:00", 0),
        ("05:30", 330),
        ("23:59", 1439),
        ("24:00", 1440),
        ("24:01", None),
        ("09:45:30", 585),
        ("-1:00", None),
        ("noon", None),
        ("ab:cd", None),
        (None, None),
        (930, None),
    ],
)
def test_clock_times_become_minutes_after_midnight(value: Any, expected: int | None) -> None:
    assert _minutes(value) == expected


def test_dates_ignore_a_time_of_day() -> None:
    assert _date("2024-01-05T10:00:00Z") == date(2024, 1, 5)
    assert _date("2024-01-05") == date(2024, 1, 5)
    assert _date("soon") is None
    assert _date(None) is None
    assert _date(20240105) is None


@pytest.mark.parametrize(
    ("opens", "closes", "status", "closed"),
    [
        ("05:00", "22:00", "open", False),
        ("05:00", "22:00", "24hrs", False),
        ("05:00", "22:00", None, False),
        ("05:00", "22:00", "closed", True),
        ("05:00", "22:00", "CLOSED", True),
        (None, "22:00", "open", True),
        ("05:00", None, "open", True),
        (None, None, "open", True),
        (None, None, "closed", True),
    ],
)
def test_a_day_is_closed_without_both_times_or_when_marked_closed(
    opens: str | None, closes: str | None, status: str | None, closed: bool
) -> None:
    data = {"dayOfWeek": 2, "opens": opens, "closes": closes, "status": status}
    day = DayHours.from_api(data)
    assert day is not None and day.closed is closed


def test_day_hours_map_every_field() -> None:
    day = DayHours.from_api({"dayOfWeek": "3", "opens": "05:15", "closes": "21:45", "status": "open"})
    assert day == DayHours(3, 315, 1305, "open")


@pytest.mark.parametrize("day", [0, 8, "x", None])
def test_a_day_outside_the_week_is_dropped(day: Any) -> None:
    assert DayHours.from_api({"dayOfWeek": day, "opens": "05:00", "closes": "22:00"}) is None
    assert DayHours.from_api({"opens": "05:00", "closes": "22:00"}) is None


def test_the_first_and_last_day_of_the_week_are_kept() -> None:
    assert DayHours.from_api({"dayOfWeek": 1, "opens": "05:00", "closes": "22:00"}) is not None
    assert DayHours.from_api({"dayOfWeek": 7, "opens": "05:00", "closes": "22:00"}) is not None


@pytest.mark.parametrize(
    ("opens", "closes", "status", "expected"),
    [
        (None, None, "24hrs", (0, 1440)),
        (None, None, "open", (None, None)),
        (None, None, None, (None, None)),
        (None, "22:00", "24hrs", (None, 1320)),
        ("05:00", None, "24hrs", (300, None)),
        ("05:00", "22:00", "24hrs", (300, 1320)),
        ("00:00", "24:00", "24hrs", (0, 1440)),
    ],
)
def test_a_24_hour_status_without_times_means_all_day(
    opens: str | None, closes: str | None, status: str | None, expected: tuple[int | None, int | None]
) -> None:
    day = DayHours.from_api({"dayOfWeek": 5, "opens": opens, "closes": closes, "status": status})
    assert day is not None and (day.opens, day.closes) == expected


def test_a_holiday_date_maps_every_field() -> None:
    holiday = HolidayDate.from_api(
        {"date": "2026-12-14T00:00:00Z", "opens": "07:30", "closes": "15:45", "status": "open", "action": "Closes at"}
    )
    assert holiday == HolidayDate(date(2026, 12, 14), 450, 945, "open", "Closes at")
    assert holiday.has_hours and not holiday.closed
    assert HolidayDate.from_api({"date": "garbage"}) is None
    assert HolidayDate.from_api({}) is None


@pytest.mark.parametrize(
    ("opens", "closes", "has_hours"),
    [("07:00", "15:00", True), ("07:00", None, False), (None, "15:00", False), (None, None, False)],
)
def test_a_holiday_date_has_hours_only_with_both_times(opens: str | None, closes: str | None, has_hours: bool) -> None:
    holiday = HolidayDate.from_api({"date": "2026-12-15", "opens": opens, "closes": closes})
    assert holiday is not None and holiday.has_hours is has_hours


def test_a_closed_holiday_arrives_with_no_times_and_a_closed_status() -> None:
    holiday = HolidayDate.from_api(
        {"date": "2026-12-15", "action": "Closed", "status": "closed", "opens": None, "closes": None}
    )
    assert holiday == HolidayDate(date(2026, 12, 15), None, None, "closed", "Closed")
    assert holiday.closed and not holiday.has_hours


def test_a_holiday_date_is_closed_by_its_status() -> None:
    closed = HolidayDate.from_api({"date": "2026-12-15", "status": "closed"})
    open_ = HolidayDate.from_api({"date": "2026-12-15", "status": "open"})
    unmarked = HolidayDate.from_api({"date": "2026-12-15"})
    assert closed is not None and closed.closed
    assert open_ is not None and not open_.closed
    assert unmarked is not None and not unmarked.closed


def test_a_holiday_keeps_its_name_lines_and_dates() -> None:
    holiday = Holiday.from_api(
        {
            "holidayName": "Example Day",
            "line1": "First line",
            "line2": "",
            "line3": "Third line",
            "dates": [{"date": "2026-12-15", "status": "closed"}, {"date": "bad"}, {"date": "2026-12-16"}],
        }
    )
    assert holiday.name == "Example Day"
    assert holiday.lines == ("First line", "Third line")
    assert [d.day for d in holiday.dates] == [date(2026, 12, 15), date(2026, 12, 16)]
    all_lines = Holiday.from_api({"line1": "A", "line2": "B", "line3": "C"})
    assert all_lines.lines == ("A", "B", "C")
    assert all_lines.name == "" and all_lines.dates == ()


def club_payload() -> dict[str, Any]:
    return {
        "pfxClubId": "pfx:clubs:00000000-0000-4000-8000-0000000000aa",
        "pfClubId": "1234",
        "name": "Example North",
        "status": "OPEN",
        "slug": "example-north",
        "timezone": "America/Chicago",
        "location": {
            "latitude": "39.25",
            "longitude": "-94.75",
            "address": {"city": "Example City", "stateCode": "MO"},
        },
        "occupancyPercentage": 37,
        "hours": {
            "description": "Open all week",
            "hours": [
                {"dayOfWeek": 1, "opens": "05:00", "closes": "22:30", "status": "open"},
                {"dayOfWeek": 9, "opens": "05:00", "closes": "22:30"},
                {"dayOfWeek": 2, "opens": "06:00", "closes": "20:00", "status": "open"},
            ],
        },
        "content": {
            "holidayHours": [
                {"holidayName": "Example Day", "line1": "L1", "dates": [{"date": "2026-12-15", "action": "Closed"}]},
                {"holidayName": "Other Day"},
            ]
        },
    }


def test_a_club_maps_every_field() -> None:
    club = Club.from_api(club_payload())
    assert club.club_id == "pfx:clubs:00000000-0000-4000-8000-0000000000aa"
    assert club.pf_club_id == "1234"
    assert club.name == "Example North"
    assert club.status == "OPEN"
    assert club.slug == "example-north"
    assert club.timezone == "America/Chicago"
    assert (club.city, club.state) == ("Example City", "MO")
    assert (club.latitude, club.longitude) == (39.25, -94.75)
    assert club.occupancy_percentage == 37
    assert club.hours_description == "Open all week"
    assert [(h.day_of_week, h.opens, h.closes) for h in club.hours] == [(1, 300, 1350), (2, 360, 1200)]
    assert [h.name for h in club.holidays] == ["Example Day", "Other Day"]
    assert club.holidays[0].lines == ("L1",)
    assert club.holidays[0].dates[0].action == "Closed"
    assert club.operating


def test_a_club_with_only_an_id_has_defaults() -> None:
    club = Club.from_api({"pfxClubId": "pfx:clubs:x", "location": None, "hours": None, "content": None})
    assert club.name == "Planet Fitness"
    assert club.pf_club_id is None and club.status is None and club.slug is None and club.timezone is None
    assert club.city is None and club.state is None and club.latitude is None and club.longitude is None
    assert club.occupancy_percentage is None and club.hours_description is None
    assert club.hours == () and club.holidays == ()
    assert Club.from_api({"pfxClubId": "pfx:clubs:x", "location": {"latitude": "1.5"}}).city is None
    assert Club.from_api({"pfxClubId": "pfx:clubs:x", "name": ""}).name == "Planet Fitness"


@pytest.mark.parametrize(("status", "operating"), [(None, True), ("OPEN", True), ("open", True), ("PRESALE", False)])
def test_only_open_clubs_are_operating(status: str | None, operating: bool) -> None:
    assert Club.from_api({"pfxClubId": "pfx:clubs:x", "status": status}).operating is operating


def test_a_club_summary_maps_every_field() -> None:
    summary = ClubSummary.from_api(
        {
            "pfxClubId": "pfx:clubs:summary",
            "name": "Example South",
            "location": {"address": {"city": "Example Town", "stateCode": "KS"}},
            "distance": "1609.5",
        }
    )
    assert summary == ClubSummary("pfx:clubs:summary", "Example South", "Example Town", "KS", 1609.5)
    bare = ClubSummary.from_api({"pfxClubId": "pfx:clubs:bare"})
    assert bare == ClubSummary("pfx:clubs:bare", "Planet Fitness", None, None, None)
    assert ClubSummary.from_api({"pfxClubId": "x", "name": "", "location": None}).name == "Planet Fitness"


def test_every_weekday_name_maps_to_its_index() -> None:
    rows = [{"weekDay": name, "hourOfDay": 7, "visits": float(i)} for i, name in enumerate(WEEKDAYS)]
    profile = CrowdProfile.from_api({"maxCapacity": 100, "crowdHistory": rows})
    assert profile.visits == {(i, 7): float(i) for i in range(7)}
    assert WEEKDAYS == ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY")


def test_crowd_rows_that_do_not_fit_are_ignored() -> None:
    rows: list[dict[str, Any]] = [
        {"weekDay": "monday", "hourOfDay": 0, "visits": 1.0},
        {"weekDay": "TUESDAY", "hourOfDay": 23, "visits": 2.0},
        {"weekDay": "FUNDAY", "hourOfDay": 5, "visits": 3.0},
        {"weekDay": "WEDNESDAY", "hourOfDay": "5", "visits": 3.0},
        {"weekDay": "WEDNESDAY", "hourOfDay": 24, "visits": 3.0},
        {"weekDay": "WEDNESDAY", "hourOfDay": -1, "visits": 3.0},
        {"weekDay": "WEDNESDAY", "hourOfDay": 5, "visits": None},
        {"weekDay": "WEDNESDAY", "hourOfDay": 5, "visits": "many"},
        {"hourOfDay": 5, "visits": 3.0},
        {"weekDay": "THURSDAY", "visits": 3.0},
    ]
    profile = CrowdProfile.from_api({"maxCapacity": 100, "crowdHistory": rows})
    assert profile.visits == {(0, 0): 1.0, (1, 23): 2.0}


def test_a_crowd_profile_without_a_capacity_has_no_typical_percent() -> None:
    row = {"weekDay": "MONDAY", "hourOfDay": 9, "visits": 5.0}
    profile = CrowdProfile.from_api({"crowdHistory": [row]})
    assert profile.max_capacity == 0
    assert profile.typical_percent(0, 9) is None
    assert CrowdProfile.from_api({"maxCapacity": None}).max_capacity == 0
    assert CrowdProfile.from_api({"maxCapacity": 60.0}).max_capacity == 60


def test_typical_percent_is_a_share_of_capacity() -> None:
    profile = CrowdProfile(1, {(0, 9): 0.5})
    assert profile.typical_percent(0, 9) == 50.0
    assert profile.typical_percent(0, 10) is None
    assert CrowdProfile(200, {(2, 18): 30.0}).typical_percent(2, 18) == 15.0


def test_a_check_in_reads_the_first_timestamp_present() -> None:
    all_three = {
        "localTimestamp": "2026-11-07T06:30:15.987654",
        "dateTime": "2026-11-07T07:00:00Z",
        "historyDate": "2026-11-07T08:00:00Z",
        "clubName": "Example Central",
    }
    check_in = CheckIn.from_api(all_three)
    assert check_in == CheckIn(datetime(2026, 11, 7, 6, 30, 15), "Example Central")
    assert check_in is not None and check_in.key == "2026-11-07T06:30:15"
    assert CheckIn.from_api({"dateTime": "2026-11-07T07:00:00Z", "historyDate": "2026-11-07T08:00:00Z"}) == CheckIn(
        datetime(2026, 11, 7, 7, 0), None
    )
    assert CheckIn.from_api({"historyDate": "2026-11-07T08:00:00Z"}) == CheckIn(datetime(2026, 11, 7, 8, 0), None)
    offset = CheckIn.from_api({"localTimestamp": "2026-11-07T06:30:00+00:00"})
    assert offset == CheckIn(datetime(2026, 11, 7, 6, 30), None)
    assert CheckIn.from_api({"localTimestamp": "", "dateTime": "2026-11-07T07:00:00Z"}) == CheckIn(
        datetime(2026, 11, 7, 7, 0), None
    )


@pytest.mark.parametrize(
    "data",
    [{}, {"localTimestamp": 5}, {"localTimestamp": "yesterday"}, {"localTimestamp": "2026-11-07T06:30:00_"}],
)
def test_a_check_in_without_a_usable_timestamp_is_dropped(data: dict[str, Any]) -> None:
    assert CheckIn.from_api(data) is None


def test_a_fee_schedule_maps_every_field() -> None:
    schedule = FeeSchedule.from_api(
        {
            "monthlyFee": {"amount": "11.5", "billingDay": 7},
            "annualFee": {"amount": 22.5, "billingMonth": 4, "billingDay": 9},
            "nextPayment": {"amount": 33.5, "date": "2026-12-10T00:00:00Z"},
        }
    )
    assert schedule == FeeSchedule(11.5, 7, 22.5, 4, 9, 33.5, date(2026, 12, 10))
    assert FeeSchedule.from_api({}) == FeeSchedule(None, None, None, None, None, None, None)


def test_a_balance_maps_every_field() -> None:
    balance = Balance.from_api(
        {"payableBalance": "4.5", "processingBalance": 2, "isOverdue": True, "inDraftPeriod": True}
    )
    assert balance == Balance(4.5, 2.0, True, True)
    assert Balance.from_api({}) == Balance(None, None, False, False)


def test_a_membership_maps_every_date() -> None:
    info = MembershipInfo.from_api(
        {"sinceDate": "2020-01-02", "beginDate": "2021-03-04", "expirationDate": "2027-05-07T00:00:00Z"}
    )
    assert info == MembershipInfo(date(2020, 1, 2), date(2021, 3, 4), date(2027, 5, 7))
    assert MembershipInfo.from_api({}) == MembershipInfo(None, None, None)


def sample_models() -> list[Any]:
    club = club_payload()
    return [
        DayHours.from_api({"dayOfWeek": 1, "opens": "05:00", "closes": "22:00"}),
        HolidayDate.from_api({"date": "2026-12-15"}),
        Holiday.from_api({"holidayName": "Example Day"}),
        Club.from_api(club),
        ClubSummary.from_api({"pfxClubId": "x"}),
        CrowdProfile.from_api({"maxCapacity": 10}),
        CheckIn.from_api({"localTimestamp": "2026-11-07T06:30:00"}),
        FeeSchedule.from_api({}),
        Balance.from_api({}),
        MembershipInfo.from_api({}),
    ]


@pytest.mark.parametrize("model", sample_models(), ids=lambda m: type(m).__name__)
def test_models_are_frozen_and_slotted(model: Any) -> None:
    field_name = next(iter(model.__dataclass_fields__))
    with pytest.raises(FrozenInstanceError):
        setattr(model, field_name, None)
    assert not hasattr(model, "__dict__")
