"""Sign-in page handling, token endpoint and protocol values, with mocked HTTP."""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
import email.utils
import hashlib
import json
import time
from typing import Any
import urllib.parse

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import pytest
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.planet_fitness.api import (
    EmailCodeLogin,
    LoginError,
    PlanetFitnessAuthError,
    PlanetFitnessConnectionError,
    PlanetFitnessError,
    PlanetFitnessRateLimitError,
    auth,
)
from custom_components.planet_fitness.api.auth import jwt_claims, parse_retry_after, post_token
from custom_components.planet_fitness.api.const import AUTH_DOMAIN, REDIRECT_URI

from .conftest import fake_jwt

IDENTIFIER = f"{AUTH_DOMAIN}/u/login/identifier"
CHALLENGE = f"{AUTH_DOMAIN}/u/login/passwordless-email-challenge"
RESUME = f"{AUTH_DOMAIN}/authorize/resume"
TOKEN_URL = f"{AUTH_DOMAIN}/oauth/token"

EMAIL_PAGE = """<html><body><form method="POST">
<input type="hidden" name="state" value="S1"><input type="text" name="username" value="">
<button type="submit" name="action" value="default">Continue</button></form></body></html>"""
CODE_PAGE = """<html><body><form method="POST"><input type="hidden" name="state" value="S1">
<input type="text" name="code" value=""><button type="submit" name="action" value="default">Continue</button>
</form></body></html>"""


class FakeResponse:
    def __init__(self, status: int = 200, headers: dict[str, str] | None = None, text: str = "", body: Any = None):
        self.status = status
        self.headers = headers or {}
        self._text = text
        self._body = body

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def text(self) -> str:
        return self._text

    async def json(self, content_type: str | None = None) -> Any:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class FakeSession:
    def __init__(self, responses: list[FakeResponse] | FakeResponse) -> None:
        self._responses = responses
        self.calls: list[dict[str, Any]] = []

    def _next(self) -> FakeResponse:
        if isinstance(self._responses, FakeResponse):
            return self._responses
        return self._responses.pop(0)

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        headers = dict(kwargs.pop("headers", None) or {})
        self.calls.append({"method": method, "url": url, "headers": headers, **kwargs})
        return self._next()

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append({"method": "POST", "url": url, **kwargs})
        return self._next()


def redirect(location: str, status: int = 302) -> FakeResponse:
    return FakeResponse(status, {"Location": location})


def login_on(session: FakeSession) -> EmailCodeLogin:
    return EmailCodeLogin(session)  # type: ignore[arg-type]


def mock_pages(aioclient_mock: AiohttpClientMocker, callback: str, code_page: str = CODE_PAGE) -> None:
    aioclient_mock.get(f"{AUTH_DOMAIN}/authorize", status=302, headers={"Location": "/u/login/identifier?state=S1"})
    aioclient_mock.get(IDENTIFIER, text=EMAIL_PAGE)
    aioclient_mock.post(IDENTIFIER, status=302, headers={"Location": "/u/login/passwordless-email-challenge?state=S1"})
    aioclient_mock.get(CHALLENGE, text=code_page)
    aioclient_mock.post(CHALLENGE, status=302, headers={"Location": "/authorize/resume?state=S1"})
    aioclient_mock.get(RESUME, status=302, headers={"Location": callback})
    aioclient_mock.post(TOKEN_URL, json={"access_token": fake_jwt(), "refresh_token": "r", "expires_in": 100})


# ---- the sign-in form parser -------------------------------------------------


def test_a_form_keeps_its_action_and_method_as_written() -> None:
    form = auth._find_form(
        '<form method="post" action="/u/other?x=1"><input name="code">'
        '<button name="action" value="default">Go</button></form>',
        "code",
    )
    assert form is not None
    assert form.action == "/u/other?x=1" and form.method == "POST"


