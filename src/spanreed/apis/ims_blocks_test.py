import asyncio
import datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from spanreed.apis import ims
from spanreed.apis.ims import IsraelWeatherPlugin
from spanreed.apis.ims_blocks import (
    CurrentWeather,
    CurrentWeatherInput,
    Forecast,
    ForecastInput,
    UvIndex,
    UvIndexInput,
    _spans,
    _uv_level,
    israel_weather_blocks,
)
from spanreed.apis.ims_test_data import (
    TODAY,
    TOMORROW,
    a_dry_summer_day,
    a_wet_winter_day,
    answers,
    day,
    hour,
)
from spanreed.interaction import commands
from spanreed.plugin import Plugin
from spanreed.plugins.workflows import WorkflowsPlugin
from spanreed.test_utils import (
    async_return_true,
    mock_user_find_by_id,
    patch_user_interaction,
)
from spanreed.workflows.blocks import BlockRegistry, RunInfo, StepContext
from spanreed.workflows.engine import WorkflowEngine
from spanreed.workflows.recipes import all_recipes
from spanreed.workflows.testing import fake_plugin, fake_storage
from spanreed.workflows.values import from_data


def setup_function() -> None:
    ims.forget_answers()
    commands.reset_registry_for_tests()


def _ctx() -> StepContext:
    return StepContext(
        user=mock_user_find_by_id(4),
        workflow_id="wf_1",
        run=RunInfo(id="run_1", manual=True),
    )


def _service(days: list[dict[str, Any]]) -> Any:
    """Stand in for the service on 13 December: it answers with these days."""
    found = answers(days)
    return patch.multiple(
        "spanreed.apis.ims",
        _fetch=AsyncMock(side_effect=lambda url: found[url]),
        today=lambda: datetime.date(2026, 12, 13),
    )


def _forecast(days: list[dict[str, Any]], **inputs: Any) -> Any:
    with _service(days):
        return asyncio.run(Forecast().run(_ctx(), ForecastInput(**inputs)))


def _uv(days: list[dict[str, Any]], **inputs: Any) -> Any:
    with _service(days):
        return asyncio.run(UvIndex().run(_ctx(), UvIndexInput(**inputs)))


def test_the_blocks_are_well_formed() -> None:
    registry = BlockRegistry()
    for block in israel_weather_blocks():
        registry.register(block, fake_plugin())
    assert [block.id for block in registry.all()] == [
        "israel-weather.current-weather",
        "israel-weather.forecast",
        "israel-weather.uv-index",
    ]


def test_a_block_asks_for_ramat_gan_today_in_english_unless_told_otherwise() -> None:
    assert from_data(ForecastInput, {}) == ForecastInput(
        location="Ramat Gan", day="today", rain_chance=30, language="English"
    )
    assert from_data(UvIndexInput, {}).sunscreen_from == 3
    with pytest.raises(ValueError, match="from 1 to 100 percent"):
        from_data(ForecastInput, {"rain_chance": 0})
    with pytest.raises(ValueError, match="1 or more"):
        from_data(UvIndexInput, {"sunscreen_from": 0})


def test_the_current_weather_in_values_and_in_a_line() -> None:
    with _service(a_wet_winter_day()):
        now = asyncio.run(CurrentWeather().run(_ctx(), CurrentWeatherInput()))

    assert (now.location, now.time) == ("Ramat Gan", "2026-12-13 07:00")
    assert (now.weather, now.temperature, now.feels_like) == ("Clear", 16.8, 17.0)
    assert (now.uv_index, now.uv_level, now.rain_chance) == (0, "low", 0)
    assert now.summary == (
        "Ramat Gan: Clear, 16.8°C (feels like 17°C), humidity 53%, wind SSE 1 km/h"
    )


def test_the_current_weather_in_hebrew() -> None:
    with _service(a_wet_winter_day()):
        now = asyncio.run(
            CurrentWeather().run(_ctx(), CurrentWeatherInput(language="Hebrew"))
        )

    assert (now.location, now.weather, now.uv_level) == ("רמת גן", "בהיר", "נמוך")
    assert now.summary == (
        "רמת גן: בהיר, 16.8°C (מרגיש כמו 17°C), לחות 53%, רוח דר'-דר'-מז' 1 קמ״ש"
    )


