"""The keys saved in config entries and the documented defaults."""

from __future__ import annotations

from datetime import date, timedelta
import json
from pathlib import Path

from custom_components.planet_fitness import const

STRINGS = json.loads(
    (Path(__file__).parents[1] / "custom_components" / "planet_fitness" / "strings.json").read_text("utf-8")
)


def test_saved_keys_keep_their_released_names() -> None:
    assert const.DOMAIN == "planet_fitness"
    assert const.CONF_TOKEN == "token"
    assert const.CONF_CLUB_ID == "club_id"
    assert const.CONF_ZIP_CODE == "zip_code"
    assert const.SUBENTRY_CLUB == "club"
    assert const.CONF_LOW_THRESHOLD == "low_threshold"
    assert const.CONF_HIGH_THRESHOLD == "high_threshold"
    assert const.CONF_BUSIER_FACTOR == "busier_factor"
    assert const.CONF_VISIT_MINUTES == "visit_minutes"
    assert const.CURRENCY == "USD"


def test_the_option_keys_are_the_fields_of_the_options_form() -> None:
    fields = set(STRINGS["options"]["step"]["init"]["data"])
    assert fields == {
        const.CONF_LOW_THRESHOLD,
        const.CONF_HIGH_THRESHOLD,
        const.CONF_BUSIER_FACTOR,
        const.CONF_VISIT_MINUTES,
    }


def test_the_club_form_fields_are_the_saved_keys() -> None:
    club = STRINGS["config_subentries"]["club"]["step"]
    assert const.CONF_ZIP_CODE in club["user"]["data"]
    assert const.CONF_CLUB_ID in club["pick"]["data"]


def test_documented_defaults() -> None:
    assert const.DEFAULT_LOW_THRESHOLD == 25
    assert const.DEFAULT_HIGH_THRESHOLD == 50
    assert const.DEFAULT_BUSIER_FACTOR == 1.25
    assert const.DEFAULT_VISIT_MINUTES == 60


def test_history_limits() -> None:
    assert date(1992, 1, 1) == const.EARLIEST_START
    assert const.HISTORY_MAX_WINDOWS == 40
    assert timedelta(minutes=15) == const.TREND_MIN_SPAN
