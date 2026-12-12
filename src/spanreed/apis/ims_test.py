import asyncio
import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from spanreed.apis import ims
from spanreed.apis.ims import IsraelWeather, IsraelWeatherPlugin
from spanreed.apis.ims_test_data import (
    TODAY,
    TOMORROW,
    a_wet_winter_day,
    answers,
    day,
    hour,
)
from spanreed.plugin import Plugin


def setup_function() -> None:
    ims.forget_answers()


def _service(days: list[dict[str, Any]]) -> Any:
    """Stand in for the service: it answers with these days."""
    found = answers(days)
    return patch(
        "spanreed.apis.ims._fetch", new=AsyncMock(side_effect=lambda url: found[url])
    )


def test_the_weather_now_is_read_as_numbers_and_words() -> None:
    with _service(a_wet_winter_day()):
        weather = asyncio.run(IsraelWeather().weather("Ramat Gan"))

    now = weather.now
    assert weather.location == "Ramat Gan"
    assert (now.time, now.weather) == ("2026-12-13 07:00", "Clear")
    assert (now.temperature, now.feels_like, now.humidity) == (16.8, 17.0, 53)
    assert (now.wind_speed, now.wind_direction, now.gust_speed) == (1, "SSE", 6)
    assert (now.rain, now.rain_chance, now.uv_index) == (0.0, 0, 0)


def test_the_forecast_has_a_day_for_each_date_and_its_hours_in_order() -> None:
    with _service(a_wet_winter_day()):
        weather = asyncio.run(IsraelWeather().weather("Ramat Gan"))

    assert [d.date for d in weather.days] == [TODAY, TOMORROW]
    today = weather.day(datetime.date(2026, 12, 13))
    assert (today.weather, today.min_temperature, today.max_temperature) == (
        "Rainy",
        12,
        18,
    )
    assert (today.uv_max, today.description) == (3, "Rainy at times.")
    assert [h.time for h in today.hours][:3] == ["07:00", "08:00", "09:00"]
    nine = today.hours[2]
    assert (nine.hour, nine.rain_chance, nine.temperature) == (9, 85, 16.8)
    assert (nine.wind_speed, nine.wind_direction, nine.humidity) == (4, "W", 63)


def test_what_the_service_leaves_out_is_unknown() -> None:
    days = [
        # A day that is far off: no chance of rain, no text, and a highest
        # UV index of 0 although an hour has more.
        day(TODAY, [hour(12, rain_chance=None, uv=4)], uv_max=0, description=None),
    ]
    found = answers(days)
    # The last day has no forecast yet.
    found["https://ims.gov.il/en/city_portal/11"]["forecast_data"]["2026-12-19"] = {
        "hourly": {}
    }
    with patch("spanreed.apis.ims._fetch", new=AsyncMock(side_effect=found.get)):
        weather = asyncio.run(IsraelWeather().weather("Ramat Gan"))

    (only,) = weather.days
    assert (only.uv_max, only.description) == (4, "")
    assert only.hours[0].rain_chance is None
    with pytest.raises(RuntimeError, match="no forecast for 2026-12-20"):
        weather.day(datetime.date(2026, 12, 20))


def test_a_place_is_found_by_its_name_in_either_language_or_by_its_number() -> None:
    with _service(a_wet_winter_day()):
        for asked in ("ramat  gan ", "רמת גן", "11"):
            assert asyncio.run(IsraelWeather().weather(asked)).location == "Ramat Gan"
        assert (
            asyncio.run(IsraelWeather("he").weather("Ramat Gan")).location == "רמת גן"
        )


def test_a_place_that_the_service_does_not_have_is_refused_with_a_hint() -> None:
    with _service(a_wet_winter_day()):
        with pytest.raises(ValueError) as refused:
            asyncio.run(IsraelWeather().weather("Ramat Gun"))

    assert str(refused.value) == (
        "The Israel Meteorological Service has no place named “Ramat Gun”. "
        "Did you mean Ramat Gan or Ramat Hasharon?"
    )


def test_an_answer_is_used_again_until_it_is_old() -> None:
    with _service(a_wet_winter_day()) as fetch:
        asyncio.run(IsraelWeather().weather("Ramat Gan"))
        asyncio.run(IsraelWeather().weather("Ramat Gan"))
        # The places in both languages, and the weather: each once.
        assert fetch.await_count == 3

        with patch("spanreed.apis.ims.time.monotonic", return_value=1e12):
            asyncio.run(IsraelWeather().weather("Ramat Gan"))
        assert fetch.await_count == 6


def _session(status: int, answer: Any) -> MagicMock:
    """Stand in for aiohttp: every request gets this answer."""
    response = MagicMock(status=status)
    response.json = AsyncMock(return_value=answer)
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=None)
    session.get.return_value.__aenter__ = AsyncMock(return_value=response)
    session.get.return_value.__aexit__ = AsyncMock(return_value=None)
    return MagicMock(return_value=session)


def test_the_data_of_an_answer_is_what_is_read() -> None:
    with patch("aiohttp.ClientSession", new=_session(200, {"data": {"a": 1}})):
        assert asyncio.run(ims._fetch("https://ims.gov.il/en/x")) == {"a": 1}


@pytest.mark.parametrize(
    "status, answer, said",
    [(404, None, "did not answer \\(HTTP 404"), (200, {"data": []}, "gave no data")],
)
def test_an_answer_that_is_not_one_fails(status: int, answer: Any, said: str) -> None:
    with patch("aiohttp.ClientSession", new=_session(status, answer)):
        with pytest.raises(RuntimeError, match=said):
            asyncio.run(ims._fetch("https://ims.gov.il/en/x"))


def test_the_plugin_publishes_the_blocks_and_has_no_settings() -> None:
    Plugin.reset_registry()
    plugin = IsraelWeatherPlugin()

    assert plugin.name() == "Israel Weather"
    assert plugin.canonical_name() == "israel-weather"
    assert plugin.has_user_config() is False
    assert [block.id for block in plugin.blocks()] == [
        "israel-weather.current-weather",
        "israel-weather.forecast",
        "israel-weather.uv-index",
    ]
