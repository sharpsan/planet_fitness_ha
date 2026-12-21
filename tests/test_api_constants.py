"""The protocol values and tuning constants, pinned to what the app and docs/API.md describe."""

from __future__ import annotations

from custom_components.planet_fitness.api import auth, const


def test_sign_in_protocol_values() -> None:
    assert const.AUTH_DOMAIN == "https://login.planetfitness.com"
    assert const.CLIENT_ID == "V90DU2UBXm6sbkpk0rj08i0ol3rQey06"
    assert const.REDIRECT_URI == "com.planetfitness.pfmobileauth://callback"
    assert const.AUDIENCE == "https://*.api.planetfitness.com"
    assert const.LOGIN_SCOPE == "openid offline_access"
    assert const.REFRESH_SCOPE == "openid offline_access"
    assert const.APP_VERSION == "10.0.5"
    assert const.AUTHORIZE_EXTRAS == {
        "connection": "email",
        "ui_locales": "en",
        "ext-countryCode": "US",
        "ext-appVersion": "10.0.5",
    }
    assert const.AUTH_HEADERS == {"Accept": "application/json"}


def test_api_values() -> None:
    assert const.API_BASE == "https://api.planetfitness.com/mobile/"
    assert const.API_HEADERS == {
        "Accept": "application/json",
        "User-Agent": "pfx-mobile",
        "Accept-Version": "25",
        "Mobile-App-Version": "10.0.5",
        "Mobile-App-Platform": "Android",
        "mobile-app-preview-mode": "false",
        "Accept-Language": "en-US",
        "countryCode": "US",
    }


def test_tuning_constants() -> None:
    assert const.REQUEST_TIMEOUT == 20
    assert const.TOKEN_REFRESH_MARGIN == 120
    assert const.RATE_LIMIT_PAUSE == 900
    assert const.HISTORY_PAGE_SIZE == 500
    assert const.HISTORY_MAX_PAGES == 5
    assert auth.MAX_REDIRECTS == 6
    assert auth.MAX_RETRY_AFTER == 86400
