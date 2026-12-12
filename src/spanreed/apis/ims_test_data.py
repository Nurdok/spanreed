"""Answers of the Israel Meteorological Service, for tests.

They are shaped as ``https://ims.gov.il/en/city_portal/11`` answered in
December 2026: numbers as text, a number it does not have as ``None``, and
the names of its codes next to the data.
"""

from __future__ import annotations

from typing import Any

TODAY = "2026-12-13"
TOMORROW = "2026-12-14"

PLACES_EN = {
    "2": {"lid": "2", "name": "Tel Aviv Coast"},
    "11": {"lid": "11", "name": "Ramat Gan"},
    "37": {"lid": "37", "name": "Ramat Hasharon"},
}
PLACES_HE = {
    "2": {"lid": "2", "name": "תל-אביב, חוף"},
    "11": {"lid": "11", "name": "רמת גן"},
    "37": {"lid": "37", "name": "רמת השרון"},
}

_WEATHER_CODES = {
    "en": {"1250": "Clear", "1220": "Partly cloudy", "1140": "Rainy"},
    "he": {"1250": "בהיר", "1220": "מעונן חלקית", "1140": "גשום"},
}
_WIND_DIRECTIONS = {
    "en": {"8": "SSE", "13": "W"},
    "he": {"8": "דר'-דר'-מז'", "13": "מע'"},
}


def hour(
    at: int,
    *,
    rain_chance: int | None = 0,
    uv: int = 0,
    rain: str = "0.00",
    code: str = "1220",
) -> dict[str, Any]:
    """Return the forecast of the service for one hour."""
    return {
        "lid": "11",
        "hour": str(at),
        "weather_code": code,
        "rain_chance": None if rain_chance is None else str(rain_chance),
        "wave_height": None,
        "temperature": "17",
        "precise_temperature": "16.8",
        "relative_humidity": "63",
        "gust_speed": "7",
        "rain": rain,
        "wind_direction_id": "13",
        "wind_speed": "4",
        "u_v_index": str(uv),
    }


def day(
    date: str,
    hours: list[dict[str, Any]],
    *,
    code: str = "1220",
    uv_max: int = 0,
    description: str | None = "Partly cloudy.\n",
) -> dict[str, Any]:
    """Return the forecast of the service for one day."""
    entry: dict[str, Any] = {
        "daily": {
            "lid": "11",
            "forecast_date": date,
            "weather_code": code,
            "minimum_temperature": "12",
            "maximum_temperature": "18",
            "maximum_uvi": str(uv_max),
        },
        "hourly": {f"{int(h['hour']):02d}:00": h for h in hours},
    }
    if description is not None:
        entry["country"] = {"forecast_day": date, "description": description}
    return entry


def portal(days: list[dict[str, Any]], language: str = "en") -> dict[str, Any]:
    """Return what the service answers for Ramat Gan, with these days."""
    places = PLACES_HE if language == "he" else PLACES_EN
    return {
        "title": places["11"]["name"],
        "location_info": dict(places["11"]),
        "analysis": {
            "lid": "11",
            "forecast_time": "2026-12-13 07:00:00",
            "type": "forecast",
            "relative_humidity": "53",
            "rain": "0.00",
            "temperature": "16.8",
            "wind_direction_id": "8",
            "wind_speed": 1,
            "weather_code": "1250",
            "feels_like": "17",
            "u_v_index": "0",
            "u_v_level": "L",
            "rain_chance": "0",
            "wave_height": None,
            "gust_speed": "6",
        },
        "forecast_data": {d["daily"]["forecast_date"]: d for d in days},
        "weather_codes": {
            code: {"weather_code": code, "desc": name}
            for code, name in _WEATHER_CODES[language].items()
        },
        "wind_directions": {
            number: {"direction": "0", "text": name}
            for number, name in _WIND_DIRECTIONS[language].items()
        },
    }


def a_wet_winter_day() -> list[dict[str, Any]]:
    """Return a day with rain in the morning and a weak sun, and the next."""
    wet = {7: 45, 8: 80, 9: 85, 10: 20, 16: 30}
    sun = {10: 2, 11: 3, 12: 3, 13: 2}
    hours = [
        hour(at, rain_chance=wet.get(at, 5), uv=sun.get(at, 0)) for at in range(7, 24)
    ]
    return [
        day(TODAY, hours, code="1140", uv_max=3, description=" Rainy at times. \n"),
        day(TOMORROW, [hour(at) for at in range(24)], uv_max=0),
    ]


def a_dry_summer_day() -> list[dict[str, Any]]:
    """Return a day without rain and with a strong sun, and the next."""
    sun = {8: 2, 9: 4, 10: 7, 11: 9, 12: 10, 13: 10, 14: 8, 15: 6, 16: 3, 17: 1}
    hours = [hour(at, uv=sun.get(at, 0), code="1250") for at in range(7, 24)]
    return [
        day(TODAY, hours, code="1250", uv_max=10),
        day(TOMORROW, [hour(at) for at in range(24)], uv_max=9),
    ]


def answers(days: list[dict[str, Any]]) -> dict[str, Any]:
    """Return what the service answers at each of its addresses."""
    base = "https://ims.gov.il"
    return {
        f"{base}/en/locations_info": PLACES_EN,
        f"{base}/he/locations_info": PLACES_HE,
        f"{base}/en/city_portal/11": portal(days, "en"),
        f"{base}/he/city_portal/11": portal(days, "he"),
    }
