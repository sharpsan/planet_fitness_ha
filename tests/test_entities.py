"""Entity ids and device info, clock-driven states, availability, attributes and the check-in event's bookkeeping."""

from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, time, timedelta
from unittest.mock import MagicMock

from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState, ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.planet_fitness import binary_sensor, calendar, event, sensor
from custom_components.planet_fitness.api import (
    CheckIn,
    Club,
    CrowdProfile,
    DayHours,
    MembershipInfo,
    PlanetFitnessError,
)
from custom_components.planet_fitness.const import DOMAIN
from custom_components.planet_fitness.entity import PlanetFitnessClubEntity
from custom_components.planet_fitness.sensor import _next_annual

from .conftest import HOME_ID, OTHER_ID, SUBJECT, load, make_token

NOW = "2026-11-07 18:20:00-06:00"  # Saturday evening, Central time
EVENT = "event.planet_fitness_membership_check_in"
CALENDAR = "calendar.planet_fitness_membership_visits"
MEMBERSHIP = "planet_fitness_membership"


@pytest.fixture(autouse=True)
def frozen(freezer: FrozenDateTimeFactory) -> FrozenDateTimeFactory:
    freezer.move_to(NOW)
    return freezer


async def setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def advance(hass: HomeAssistant, frozen: FrozenDateTimeFactory, **delta: float) -> None:
    frozen.tick(timedelta(**delta))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


def state(hass: HomeAssistant, entity_id: str) -> str:
    return hass.states.get(entity_id).state


def stop_polling(entry: MockConfigEntry) -> None:
    """Leave only the clock: no refresh can write a state between ticks."""
    for coordinator in entry.runtime_data.clubs.values():
        coordinator.update_interval = None
        coordinator._unschedule_refresh()


# ---- unique ids, devices and persisted keys ---------------------------------

CLUB_KEYS = {
    "sensor": (
        "crowd_level",
        "estimated_people",
        "capacity",
        "crowd_status",
        "typical_crowd",
        "quietest_time_today",
        "crowd_trend",
        "next_closing",
        "next_opening",
    ),
    "binary_sensor": ("open", "busier_than_usual"),
}
ACCOUNT_KEYS = {
    "sensor": (
        "last_check_in",
        "check_ins_this_week",
        "check_ins_this_month",
        "check_ins_this_year",
        "total_check_ins",
        "weekly_streak",
        "member_since",
        "next_payment_amount",
        "next_payment_date",
        "monthly_fee",
        "annual_fee",
        "balance_due",
    ),
    "binary_sensor": ("checked_in", "checked_in_today", "payment_overdue"),
    "event": ("check_in",),
    "calendar": ("visits",),
}


async def test_every_entity_keeps_its_released_unique_id(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock
) -> None:
    await setup(hass, config_entry)
    registry = er.async_get(hass)
    found = {(e.domain, e.unique_id) for e in er.async_entries_for_config_entry(registry, config_entry.entry_id)}
    expected = {
        (domain, f"email|test-member_pfx:clubs:00000000-0000-4000-8000-000000000001_{key}")
        for domain, keys in CLUB_KEYS.items()
        for key in keys
    } | {(domain, f"email|test-member_{key}") for domain, keys in ACCOUNT_KEYS.items() for key in keys}
    assert found == expected
    assert len(expected) == 11 + 17


async def test_devices_keep_their_identifiers_and_details(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock
) -> None:
    await setup(hass, config_entry)
    registry = dr.async_get(hass)
    devices = dr.async_entries_for_config_entry(registry, config_entry.entry_id)
    assert {frozenset(d.identifiers) for d in devices} == {
        frozenset({(DOMAIN, "email|test-member_pfx:clubs:00000000-0000-4000-8000-000000000001")}),
        frozenset({(DOMAIN, "email|test-member")}),
    }
    club = registry.async_get_device_by_identifier((DOMAIN, f"{SUBJECT}_{HOME_ID}"), config_entry.entry_id)
    assert (club.name, club.manufacturer, club.model) == ("Example Central", "Planet Fitness", "Club")
    assert club.entry_type is dr.DeviceEntryType.SERVICE
    membership = registry.async_get_device_by_identifier((DOMAIN, SUBJECT), config_entry.entry_id)
    assert (membership.name, membership.manufacturer, membership.model) == (
        "Planet Fitness membership",
        "Planet Fitness",
        "Membership",
    )
    assert membership.entry_type is dr.DeviceEntryType.SERVICE
    assert membership.configuration_url is None


