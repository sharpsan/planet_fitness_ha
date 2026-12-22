"""The coordinators' schedules to the second: how many requests go out, and when."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import dataclasses
from datetime import date, datetime, timedelta
import logging
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.planet_fitness.api import (
    CheckIn,
    Club,
    CrowdProfile,
    MembershipInfo,
    PlanetFitnessError,
    PlanetFitnessRateLimitError,
)
from custom_components.planet_fitness.const import DOMAIN
from custom_components.planet_fitness.coordinator import (
    AccountCoordinator,
    AccountData,
    ClubCoordinator,
    ClubData,
    _update_error,
    club_timezone,
)

from .conftest import HOME_ID, SUBJECT, check_ins, load

NOW = "2026-11-07 18:20:00-06:00"  # Saturday evening, Central time
CHICAGO = "America/Chicago"


@pytest.fixture(autouse=True)
def frozen(freezer: FrozenDateTimeFactory) -> FrozenDateTimeFactory:
    freezer.move_to(NOW)
    return freezer


def make_account(
    hass: HomeAssistant, entry: MockConfigEntry, client: MagicMock, tz: str = CHICAGO
) -> AccountCoordinator:
    entry.add_to_hass(hass)
    return AccountCoordinator(hass, entry, client, lambda: dt_util.get_time_zone(tz))


def make_club(hass: HomeAssistant, entry: MockConfigEntry, client: MagicMock) -> ClubCoordinator:
    home = Club.from_api(load("home_club"))
    return ClubCoordinator(hass, entry, client, HOME_ID, initial=home)


class Clock:
    """Refreshes a coordinator at exact offsets from when it was created."""

    def __init__(self, coordinator: AccountCoordinator | ClubCoordinator, frozen: FrozenDateTimeFactory) -> None:
        self.coordinator = coordinator
        self.frozen = frozen
        self.start = dt_util.utcnow()

    async def at(self, seconds: float) -> None:
        self.frozen.move_to(self.start + timedelta(seconds=seconds))
        await self.coordinator.async_refresh()


HOUR = 3600
DAY = 24 * HOUR


def spans(client: MagicMock) -> list[int]:
    return [(c.args[1] - c.args[0]).days for c in client.async_get_check_ins.await_args_list]


def checks(client: MagicMock) -> int:
    return client.async_get_check_ins.await_count


def visits_api(visits: list[CheckIn], fail: Callable[[date, date], bool] | None = None):
    async def api(start: date, end: date) -> list[CheckIn]:
        if fail is not None and fail(start, end):
            raise PlanetFitnessError("HTTP 503", status=503)
        return [c for c in visits if start <= c.local_time.date() <= end]

    return api


# ---- pure helpers and data classes -----------------------------------------------------


def test_a_club_without_a_known_time_zone_uses_the_home_assistant_one() -> None:
    home = Club.from_api(load("home_club"))
    assert club_timezone(None) == dt_util.get_default_time_zone()
    assert club_timezone(dataclasses.replace(home, timezone=None)) == dt_util.get_default_time_zone()
    assert club_timezone(dataclasses.replace(home, timezone="Nowhere/Example")) == dt_util.get_default_time_zone()
    assert club_timezone(home) == ZoneInfo(CHICAGO)


def test_an_unexpected_api_error_becomes_a_failed_update_with_its_message() -> None:
    err = _update_error(PlanetFitnessError("HTTP 503", status=503))
    assert isinstance(err, UpdateFailed)
    assert "HTTP 503" in str(err)


def test_coordinator_data_is_immutable() -> None:
    home = Club.from_api(load("home_club"))
    data = ClubData(home, None, ())
    with pytest.raises(dataclasses.FrozenInstanceError):
        data.profile = CrowdProfile(1, {})  # type: ignore[misc]
    assert not hasattr(data, "__dict__")

    account = AccountData((), False, False, None, None, None, None, None, ())
    with pytest.raises(dataclasses.FrozenInstanceError):
        account.history_loaded = True  # type: ignore[misc]
    assert not hasattr(account, "__dict__")


# ---- club: trend samples, crowd profile, device link, schedule -----------------------------


async def test_trend_samples_cover_exactly_the_last_45_minutes(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    home = Club.from_api(load("home_club"))
    coordinator = make_club(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    start = dt_util.utcnow()
    await coordinator.async_refresh()
    assert coordinator.data.samples == ((start, 23),)

    mock_client.async_get_club.side_effect = None
    mock_client.async_get_club.return_value = dataclasses.replace(home, occupancy_percentage=None)
    await clock.at(5 * 60)
    assert coordinator.data.samples == ((start, 23),)  # no reading, no sample

    mock_client.async_get_club.return_value = dataclasses.replace(home, occupancy_percentage=30)
    await clock.at(45 * 60)
    assert coordinator.data.samples == ((start, 23), (start + timedelta(minutes=45), 30))  # 45 minutes old is in

    await clock.at(45 * 60 + 1)
    assert [s[1] for s in coordinator.data.samples] == [30, 30]  # a second past it is out


async def test_a_crowd_profile_is_fetched_daily(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    coordinator = make_club(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)
    profile = mock_client.async_get_crowd_profile
    assert profile.await_count == 1
    await clock.at(DAY - 1)
    assert profile.await_count == 1
    await clock.at(DAY)
    assert profile.await_count == 2


async def test_a_crowd_profile_without_rows_is_checked_again_after_an_hour(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    mock_client.async_get_crowd_profile.return_value = CrowdProfile(300, {})
    coordinator = make_club(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)
    profile = mock_client.async_get_crowd_profile
    await clock.at(10 * 60)
    assert profile.await_count == 1
    await clock.at(HOUR)
    assert profile.await_count == 2
    await clock.at(2 * HOUR)  # the second miss waits two hours
    assert profile.await_count == 2
    await clock.at(3 * HOUR)
    assert profile.await_count == 3


async def test_a_crowd_profile_outage_starts_again_at_an_hour_after_it_ends(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    good = mock_client.async_get_crowd_profile.return_value
    mock_client.async_get_crowd_profile.side_effect = PlanetFitnessError("HTTP 503", status=503)
    coordinator = make_club(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)
    mock_client.async_get_crowd_profile.side_effect = None
    mock_client.async_get_crowd_profile.return_value = good
    await clock.at(HOUR)
    assert mock_client.async_get_crowd_profile.await_count == 2

    mock_client.async_get_crowd_profile.side_effect = PlanetFitnessError("HTTP 503", status=503)
    await clock.at(HOUR + DAY)
    assert mock_client.async_get_crowd_profile.await_count == 3
    await clock.at(2 * HOUR + DAY)  # an hour after this failure, as for a first one
    assert mock_client.async_get_crowd_profile.await_count == 4


async def test_a_capacity_of_one_is_a_capacity(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock
) -> None:
    good = mock_client.async_get_crowd_profile.return_value
    mock_client.async_get_crowd_profile.return_value = CrowdProfile(1, dict(good.visits))
    coordinator = make_club(hass, config_entry, mock_client)
    await coordinator.async_refresh()
    assert coordinator.data.profile.max_capacity == 1


async def test_the_club_device_link_waits_for_the_device_and_keeps_a_page_it_has(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock
) -> None:
    config_entry.add_to_hass(hass)
    coordinator = make_club(hass, config_entry, mock_client)
    home = Club.from_api(load("home_club"))
    assert coordinator._link_device(home) is False  # no device yet

    registry = dr.async_get(hass)
    device = registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={(DOMAIN, f"{SUBJECT}_{HOME_ID}")},
        configuration_url="https://www.planetfitness.com/gyms/old-page",
    )
    assert coordinator._link_device(dataclasses.replace(home, slug=None)) is True
    assert registry.async_get(device.id).configuration_url == "https://www.planetfitness.com/gyms/old-page"
    assert coordinator._link_device(home) is True
    assert registry.async_get(device.id).configuration_url == "https://www.planetfitness.com/gyms/example-central-mo"


# ---- account: how often each request goes out ------------------------------------------


async def test_history_requests_follow_the_schedule_to_the_second(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)
    assert checks(mock_client) == 5  # every year back to the join date, once

    await clock.at(10 * 60)
    assert checks(mock_client) == 5  # the last 35 days are not asked for again at once
    await clock.at(HOUR - 1)
    assert checks(mock_client) == 5
    await clock.at(HOUR)
    assert checks(mock_client) == 6
    assert spans(mock_client)[-1] == 34
    await clock.at(HOUR + 10 * 60)
    assert checks(mock_client) == 6

    await clock.at(DAY - 1)
    assert checks(mock_client) == 7
    assert spans(mock_client)[-1] == 34
    await clock.at(DAY)
    assert checks(mock_client) == 8
    assert spans(mock_client)[-1] == 364  # the day is up: the last year
    await clock.at(DAY + 10 * 60)
    assert checks(mock_client) == 8  # and the 35 days wait an hour after it


async def test_billing_is_fetched_every_12_hours_to_the_second(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)
    assert mock_client.async_get_membership_info.await_count == 1
    await clock.at(12 * HOUR - 1)
    assert mock_client.async_get_membership_info.await_count == 1
    await clock.at(12 * HOUR)
    assert mock_client.async_get_membership_info.await_count == 2
    assert mock_client.async_get_fee_schedule.await_count == 2


async def test_requests_resume_the_second_a_rate_limit_pause_ends(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    mock_client.async_get_check_ins.side_effect = PlanetFitnessRateLimitError(900)
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)
    assert checks(mock_client) == 1
    mock_client.async_get_check_ins.side_effect = visits_api(check_ins())
    await clock.at(899)
    assert checks(mock_client) == 1
    await clock.at(900)
    assert checks(mock_client) > 1


async def test_a_failed_first_history_load_is_retried_after_an_hour_exactly(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    mock_client.async_get_check_ins.side_effect = PlanetFitnessError("HTTP 503", status=503)
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)
    assert checks(mock_client) == 1
    await clock.at(HOUR - 1)
    assert checks(mock_client) == 1
    await clock.at(HOUR)
    assert checks(mock_client) == 2


async def test_older_years_that_failed_are_retried_after_an_hour_exactly(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    visits = check_ins()
    older_fail = {"on": True}
    mock_client.async_get_check_ins.side_effect = visits_api(
        visits, lambda start, end: older_fail["on"] and (date(2026, 11, 7) - end).days > 300
    )
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)
    assert checks(mock_client) == 2  # the newest year loaded, the next one failed
    older_fail["on"] = False
    await clock.at(HOUR - 1)
    assert checks(mock_client) == 2
    await clock.at(HOUR)
    assert spans(mock_client)[2] == 364  # the older year, not the 35 days
    assert mock_client.async_get_check_ins.await_args_list[2].args[1] < date(2025, 11, 9)


async def test_membership_info_that_fails_is_retried_alone_after_an_hour_exactly(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    mock_client.async_get_membership_info.side_effect = PlanetFitnessError("HTTP 500", status=500)
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)
    info = mock_client.async_get_membership_info
    await clock.at(10 * 60)
    assert info.await_count == 1
    await clock.at(HOUR - 1)
    assert info.await_count == 1
    await clock.at(HOUR)
    assert info.await_count == 2
    assert mock_client.async_get_fee_schedule.await_count == 1  # alone


async def test_a_failing_fee_schedule_is_retried_with_the_billing_while_the_join_date_is_unknown(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    mock_client.async_get_membership_info.side_effect = PlanetFitnessError("HTTP 500", status=500)
    mock_client.async_get_fee_schedule.side_effect = PlanetFitnessError("HTTP 500", status=500)
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)
    await clock.at(HOUR)
    assert mock_client.async_get_fee_schedule.await_count == 2
    assert mock_client.async_get_balance.await_count == 2


async def test_a_failing_membership_info_drags_the_billing_along_once_the_join_date_is_known(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)
    mock_client.async_get_membership_info.side_effect = PlanetFitnessError("HTTP 500", status=500)
    await clock.at(12 * HOUR)
    assert mock_client.async_get_fee_schedule.await_count == 2
    await clock.at(13 * HOUR)  # all of it again, after an hour
    assert mock_client.async_get_membership_info.await_count == 3
    assert mock_client.async_get_fee_schedule.await_count == 3


async def test_a_failing_membership_info_without_a_join_date_is_retried_alone(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    mock_client.async_get_membership_info.return_value = MembershipInfo(None, None, None)
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)
    mock_client.async_get_membership_info.side_effect = PlanetFitnessError("HTTP 500", status=500)
    await clock.at(12 * HOUR)
    assert mock_client.async_get_fee_schedule.await_count == 2
    await clock.at(13 * HOUR)
    assert mock_client.async_get_membership_info.await_count == 3
    assert mock_client.async_get_fee_schedule.await_count == 2  # not dragged along


async def test_a_rate_limited_membership_retry_is_tried_again_when_the_pause_ends(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    mock_client.async_get_membership_info.side_effect = PlanetFitnessError("HTTP 500", status=500)
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)
    mock_client.async_get_membership_info.side_effect = PlanetFitnessRateLimitError(2 * HOUR)
    await clock.at(HOUR)  # the hourly retry is rate limited
    info = mock_client.async_get_membership_info
    assert info.await_count == 2
    await clock.at(3 * HOUR - 1)
    assert info.await_count == 2
    await clock.at(3 * HOUR)  # as long as asked, then at once
    assert info.await_count == 3


async def test_the_join_date_arriving_at_the_edge_of_the_loaded_years_loads_one_more_day(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    mock_client.async_get_membership_info.side_effect = PlanetFitnessError("HTTP 500", status=500)
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)
    assert checks(mock_client) == 2  # a year with visits, then an empty one: the end of what it can know
    edge = mock_client.async_get_check_ins.await_args_list[1].args[0] - timedelta(days=1)

    mock_client.async_get_membership_info.side_effect = None
    mock_client.async_get_membership_info.return_value = MembershipInfo(edge, edge, None)
    await clock.at(HOUR)
    assert mock_client.async_get_check_ins.await_args_list[-1].args == (edge, edge)


async def test_a_billing_run_after_a_rate_limit_waits_an_hour_again_the_next_time(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    mock_client.async_get_fee_schedule.side_effect = PlanetFitnessRateLimitError(60)
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)
    mock_client.async_get_fee_schedule.side_effect = None
    await clock.at(HOUR)
    assert mock_client.async_get_fee_schedule.await_count == 2
    mock_client.async_get_fee_schedule.side_effect = PlanetFitnessRateLimitError(60)
    await clock.at(13 * HOUR)
    assert mock_client.async_get_fee_schedule.await_count == 3
    mock_client.async_get_fee_schedule.side_effect = None
    await clock.at(14 * HOUR)
    assert mock_client.async_get_fee_schedule.await_count == 4


async def test_a_check_in_during_a_backoff_gets_one_try_and_the_hour_restarts_from_it(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    visits = check_ins()
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)
    mock_client.async_get_check_ins.side_effect = PlanetFitnessError("HTTP 503", status=503)
    await clock.at(HOUR)  # the hourly 35 days fail: back off an hour
    failed = checks(mock_client)
    mock_client.async_get_check_ins.side_effect = visits_api(visits)
    mock_client.async_get_current_checkin.return_value = {"club": "x"}
    await clock.at(HOUR + 10 * 60)
    assert checks(mock_client) == failed + 1  # the check-in's one try
    assert spans(mock_client)[-1] == 34
    await clock.at(2 * HOUR)  # the backoff ends, but the 35 days are only 50 minutes old
    assert checks(mock_client) == failed + 1
    await clock.at(2 * HOUR + 10 * 60)
    assert checks(mock_client) == failed + 2


async def test_a_check_in_held_back_by_another_pause_during_the_first_load_doesnt_add_a_fetch_later(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    visits = check_ins()
    mock_client.async_get_current_checkin.return_value = {"club": "x"}  # checked in at startup
    older_held = {"on": True}

    async def api(start: date, end: date) -> list[CheckIn]:
        if older_held["on"] and (date(2026, 11, 7) - end).days > 300:
            raise PlanetFitnessRateLimitError(900, sent=False)
        return [c for c in visits if start <= c.local_time.date() <= end]

    mock_client.async_get_check_ins.side_effect = api
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)
    assert checks(mock_client) == 2
    older_held["on"] = False
    await clock.at(900)
    done = checks(mock_client)
    assert done == 6  # the older years, and nothing else
    await clock.at(900 + 10 * 60)
    assert checks(mock_client) == done  # the first load had the last 35 days


async def test_a_rate_limit_on_an_older_year_pauses_every_request(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    visits = check_ins()
    older_limited = {"on": True}

    async def api(start: date, end: date) -> list[CheckIn]:
        if older_limited["on"] and (date(2026, 11, 7) - end).days > 300:
            raise PlanetFitnessRateLimitError(HOUR)
        return [c for c in visits if start <= c.local_time.date() <= end]

    mock_client.async_get_check_ins.side_effect = api
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)
    assert checks(mock_client) == 2
    older_limited["on"] = False
    mock_client.async_get_current_checkin.return_value = {"club": "x"}  # a check-in wants the 35 days now
    await clock.at(10 * 60)
    assert checks(mock_client) == 2  # but the pause holds everything
    await clock.at(HOUR)
    assert checks(mock_client) > 2


async def test_a_rate_limit_on_the_daily_year_pauses_every_request(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    visits = check_ins()
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)

    async def limited(start: date, end: date) -> list[CheckIn]:
        raise PlanetFitnessRateLimitError(HOUR)

    mock_client.async_get_check_ins.side_effect = limited
    await clock.at(DAY)
    reached = checks(mock_client)
    mock_client.async_get_check_ins.side_effect = visits_api(visits)
    mock_client.async_get_current_checkin.return_value = {"club": "x"}
    await clock.at(DAY + 10 * 60)
    assert checks(mock_client) == reached
    await clock.at(DAY + HOUR)
    assert checks(mock_client) > reached


async def test_after_a_year_reload_succeeds_a_failure_waits_an_hour_again(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    visits = check_ins()
    failing = {"on": False}
    mock_client.async_get_check_ins.side_effect = visits_api(
        visits, lambda start, end: failing["on"] and (end - start).days == 364
    )
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)
    await clock.at(DAY)
    assert spans(mock_client)[-1] == 364
    failing["on"] = True
    await clock.at(2 * DAY)
    await clock.at(2 * DAY + HOUR)  # the second failure doubles the wait
    failed = spans(mock_client).count(364)
    await clock.at(2 * DAY + 3 * HOUR - 1)
    assert spans(mock_client).count(364) == failed
    failing["on"] = False
    await clock.at(2 * DAY + 3 * HOUR)
    assert spans(mock_client).count(364) == failed + 1  # it recovers
    failing["on"] = True
    await clock.at(3 * DAY + 3 * HOUR)  # the next daily reload fails
    failed = spans(mock_client).count(364)
    await clock.at(3 * DAY + 4 * HOUR - 1)
    assert spans(mock_client).count(364) == failed
    await clock.at(3 * DAY + 4 * HOUR)
    assert spans(mock_client).count(364) == failed + 1  # an hour, not four


async def test_older_years_that_fail_twice_wait_two_hours_and_are_not_asked_for_again_once_loaded(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    visits = check_ins()
    mock_client.async_get_membership_info.side_effect = PlanetFitnessError("HTTP 500", status=500)
    older_fail = {"on": False}
    mock_client.async_get_check_ins.side_effect = visits_api(
        visits, lambda start, end: older_fail["on"] and (date(2026, 11, 7) - end).days > 300
    )
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)  # no join date: it stops at the first empty year
    first_load = checks(mock_client)

    older_fail["on"] = True
    mock_client.async_get_membership_info.side_effect = None
    mock_client.async_get_membership_info.return_value = MembershipInfo(date(2020, 1, 1), date(2020, 1, 1), None)
    await clock.at(HOUR)  # the join date is far back: older years again, and they fail
    assert checks(mock_client) == first_load + 1

    def older_requests() -> int:
        calls = mock_client.async_get_check_ins.await_args_list
        return sum(1 for c in calls if (date(2026, 11, 7) - c.args[1]).days > 300)

    failed_once = older_requests()
    await clock.at(2 * HOUR)  # an hour later: the second failure doubles the wait
    assert older_requests() == failed_once + 1
    failed_twice = older_requests()
    older_fail["on"] = False
    await clock.at(4 * HOUR - 1)
    assert older_requests() == failed_twice
    await clock.at(4 * HOUR)
    assert older_requests() > failed_twice  # the older years again, not the 35 days
    loaded = older_requests()
    await clock.at(4 * HOUR + DAY)
    assert older_requests() == loaded  # nothing is left to load


async def test_after_visits_come_back_a_failing_year_reload_waits_an_hour_again(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    visits: list[CheckIn] = []
    failing = {"on": False}
    mock_client.async_get_check_ins.side_effect = visits_api(
        visits, lambda start, end: failing["on"] and (end - start).days == 364
    )
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)  # a gap: every year loads empty
    visits.append(CheckIn(datetime(2026, 11, 7, 19, 0), "Example Central"))
    await clock.at(HOUR)  # the hourly year reload has a visit: every year again
    await clock.at(HOUR + 10 * 60)
    failing["on"] = True
    await clock.at(HOUR + DAY)
    await clock.at(2 * HOUR + DAY)  # the second failure doubles the wait
    failed = spans(mock_client).count(364)
    await clock.at(4 * HOUR + DAY - 1)
    assert spans(mock_client).count(364) == failed
    failing["on"] = False
    await clock.at(4 * HOUR + DAY)
    assert spans(mock_client).count(364) == failed + 1  # it recovers
    failing["on"] = True
    await clock.at(4 * HOUR + 2 * DAY)  # the next daily reload fails
    failed = spans(mock_client).count(364)
    await clock.at(5 * HOUR + 2 * DAY - 1)
    assert spans(mock_client).count(364) == failed
    await clock.at(5 * HOUR + 2 * DAY)
    assert spans(mock_client).count(364) == failed + 1  # an hour, not four


async def test_with_no_visits_the_year_reload_stands_in_for_the_35_days_even_after_a_held_back_first_load(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    held = {"on": True}

    async def api(start: date, end: date) -> list[CheckIn]:
        if held["on"] and (date(2026, 11, 7) - end).days > 300:
            raise PlanetFitnessRateLimitError(900, sent=False)
        return []

    mock_client.async_get_check_ins.side_effect = api
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)  # the newest year loaded, an older one was held back by another's pause
    held["on"] = False
    await clock.at(900)
    await clock.at(HOUR)
    assert spans(mock_client)[-1] == 364
    done = checks(mock_client)
    await clock.at(HOUR + 10 * 60)
    assert checks(mock_client) == done


# ---- the first visit after an empty history, and the days around the join date -------------


def strict_api(visits: list[CheckIn], status: int | None = None) -> Callable[[date, date], Awaitable[list[CheckIn]]]:
    """An API that refuses an end date after the club's today (HTTP 400)."""

    async def api(start: date, end: date) -> list[CheckIn]:
        if end > dt_util.now(ZoneInfo(CHICAGO)).date() or status is not None:
            raise PlanetFitnessError("HTTP 400", status=400)
        return [c for c in visits if start <= c.local_time.date() <= end]

    return api


