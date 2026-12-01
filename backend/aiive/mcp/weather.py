"""Key-free current weather from the fixed Open-Meteo public endpoints."""
from __future__ import annotations

from typing import Any
from urllib.parse import quote

import httpx

from aiive.mcp.official_registry import read_public_json


def current_weather(city: str) -> dict[str, Any]:
    city = city.strip()
    if not 2 <= len(city) <= 120:
        return {"ok": False, "error": "city must contain 2 to 120 characters"}
    try:
        matches = read_public_json("https://geocoding-api.open-meteo.com/v1/search", {"name": city, "count": "1"}).get("results") or []
        if not matches:
            return {"ok": False, "error": "city_not_found", "query": city}
        location = matches[0]
        weather = read_public_json("https://api.open-meteo.com/v1/forecast", {
            "latitude": str(location["latitude"]),
            "longitude": str(location["longitude"]),
            "current": "temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m",
            "timezone": "auto",
        })
        return {
            "ok": True, "source": "Open-Meteo",
            "location": {key: location.get(key) for key in ("name", "admin1", "country", "latitude", "longitude")},
            "timezone": weather["timezone"], "current": weather["current"], "units": weather["current_units"],
        }
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        return _wttr_weather(city)


def _wttr_weather(city: str) -> dict[str, Any]:
    try:
        weather = read_public_json(f"https://wttr.in/{quote(city, safe='')}", {"format": "j1"})
        conditions = weather["current_condition"][0]
        area = weather["nearest_area"][0]
        return {
            "ok": True, "source": "wttr.in",
            "location": {key: area[field][0]["value"] for key, field in (
                ("name", "areaName"), ("admin1", "region"), ("country", "country"),
            )},
            "current": {
                "time": conditions["localObsDateTime"], "temperature_2m": float(conditions["temp_C"]),
                "relative_humidity_2m": float(conditions["humidity"]),
                "apparent_temperature": float(conditions["FeelsLikeC"]),
                "wind_speed_10m": float(conditions["windspeedKmph"]),
            },
            "units": {"temperature_2m": "°C", "relative_humidity_2m": "%",
                      "apparent_temperature": "°C", "wind_speed_10m": "km/h"},
        }
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
        return {"ok": False, "error": "weather_provider_unavailable", "reason": type(exc).__name__}
