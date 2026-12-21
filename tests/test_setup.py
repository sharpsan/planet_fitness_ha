"""Which club coordinators setup and the runtime sync create, and what setup waits for."""

from __future__ import annotations

import dataclasses
from datetime import date, timedelta
from types import MappingProxyType
from unittest.mock import AsyncMock, MagicMock, patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState, ConfigSubentry, ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.planet_fitness import SETUP_PAUSED_UNTIL, _async_sync_clubs, async_setup_entry
from custom_components.planet_fitness.api import Club, PlanetFitnessError
from custom_components.planet_fitness.const import CONF_CLUB_ID, CONF_TOKEN, DOMAIN, SUBENTRY_CLUB

from .conftest import HOME_ID, OTHER_ID, SUBJECT, load, make_token

NOW = "2026-11-07 18:20:00-06:00"  # Saturday evening, Central time
OTHER_CLUB = "pfx:clubs:00000000-0000-4000-8000-000000000003"
NORTH_CROWD = "sensor.example_north_crowd_level"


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


def club_entry(*subentries: ConfigSubentryData) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN, unique_id=SUBJECT, data={CONF_TOKEN: make_token()}, subentries_data=list(subentries)
    )


def club_subentry(club_id: str | None, title: str = "Example North", kind: str = SUBENTRY_CLUB) -> ConfigSubentryData:
    return ConfigSubentryData(
        data={CONF_CLUB_ID: club_id} if club_id else {}, subentry_type=kind, title=title, unique_id=club_id or title
    )


def polled(mock_client: MagicMock, club_id: str) -> int:
    return [c.args[0] for c in mock_client.async_get_club.await_args_list].count(club_id)


async def test_setup_goes_ahead_the_moment_a_rate_limit_pause_ends(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock
) -> None:
    config_entry.add_to_hass(hass)
    until = dt_util.utcnow()
    hass.data[SETUP_PAUSED_UNTIL] = {config_entry.entry_id: until + timedelta(microseconds=1)}
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert mock_client.async_get_home_club.await_count == 0

    hass.data[SETUP_PAUSED_UNTIL][config_entry.entry_id] = until
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED


async def test_setup_returns_true(hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock) -> None:
    config_entry.add_to_hass(hass)
    config_entry._async_set_state(hass, ConfigEntryState.SETUP_IN_PROGRESS, None)
    with patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()):
        assert await async_setup_entry(hass, config_entry) is True


async def test_only_club_subentries_with_a_new_club_start_a_coordinator_at_setup(
    hass: HomeAssistant, mock_client: MagicMock
) -> None:
    entry = club_entry(
        club_subentry(OTHER_ID, "Example Other", kind="other"),
        club_subentry(None, "Example Nowhere"),
        club_subentry(HOME_ID, "Example Home Again"),
        club_subentry(OTHER_CLUB, "Example North"),
    )
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert set(entry.runtime_data.clubs) == {HOME_ID, OTHER_CLUB}
    assert entry.runtime_data.clubs[HOME_ID].subentry_id is None  # still the home club
    assert polled(mock_client, OTHER_ID) == 0


async def test_extra_clubs_load_during_setup_and_a_failing_one_doesnt_block_it(
    hass: HomeAssistant, mock_client: MagicMock
) -> None:
    clubs = mock_client.async_get_club.side_effect

    def north_fails(club_id: str):
        if club_id == OTHER_ID:
            raise PlanetFitnessError("HTTP 503", status=503)
        return clubs(club_id)

    east = dataclasses.replace(Club.from_api(load("club_other")), name="Example East", club_id=OTHER_CLUB)

    def clubs_by_id(club_id: str):
        return east if club_id == OTHER_CLUB else north_fails(club_id)

    entry = club_entry(club_subentry(OTHER_ID), club_subentry(OTHER_CLUB, "Example East"))
    mock_client.async_get_club.side_effect = clubs_by_id
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert polled(mock_client, OTHER_CLUB) == 1  # asked once during setup, not by a timer
    assert hass.states.get(NORTH_CROWD).state == "unavailable"
    assert hass.states.get("sensor.example_east_crowd_level").state == "41"


