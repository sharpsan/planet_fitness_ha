"""Diagnostics: what is left out, and what is reported when data is missing."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
import json
from typing import Any
from unittest.mock import MagicMock

from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.planet_fitness.api import Club, CrowdProfile, Holiday, HolidayDate
from custom_components.planet_fitness.const import (
    CONF_BUSIER_FACTOR,
    CONF_CLUB_ID,
    CONF_HIGH_THRESHOLD,
    CONF_LOW_THRESHOLD,
    CONF_TOKEN,
    CONF_VISIT_MINUTES,
    DOMAIN,
    SUBENTRY_CLUB,
)
from custom_components.planet_fitness.coordinator import ClubData
from custom_components.planet_fitness.diagnostics import async_get_config_entry_diagnostics

from .conftest import HOME_ID, OTHER_ID, SUBJECT, check_ins, load, make_token

REDACTED = "**REDACTED**"
NOW = "2026-11-07 18:20:00-06:00"
OPTIONS = {CONF_LOW_THRESHOLD: 21, CONF_HIGH_THRESHOLD: 61, CONF_BUSIER_FACTOR: 1.4, CONF_VISIT_MINUTES: 80}

ZULU_CLUB = replace(
    Club.from_api(load("home_club")),
    pf_club_id="PF-ZULU-4417",
    name="Zulu Gym Example",
    slug="zulu-example-slug",
    timezone="Example/Zone-Zulu",
    city="Zulutown",
    state="ZZ",
    latitude=39.1,
    longitude=-94.5,
    hours_description="Zulu opening hours text",
    holidays=(
        Holiday(
            "Founders Day",
            ("12/24/2026: Zulu holiday note",),
            (HolidayDate(date(2026, 12, 14), 360, 1200, "open", "Closes at"),),
        ),
    ),
)
SECRETS = (
    HOME_ID,
    "PF-ZULU-4417",
    "Zulu Gym Example",
    "zulu-example-slug",
    "Example/Zone-Zulu",
    "Zulutown",
    "Zulu opening hours text",
    "Zulu holiday note",
    "39.1",
    "-94.5",
)
# What the README promises to leave out: billing, the join date, the account id, visit history
# and the other club's identifying details.
ACCOUNT_SECRETS = (
    SUBJECT,
    "15.0",
    "49.0",
    "2026-12-05",
    "2022-02-14",
    "Example Central",
    "Example North",
    "example-north-mo",
    "Northtown",
)


@pytest.fixture(autouse=True)
def frozen(freezer: FrozenDateTimeFactory) -> FrozenDateTimeFactory:
    freezer.move_to(NOW)
    return freezer


def make_entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=SUBJECT,
        data={CONF_TOKEN: make_token()},
        options=OPTIONS,
        subentries_data=[
            ConfigSubentryData(
                data={CONF_CLUB_ID: OTHER_ID},
                subentry_type=SUBENTRY_CLUB,
                title="Zulu Subentry Title",
                unique_id=OTHER_ID,
            )
        ],
    )


async def loaded(hass: HomeAssistant) -> MockConfigEntry:
    entry = make_entry()
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def sample(minute: int, value: int) -> tuple[datetime, int]:
    return datetime(2026, 11, 7, 18, minute), value


async def test_every_identifying_club_field_is_redacted_and_no_raw_value_is_reported(
    hass: HomeAssistant, mock_client: MagicMock
) -> None:
    entry = await loaded(hass)
    runtime = entry.runtime_data
    runtime.clubs[HOME_ID].data = ClubData(ZULU_CLUB, CrowdProfile(300, {(0, 1): 2.0}), (sample(0, 20),))

    diag = await async_get_config_entry_diagnostics(hass, entry)

    club = diag["clubs"][0]["club"]
    for key in (
        "club_id",
        "pf_club_id",
        "name",
        "slug",
        "timezone",
        "city",
        "state",
        "latitude",
        "longitude",
        "hours_description",
    ):
        assert club[key] == REDACTED, key
    assert [h["lines"] for h in club["holidays"]] == [REDACTED]
    text = json.dumps(diag)
    for secret in SECRETS:
        assert secret not in text, secret
    assert "Zulu Subentry Title" not in text and OTHER_ID not in text
    for visit in check_ins():
        assert visit.local_time.isoformat() not in text
    assert "refresh-1" not in text and make_token()["access_token"][:12] not in text
    for secret in ACCOUNT_SECRETS:
        assert secret not in text, secret
    assert {c.club_name for c in check_ins()} == {"Example Central", "Example North"}
    assert set(diag["account"]) == {
        "last_update_success",
        "history_loaded",
        "all_loaded",
        "check_in_count",
        "checked_in",
        "current_checkin_shape",
        "has_fee_schedule",
        "has_balance",
        "has_membership_info",
    }
    assert all(isinstance(v, bool | type(None) | str) for k, v in diag["account"].items() if k != "check_in_count")


async def test_the_rest_of_a_club_stays_readable(hass: HomeAssistant, mock_client: MagicMock) -> None:
    entry = await loaded(hass)
    runtime = entry.runtime_data
    runtime.clubs[HOME_ID].data = ClubData(ZULU_CLUB, CrowdProfile(300, {(0, 1): 2.0}), (sample(0, 20),))

    diag = await async_get_config_entry_diagnostics(hass, entry)

    club = diag["clubs"][0]["club"]
    assert club["status"] == "OPEN"
    assert club["occupancy_percentage"] == 23
    assert club["hours"] and club["hours"][0]["day_of_week"] == 1
    holiday = club["holidays"][0]
    assert holiday["name"] == "Founders Day"
    assert holiday["dates"] == [
        {"day": "2026-12-14", "opens": 360, "closes": 1200, "status": "open", "action": "Closes at"}
    ]


async def test_fields_a_club_doesnt_have_stay_empty_rather_than_redacted(
    hass: HomeAssistant, mock_client: MagicMock
) -> None:
    entry = await loaded(hass)
    bare = replace(
        ZULU_CLUB,
        pf_club_id=None,
        slug=None,
        timezone=None,
        city=None,
        state=None,
        latitude=None,
        longitude=None,
        hours_description=None,
    )
    entry.runtime_data.clubs[HOME_ID].data = ClubData(bare, None, ())

    club = (await async_get_config_entry_diagnostics(hass, entry))["clubs"][0]["club"]
    for key in ("pf_club_id", "slug", "timezone", "city", "state", "latitude", "longitude", "hours_description"):
        assert club[key] is None, key
    assert club["name"] == REDACTED and club["club_id"] == REDACTED


async def test_entry_section_has_a_redacted_token_options_and_subentry_types_only(
    hass: HomeAssistant, mock_client: MagicMock
) -> None:
    entry = await loaded(hass)

    section = (await async_get_config_entry_diagnostics(hass, entry))["entry"]

    assert section == {
        "data": {CONF_TOKEN: REDACTED},
        "options": OPTIONS,
        "subentries": [{"type": SUBENTRY_CLUB}],
    }


async def test_club_summaries_report_what_each_coordinator_has(hass: HomeAssistant, mock_client: MagicMock) -> None:
    entry = await loaded(hass)
    clubs = entry.runtime_data.clubs
    clubs[HOME_ID].data = ClubData(ZULU_CLUB, CrowdProfile(300, {(0, 1): 2.0, (0, 2): 3.0}), (sample(0, 20),) * 3)
    clubs[HOME_ID].last_update_success = True
    clubs[OTHER_ID].data = ClubData(ZULU_CLUB, None, (sample(0, 20), sample(5, 22)))
    clubs[OTHER_ID].last_update_success = False

    home, other = (await async_get_config_entry_diagnostics(hass, entry))["clubs"]

    assert (home["home"], home["last_update_success"]) == (True, True)
    assert (home["max_capacity"], home["profile_hours"], home["trend_samples"]) == (300, 2, 3)
    assert home["club"] is not None
    assert (other["home"], other["last_update_success"]) == (False, False)
    assert (other["max_capacity"], other["profile_hours"], other["trend_samples"]) == (None, 0, 2)
    assert other["club"] is not None


async def test_a_club_that_has_not_loaded_reports_no_club_and_zero_counts(
    hass: HomeAssistant, mock_client: MagicMock
) -> None:
    entry = await loaded(hass)
    entry.runtime_data.clubs[OTHER_ID].data = None

    other = (await async_get_config_entry_diagnostics(hass, entry))["clubs"][1]

    assert other["club"] is None
    assert other["max_capacity"] is None
    assert other["profile_hours"] == 0
    assert other["trend_samples"] == 0


async def test_account_summary_counts_and_flags_what_is_loaded(hass: HomeAssistant, mock_client: MagicMock) -> None:
    entry = await loaded(hass)
    runtime = entry.runtime_data
    runtime.account.last_update_success = True

    account = (await async_get_config_entry_diagnostics(hass, entry))["account"]

    assert account == {
        "last_update_success": True,
        "history_loaded": True,
        "all_loaded": True,
        "check_in_count": 8,
        "checked_in": False,
        "current_checkin_shape": "NoneType",
        "has_fee_schedule": True,
        "has_balance": True,
        "has_membership_info": True,
    }

    runtime.account.last_update_success = False
    runtime.account.data = replace(
        runtime.account.data,
        history_loaded=False,
        all_loaded=False,
        current_checkin={"club": "Example Central"},
        check_ins=runtime.account.data.check_ins[:3],
    )
    account = (await async_get_config_entry_diagnostics(hass, entry))["account"]
    assert account["last_update_success"] is False
    assert (account["history_loaded"], account["all_loaded"], account["check_in_count"]) == (False, False, 3)
    assert account["checked_in"] is True
    assert account["current_checkin_shape"] == {"club": "str"}


@pytest.mark.parametrize("missing", ["fee_schedule", "balance", "membership"])
async def test_each_billing_flag_follows_its_own_data(
    hass: HomeAssistant, mock_client: MagicMock, missing: str
) -> None:
    entry = await loaded(hass)
    account = entry.runtime_data.account
    account.data = replace(account.data, **{missing: None})

    result = (await async_get_config_entry_diagnostics(hass, entry))["account"]

    flags = {
        "fee_schedule": "has_fee_schedule",
        "balance": "has_balance",
        "membership": "has_membership_info",
    }
    assert {flag: result[flag] for flag in flags.values()} == {flag: key != missing for key, flag in flags.items()}


async def test_missing_account_data_reports_empty_values_not_an_error(
    hass: HomeAssistant, mock_client: MagicMock
) -> None:
    entry = await loaded(hass)
    entry.runtime_data.account.data = None
    entry.runtime_data.account.last_update_success = False

    diag = await async_get_config_entry_diagnostics(hass, entry)

    assert diag["account"] == {
        "last_update_success": False,
        "history_loaded": False,
        "all_loaded": False,
        "check_in_count": 0,
        "checked_in": None,
        "current_checkin_shape": None,
        "has_fee_schedule": False,
        "has_balance": False,
        "has_membership_info": False,
    }
    json.dumps(diag)


async def test_diagnostics_serialize_to_json_with_holidays_and_dates(
    hass: HomeAssistant, mock_client: MagicMock
) -> None:
    entry = await loaded(hass)

    diag: dict[str, Any] = await async_get_config_entry_diagnostics(hass, entry)

    text = json.dumps(diag)
    assert "Thanksgiving" in text and '"2026-11-26"' in text