def test_a_day_with_rain_says_when_and_to_take_an_umbrella() -> None:
    forecast = _forecast(a_wet_winter_day())

    assert (forecast.date, forecast.weather) == (TODAY, "Rainy")
    assert (forecast.min_temperature, forecast.max_temperature) == (12, 18)
    assert forecast.rain_expected is True
    assert (forecast.rain_chance, forecast.rain_hours) == (
        85,
        "07:00–10:00, 16:00–17:00",
    )
    assert forecast.rain_summary == (
        "Rain is possible 07:00–10:00, 16:00–17:00 (up to 85% chance). "
        "Take an umbrella."
    )
    assert forecast.summary == "Ramat Gan, 2026-12-13: Rainy, 12–18°C"
    assert forecast.description == "Rainy at times."
    assert (forecast.uv_max, len(forecast.hours)) == (3, 17)
    assert [d.date for d in forecast.days] == [TODAY, TOMORROW]


def test_what_counts_as_rain_is_the_users_to_say() -> None:
    careful = _forecast(a_wet_winter_day(), rain_chance=20)
    relaxed = _forecast(a_wet_winter_day(), rain_chance=90)

    assert careful.rain_hours == "07:00–11:00, 16:00–17:00"
    assert (relaxed.rain_expected, relaxed.rain_hours) == (False, "")
    # The highest chance is there to decide on in another way.
    assert relaxed.rain_chance == 85
    assert relaxed.rain_summary == "No rain is expected. No umbrella is needed."


def test_a_day_without_rain_needs_no_umbrella() -> None:
    forecast = _forecast(a_dry_summer_day())

    assert (forecast.rain_expected, forecast.rain_chance) == (False, 0)
    assert forecast.rain_summary == "No rain is expected. No umbrella is needed."


def test_tomorrow_is_the_day_after_today_in_israel() -> None:
    forecast = _forecast(a_wet_winter_day(), day="tomorrow")

    assert (forecast.date, len(forecast.hours)) == (TOMORROW, 24)
    assert forecast.rain_expected is False


def test_a_day_that_the_service_has_no_forecast_for_fails_the_step() -> None:
    with pytest.raises(RuntimeError, match="no forecast for 2026-12-14"):
        _forecast(a_wet_winter_day()[:1], day="tomorrow")


def test_an_hour_without_a_chance_of_rain_goes_by_its_rain() -> None:
    days = [day(TODAY, [hour(9, rain_chance=None, rain="0.40"), hour(10)])]
    days[0]["hourly"]["10:00"]["rain_chance"] = None

    forecast = _forecast(days)

    assert (forecast.rain_expected, forecast.rain_chance) == (True, None)
    assert forecast.rain_summary == "Rain is possible 09:00–10:00. Take an umbrella."


def test_the_forecast_in_hebrew() -> None:
    forecast = _forecast(a_wet_winter_day(), language="Hebrew")

    assert forecast.summary == "רמת גן, 2026-12-13: גשום, 12–18°C"
    assert forecast.rain_summary == (
        "ייתכן גשם 07:00–10:00, 16:00–17:00 (סיכוי של עד 85%). כדאי לקחת מטרייה."
    )


def test_a_strong_sun_says_when_to_put_on_sunscreen() -> None:
    uv = _uv(a_dry_summer_day())

    assert (uv.date, uv.uv_max, uv.uv_level, uv.peak_time) == (
        TODAY,
        10,
        "very high",
        "12:00",
    )
    assert (uv.sunscreen_needed, uv.sunscreen_hours) == (True, "09:00–17:00")
    assert uv.current == 0
    assert uv.summary == (
        "The UV index reaches 10 (very high). Put on sunscreen 09:00–17:00."
    )


def test_a_weak_sun_needs_sunscreen_only_if_the_user_says_so() -> None:
    by_default = _uv(a_wet_winter_day())
    relaxed = _uv(a_wet_winter_day(), sunscreen_from=4)

    assert (by_default.sunscreen_needed, by_default.sunscreen_hours) == (
        True,
        "11:00–13:00",
    )
    assert (relaxed.sunscreen_needed, relaxed.sunscreen_hours) == (False, "")
    assert relaxed.summary == (
        "The UV index reaches 3 at most (moderate). No sunscreen is needed."
    )