async def test_setup_loads_each_extra_club_before_the_entities_exist(
    hass: HomeAssistant, mock_client: MagicMock
) -> None:
    entry = club_entry(club_subentry(OTHER_ID))
    await setup(hass, entry)
    assert polled(mock_client, OTHER_ID) == 1
    assert hass.states.get(NORTH_CROWD).state == "41"


async def test_the_membership_follows_the_home_clubs_current_time_zone(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    await setup(hass, config_entry)
    home = Club.from_api(load("home_club"))
    mock_client.async_get_club.side_effect = lambda club_id: dataclasses.replace(home, timezone="Pacific/Auckland")
    await advance(hass, frozen, minutes=6)  # the home club's poll learns the club's zone
    await advance(hass, frozen, minutes=61)
    # Nov 8 in Auckland while it's still Nov 7 evening in Chicago: tomorrow is the 9th there
    assert mock_client.async_get_check_ins.await_args_list[-1].args[1] == date(2026, 11, 9)


async def test_removing_a_club_shuts_its_coordinator_down(
    hass: HomeAssistant, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    entry = club_entry(club_subentry(OTHER_ID))
    await setup(hass, entry)
    coordinator = entry.runtime_data.clubs[OTHER_ID]
    hass.config_entries.async_remove_subentry(entry, next(iter(entry.subentries)))
    await hass.async_block_till_done()
    polls = polled(mock_client, OTHER_ID)
    await coordinator.async_refresh()
    await coordinator.async_request_refresh()
    await hass.async_block_till_done()
    assert polled(mock_client, OTHER_ID) == polls


async def test_a_closed_club_is_polled_at_its_slower_pace(
    hass: HomeAssistant, mock_client: MagicMock, frozen: FrozenDateTimeFactory
) -> None:
    frozen.move_to("2026-11-08 02:00:00-06:00")  # Sunday night; North opens at 07:00
    entry = club_entry(club_subentry(OTHER_ID))
    await setup(hass, entry)
    polls = polled(mock_client, OTHER_ID)
    await advance(hass, frozen, minutes=6)
    assert polled(mock_client, OTHER_ID) == polls
    await advance(hass, frozen, minutes=25)
    assert polled(mock_client, OTHER_ID) == polls + 1


def add_subentry(hass: HomeAssistant, entry: MockConfigEntry, club_id: str | None, kind: str = SUBENTRY_CLUB) -> str:
    subentry = ConfigSubentry(
        data=MappingProxyType({CONF_CLUB_ID: club_id} if club_id else {}),
        subentry_type=kind,
        title="Example Added",
        unique_id=club_id or "added",
    )
    hass.config_entries.async_add_subentry(entry, subentry)
    return subentry.subentry_id


async def test_runtime_sync_only_starts_clubs_that_are_new(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock
) -> None:
    await setup(hass, config_entry)
    home = config_entry.runtime_data.clubs[HOME_ID]
    add_subentry(hass, config_entry, OTHER_ID, kind="other")
    add_subentry(hass, config_entry, None)
    add_subentry(hass, config_entry, HOME_ID)
    await hass.async_block_till_done()
    assert set(config_entry.runtime_data.clubs) == {HOME_ID}
    assert config_entry.runtime_data.clubs[HOME_ID] is home
    assert polled(mock_client, OTHER_ID) == 0

    add_subentry(hass, config_entry, OTHER_CLUB)
    await hass.async_block_till_done()
    assert set(config_entry.runtime_data.clubs) == {HOME_ID, OTHER_CLUB}


async def test_runtime_sync_leaves_a_known_subentry_alone_even_if_its_club_changes(
    hass: HomeAssistant, mock_client: MagicMock
) -> None:
    entry = club_entry(club_subentry(OTHER_ID))
    await setup(hass, entry)
    subentry = next(iter(entry.subentries.values()))
    hass.config_entries.async_update_subentry(entry, subentry, data={CONF_CLUB_ID: OTHER_CLUB})
    await hass.async_block_till_done()
    _async_sync_clubs(hass, entry)
    await hass.async_block_till_done()
    assert set(entry.runtime_data.clubs) == {HOME_ID, OTHER_ID}