async def test_a_form_is_posted_to_its_own_action_or_else_to_its_page() -> None:
    page = "https://login.example.com/u/page?state=S1"
    with_action = auth._find_form(
        '<form method="POST" action="/u/other?x=1"><input name="code">'
        '<button name="action" value="default">Go</button></form>',
        "code",
    )
    without_action = auth._find_form(
        '<form method="POST"><input name="code"><button name="action" value="default">Go</button></form>', "code"
    )
    assert with_action is not None and without_action is not None
    for form, target in ((with_action, "https://login.example.com/u/other?x=1"), (without_action, page)):
        session = FakeSession(FakeResponse(200))
        login = login_on(session)
        login._page_url = page
        await login._submit(form, {"code": "1"})
        assert session.calls[0]["url"] == target
        assert session.calls[0]["method"] == "POST"


async def test_a_form_submission_carries_hidden_checked_and_named_fields_but_never_password_fields() -> None:
    page = """<form method="POST"><input type="hidden" name="state" value="S1"><input name="empty">
    <input type="hidden" name="flag" value><input type="text" name="username">
    <input type="password" name="password" value="secret"><input type="password" value="x">
    <input type="radio" name="plan" value="a"><input type="radio" name="plan" value="b" checked>
    <input type="radio" name="skipped" value="c"><input value="nameless">
    <button type="submit" name="action" value="resend">Resend</button>
    <button type="submit" name="action" value="default">Go</button></form>"""
    form = auth._find_form(page, "username")
    assert form is not None
    session = FakeSession(FakeResponse(200))
    login = login_on(session)
    login._page_url = "https://login.example.com/u/page"
    await login._submit(form, {"username": "member@example.com"})
    assert session.calls[0]["data"] == {
        "state": "S1",
        "empty": "",
        "flag": "",
        "username": "member@example.com",
        "plan": "b",
        "action": "default",
    }


def test_closing_tags_inside_a_form_do_not_end_the_form() -> None:
    page = """<form method="POST"><div><input name="a"></div><p>text</p><input name="code">
    <button name="action" value="default">Go</button></form><input name="stray">"""
    form = auth._find_form(page, "code")
    assert form is not None
    assert form.field_names == {"a", "code"}


def test_a_button_needs_a_name_and_the_asked_value() -> None:
    page = """<form method="POST"><input name="code"><button value="default">Nameless</button>
    <button name="action" value="resend">Resend</button><button name="skip">Valueless</button></form>"""
    form = auth._forms(page)[0]
    assert form.button("default") is None
    assert form.button("resend") == {"name": "action", "value": "resend"}
    assert auth._find_form(page, "code") is None


def test_only_post_forms_count() -> None:
    page = '<form method="get"><input name="code"><button name="action" value="default">Go</button></form>'
    assert auth._forms(page) == []
    assert auth._forms("<form><input name='code'></form>") == []


# ---- fetching sign-in pages --------------------------------------------------


async def test_pages_are_requested_with_browser_like_headers_and_without_following_redirects() -> None:
    session = FakeSession(FakeResponse(200, text="<html></html>"))
    login = login_on(session)
    status, url, html = await login._fetch("https://login.example.com/start")
    assert (status, url, html) == (200, "https://login.example.com/start", "<html></html>")
    call = session.calls[0]
    assert call["method"] == "GET" and call["data"] is None
    assert call["allow_redirects"] is False
    assert call["headers"] == {
        "User-Agent": "Mozilla/5.0 (compatible; planet_fitness-homeassistant)",
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US",
    }
    assert call["timeout"].total == 20


async def test_a_post_sends_origin_and_referer_and_a_redirect_turns_into_a_plain_get() -> None:
    session = FakeSession([redirect("/next?x=1", 303), FakeResponse(200, text="done")])
    login = login_on(session)
    result = await login._fetch("https://login.example.com/u/page", {"a": "b"}, referer="https://login.example.com/ref")
    assert result == (200, "https://login.example.com/next?x=1", "done")
    first, second = session.calls
    assert first["method"] == "POST" and first["data"] == {"a": "b"}
    assert first["headers"]["Origin"] == "https://login.planetfitness.com"
    assert first["headers"]["Referer"] == "https://login.example.com/ref"
    assert second["method"] == "GET" and second["data"] is None
    assert "Origin" not in second["headers"]
    assert second["headers"]["Referer"] == "https://login.example.com/ref"


