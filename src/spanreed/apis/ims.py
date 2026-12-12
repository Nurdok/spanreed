"""The Israel Meteorological Service: its weather for a place in Israel.

The service (IMS) is the forecaster of the state of Israel. Its website
shows a page for each of some 175 places, and reads what the page shows as
JSON from ``https://ims.gov.il/{language}/city_portal/{place}``: the weather
now, the forecast for each hour of the coming days, and the names of its
codes. That address needs no key. It is not documented either: it is read
here as the website reads it, and everything that is not there is taken to
be unknown.

The times are those of Israel, as the service gives them.
"""

from __future__ import annotations

import datetime
import difflib
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

import aiohttp
import dateutil.tz

from spanreed.config_form import described
from spanreed.plugin import Plugin

if TYPE_CHECKING:
    from spanreed.workflows.blocks import Block

BASE_URL = "https://ims.gov.il"
Language = Literal["en", "he"]
LANGUAGES: tuple[Language, ...] = ("en", "he")
TIMEOUT_S = 30
# How long an answer of the service is used again. It makes a new forecast
# a few times a day, and the weather of now every ten minutes.
WEATHER_TTL_S = 10 * 60
PLACES_TTL_S = 24 * 60 * 60

# What the service answered: address -> (when, answer).
_answers: dict[str, tuple[float, Any]] = {}


def forget_answers() -> None:
    """Forget what the service answered, so that it is asked again."""
    _answers.clear()


def today() -> datetime.date:
    """Return the date that it is in Israel now."""
    return datetime.datetime.now(dateutil.tz.gettz("Asia/Jerusalem")).date()


@dataclass
class HourForecast:
    """The forecast for one hour of a day."""

    time: str = described("The hour: 14:00")
    weather: str = described("The weather in words: Partly cloudy")
    temperature: float | None = described("The temperature, in °C")
    rain_chance: int | None = described(
        "The chance of rain, in percent. Nothing if the service gives none",
    )
    rain: float = described("The rain that is expected in the hour, in mm")
    uv_index: int = described("The UV index")
    humidity: int | None = described("The relative humidity, in percent")
    wind_speed: int | None = described("The speed of the wind, in km/h")
    wind_direction: str = described("Where the wind comes from: NW")

    @property
    def hour(self) -> int:
        """Return the hour as a number: 14."""
        return int(self.time[:2])


@dataclass
class DayForecast:
    """The forecast for one day."""

    date: str = described("The day: 2026-12-13")
    weather: str = described("The weather of the day in words: Rainy")
    min_temperature: int | None = described("The lowest temperature, in °C")
    max_temperature: int | None = described("The highest temperature, in °C")
    uv_max: int = described("The highest UV index of the day")
    description: str = described(
        "What the forecaster wrote about the day, for the whole country. "
        "Empty for a day that is far off",
    )
    hours: list[HourForecast] = described(
        "The hours of the day. Of today, the hours that are still to come",
    )


@dataclass
class Conditions:
    """The weather at a place now, as the service works it out."""

    time: str = described("When this was the weather: 2026-12-12 17:50")
    weather: str = described("The weather in words: Cloudy")
    temperature: float | None = described("The temperature, in °C")
    feels_like: float | None = described("What the temperature feels like, in °C")
    humidity: int | None = described("The relative humidity, in percent")
    wind_speed: int | None = described("The speed of the wind, in km/h")
    wind_direction: str = described("Where the wind comes from: NW")
    gust_speed: int | None = described("The speed of the gusts, in km/h")
    rain: float = described("The rain that is falling, in mm")
    rain_chance: int | None = described("The chance of rain, in percent")
    uv_index: int = described("The UV index")


@dataclass
class Weather:
    """What the service says about one place."""

    location: str
    now: Conditions
    days: list[DayForecast]

    def day(self, date: datetime.date) -> DayForecast:
        """Return the forecast for a date.

        Raise ``RuntimeError`` if the service gave none for it.
        """
        for day in self.days:
            if day.date == date.isoformat():
                return day
        raise RuntimeError(
            f"The Israel Meteorological Service has no forecast for {date}."
        )


def _number(value: Any) -> float | None:
    """Return a value of the service as a number, or ``None`` if it is none.

    The service writes most numbers as text ("16.8"), some as numbers, and
    one that it does not have as ``null``.
    """
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _whole(value: Any) -> int | None:
    """Return a value of the service as a whole number, if it is a number."""
    number = _number(value)
    return None if number is None else round(number)


def _named(names: Any, code: Any, key: str) -> str:
    """Return the name that the service has for one of its codes."""
    entry = names.get(str(code)) if isinstance(names, dict) else None
    name = entry.get(key) if isinstance(entry, dict) else None
    return " ".join(str(name).split()) if name else ""