async def test_an_entry_saved_with_the_released_keys_loads_with_its_options_and_clubs(
    hass: HomeAssistant, mock_client: MagicMock
) -> None:
    await hass.config.async_set_time_zone("America/Chicago")
    token = make_token()
    entry = MockConfigEntry(
        domain="planet_fitness",
        title="Planet Fitness",
        unique_id=SUBJECT,
        data={"token": token},
        options={"low_threshold": 10, "high_threshold": 20, "busier_factor": 1.5, "visit_minutes": 90},
        subentries_data=[
            ConfigSubentryData(
                data={"club_id": OTHER_ID}, subentry_type="club", title="Example North", unique_id=OTHER_ID
            )
        ],
    )
    busy_club = Club.from_api({**load("home_club"), "occupancyPercentage": 52})
    mock_client.async_get_home_club.return_value = busy_club
    mock_client.async_get_crowd_profile.return_value = CrowdProfile(300, {(5, 18): 120.0})  # 40% on Saturdays at 6 PM
    good = mock_client.async_get_check_ins.side_effect

    async def with_visit(start: date, end: date) -> list[CheckIn]:
        return [CheckIn(datetime(2026, 11, 7, 17, 10), "Example Central"), *await good(start, end)]

    mock_client.async_get_check_ins.side_effect = with_visit
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert state(hass, "sensor.example_north_crowd_level") == "41"  # the club subentry
    assert state(hass, "sensor.example_central_crowd_status") == "high"  # 52 against 10 and 20
    assert state(hass, "binary_sensor.example_central_busier_than_usual") == "off"  # 52 is under 40 * 1.5
    assert hass.states.get(CALENDAR).attributes["end_time"] == "2026-11-07 18:40:00"  # 17:10 and 90 minutes


@pytest.mark.parametrize(("percent", "status"), [(24, "low"), (25, "moderate"), (49, "moderate"), (50, "high")])
async def test_crowd_levels_change_at_25_and_50_percent_without_saved_options(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, percent: int, status: str
) -> None:
    club = Club.from_api({**load("home_club"), "occupancyPercentage": percent})
    mock_client.async_get_home_club.return_value = club
    assert not config_entry.options
    await setup(hass, config_entry)
    assert state(hass, "sensor.example_central_crowd_status") == status


async def test_the_visit_is_an_hour_long_without_saved_options(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock
) -> None:
    await hass.config.async_set_time_zone("America/Chicago")
    good = mock_client.async_get_check_ins.side_effect

    async def with_visit(start: date, end: date) -> list[CheckIn]:
        return [CheckIn(datetime(2026, 11, 7, 18, 0), "Example Central"), *await good(start, end)]

    mock_client.async_get_check_ins.side_effect = with_visit
    await setup(hass, config_entry)
    assert hass.states.get(CALENDAR).attributes["end_time"] == "2026-11-07 19:00:00"


async def test_history_goes_back_no_further_than_the_year_planet_fitness_opened(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock
) -> None:
    since = date(1900, 1, 1)  # a placeholder
    mock_client.async_get_membership_info.return_value = MembershipInfo(since, since, None)
    await setup(hass, config_entry)
    windows = [call.args for call in mock_client.async_get_check_ins.await_args_list]
    assert windows[-1][0] == date(1992, 1, 1)


async def test_history_goes_back_at_most_40_years_without_a_join_date(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock
) -> None:
    mock_client.async_get_membership_info.return_value = MembershipInfo(None, None, None)

    async def every_year_has_a_visit(start: date, end: date) -> list[CheckIn]:
        return [CheckIn(datetime.combine(start + timedelta(days=1), time(9, 0)), "Example Central")]

    mock_client.async_get_check_ins.side_effect = every_year_has_a_visit
    await setup(hass, config_entry)
    windows = [call.args for call in mock_client.async_get_check_ins.await_args_list]
    assert len([w for w in windows if (w[1] - w[0]).days == 364]) == 40