async def test_an_api_that_refuses_tomorrow_is_asked_for_today_and_tomorrow_again_daily(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    mock_client.async_get_check_ins.side_effect = strict_api(check_ins())
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)

    def ends() -> list[date]:
        return [c.args[1] for c in mock_client.async_get_check_ins.await_args_list]

    assert ends()[:2] == [date(2026, 11, 8), date(2026, 11, 7)]  # tomorrow refused, then today
    asked = checks(mock_client)

    await clock.at(HOUR)
    assert ends()[asked:] == [date(2026, 11, 7)]  # now it asks for today only
    asked = checks(mock_client)
    await clock.at(DAY - 1)
    assert ends()[asked:] == [date(2026, 11, 8)]
    asked = checks(mock_client)
    await clock.at(DAY)  # the daily year reload tries tomorrow again
    assert ends()[asked:] == [date(2026, 11, 9), date(2026, 11, 8)]


async def test_an_api_that_refuses_tomorrow_isnt_asked_again_while_there_are_no_visits(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    mock_client.async_get_check_ins.side_effect = strict_api([])
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)
    asked = checks(mock_client)
    await clock.at(HOUR)  # the hourly year reload stands in for the 35 days
    assert [c.args[1] for c in mock_client.async_get_check_ins.await_args_list[asked:]] == [date(2026, 11, 7)]
    assert spans(mock_client)[-1] == 364
    await clock.at(HOUR + 10 * 60)
    assert checks(mock_client) == asked + 1


