"""The Israel Weather blocks for workflows.

Three blocks read the Israel Meteorological Service: the weather now, the
forecast for a day, and the UV index of a day. The forecast says whether
rain is expected, and the UV index whether it calls for sunscreen, each as
a yes or no to decide on and as a line that can be sent as it is. That is
what a message in the morning is made of.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import Literal

from spanreed.apis import ims
from spanreed.apis.ims import DayForecast, HourForecast, IsraelWeather
from spanreed.config_form import HELP_KEY, described
from spanreed.workflows.blocks import Action, Block, StepContext

LanguageName = Literal["English", "Hebrew"]
DayName = Literal["today", "tomorrow"]

_LANGUAGES: dict[str, ims.Language] = {"English": "en", "Hebrew": "he"}

_LOCATION_HELP = (
    "A place as the Israel Meteorological Service names it, in English or "
    "in Hebrew: Ramat Gan"
)
_LANGUAGE_HELP = "The language of the words: the weather, the place and the lines"
_DAY_HELP = "The hours of today are those that are still to come"

# The lowest UV index of each level of the World Health Organization.
_UV_LEVELS = ((11, "extreme"), (8, "very high"), (6, "high"), (3, "moderate"))

_WORDS: dict[ims.Language, dict[str, str]] = {
    "en": {
        "low": "low",
        "moderate": "moderate",
        "high": "high",
        "very high": "very high",
        "extreme": "extreme",
        "now": (
            "{location}: {weather}, {temperature}°C (feels like {feels_like}°C), "
            "humidity {humidity}%, wind {wind}"
        ),
        "wind": "{direction} {speed} km/h",
        "day": "{location}, {date}: {weather}, {min}–{max}°C",
        "rain": "Rain is possible {hours} (up to {chance}% chance). Take an umbrella.",
        "rain no chance": "Rain is possible {hours}. Take an umbrella.",
        "no rain": "No rain is expected. No umbrella is needed.",
        "uv": "The UV index reaches {max} ({level}). Put on sunscreen {hours}.",
        "uv no hours": "The UV index reaches {max} ({level}). Put on sunscreen.",
        "no uv": "The UV index reaches {max} at most ({level}). No sunscreen is needed.",
    },
    "he": {
        "low": "נמוך",
        "moderate": "בינוני",
        "high": "גבוה",
        "very high": "גבוה מאוד",
        "extreme": "קיצוני",
        "now": (
            "{location}: {weather}, {temperature}°C (מרגיש כמו {feels_like}°C), "
            "לחות {humidity}%, רוח {wind}"
        ),
        "wind": "{direction} {speed} קמ״ש",
        "day": "{location}, {date}: {weather}, {min}–{max}°C",
        "rain": "ייתכן גשם {hours} (סיכוי של עד {chance}%). כדאי לקחת מטרייה.",
        "rain no chance": "ייתכן גשם {hours}. כדאי לקחת מטרייה.",
        "no rain": "לא צפוי גשם. אין צורך במטרייה.",
        "uv": "מדד הקרינה יגיע ל-{max} ({level}). כדאי למרוח קרם הגנה {hours}.",
        "uv no hours": "מדד הקרינה יגיע ל-{max} ({level}). כדאי למרוח קרם הגנה.",
        "no uv": "מדד הקרינה יגיע ל-{max} לכל היותר ({level}). אין צורך בקרם הגנה.",
    },
}


def _uv_level(uv_index: int) -> str:
    """Return the level of a UV index in English: 7 is high."""
    return next((name for least, name in _UV_LEVELS if uv_index >= least), "low")


def _shown(number: float | None) -> str:
    """Return a number as a message shows it: 17 and 16.8, or ? for none."""
    if number is None:
        return "?"
    return str(int(number)) if number == int(number) else f"{number:.1f}"


def _spans(hours: list[int]) -> str:
    """Return hours as the stretches they make: 09:00–14:00, 17:00–18:00.

    A stretch ends when its last hour does.
    """
    spans: list[list[int]] = []
    for hour in sorted(hours):
        if spans and spans[-1][1] == hour:
            spans[-1][1] = hour + 1
        else:
            spans.append([hour, hour + 1])
    return ", ".join(f"{start:02d}:00–{end:02d}:00" for start, end in spans)


def _date_of(day: DayName) -> datetime.date:
    """Return the date in Israel of today or of tomorrow."""
    return ims.today() + datetime.timedelta(days=1 if day == "tomorrow" else 0)


# -- the weather now -------------------------------------------------------------


@dataclass
class CurrentWeatherInput:
    """Where, and in which language."""

    location: str = field(default="Ramat Gan", metadata={HELP_KEY: _LOCATION_HELP})
    language: LanguageName = field(
        default="English", metadata={HELP_KEY: _LANGUAGE_HELP}
    )


@dataclass
class CurrentWeatherOutput:
    """The weather at the place now."""

    location: str = described("The place, as the service names it")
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
    uv_level: str = described(
        "The UV index in a word: low, moderate, high, very high or extreme",
    )
    summary: str = described(
        "All of it in one line, to send: Ramat Gan: Cloudy, 16.8°C (feels "
        "like 16.8°C), humidity 53%, wind SSE 1 km/h",
    )


class CurrentWeather(Action[CurrentWeatherInput, CurrentWeatherOutput]):
    """Get the weather now from the Israel Meteorological Service."""

    id = "israel-weather.current-weather"
    title = "Get current weather"

    async def run(
        self, ctx: StepContext, inputs: CurrentWeatherInput
    ) -> CurrentWeatherOutput:
        """Return the weather at the place now."""
        language = _LANGUAGES[inputs.language]
        words = _WORDS[language]
        weather = await IsraelWeather(language).weather(inputs.location)
        now = weather.now
        wind = words["wind"].format(
            direction=now.wind_direction, speed=_shown(now.wind_speed)
        )
        return CurrentWeatherOutput(
            location=weather.location,
            time=now.time,
            weather=now.weather,
            temperature=now.temperature,
            feels_like=now.feels_like,
            humidity=now.humidity,
            wind_speed=now.wind_speed,
            wind_direction=now.wind_direction,
            gust_speed=now.gust_speed,
            rain=now.rain,
            rain_chance=now.rain_chance,
            uv_index=now.uv_index,
            uv_level=words[_uv_level(now.uv_index)],
            summary=words["now"].format(
                location=weather.location,
                weather=now.weather,
                temperature=_shown(now.temperature),
                feels_like=_shown(now.feels_like),
                humidity=_shown(now.humidity),
                wind=" ".join(wind.split()),
            ),
        )


# -- the forecast for a day ------------------------------------------------------


@dataclass
class ForecastInput:
    """Where, which day, and what counts as rain."""

    location: str = field(default="Ramat Gan", metadata={HELP_KEY: _LOCATION_HELP})
    day: DayName = field(default="today", metadata={HELP_KEY: _DAY_HELP})
    rain_chance: int = field(
        default=30,
        metadata={
            HELP_KEY: "Rain is expected in an hour whose chance of rain is "
            "this many percent or more"
        },
    )
    language: LanguageName = field(
        default="English", metadata={HELP_KEY: _LANGUAGE_HELP}
    )

    def __post_init__(self) -> None:
        """Raise ``ValueError`` for a chance that is not a percentage."""
        if not 1 <= self.rain_chance <= 100:
            raise ValueError("The chance of rain is from 1 to 100 percent.")


@dataclass
class ForecastOutput:
    """The forecast for the day, and whether it rains."""

    location: str = described("The place, as the service names it")
    date: str = described("The day: 2026-12-13")
    weather: str = described("The weather of the day in words: Rainy")
    min_temperature: int | None = described("The lowest temperature, in °C")
    max_temperature: int | None = described("The highest temperature, in °C")
    rain_expected: bool = described(
        "Whether rain is expected in an hour of the day: whether to take an "
        "umbrella",
    )
    rain_chance: int | None = described(
        "The highest chance of rain of an hour of the day, in percent",
    )
    rain_hours: str = described(
        "When rain is expected: 09:00–14:00, 17:00–18:00. Empty if it is not",
    )
    rain_summary: str = described(
        "Whether to take an umbrella, in a line to send: “Rain is possible "
        "09:00–14:00 (up to 85% chance). Take an umbrella.”",
    )
    uv_max: int = described("The highest UV index of the day")
    description: str = described(
        "What the forecaster wrote about the day, for the whole country",
    )
    summary: str = described(
        "The day in one line, to send: Ramat Gan, 2026-12-13: Rainy, 11–18°C",
    )
    hours: list[HourForecast] = described(
        "The forecast for each hour of the day. Of today, the hours that "
        "are still to come",
    )
    days: list[DayForecast] = described(
        "The forecast for every day that the service has one for, today first",
    )


def _rains(hour: HourForecast, least_chance: int) -> bool:
    """Return whether rain is expected in an hour.

    An hour that has no chance of rain is one that is too far off for the
    service to give one. Its rain is what is left to go by.
    """
    if hour.rain_chance is None:
        return hour.rain > 0
    return hour.rain_chance >= least_chance


class Forecast(Action[ForecastInput, ForecastOutput]):
    """Get the forecast for today or tomorrow, and whether rain is expected."""

    id = "israel-weather.forecast"
    title = "Get forecast"

    async def run(self, ctx: StepContext, inputs: ForecastInput) -> ForecastOutput:
        """Return the forecast for the day at the place."""
        language = _LANGUAGES[inputs.language]
        words = _WORDS[language]
        weather = await IsraelWeather(language).weather(inputs.location)
        day = weather.day(_date_of(inputs.day))

        rainy = [hour for hour in day.hours if _rains(hour, inputs.rain_chance)]
        chances = [h.rain_chance for h in day.hours if h.rain_chance is not None]
        chance = max(chances, default=None)
        rain_hours = _spans([hour.hour for hour in rainy])
        if not rainy:
            rain_summary = words["no rain"]
        elif chance is None:
            rain_summary = words["rain no chance"].format(hours=rain_hours)
        else:
            rain_summary = words["rain"].format(hours=rain_hours, chance=chance)

        return ForecastOutput(
            location=weather.location,
            date=day.date,
            weather=day.weather,
            min_temperature=day.min_temperature,
            max_temperature=day.max_temperature,
            rain_expected=bool(rainy),
            rain_chance=chance,
            rain_hours=rain_hours,
            rain_summary=rain_summary,
            uv_max=day.uv_max,
            description=day.description,
            summary=words["day"].format(
                location=weather.location,
                date=day.date,
                weather=day.weather,
                min=_shown(day.min_temperature),
                max=_shown(day.max_temperature),
            ),
            hours=day.hours,
            days=[d for d in weather.days if d.date >= ims.today().isoformat()],
        )


# -- the UV index of a day -------------------------------------------------------


@dataclass
class UvIndexInput:
    """Where, which day, and from which UV index to put on sunscreen."""

    location: str = field(default="Ramat Gan", metadata={HELP_KEY: _LOCATION_HELP})
    day: DayName = field(default="today", metadata={HELP_KEY: _DAY_HELP})
    sunscreen_from: int = field(
        default=3,
        metadata={
            HELP_KEY: "Sunscreen is needed in an hour whose UV index is this "
            "or more. The World Health Organization says 3"
        },
    )
    language: LanguageName = field(
        default="English", metadata={HELP_KEY: _LANGUAGE_HELP}
    )

    def __post_init__(self) -> None:
        """Raise ``ValueError`` for a UV index that every hour reaches."""
        if self.sunscreen_from < 1:
            raise ValueError("Sunscreen is needed from a UV index of 1 or more.")


@dataclass
class UvIndexOutput:
    """The UV index of the day, and whether it calls for sunscreen."""

    location: str = described("The place, as the service names it")
    date: str = described("The day: 2026-12-13")
    uv_max: int = described(
        "The highest UV index of the day. Of today, of the hours that are "
        "still to come",
    )
    uv_level: str = described(
        "The highest UV index in a word: low, moderate, high, very high or " "extreme",
    )
    peak_time: str = described(
        "The hour at which the UV index is highest: 12:00. Empty if the "
        "service gives no hours",
    )
    sunscreen_needed: bool = described(
        "Whether the UV index gets high enough to put on sunscreen",
    )
    sunscreen_hours: str = described(
        "When sunscreen is needed: 09:00–15:00. Empty if it is not",
    )
    current: int = described("The UV index at the place now")
    summary: str = described(
        "Whether to put on sunscreen, in a line to send: “The UV index "
        "reaches 8 (very high). Put on sunscreen 09:00–16:00.”",
    )


class UvIndex(Action[UvIndexInput, UvIndexOutput]):
    """Get the UV index of today or tomorrow, and whether to put on sunscreen."""

    id = "israel-weather.uv-index"
    title = "Get UV index"

    async def run(self, ctx: StepContext, inputs: UvIndexInput) -> UvIndexOutput:
        """Return the UV index of the day at the place."""
        language = _LANGUAGES[inputs.language]
        words = _WORDS[language]
        weather = await IsraelWeather(language).weather(inputs.location)
        day = weather.day(_date_of(inputs.day))

        # Of today, the day's highest may be behind us: the hours that are
        # left say what is still to come. A day without hours has only its
        # highest to go by.
        if day.hours:
            peak = max(day.hours, key=lambda hour: hour.uv_index)
            uv_max, peak_time = peak.uv_index, peak.time if peak.uv_index else ""
        else:
            uv_max, peak_time = day.uv_max, ""
        strong = [h.hour for h in day.hours if h.uv_index >= inputs.sunscreen_from]
        hours = _spans(strong)
        needed = uv_max >= inputs.sunscreen_from
        level = words[_uv_level(uv_max)]
        if not needed:
            summary = words["no uv"].format(max=uv_max, level=level)
        elif hours:
            summary = words["uv"].format(max=uv_max, level=level, hours=hours)
        else:
            summary = words["uv no hours"].format(max=uv_max, level=level)

        return UvIndexOutput(
            location=weather.location,
            date=day.date,
            uv_max=uv_max,
            uv_level=level,
            peak_time=peak_time,
            sunscreen_needed=needed,
            sunscreen_hours=hours,
            current=weather.now.uv_index,
            summary=summary,
        )


def israel_weather_blocks() -> list[Block]:
    """Return the blocks that the Israel Weather plugin publishes."""
    return [CurrentWeather(), Forecast(), UvIndex()]
