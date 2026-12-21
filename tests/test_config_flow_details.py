"""Config flow details: error keys, sign-in session lifecycle, form values and the club picker label."""

from __future__ import annotations

from collections.abc import Generator
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.planet_fitness.api import (
    ClubSummary,
    LoginError,
    PlanetFitnessAuthError,
    PlanetFitnessConnectionError,
    PlanetFitnessError,
    PlanetFitnessRateLimitError,
)
from custom_components.planet_fitness.config_flow import _club_label, _error_key
from custom_components.planet_fitness.const import (
    CONF_BUSIER_FACTOR,
    CONF_CODE,
    CONF_EMAIL,
    CONF_HIGH_THRESHOLD,
    CONF_LOW_THRESHOLD,
    CONF_VISIT_MINUTES,
    CONF_ZIP_CODE,
    DOMAIN,
    SUBENTRY_CLUB,
)

from .conftest import build_client_mock, make_token


@pytest.fixture
def mock_login() -> Generator[MagicMock]:
    login = MagicMock()
    login.async_request_code = AsyncMock()
    login.async_submit_code = AsyncMock(return_value=make_token())
    with patch("custom_components.planet_fitness.config_flow.EmailCodeLogin", return_value=login):
        yield login


@pytest.fixture
def flow_client() -> Generator[MagicMock]:
    client = build_client_mock()
    with patch("custom_components.planet_fitness.config_flow.PlanetFitnessClient", return_value=client):
        yield client


@pytest.fixture
def sessions() -> Generator[list[MagicMock]]:
    created: list[MagicMock] = []

    def create(*args: Any, **kwargs: Any) -> MagicMock:
        session = MagicMock()
        created.append(session)
        return session

    with patch("custom_components.planet_fitness.config_flow.async_create_clientsession", side_effect=create):
        yield created


def suggested(result: Any, key: str) -> Any:
    marker = next(k for k in result["data_schema"].schema if k == key)
    return (marker.description or {}).get("suggested_value", "<none>")


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (LoginError("invalid_email"), "invalid_email"),
        (LoginError("invalid_code"), "invalid_code"),
        (LoginError("page_changed"), "unexpected_page"),
        (PlanetFitnessRateLimitError(30), "rate_limited"),
        (PlanetFitnessAuthError("rejected"), "invalid_auth"),
        (PlanetFitnessConnectionError("down"), "cannot_connect"),
        (PlanetFitnessError("HTTP 500", status=500), "cannot_connect"),
    ],
)
def test_error_keys(error: Exception, key: str) -> None:
    assert _error_key(error) == key


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (PlanetFitnessRateLimitError(30), "rate_limited"),
        (PlanetFitnessAuthError("rejected"), "invalid_auth"),
        (LoginError("page_changed"), "unexpected_page"),
    ],
)
async def test_the_email_step_shows_the_error_for_what_went_wrong(
    hass: HomeAssistant, mock_login: MagicMock, error: Exception, key: str
) -> None:
    mock_login.async_request_code.side_effect = error
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"email": "member@example.com"})
    assert result["step_id"] == "user" and result["errors"] == {"base": key}


async def test_the_code_step_shows_a_rate_limit_and_keeps_the_sign_in_for_a_retry(
    hass: HomeAssistant, mock_login: MagicMock, flow_client: MagicMock, sessions: list[MagicMock]
) -> None:
    mock_login.async_submit_code.side_effect = PlanetFitnessRateLimitError(30)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"email": "member@example.com"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "123456"})
    assert result["step_id"] == "code" and result["errors"] == {"base": "rate_limited"}
    assert result["description_placeholders"] == {"email": "member@example.com"}
    sessions[0].detach.assert_not_called()


async def test_a_sign_in_without_an_account_id_aborts(
    hass: HomeAssistant, mock_login: MagicMock, flow_client: MagicMock
) -> None:
    flow_client.subject = None
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"email": "member@example.com"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "123456"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "unexpected_page"