def test_the_uv_index_of_today_is_that_of_the_hours_still_to_come() -> None:
    # In the evening the day's highest is behind us.
    days = [day(TODAY, [hour(at) for at in range(18, 24)], uv_max=9)]

    uv = _uv(days)

    assert (uv.uv_max, uv.peak_time, uv.sunscreen_needed) == (0, "", False)
    assert uv.summary == "The UV index reaches 0 at most (low). No sunscreen is needed."


def test_a_day_without_hours_goes_by_its_highest_uv_index() -> None:
    uv = _uv([day(TODAY, [], uv_max=7)])

    assert (uv.uv_max, uv.sunscreen_needed, uv.sunscreen_hours) == (7, True, "")
    assert uv.summary == "The UV index reaches 7 (high). Put on sunscreen."


def test_the_uv_index_in_hebrew() -> None:
    uv = _uv(a_dry_summer_day(), language="Hebrew")

    assert uv.uv_level == "גבוה מאוד"
    assert uv.summary == (
        "מדד הקרינה יגיע ל-10 (גבוה מאוד). כדאי למרוח קרם הגנה 09:00–17:00."
    )


def test_the_levels_of_the_uv_index() -> None:
    assert [_uv_level(uv) for uv in (0, 2, 3, 5, 6, 7, 8, 10, 11, 14)] == [
        "low",
        "low",
        "moderate",
        "moderate",
        "high",
        "high",
        "very high",
        "very high",
        "extreme",
        "extreme",
    ]


def test_hours_are_shown_as_the_stretches_they_make() -> None:
    assert _spans([]) == ""
    assert _spans([9]) == "09:00–10:00"
    assert _spans([11, 9, 10, 23]) == "09:00–12:00, 23:00–24:00"


def _run_morning_weather(mock_bot: AsyncMock, days: list[dict[str, Any]]) -> Any:
    """Run the recipe "Morning weather" once, by hand, and return its trace."""
    Plugin.reset_registry()
    registry = BlockRegistry.from_plugins([WorkflowsPlugin(), IsraelWeatherPlugin()])

    async def scenario() -> Any:
        engine = WorkflowEngine(registry)
        user = mock_user_find_by_id(4)
        workflow = await engine.install(user, all_recipes()["israel-weather-morning"])
        await engine.run_by_hand(workflow.id, user)
        runs = await engine.store.recent_runs(workflow.id, 10)
        await engine.stop()
        (run,) = [run for run in runs if run["manual"]]
        return run

    with fake_storage(), _service(days), patch.object(
        Plugin, "is_registered", async_return_true
    ), patch("spanreed.workflows.blocks.UserInteractionApi", new=mock_bot):
        return asyncio.run(scenario())


@patch_user_interaction("spanreed.workflows.engine")
def test_morning_weather_says_to_take_an_umbrella(mock_bot: AsyncMock) -> None:
    run = _run_morning_weather(mock_bot, a_wet_winter_day())

    assert run["status"] == "finished"
    mock_bot.send_message.assert_any_await(
        "Ramat Gan, 2026-12-13: Rainy, 12–18°C\n"
        "☔ Rain is possible 07:00–10:00, 16:00–17:00 (up to 85% chance). "
        "Take an umbrella.\n"
        "🧴 The UV index reaches 3 (moderate). Put on sunscreen 11:00–13:00.",
        parse_html=False,
        parse_markdown=False,
    )


@patch_user_interaction("spanreed.workflows.engine")
def test_morning_weather_says_to_put_on_sunscreen(mock_bot: AsyncMock) -> None:
    run = _run_morning_weather(mock_bot, a_dry_summer_day())

    assert run["status"] == "finished"
    mock_bot.send_message.assert_any_await(
        "Ramat Gan, 2026-12-13: Clear, 12–18°C\n"
        "☔ No rain is expected. No umbrella is needed.\n"
        "🧴 The UV index reaches 10 (very high). Put on sunscreen 09:00–17:00.",
        parse_html=False,
        parse_markdown=False,
    )
