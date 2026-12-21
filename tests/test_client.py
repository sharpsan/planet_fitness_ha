"""Client requests, token handling, pauses and error types against mocked HTTP."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import pytest
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker, AiohttpClientMockResponse

from custom_components.planet_fitness.api import (
    Balance,
    CrowdProfile,
    FeeSchedule,
    LoginError,
    MembershipInfo,
    PlanetFitnessAuthError,
    PlanetFitnessClient,
    PlanetFitnessError,
    PlanetFitnessRateLimitError,
    client as client_module,
)
from custom_components.planet_fitness.api.const import API_BASE, AUTH_DOMAIN, CLIENT_ID, REFRESH_SCOPE

from .conftest import HOME_ID, SUBJECT, fake_jwt, load, make_token

TOKEN_URL = f"{AUTH_DOMAIN}/oauth/token"
CLUB_URL = f"{API_BASE}clubs/pfx%3Aclubs%3A00000000-0000-4000-8000-000000000001"


def client_for(hass: HomeAssistant, token: dict[str, Any] | None = None) -> PlanetFitnessClient:
    return PlanetFitnessClient(async_get_clientsession(hass), token or make_token())


def at_time(monkeypatch: pytest.MonkeyPatch, now: float) -> None:
    monkeypatch.setattr(client_module, "time", SimpleNamespace(time=lambda: now))


async def test_the_refreshed_token_is_the_one_sent_and_the_refresh_request_is_complete(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    new_token = fake_jwt("email|renewed-member")
    aioclient_mock.post(TOKEN_URL, json={"access_token": new_token, "refresh_token": "refresh-2", "expires_in": 86400})
    aioclient_mock.get(CLUB_URL, json=load("home_club"))
    client = client_for(hass, {**make_token(), "expires_at": 0})
    await client.async_get_club(HOME_ID)
    assert aioclient_mock.mock_calls[0][2] == {
        "grant_type": "refresh_token",
        "refresh_token": "refresh-1",
        "scope": REFRESH_SCOPE,
        "client_id": CLIENT_ID,
    }
    assert aioclient_mock.mock_calls[1][3]["Authorization"] == f"Bearer {new_token}"
    assert client.token["access_token"] == new_token


async def test_after_a_401_the_retry_carries_the_new_token(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    old = make_token()
    new_token = fake_jwt("email|renewed-member")
    aioclient_mock.post(TOKEN_URL, json={"access_token": new_token, "expires_in": 86400})
    responses = [
        AiohttpClientMockResponse("GET", CLUB_URL, status=401),
        AiohttpClientMockResponse("GET", CLUB_URL, json=load("home_club")),
    ]

    async def respond(method: str, url: Any, data: Any) -> AiohttpClientMockResponse:
        return responses.pop(0)

    aioclient_mock.get(CLUB_URL, side_effect=respond)
    await client_for(hass, old).async_get_club(HOME_ID)
    sent = [c[3]["Authorization"] for c in aioclient_mock.mock_calls if c[0] == "GET"]
    assert sent == [f"Bearer {old['access_token']}", f"Bearer {new_token}"]


async def test_a_second_401_is_an_auth_error_with_its_status(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(CLUB_URL, status=401)
    aioclient_mock.post(TOKEN_URL, json={"access_token": fake_jwt(), "expires_in": 86400})
    with pytest.raises(PlanetFitnessAuthError) as err:
        await client_for(hass).async_get_club(HOME_ID)
    assert err.value.status == 401
    assert str(err.value) == "GET clubs/pfx%3Aclubs%3A00000000-0000-4000-8000-000000000001: HTTP 401"


async def test_a_pause_that_starts_during_a_token_refresh_stops_the_request(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    client = client_for(hass, {**make_token(), "expires_at": 0})

    async def refresh(method: str, url: Any, data: Any) -> AiohttpClientMockResponse:
        client._pause(PlanetFitnessRateLimitError(300))  # another request's 429 lands meanwhile
        return AiohttpClientMockResponse(method, url, json={"access_token": fake_jwt(), "expires_in": 86400})

    aioclient_mock.post(TOKEN_URL, side_effect=refresh)
    aioclient_mock.get(CLUB_URL, json=load("home_club"))
    with pytest.raises(PlanetFitnessRateLimitError) as err:
        await client.async_get_club(HOME_ID)
    assert not err.value.sent
    assert [c[0] for c in aioclient_mock.mock_calls] == ["POST"]


async def test_a_pause_blocks_until_its_last_moment(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    client = client_for(hass)
    at_time(monkeypatch, 1000.0)
    client._paused_until = 1000.5
    with pytest.raises(PlanetFitnessRateLimitError) as err:
        client._check_paused()
    assert err.value.retry_after == 1
    assert err.value.status == 429
    client._paused_until = 1000.0
    client._check_paused()


async def test_a_new_client_is_not_paused(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    client = client_for(hass)
    at_time(monkeypatch, 0.5)
    client._check_paused()


async def test_a_token_is_refreshed_once_it_is_within_the_margin_of_expiring(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    at_time(monkeypatch, 1000.0)
    access = fake_jwt()
    on_the_margin = {"access_token": access, "expires_at": 1120.0}
    with pytest.raises(PlanetFitnessAuthError, match="No refresh token"):
        await client_for(hass, on_the_margin)._access_token()
    just_outside = {"access_token": access, "expires_at": 1120.5}
    assert await client_for(hass, just_outside)._access_token() == access


async def test_a_token_without_an_expiry_is_refreshed(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    at_time(monkeypatch, -119.5)
    client = client_for(hass, {"access_token": fake_jwt()})
    client._paused_until = -1000.0
    with pytest.raises(PlanetFitnessAuthError, match="No refresh token"):
        await client._access_token()


async def test_the_subject_is_read_from_the_access_token(hass: HomeAssistant) -> None:
    assert client_for(hass).subject == SUBJECT
    assert client_for(hass, make_token("email|other-member")).subject == "email|other-member"
    assert client_for(hass, {"refresh_token": "refresh-1"}).subject is None
    assert client_for(hass, {"access_token": "not-a-token"}).subject is None


async def test_the_home_club_is_requested_with_occupancy_and_parsed(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(f"{API_BASE}clubs/home-club", json=load("home_club"))
    club = await client_for(hass).async_get_home_club()
    assert club.club_id == HOME_ID
    assert club.name == "Example Central"
    assert aioclient_mock.mock_calls[0][0] == "GET"
    assert dict(aioclient_mock.mock_calls[0][1].query) == {"includeOccupancy": "true"}


async def test_a_club_is_requested_by_its_quoted_id_and_parsed(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(CLUB_URL, json=load("home_club"))
    club = await client_for(hass).async_get_club(HOME_ID)
    assert club.club_id == HOME_ID
    assert dict(aioclient_mock.mock_calls[0][1].query) == {"includeOccupancy": "true"}


async def test_a_crowd_profile_is_requested_and_parsed(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(f"{CLUB_URL}/capacity", json=load("club_capacity"))
    profile = await client_for(hass).async_get_crowd_profile(HOME_ID)
    assert isinstance(profile, CrowdProfile)
    assert profile.max_capacity == 300
    assert profile.visits[(0, 0)] == 4.000167
    assert aioclient_mock.mock_calls[0][1].query_string == ""


async def test_the_fee_schedule_is_requested_and_parsed(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(f"{API_BASE}billing/v2/fee-schedule", json=load("fee_schedule"))
    schedule = await client_for(hass).async_get_fee_schedule()
    assert schedule == FeeSchedule(15.0, 5, 49.0, 3, 15, 15.0, date(2026, 12, 5))


async def test_the_balance_is_requested_and_parsed(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    body = {**load("balance"), "payableBalance": 12.5, "isOverdue": True}
    aioclient_mock.get(f"{API_BASE}billing/v2/balance", json=body)
    balance = await client_for(hass).async_get_balance()
    assert balance == Balance(payable=12.5, processing=0.0, overdue=True, in_draft_period=False)


async def test_the_membership_is_requested_and_parsed(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    aioclient_mock.get(f"{API_BASE}memberships/info", json=load("memberships_info"))
    info = await client_for(hass).async_get_membership_info()
    assert info == MembershipInfo(date(2022, 2, 14), date(2022, 2, 14), None)


async def test_history_is_posted_with_the_dates_and_paging(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(f"{API_BASE}history", json=load("history"))
    await client_for(hass).async_get_check_ins(date(2026, 1, 5), date(2026, 11, 8))
    assert aioclient_mock.mock_calls[0][2] == {
        "startDate": "2026-01-05",
        "endDate": "2026-11-08",
        "pageNumber": 1,
        "pageSize": 500,
        "includeCheckIn": True,
    }


async def test_club_search_skips_entries_without_an_id(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    valid = load("club_search")["clubs"][0]
    aioclient_mock.get(f"{API_BASE}clubs", json={"clubs": ["junk", None, {"name": "No id"}, {"pfxClubId": ""}, valid]})
    results = await client_for(hass).async_search_clubs(39.0, -94.5)
    assert [r.club_id for r in results] == [valid["pfxClubId"]]


async def test_club_search_without_any_clubs_is_empty(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    aioclient_mock.get(f"{API_BASE}clubs", json={"clubs": None})
    assert await client_for(hass).async_search_clubs(39.0, -94.5) == []


@pytest.mark.parametrize("body", ["null", '""', "[]", "{}", "  "])
async def test_an_empty_current_checkin_means_not_checked_in(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, body: str
) -> None:
    aioclient_mock.get(f"{API_BASE}current-checkin", text=body)
    assert await client_for(hass).async_get_current_checkin() is None


async def test_a_non_empty_current_checkin_is_returned_as_is(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(f"{API_BASE}current-checkin", json={"club": "x"})
    assert await client_for(hass).async_get_current_checkin() == {"club": "x"}


@pytest.mark.parametrize(
    ("call", "body", "label"),
    [
        (lambda c: c.async_get_home_club(), {"name": "no id"}, "home club"),
        (lambda c: c.async_get_club(HOME_ID), {"name": "no id"}, "club"),
        (lambda c: c.async_get_crowd_profile(HOME_ID), {"maxCapacity": "many"}, "crowd profile"),
        (lambda c: c.async_get_fee_schedule(), {"monthlyFee": 5}, "fee schedule"),
        (
            lambda c: c.async_search_clubs(39.0, -94.5),
            {"clubs": [{"pfxClubId": "x", "location": "here"}]},
            "club search",
        ),
    ],
)
async def test_a_response_of_the_wrong_shape_names_what_was_expected(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, call: Any, body: dict[str, Any], label: str
) -> None:
    aioclient_mock.get(f"{API_BASE}clubs/home-club", json=body)
    aioclient_mock.get(CLUB_URL, json=body)
    aioclient_mock.get(f"{CLUB_URL}/capacity", json=body)
    aioclient_mock.get(f"{API_BASE}billing/v2/fee-schedule", json=body)
    aioclient_mock.get(f"{API_BASE}clubs", json=body)
    with pytest.raises(PlanetFitnessError, match=f"^Unexpected {label} response: "):
        await call(client_for(hass))


async def test_a_response_that_is_not_an_object_is_an_error(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(f"{API_BASE}billing/v2/balance", json=[1, 2])
    with pytest.raises(PlanetFitnessError, match=r"^GET billing/v2/balance: unexpected response$"):
        await client_for(hass).async_get_balance()


def test_errors_carry_their_message_and_status() -> None:
    error = PlanetFitnessError("something broke", status=502)
    assert str(error) == "something broke" and error.status == 502
    assert PlanetFitnessError("no status").status is None
    limited = PlanetFitnessRateLimitError(45)
    assert str(limited) == "Rate limited by Planet Fitness"
    assert limited.status == 429 and limited.retry_after == 45 and limited.sent
    assert not PlanetFitnessRateLimitError(1, sent=False).sent


def test_a_login_error_reads_as_its_detail_or_else_its_reason() -> None:
    bare = LoginError("invalid_code")
    assert str(bare) == "invalid_code" and bare.reason == "invalid_code"
    detailed = LoginError("invalid_code", "The code was wrong")
    assert str(detailed) == "The code was wrong" and detailed.reason == "invalid_code"