async def test_the_crowd_trend_needs_15_minutes_of_samples(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    await setup(hass, config_entry)
    busier = Club.from_api({**load("home_club"), "occupancyPercentage": 40})
    mock_client.async_get_club.side_effect = lambda club_id: busier
    trend = "sensor.example_central_crowd_trend"
    await advance(hass, frozen, minutes=5, seconds=1)
    await advance(hass, frozen, minutes=5, seconds=1)
    assert state(hass, trend) == "unknown"
    await advance(hass, frozen, minutes=5, seconds=1)
    assert state(hass, trend) == "rising"


# ---- clock-driven states ----------------------------------------------------------


def club_with_hours(*hours: DayHours) -> Club:
    return replace(Club.from_api(load("home_club")), hours=hours, holidays=())


SUNDAY = DayHours(7, 7 * 60, 19 * 60, "open")


async def test_open_and_next_times_follow_the_clock_between_polls(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    frozen.move_to("2026-11-07 06:50:00-06:00")
    mock_client.async_get_home_club.return_value = club_with_hours(DayHours(6, 7 * 60, 7 * 60 + 30, "open"), SUNDAY)
    await setup(hass, config_entry)
    stop_polling(config_entry)
    polls = mock_client.async_get_club.await_count
    open_id = "binary_sensor.example_central_open"
    closing = "sensor.example_central_next_closing"
    opening = "sensor.example_central_next_opening"
    typical = "sensor.example_central_typical_crowd_now"
    assert [state(hass, e) for e in (open_id, closing, opening, typical)] == [
        "off",
        "2026-11-07T13:30:00+00:00",
        "2026-11-07T13:00:00+00:00",
        "7.7",
    ]

    await advance(hass, frozen, minutes=10, seconds=1)  # 7:00:01, the first tick after it opens
    assert [state(hass, e) for e in (open_id, closing, opening, typical)] == [
        "on",
        "2026-11-07T13:30:00+00:00",
        "2026-11-08T13:00:00+00:00",
        "9.5",
    ]

    await advance(hass, frozen, minutes=15)
    await advance(hass, frozen, minutes=15)  # 7:30:01
    assert [state(hass, e) for e in (open_id, closing, opening)] == [
        "off",
        "2026-11-09T01:00:00+00:00",
        "2026-11-08T13:00:00+00:00",
    ]
    assert mock_client.async_get_club.await_count == polls


async def test_the_quietest_time_moves_on_with_the_clock_between_polls(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    frozen.move_to("2026-11-07 11:50:00-06:00")
    other = Club.from_api(load("club_other"))
    mock_client.async_get_home_club.return_value = replace(club_with_hours(*other.hours), name="Example Central")
    await setup(hass, config_entry)
    stop_polling(config_entry)
    quietest = "sensor.example_central_quietest_time_today"
    assert state(hass, quietest) == "2026-11-07T18:00:00+00:00"  # 12:00
    await advance(hass, frozen, minutes=10, seconds=1)  # 12:00:01
    assert state(hass, quietest) == "2026-11-07T19:00:00+00:00"  # 1 PM


# ---- availability ----------------------------------------------------------------------

NEEDS_HISTORY = (
    "sensor.planet_fitness_membership_last_check_in",
    "sensor.planet_fitness_membership_check_ins_this_week",
    "sensor.planet_fitness_membership_check_ins_this_month",
    "sensor.planet_fitness_membership_check_ins_this_year",
    "sensor.planet_fitness_membership_total_check_ins",
    "sensor.planet_fitness_membership_weekly_streak",
    "binary_sensor.planet_fitness_membership_checked_in_today",
)
NEEDS_NO_HISTORY = (
    "sensor.planet_fitness_membership_member_since",
    "sensor.planet_fitness_membership_next_payment_amount",
    "sensor.planet_fitness_membership_next_payment_date",
    "sensor.planet_fitness_membership_monthly_fee",
    "sensor.planet_fitness_membership_annual_fee",
    "sensor.planet_fitness_membership_balance_due",
    "binary_sensor.planet_fitness_membership_checked_in",
    "binary_sensor.planet_fitness_membership_payment_overdue",
)


async def test_only_the_history_entities_wait_for_the_history(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock
) -> None:
    mock_client.async_get_check_ins.side_effect = PlanetFitnessError("HTTP 503", status=503)
    await setup(hass, config_entry)
    assert {e: state(hass, e) for e in NEEDS_HISTORY} == dict.fromkeys(NEEDS_HISTORY, "unavailable")
    assert not {e for e in NEEDS_NO_HISTORY if state(hass, e) == "unavailable"}
    assert state(hass, "sensor.planet_fitness_membership_monthly_fee") == "15.0"
    assert state(hass, "binary_sensor.planet_fitness_membership_checked_in") == "off"


async def test_every_membership_entity_is_unavailable_while_check_in_status_cant_be_read(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    await setup(hass, config_entry)
    account = [
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), config_entry.entry_id)
        if HOME_ID not in e.unique_id
    ]
    assert len(account) == 17
    assert not {e for e in account if state(hass, e) == "unavailable"}
    mock_client.async_get_current_checkin.side_effect = PlanetFitnessError("HTTP 503", status=503)
    await advance(hass, frozen, minutes=11)
    assert {e: state(hass, e) for e in account} == dict.fromkeys(account, "unavailable")
    assert state(hass, "sensor.example_central_crowd_level") == "23"  # the clubs are unaffected
    mock_client.async_get_current_checkin.side_effect = None
    mock_client.async_get_current_checkin.return_value = None
    await advance(hass, frozen, minutes=11)
    assert not {e for e in account if state(hass, e) == "unavailable"}


# ---- units, options and attributes -----------------------------------------------------


async def test_units_options_and_attributes(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock
) -> None:
    await setup(hass, config_entry)

    def attributes(entity_id: str) -> dict:
        return hass.states.get(entity_id).attributes

    assert attributes("sensor.example_central_crowd_level")["unit_of_measurement"] == "%"
    assert attributes("sensor.example_central_typical_crowd_now")["unit_of_measurement"] == "%"
    assert attributes("sensor.example_central_estimated_people")["unit_of_measurement"] == "people"
    assert attributes("sensor.example_central_capacity")["unit_of_measurement"] == "people"
    assert attributes("sensor.example_central_crowd_status")["options"] == ["low", "moderate", "high"]
    assert attributes("sensor.example_central_crowd_trend")["options"] == ["rising", "steady", "falling"]
    for key in ("next_payment_amount", "monthly_fee", "annual_fee", "balance_due"):
        assert attributes(f"sensor.planet_fitness_membership_{key}")["unit_of_measurement"] == "USD"
    assert attributes("binary_sensor.example_central_open")["upcoming_holidays"] == [
        {
            "name": "Thanksgiving",
            "details": ["11/25/2026: Closes at 8:00 PM", "11/26/2026: Closed", "11/27/2026: Reopens at 6:00 AM"],
        }
    ]


def test_the_typical_day_is_kept_out_of_the_recorder() -> None:
    assert sensor.ClubSensor._unrecorded_attributes == frozenset({"today"})


def test_an_annual_billing_date_needs_both_a_month_and_a_day() -> None:
    today = date(2026, 11, 7)
    assert _next_annual(None, 5, today) is None
    assert _next_annual(3, None, today) is None
    assert _next_annual(0, 0, today) is None
    assert _next_annual(3, 15, today) == date(2027, 3, 15)


async def test_a_visit_without_a_club_name_is_listed_as_planet_fitness(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock
) -> None:
    await hass.config.async_set_time_zone("America/Chicago")
    good = mock_client.async_get_check_ins.side_effect

    async def with_visit(start: date, end: date) -> list[CheckIn]:
        return [CheckIn(datetime(2026, 11, 7, 18, 0), None), *await good(start, end)]

    mock_client.async_get_check_ins.side_effect = with_visit
    await setup(hass, config_entry)
    assert hass.states.get(CALENDAR).attributes["message"] == "Planet Fitness"
    result = await hass.services.async_call(
        "calendar",
        "get_events",
        {
            "entity_id": CALENDAR,
            "start_date_time": "2026-11-07T00:00:00-06:00",
            "end_date_time": "2026-11-08T00:00:00-06:00",
        },
        blocking=True,
        return_response=True,
    )
    assert [e["summary"] for e in result[CALENDAR]["events"]] == ["Planet Fitness"]


@pytest.mark.parametrize("module", [binary_sensor, calendar, event, sensor])
def test_platforms_update_all_their_entities_at_once(module: object) -> None:
    assert module.PARALLEL_UPDATES == 0


@pytest.mark.parametrize(
    "description",
    [
        binary_sensor.CLUB_BINARY_SENSORS[0],
        binary_sensor.ACCOUNT_BINARY_SENSORS[0],
        sensor.CLUB_SENSORS[0],
        sensor.ACCOUNT_SENSORS[0],
    ],
)
def test_entity_descriptions_are_frozen(description: object) -> None:
    with pytest.raises(FrozenInstanceError):
        description.key = "other"
    with pytest.raises(FrozenInstanceError):
        description.value_fn = None


# ---- the check-in event ------------------------------------------------------------------


def event_entity(hass: HomeAssistant) -> event.CheckInEvent:
    return hass.data["event"].get_entity(EVENT)


async def test_the_newest_visit_at_startup_is_remembered_for_the_next_restart(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock
) -> None:
    await setup(hass, config_entry)
    stored = event_entity(hass).extra_restore_state_data.as_dict()
    assert stored["known_until"] == "2026-11-05T06:30:00-06:00"
    assert state(hass, EVENT) == "unknown"


async def test_a_visit_that_fired_doesnt_fire_again_when_the_club_time_zone_changes(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    await setup(hass, config_entry)
    good = mock_client.async_get_check_ins.side_effect

    async def with_visit(start: date, end: date) -> list[CheckIn]:
        return [CheckIn(datetime(2026, 11, 7, 18, 25), "Example Central"), *await good(start, end)]

    mock_client.async_get_check_ins.side_effect = with_visit
    mock_client.async_get_current_checkin.return_value = {"club": "x"}
    await advance(hass, frozen, minutes=11)
    fired_at = state(hass, EVENT)
    assert fired_at != "unknown"
    assert hass.states.get(EVENT).attributes["check_in_time"] == "2026-11-07T18:25:00-06:00"

    west = Club.from_api({**load("home_club"), "timezone": "America/Los_Angeles"})
    mock_client.async_get_club.side_effect = lambda club_id: west
    await advance(hass, frozen, minutes=5, seconds=1)  # the club's refresh, not the account's
    frozen.tick(timedelta(seconds=1))
    token = {**config_entry.data["token"], "access_token": "rotated"}
    hass.config_entries.async_update_entry(config_entry, data={**config_entry.data, "token": token})
    await hass.async_block_till_done()
    assert state(hass, EVENT) == fired_at


def test_only_the_sensors_that_follow_the_clock_tick() -> None:
    assert PlanetFitnessClubEntity._time_sensitive is False
    assert [s.key for s in sensor.CLUB_SENSORS if s.time_sensitive] == [
        "typical_crowd",
        "quietest_time_today",
        "next_closing",
        "next_opening",
    ]


async def test_sensors_suggest_how_many_decimals_to_show(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock
) -> None:
    await setup(hass, config_entry)
    registry = er.async_get(hass)

    def precision(entity_id: str) -> int | None:
        return registry.async_get(entity_id).options.get("sensor", {}).get("suggested_display_precision")

    assert precision("sensor.example_central_typical_crowd_now") == 0
    for key in ("next_payment_amount", "monthly_fee", "annual_fee", "balance_due"):
        assert precision(f"sensor.planet_fitness_membership_{key}") == 2


async def test_a_visit_loaded_late_is_remembered_without_firing(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    await setup(hass, config_entry)
    good = mock_client.async_get_check_ins.side_effect
    earlier_today = CheckIn(datetime(2026, 11, 7, 10, 0), "Example Central")  # before Home Assistant started

    async def with_visit(start: date, end: date) -> list[CheckIn]:
        return [earlier_today, *await good(start, end)]

    mock_client.async_get_check_ins.side_effect = with_visit
    await advance(hass, frozen, minutes=61)
    assert state(hass, "sensor.planet_fitness_membership_total_check_ins") == "9"
    assert state(hass, EVENT) == "unknown"
    assert event_entity(hass).extra_restore_state_data.as_dict()["known_until"] == "2026-11-07T10:00:00-06:00"


async def test_a_visit_that_ends_now_is_not_the_calendars_current_event(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock
) -> None:
    await hass.config.async_set_time_zone("America/Chicago")
    good = mock_client.async_get_check_ins.side_effect

    async def with_visit(start: date, end: date) -> list[CheckIn]:
        return [CheckIn(datetime(2026, 11, 7, 17, 20), "Example Central"), *await good(start, end)]  # ends at NOW

    mock_client.async_get_check_ins.side_effect = with_visit
    await setup(hass, config_entry)
    assert hass.data["calendar"].get_entity(CALENDAR).event is None