async def test_each_email_gets_its_own_session_and_the_previous_one_is_released(
    hass: HomeAssistant, mock_login: MagicMock, sessions: list[MagicMock]
) -> None:
    mock_login.async_request_code.side_effect = [PlanetFitnessConnectionError("down"), None]
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert sessions == []
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"email": "member@example.com"})
    assert len(sessions) == 1
    sessions[0].detach.assert_not_called()

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"email": "member@example.com"})
    assert result["step_id"] == "code"
    assert len(sessions) == 2
    sessions[0].detach.assert_called_once_with()
    sessions[1].detach.assert_not_called()


async def test_the_sign_in_session_is_its_own_and_is_not_closed_with_the_flow_helper(
    hass: HomeAssistant, mock_login: MagicMock
) -> None:
    with patch("custom_components.planet_fitness.config_flow.async_create_clientsession") as create:
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        await hass.config_entries.flow.async_configure(result["flow_id"], {"email": "member@example.com"})
    create.assert_called_once_with(hass, auto_cleanup=False)


async def test_the_session_is_released_once_sign_in_succeeds(
    hass: HomeAssistant, mock_login: MagicMock, flow_client: MagicMock, sessions: list[MagicMock]
) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"email": "member@example.com"})
    with patch("custom_components.planet_fitness.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "123456"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    sessions[0].detach.assert_called_once_with()


async def test_the_session_is_released_when_the_sign_in_is_rejected_and_a_new_email_starts_over(
    hass: HomeAssistant, mock_login: MagicMock, flow_client: MagicMock, sessions: list[MagicMock]
) -> None:
    flow_client.async_get_home_club.side_effect = PlanetFitnessAuthError("rejected")
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"email": "member@example.com"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "123456"})
    assert result["step_id"] == "user" and result["errors"] == {"base": "invalid_auth"}
    sessions[0].detach.assert_called_once_with()

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"email": "member@example.com"})
    assert len(sessions) == 2
    sessions[0].detach.assert_called_once_with()  # not released a second time


async def test_a_rejected_sign_in_during_reauth_returns_to_the_reauth_form(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_login: MagicMock, flow_client: MagicMock
) -> None:
    config_entry.add_to_hass(hass)
    flow_client.async_get_home_club.side_effect = PlanetFitnessAuthError("rejected")
    result = await config_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"email": "member@example.com"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "123456"})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm" and result["errors"] == {"base": "invalid_auth"}


async def test_abandoning_the_flow_releases_the_session(
    hass: HomeAssistant, mock_login: MagicMock, sessions: list[MagicMock]
) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"email": "member@example.com"})
    sessions[0].detach.assert_not_called()
    hass.config_entries.flow.async_abort(result["flow_id"])
    sessions[0].detach.assert_called_once_with()


async def test_the_email_form_starts_empty_and_keeps_what_was_typed_after_an_error(
    hass: HomeAssistant, mock_login: MagicMock
) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert suggested(result, "email") == "<none>"

    mock_login.async_request_code.side_effect = LoginError("invalid_email")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"email": " member@example.com "})
    assert result["errors"] == {"base": "invalid_email"}
    assert suggested(result, "email") == "member@example.com"


async def test_the_options_form_shows_the_saved_options_then_what_was_just_entered(
    hass: HomeAssistant, mock_client: MagicMock
) -> None:
    saved = {CONF_LOW_THRESHOLD: 21, CONF_HIGH_THRESHOLD: 61, CONF_BUSIER_FACTOR: 1.4, CONF_VISIT_MINUTES: 80}
    entry = MockConfigEntry(domain=DOMAIN, unique_id="email|test-member", data={"token": make_token()}, options=saved)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    for key, value in saved.items():
        assert suggested(result, key) == value

    entered = {CONF_LOW_THRESHOLD: 70, CONF_HIGH_THRESHOLD: 30, CONF_BUSIER_FACTOR: 2.0, CONF_VISIT_MINUTES: 45}
    result = await hass.config_entries.options.async_configure(result["flow_id"], entered)
    assert result["errors"] == {CONF_HIGH_THRESHOLD: "high_not_above_low"}
    for key, value in entered.items():
        assert suggested(result, key) == value