async def test_a_400_for_a_range_ending_today_is_not_asked_again(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    mock_client.async_get_check_ins.side_effect = strict_api(check_ins())
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)
    asked = checks(mock_client)
    mock_client.async_get_check_ins.side_effect = strict_api(check_ins(), status=400)
    await clock.at(HOUR)
    assert checks(mock_client) == asked + 1


async def test_a_visit_on_the_join_date_counts_and_fires(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    frozen.move_to("2026-10-21 18:20:00-05:00")
    joined = date(2026, 10, 21)
    visits: list[CheckIn] = []
    mock_client.async_get_membership_info.return_value = MembershipInfo(joined, joined, None)
    mock_client.async_get_check_ins.side_effect = visits_api(visits)
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)
    visits.append(CheckIn(datetime(2026, 10, 21, 18, 30), "Example Central"))
    seen: list[CheckIn] = []
    coordinator.async_add_listener(lambda: seen.extend(coordinator.data.new_check_ins))
    await clock.at(HOUR)
    await clock.at(HOUR + 10 * 60)
    assert [c.local_time for c in seen] == [datetime(2026, 10, 21, 18, 30)]
    assert [c.local_time for c in coordinator.data.check_ins] == [datetime(2026, 10, 21, 18, 30)]


async def test_a_visit_exactly_at_startup_is_new(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    visits = [CheckIn(datetime(2026, 11, 7, 18, 20), "Example Central")]
    mock_client.async_get_check_ins.side_effect = visits_api(visits)
    coordinator = make_account(hass, config_entry, mock_client)
    await coordinator.async_refresh()
    assert [c.local_time for c in coordinator.data.new_check_ins] == [datetime(2026, 11, 7, 18, 20)]


async def test_a_visit_exactly_two_days_old_is_new(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    visits = [CheckIn(datetime(2026, 11, 8, 18, 20), "Example Central")]
    mock_client.async_get_check_ins.side_effect = visits_api(visits)
    coordinator = make_account(hass, config_entry, mock_client)
    frozen.move_to("2026-11-10 18:20:00-06:00")
    await coordinator.async_refresh()
    assert [c.local_time for c in coordinator.data.new_check_ins] == [datetime(2026, 11, 8, 18, 20)]


# ---- visits known where the API answers empty ----------------------------------------------


@pytest.mark.parametrize(
    "case",
    [(False, date(2026, 10, 20)), (True, date(2026, 11, 7))],
    ids=["on the first day of the range", "on the last day of the range"],
)
async def test_an_empty_year_is_a_gap_when_a_visit_is_known_on_its_first_or_last_day(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_client: MagicMock,
    frozen: FrozenDateTimeFactory,
    case: tuple[bool, date],
) -> None:
    strict, visit_day = case
    today = date(2026, 11, 7)
    joined = date(2026, 10, 20)
    visit = CheckIn(datetime.combine(visit_day, datetime.min.time()).replace(hour=9), "Example Central")
    mock_client.async_get_membership_info.return_value = MembershipInfo(joined, joined, None)

    async def api(start: date, end: date) -> list[CheckIn]:
        if strict and end > today:
            raise PlanetFitnessError("HTTP 400", status=400)
        return [visit] if (end - start).days > 30 and visits_known["on"] else []  # the short range answers empty

    visits_known = {"on": False}
    mock_client.async_get_check_ins.side_effect = api
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)
    assert coordinator.data.all_loaded is True
    visits_known["on"] = True
    await clock.at(HOUR)  # the daily year reload has the visit: every year loads again
    await clock.at(HOUR + 10 * 60)  # and the join year comes back empty although the visit is in it
    assert coordinator.data.all_loaded is False
    assert [c.local_time for c in coordinator.data.check_ins] == [visit.local_time]


@pytest.mark.parametrize(
    ("future_end_ok", "visit_day"),
    [(True, date(2026, 10, 5)), (False, date(2026, 11, 7))],
    ids=["first day of the range", "last day of the range"],
)
async def test_an_empty_answer_for_the_last_35_days_with_a_visit_on_an_end_day_is_a_gap(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, future_end_ok: bool, visit_day: date
) -> None:
    mock_client.async_get_check_ins.side_effect = visits_api([])
    coordinator = make_account(hass, config_entry, mock_client)
    visit = CheckIn(datetime.combine(visit_day, datetime.min.time()).replace(hour=9), "Example Central")
    coordinator._check_ins[visit.key] = visit
    coordinator._future_end_ok = future_end_ok
    await coordinator._fetch_recent(date(2026, 11, 7), 35)
    assert coordinator._loaded_from is None  # a gap in the answer: nothing counts as loaded


async def test_the_first_rate_limit_on_the_first_load_is_a_warning(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_client: MagicMock,
    frozen: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    mock_client.async_get_check_ins.side_effect = PlanetFitnessRateLimitError(900)
    coordinator = make_account(hass, config_entry, mock_client)
    await Clock(coordinator, frozen).at(0)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "Rate limited" in r.getMessage()]
    assert len(warnings) == 1


async def test_a_rate_limit_that_keeps_coming_back_is_warned_about_once(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_client: MagicMock,
    frozen: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    mock_client.async_get_check_ins.side_effect = PlanetFitnessRateLimitError(900)
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)
    await clock.at(900)
    await clock.at(900 + HOUR)
    assert checks(mock_client) == 3  # limited again at the end of each pause
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "Rate limited" in r.getMessage()]
    assert len(warnings) == 1

    mock_client.async_get_check_ins.side_effect = visits_api(check_ins())
    await clock.at(900 + 2 * HOUR)
    mock_client.async_get_check_ins.side_effect = PlanetFitnessRateLimitError(900)
    mock_client.async_get_current_checkin.return_value = {"club": "x"}
    await clock.at(2 * DAY)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "Rate limited" in r.getMessage()]
    assert len(warnings) == 2  # a refresh got through in between


async def test_an_older_year_failing_after_the_newest_loads_is_logged_and_its_return_noted(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_client: MagicMock,
    frozen: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="custom_components.planet_fitness")
    visits = check_ins()
    mock_client.async_get_check_ins.side_effect = visits_api(
        visits, fail=lambda start, end: (date(2026, 11, 7) - end).days > 300
    )
    coordinator = make_account(hass, config_entry, mock_client)
    clock = Clock(coordinator, frozen)
    await clock.at(0)
    await clock.at(HOUR)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len([w for w in warnings if w.startswith("Check-in history unavailable")]) == 1
    assert "Check-in history is available again" not in caplog.text

    mock_client.async_get_check_ins.side_effect = visits_api(visits)
    await clock.at(4 * HOUR)
    assert caplog.text.count("Check-in history is available again") == 1