async def test_a_get_without_a_referer_sends_neither_referer_nor_origin() -> None:
    session = FakeSession(FakeResponse(200))
    await login_on(session)._fetch("https://login.example.com/start")
    assert "Referer" not in session.calls[0]["headers"] and "Origin" not in session.calls[0]["headers"]


@pytest.mark.parametrize(
    ("status", "headers", "followed"),
    [
        (299, {"Location": "/next"}, False),
        (300, {"Location": "/next"}, True),
        (399, {"Location": "/next"}, True),
        (400, {"Location": "/next"}, False),
        (302, {}, False),
        (404, {}, False),
    ],
)
async def test_only_3xx_responses_with_a_location_are_followed(
    status: int, headers: dict[str, str], followed: bool
) -> None:
    session = FakeSession([FakeResponse(status, headers, "first"), FakeResponse(200, text="second")])
    result = await login_on(session)._fetch("https://login.example.com/start")
    if followed:
        assert result == (200, "https://login.example.com/next", "second")
    else:
        assert result == (status, "https://login.example.com/start", "first")
    assert len(session.calls) == (2 if followed else 1)


async def test_a_redirect_to_the_app_callback_is_returned_without_a_body() -> None:
    callback = f"{REDIRECT_URI}?code=C&state=S"
    session = FakeSession(FakeResponse(302, {"Location": callback}, "ignored"))
    assert await login_on(session)._fetch("https://login.example.com/x") == (302, callback, "")


async def test_an_http_redirect_to_a_plain_http_url_is_followed() -> None:
    session = FakeSession([redirect("http://login.example.com/plain"), FakeResponse(200, text="ok")])
    result = await login_on(session)._fetch("https://login.example.com/x")
    assert result == (200, "http://login.example.com/plain", "ok")


async def test_a_sixth_redirect_gives_up_after_six_requests_while_five_redirects_still_reach_the_page() -> None:
    session = FakeSession(redirect("/again"))
    with pytest.raises(PlanetFitnessError, match="Too many redirects") as err:
        await login_on(session)._fetch("https://login.example.com/x")
    assert len(session.calls) == 6
    assert type(err.value) is PlanetFitnessError

    session = FakeSession([redirect("/again")] * 5 + [FakeResponse(200, text="end")])
    assert (await login_on(session)._fetch("https://login.example.com/x"))[2] == "end"


async def test_page_statuses_map_to_the_right_errors() -> None:
    with pytest.raises(PlanetFitnessRateLimitError) as limited:
        await login_on(FakeSession(FakeResponse(429)))._fetch("https://login.example.com/x")
    assert limited.value.status == 429
    for status in (500, 503):
        with pytest.raises(PlanetFitnessError) as err:
            await login_on(FakeSession(FakeResponse(status)))._fetch("https://login.example.com/x")
        assert type(err.value) is PlanetFitnessError
        assert err.value.status == status and str(err.value) == f"Sign-in page returned HTTP {status}"
    for status in (430, 499):
        result = await login_on(FakeSession(FakeResponse(status, text="t")))._fetch("https://login.example.com/x")
        assert result[0] == status


async def test_network_failures_on_a_page_are_connection_errors() -> None:
    class Failing:
        def request(self, *args: Any, **kwargs: Any) -> Any:
            raise TimeoutError("slow")

    with pytest.raises(PlanetFitnessConnectionError, match="slow"):
        await EmailCodeLogin(Failing())._fetch("https://login.example.com/x")  # type: ignore[arg-type]


# ---- the sign-in flow --------------------------------------------------------