def _weather_from(portal: dict[str, Any]) -> Weather:
    """Return the weather that is in the answer for one place."""
    codes = portal.get("weather_codes") or {}
    winds = portal.get("wind_directions") or {}

    def weather(of: dict[str, Any]) -> str:
        return _named(codes, of.get("weather_code"), "desc")

    def wind(of: dict[str, Any]) -> str:
        return _named(winds, of.get("wind_direction_id"), "text")

    now = portal.get("analysis") or {}
    conditions = Conditions(
        time=str(now.get("forecast_time") or "")[:16],
        weather=weather(now),
        temperature=_number(now.get("temperature")),
        feels_like=_number(now.get("feels_like")),
        humidity=_whole(now.get("relative_humidity")),
        wind_speed=_whole(now.get("wind_speed")),
        wind_direction=wind(now),
        gust_speed=_whole(now.get("gust_speed")),
        rain=_number(now.get("rain")) or 0.0,
        rain_chance=_whole(now.get("rain_chance")),
        uv_index=_whole(now.get("u_v_index")) or 0,
    )

    days = []
    forecast = portal.get("forecast_data") or {}
    for date in sorted(forecast if isinstance(forecast, dict) else {}):
        entry = forecast[date] or {}
        daily = entry.get("daily")
        if not isinstance(daily, dict):
            continue
        hourly = entry.get("hourly")
        hours = [
            HourForecast(
                time=at,
                weather=weather(hour),
                temperature=_number(
                    hour.get("precise_temperature") or hour.get("temperature")
                ),
                rain_chance=_whole(hour.get("rain_chance")),
                rain=_number(hour.get("rain")) or 0.0,
                uv_index=_whole(hour.get("u_v_index")) or 0,
                humidity=_whole(hour.get("relative_humidity")),
                wind_speed=_whole(hour.get("wind_speed")),
                wind_direction=wind(hour),
            )
            for at, hour in sorted(hourly.items() if isinstance(hourly, dict) else [])
        ]
        country = entry.get("country")
        written = country.get("description") if isinstance(country, dict) else None
        days.append(
            DayForecast(
                date=date,
                weather=weather(daily),
                min_temperature=_whole(daily.get("minimum_temperature")),
                max_temperature=_whole(daily.get("maximum_temperature")),
                # The service leaves the day's highest at 0 for a day that
                # is far off, and for one whose hours say otherwise.
                uv_max=max(
                    [_whole(daily.get("maximum_uvi")) or 0]
                    + [hour.uv_index for hour in hours]
                ),
                description=str(written or "").strip(),
                hours=hours,
            )
        )

    info = portal.get("location_info")
    name = info.get("name") if isinstance(info, dict) else None
    return Weather(
        location=str(name or portal.get("title") or ""), now=conditions, days=days
    )


class IsraelWeather:
    """What the Israel Meteorological Service says, in one language."""

    def __init__(self, language: Language = "en") -> None:
        """Create a reader of the service's English or Hebrew."""
        self._language = language

    async def weather(self, location: str) -> Weather:
        """Return the weather now and the forecast for a place.

        ``location`` is the name of the place as the service writes it, in
        English or in Hebrew, or the number the service has for it. Raise
        ``ValueError`` if the service has no such place.
        """
        place = await self._place(location)
        portal = await _answer(f"/{self._language}/city_portal/{place}", WEATHER_TTL_S)
        return _weather_from(portal)

    async def _place(self, location: str) -> str:
        """Return the number the service has for a place."""
        asked = " ".join(location.split()).casefold()
        names: dict[str, str] = {}
        for language in LANGUAGES:
            places = await _answer(f"/{language}/locations_info", PLACES_TTL_S)
            for number, place in places.items():
                names[str(place.get("name") or "").strip().casefold()] = str(number)
        if asked in names:
            return names[asked]
        if asked in names.values():
            return asked
        close = difflib.get_close_matches(asked, list(names), n=3)
        hint = f" Did you mean {' or '.join(name.title() for name in close)}?"
        raise ValueError(
            f"The Israel Meteorological Service has no place named “{location}”."
            + (hint if close else "")
        )


async def _answer(path: str, ttl_s: float) -> Any:
    """Return what the service answers at a path: the data of its JSON.

    An answer is used again for ``ttl_s`` seconds.
    """
    kept = _answers.get(path)
    if kept is not None and time.monotonic() - kept[0] < ttl_s:
        return kept[1]
    data = await _fetch(BASE_URL + path)
    _answers[path] = (time.monotonic(), data)
    return data


async def _fetch(url: str) -> Any:
    """Ask the service, and return the data of its answer.

    Raise ``RuntimeError`` if it does not answer as it does for a place.
    """
    timeout = aiohttp.ClientTimeout(total=TIMEOUT_S)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url) as response:
            if response.status != 200:
                raise RuntimeError(
                    "The Israel Meteorological Service did not answer "
                    f"(HTTP {response.status} for {url})."
                )
            answer = await response.json(content_type=None)
    data = answer.get("data") if isinstance(answer, dict) else None
    if not isinstance(data, dict):
        raise RuntimeError(f"The Israel Meteorological Service gave no data for {url}.")
    return data


class IsraelWeatherPlugin(Plugin):
    """The connection to the Israel Meteorological Service, as blocks.

    It has no settings and runs nothing: the service needs no account.
    """

    @classmethod
    def name(cls) -> str:
        return "Israel Weather"

    def blocks(self) -> list["Block"]:
        """Return the weather blocks for workflows."""
        # Imported here: the blocks import this module for ``IsraelWeather``.
        from spanreed.apis.ims_blocks import israel_weather_blocks

        return israel_weather_blocks()