def summary(city: str | None, state: str | None, distance_m: float | None) -> ClubSummary:
    return ClubSummary("pfx:clubs:x", "Example Central", city, state, distance_m)


@pytest.mark.parametrize(
    ("club", "label"),
    [
        (summary(None, None, None), "Example Central"),
        (summary("Example City", None, None), "Example Central - Example City"),
        (summary(None, "MO", None), "Example Central - MO"),
        (summary("Example City", "MO", None), "Example Central - Example City, MO"),
        (summary(None, None, 1609.344), "Example Central (1.0 mi)"),
        (summary("Example City", "MO", 0.0), "Example Central - Example City, MO (0.0 mi)"),
        (summary("Example City", "MO", 12874.752), "Example Central - Example City, MO (8.0 mi)"),
        (summary(None, None, 160934.4), "Example Central (100.0 mi)"),
    ],
)
def test_club_label(club: ClubSummary, label: str) -> None:
    assert _club_label(club) == label


async def test_the_session_is_released_before_the_entry_is_created(
    hass: HomeAssistant, mock_login: MagicMock, flow_client: MagicMock, sessions: list[MagicMock]
) -> None:
    released_when_checked: list[bool] = []

    def subject(_: Any = None) -> str:
        released_when_checked.append(sessions[0].detach.called)
        return "email|test-member"

    type(flow_client).subject = PropertyMock(side_effect=subject)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"email": "member@example.com"})
    with patch("custom_components.planet_fitness.async_setup_entry", return_value=True):
        await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "123456"})
    assert released_when_checked and all(released_when_checked)


async def test_failures_while_signing_in_are_logged_for_troubleshooting(
    hass: HomeAssistant, mock_login: MagicMock, flow_client: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.planet_fitness.config_flow")
    mock_login.async_request_code.side_effect = PlanetFitnessConnectionError("code request down")
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"email": "member@example.com"})
    assert "Requesting a sign-in code failed: code request down" in caplog.text

    mock_login.async_request_code.side_effect = None
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"email": "member@example.com"})
    flow_client.async_get_home_club.side_effect = PlanetFitnessConnectionError("api check down")
    await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "123456"})
    assert "Signing in failed: api check down" in caplog.text


async def test_a_failed_club_search_is_logged(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.planet_fitness.config_flow")
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    mock_client.async_search_clubs.side_effect = PlanetFitnessConnectionError("search down")
    result = await hass.config_entries.subentries.async_init(
        (config_entry.entry_id, SUBENTRY_CLUB), context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"location": {"latitude": 39.0, "longitude": -94.5}}
    )
    assert result["errors"] == {"base": "cannot_connect"}
    assert "Club search failed: search down" in caplog.text
    zip_marker = next(k for k in result["data_schema"].schema if k == CONF_ZIP_CODE)
    assert result["data_schema"].schema[zip_marker].config["autocomplete"] == "postal-code"


async def test_input_boxes_carry_their_autocomplete_hints(hass: HomeAssistant, mock_login: MagicMock) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    email = next(k for k in result["data_schema"].schema if k == CONF_EMAIL)
    assert result["data_schema"].schema[email].config["autocomplete"] == "email"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"email": "member@example.com"})
    code = next(k for k in result["data_schema"].schema if k == CONF_CODE)
    assert result["data_schema"].schema[code].config["autocomplete"] == "one-time-code"


async def test_option_boxes_show_their_units(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_client: MagicMock
) -> None:
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    schema = result["data_schema"].schema
    units = {key: schema[key].config.get("unit_of_measurement") for key in (CONF_LOW_THRESHOLD, CONF_HIGH_THRESHOLD)}
    assert units == {CONF_LOW_THRESHOLD: "%", CONF_HIGH_THRESHOLD: "%"}
    assert schema[CONF_VISIT_MINUTES].config["unit_of_measurement"] == "min"
    assert schema[CONF_BUSIER_FACTOR].config.get("unit_of_measurement") is None