async def test_the_authorize_request_carries_the_documented_parameters(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    login = EmailCodeLogin(async_get_clientsession(hass))
    mock_pages(aioclient_mock, f"{REDIRECT_URI}?code=C&state={login._state}")
    await login.async_request_code("member@example.com")
    url = aioclient_mock.mock_calls[0][1]
    assert url.scheme == "https" and url.host == "login.planetfitness.com" and url.path == "/authorize"
    query = dict(urllib.parse.parse_qsl(url.query_string, strict_parsing=True))
    challenge, nonce = query.pop("code_challenge"), query.pop("nonce")
    expected = base64.urlsafe_b64encode(hashlib.sha256(login._verifier.encode()).digest()).rstrip(b"=").decode()
    assert challenge == expected and "=" not in challenge
    assert len(nonce) == 32
    assert query == {
        "scope": "openid offline_access",
        "audience": "https://*.api.planetfitness.com",
        "connection": "email",
        "ui_locales": "en",
        "ext-countryCode": "US",
        "ext-appVersion": "10.0.5",
        "response_type": "code",
        "code_challenge_method": "S256",
        "client_id": "V90DU2UBXm6sbkpk0rj08i0ol3rQey06",
        "redirect_uri": "com.planetfitness.pfmobileauth://callback",
        "state": login._state,
    }


async def test_each_sign_in_step_sends_the_right_headers(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    login = EmailCodeLogin(async_get_clientsession(hass))
    mock_pages(aioclient_mock, f"{REDIRECT_URI}?code=C&state={login._state}")
    await login.async_request_code("member@example.com")
    await login.async_submit_code("123456")
    calls = aioclient_mock.mock_calls
    page_headers = {
        "User-Agent": "Mozilla/5.0 (compatible; planet_fitness-homeassistant)",
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US",
    }

    def sent(method: str, path: str) -> dict[str, str]:
        (headers,) = [c[3] for c in calls if c[0] == method and c[1].path == path]
        return headers

    pages = [
        sent("GET", "/authorize"),
        sent("GET", "/u/login/identifier"),
        sent("POST", "/u/login/identifier"),
        sent("GET", "/u/login/passwordless-email-challenge"),
        sent("POST", "/u/login/passwordless-email-challenge"),
        sent("GET", "/authorize/resume"),
    ]
    for headers in pages:
        assert {k: headers.get(k) for k in page_headers} == page_headers
    assert "Referer" not in pages[0] and "Origin" not in pages[0]
    assert pages[2]["Referer"] == f"{IDENTIFIER}?state=S1"
    assert "Origin" not in pages[3]
    assert pages[4]["Referer"] == f"{CHALLENGE}?state=S1"
    assert "Origin" not in pages[5]
    assert sent("POST", "/oauth/token")["Accept"] == "application/json"


async def test_the_token_exchange_form_and_the_stored_token(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    login = EmailCodeLogin(async_get_clientsession(hass))
    mock_pages(aioclient_mock, f"{REDIRECT_URI}?code=AUTHCODE&state={login._state}")
    await login.async_request_code("member@example.com")
    before = time.time()
    token = await login.async_submit_code("123456")
    assert aioclient_mock.mock_calls[6][2] == {
        "grant_type": "authorization_code",
        "client_id": "V90DU2UBXm6sbkpk0rj08i0ol3rQey06",
        "code": "AUTHCODE",
        "code_verifier": login._verifier,
        "redirect_uri": "com.planetfitness.pfmobileauth://callback",
    }
    assert before + 100 <= token["expires_at"] <= time.time() + 100
    assert token["refresh_token"] == "r"


async def test_a_page_that_is_not_the_email_form_is_reported_with_its_address_but_not_its_query(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(f"{AUTH_DOMAIN}/authorize", text="<html>new</html>")
    with pytest.raises(LoginError) as err:
        await EmailCodeLogin(async_get_clientsession(hass)).async_request_code("member@example.com")
    assert err.value.reason == "unexpected_page"
    assert str(err.value) == f"No email form at {AUTH_DOMAIN}/authorize (HTTP 200)"


async def test_after_the_email_a_page_with_no_form_is_unexpected_and_the_email_form_again_is_a_bad_address(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(f"{AUTH_DOMAIN}/authorize", status=302, headers={"Location": "/u/login/identifier?state=S1"})
    aioclient_mock.get(IDENTIFIER, text=EMAIL_PAGE)
    aioclient_mock.post(IDENTIFIER, text="<html>maintenance</html>")
    with pytest.raises(LoginError) as err:
        await EmailCodeLogin(async_get_clientsession(hass)).async_request_code("member@example.com")
    assert err.value.reason == "unexpected_page"
    assert str(err.value) == f"No code form at {IDENTIFIER} (HTTP 200)"

    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{AUTH_DOMAIN}/authorize", status=302, headers={"Location": "/u/login/identifier?state=S1"})
    aioclient_mock.get(IDENTIFIER, text=EMAIL_PAGE)
    aioclient_mock.post(IDENTIFIER, status=400, text=EMAIL_PAGE)
    with pytest.raises(LoginError) as err:
        await EmailCodeLogin(async_get_clientsession(hass)).async_request_code("not-an-email")
    assert err.value.reason == "invalid_email"
    assert str(err.value) == f"No code form at {IDENTIFIER} (HTTP 400)"


async def test_submitting_a_code_before_requesting_one_is_unexpected(hass: HomeAssistant) -> None:
    with pytest.raises(LoginError) as err:
        await EmailCodeLogin(async_get_clientsession(hass)).async_submit_code("123456")
    assert err.value.reason == "unexpected_page"
    assert str(err.value) == "No code form; request a code first"


async def test_a_code_that_ends_somewhere_unexpected_is_reported_with_the_address(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    login = EmailCodeLogin(async_get_clientsession(hass))
    mock_pages(aioclient_mock, f"{REDIRECT_URI}?code=C&state={login._state}")
    await login.async_request_code("member@example.com")
    aioclient_mock.clear_requests()
    aioclient_mock.post(CHALLENGE, status=302, headers={"Location": "/somewhere?x=1"})
    aioclient_mock.get(f"{AUTH_DOMAIN}/somewhere", text="<html>nothing</html>")
    with pytest.raises(LoginError) as err:
        await login.async_submit_code("123456")
    assert err.value.reason == "unexpected_page"
    assert str(err.value) == f"Ended at {AUTH_DOMAIN}/somewhere (HTTP 200)"


async def test_a_rejected_code_can_be_retried_on_the_page_that_came_back(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    login = EmailCodeLogin(async_get_clientsession(hass))
    mock_pages(aioclient_mock, f"{REDIRECT_URI}?code=C&state={login._state}")
    await login.async_request_code("member@example.com")
    aioclient_mock.clear_requests()
    aioclient_mock.post(CHALLENGE, status=400, text=CODE_PAGE.replace("S1", "S2"))
    with pytest.raises(LoginError) as err:
        await login.async_submit_code("000000")
    assert err.value.reason == "invalid_code"
    assert login._page_url == f"{CHALLENGE}?state=S1"
    assert "S2" in (login._page_html or "")

    aioclient_mock.clear_requests()
    aioclient_mock.post(CHALLENGE, status=302, headers={"Location": "/authorize/resume?state=S2"})
    aioclient_mock.get(RESUME, status=302, headers={"Location": f"{REDIRECT_URI}?code=C&state={login._state}"})
    aioclient_mock.post(TOKEN_URL, json={"access_token": fake_jwt(), "refresh_token": "r", "expires_in": 100})
    token = await login.async_submit_code("111111")
    assert token["refresh_token"] == "r"
    retry = aioclient_mock.mock_calls[0]
    assert retry[0] == "POST" and retry[1].path == "/u/login/passwordless-email-challenge"
    assert retry[2]["state"] == "S2" and retry[2]["code"] == "111111"


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ("error=access_denied&error_description=Not%20allowed&state={state}", "access_denied: Not allowed"),
        ("error=server_error&error_description=Try%20later&state={state}", "server_error: Try later"),
        ("code=C&state=OTHER", "State mismatch on the callback"),
        ("code=C", "State mismatch on the callback"),
    ],
)
async def test_callback_errors_and_a_wrong_state_are_unexpected_pages(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, query: str, message: str
) -> None:
    login = EmailCodeLogin(async_get_clientsession(hass))
    mock_pages(aioclient_mock, f"{REDIRECT_URI}?{query.format(state=login._state)}")
    await login.async_request_code("member@example.com")
    with pytest.raises(LoginError) as err:
        await login.async_submit_code("123456")
    assert err.value.reason == "unexpected_page"
    assert str(err.value) == message
    assert not any(call[1].path == "/oauth/token" for call in aioclient_mock.mock_calls)


async def test_a_callback_error_without_a_description_still_names_the_error(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    login = EmailCodeLogin(async_get_clientsession(hass))
    mock_pages(aioclient_mock, f"{REDIRECT_URI}?error=server_error&state={login._state}")
    await login.async_request_code("member@example.com")
    with pytest.raises(LoginError) as err:
        await login.async_submit_code("123456")
    assert err.value.reason == "unexpected_page"
    assert str(err.value).startswith("server_error")


def test_the_authorize_url_is_a_fresh_pkce_request_each_time() -> None:
    login = login_on(FakeSession(FakeResponse()))
    first, second = login._authorize_url(), login._authorize_url()
    nonces = [dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(u).query))["nonce"] for u in (first, second)]
    assert nonces[0] != nonces[1]
    other = login_on(FakeSession(FakeResponse()))
    assert other._verifier != login._verifier and other._state != login._state
    assert 43 <= len(login._verifier) <= 128 and 43 <= len(other._verifier) <= 128
    assert first.startswith(f"{AUTH_DOMAIN}/authorize?")


# ---- the token endpoint ------------------------------------------------------


async def test_the_token_request_is_a_form_post_asking_for_json() -> None:
    session = FakeSession(FakeResponse(200, body={"access_token": "a"}))
    body = await post_token(session, {"grant_type": "refresh_token"})  # type: ignore[arg-type]
    assert body == {"access_token": "a"}
    call = session.calls[0]
    assert call["url"] == "https://login.planetfitness.com/oauth/token"
    assert call["data"] == {"grant_type": "refresh_token"}
    assert call["headers"] == {"Accept": "application/json"}
    assert call["timeout"].total == 20


@pytest.mark.parametrize("status", [400, 401, 403])
async def test_a_rejected_token_request_is_an_auth_error(status: int) -> None:
    session = FakeSession(FakeResponse(status, body={"error": "invalid_grant"}))
    with pytest.raises(PlanetFitnessAuthError) as err:
        await post_token(session, {})  # type: ignore[arg-type]
    assert err.value.status == status
    assert str(err.value) == "Token request rejected: invalid_grant"


@pytest.mark.parametrize(
    ("status", "body", "message"),
    [
        (402, {"error": "nope"}, "Token request failed: HTTP 402 nope"),
        (404, None, "Token request failed: HTTP 404"),
        (500, {}, "Token request failed: HTTP 500"),
        (200, {"token_type": "Bearer"}, "Token request failed: HTTP 200"),
        (200, ["access_token"], "Token request failed: HTTP 200"),
        (201, {"access_token": "a"}, "Token request failed: HTTP 201"),
        (401, {"access_token": "a"}, None),
    ],
)
async def test_other_token_responses_are_plain_errors_or_not_successes(
    status: int, body: Any, message: str | None
) -> None:
    with pytest.raises(PlanetFitnessError) as err:
        await post_token(FakeSession(FakeResponse(status, body=body)), {})  # type: ignore[arg-type]
    assert err.value.status == status
    if message is not None:
        assert type(err.value) is PlanetFitnessError
        assert str(err.value) == message


async def test_a_token_response_that_is_not_json_is_still_mapped_by_status() -> None:
    with pytest.raises(PlanetFitnessError) as err:
        await post_token(FakeSession(FakeResponse(502, body=ValueError("bad"))), {})  # type: ignore[arg-type]
    assert str(err.value) == "Token request failed: HTTP 502"
    with pytest.raises(PlanetFitnessAuthError):
        await post_token(FakeSession(FakeResponse(401, body=ValueError("bad"))), {})  # type: ignore[arg-type]


async def test_a_token_rate_limit_carries_the_retry_after_header() -> None:
    with pytest.raises(PlanetFitnessRateLimitError) as err:
        await post_token(FakeSession(FakeResponse(429, {"Retry-After": "45"}, body={})), {})  # type: ignore[arg-type]
    assert err.value.retry_after == 45
    with pytest.raises(PlanetFitnessRateLimitError) as err:
        await post_token(FakeSession(FakeResponse(429, body={})), {})  # type: ignore[arg-type]
    assert err.value.retry_after is None


async def test_token_network_failures_are_connection_errors() -> None:
    class Failing:
        def post(self, *args: Any, **kwargs: Any) -> Any:
            raise TimeoutError("slow")

    with pytest.raises(PlanetFitnessConnectionError, match="slow"):
        await post_token(Failing(), {})  # type: ignore[arg-type]


def test_a_token_without_expires_in_lasts_an_hour_and_one_with_it_lasts_that_long() -> None:
    before = time.time()
    token = auth.token_from_response({"access_token": "a", "expires_in": "100"})
    assert before + 100 <= token["expires_at"] <= time.time() + 100
    before = time.time()
    token = auth.token_from_response({"access_token": "a"})
    assert before + 3600 <= token["expires_at"] <= time.time() + 3600
    assert set(token) == {"access_token", "refresh_token", "expires_at"}


# ---- JWT claims and Retry-After --------------------------------------------


def jwt_with(payload: bytes) -> str:
    return "h." + base64.urlsafe_b64encode(payload).rstrip(b"=").decode() + ".s"


@pytest.mark.parametrize("subject", ["a", "ab", "abc", "abcd", "email|test-member", "x" * 21, "x" * 22])
def test_jwt_claims_decode_payloads_of_every_padding_length(subject: str) -> None:
    claims = {"sub": subject, "n": 1}
    assert jwt_claims(jwt_with(json.dumps(claims).encode())) == claims
    assert jwt_claims(fake_jwt(subject))["sub"] == subject


@pytest.mark.parametrize("token", ["", "abc", "a.b", "a.!!!.c", jwt_with(b"not json"), jwt_with(b"\xff\xfe")])
def test_jwt_claims_of_a_malformed_token_are_empty(token: str) -> None:
    assert jwt_claims(token) == {}


def test_retry_after_seconds_may_be_fractional() -> None:
    assert parse_retry_after("2.5") == 2.5


def test_retry_after_never_goes_below_zero() -> None:
    assert parse_retry_after("0") == 0
    assert parse_retry_after("-5") == 0
    past = email.utils.format_datetime(datetime.now(UTC) - timedelta(minutes=5), usegmt=True)
    assert parse_retry_after(past) == 0


def test_a_retry_after_date_without_a_zone_is_read_as_utc() -> None:
    later = datetime.now(UTC) + timedelta(seconds=120)
    naive = email.utils.format_datetime(later.replace(tzinfo=None))
    assert "-0000" in naive
    assert 100 < (parse_retry_after(naive) or 0) <= 120


def test_a_retry_after_more_than_a_day_away_is_capped_at_a_day() -> None:
    far = email.utils.format_datetime(datetime.now(UTC) + timedelta(days=10), usegmt=True)
    assert parse_retry_after(far) == 86400
    assert parse_retry_after("864000") == 86400


def test_an_empty_retry_after_is_missing() -> None:
    assert parse_retry_after("") is None
    assert parse_retry_after(None) is None
