"""Weather now, forecast, sun and air quality from Open-Meteo, with Canadian and US alerts."""

from datetime import datetime
from typing import Any

from .. import net
from ..net import SourceError
from ..places import find, place_label, zone_for
from . import command

COMPASS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")


def _compass(degrees: Any) -> str:
    if not isinstance(degrees, int | float):
        return ""
    return COMPASS[round((degrees % 360) / 45) % 8]


def _aqi_label(aqi: float) -> str:
    if aqi <= 50:
        return "good"
    if aqi <= 100:
        return "moderate"
    if aqi <= 150:
        return "unhealthy for sensitive"
    if aqi <= 200:
        return "unhealthy"
    if aqi <= 300:
        return "very unhealthy"
    return "hazardous"


# Open-Meteo returns a WMO weather code, and this names it.
WMO_CODES = {
    0: "clear",
    1: "mainly clear",
    2: "partly cloudy",
    3: "overcast",
    45: "fog",
    48: "freezing fog",
    51: "light drizzle",
    53: "drizzle",
    55: "heavy drizzle",
    56: "freezing drizzle",
    57: "freezing drizzle",
    61: "light rain",
    63: "rain",
    65: "heavy rain",
    66: "freezing rain",
    67: "freezing rain",
    71: "light snow",
    73: "snow",
    75: "heavy snow",
    77: "snow grains",
    80: "rain showers",
    81: "rain showers",
    82: "heavy rain showers",
    85: "snow showers",
    86: "heavy snow showers",
    95: "thunderstorm",
    96: "thunderstorm with hail",
    99: "thunderstorm with hail",
}


def open_meteo(hit: dict[str, Any], days: int = 1, **fields: str) -> dict[str, Any] | None:
    data = net.get_json(
        "https://api.open-meteo.com/v1/forecast",
        "Open-Meteo",
        params={
            "latitude": hit["latitude"],
            "longitude": hit["longitude"],
            "timezone": "auto",
            "forecast_days": days,
            **fields,
        },
    )
    return data if isinstance(data, dict) else None


def ec_alerts(hit: dict[str, Any]) -> list[str]:
    """Names of the Environment Canada alerts in force at a Canadian place."""
    if hit.get("country_code") != "CA":
        return []
    lat, lon = hit["latitude"], hit["longitude"]
    data = net.get_json(
        "https://api.weather.gc.ca/collections/weather-alerts/items",
        "Environment Canada",
        params={
            "f": "json",
            "bbox": f"{lon - 0.01:.4f},{lat - 0.01:.4f},{lon + 0.01:.4f},{lat + 0.01:.4f}",
            "skipGeometry": "true",
            "limit": 50,
        },
    )
    now = net.now()
    names: list[str] = []
    for feature in (data or {}).get("features") or []:
        props = feature.get("properties") or {}
        expires = props.get("expiration_datetime")
        expired = False
        if expires:
            try:
                exp = datetime.fromisoformat(expires)
                expired = exp < now if exp.tzinfo else exp.replace(tzinfo=now.tzinfo) < now
            except ValueError:
                expired = False
        if props.get("status_en") == "ended" or expired:
            continue
        name = props.get("alert_name_en")
        if name and name not in names:
            names.append(name)
    return names


# The National Weather Service covers the states and the territories, and answers 400
# for a point anywhere else.
NWS_PLACES = frozenset({"US", "PR", "VI", "GU", "AS", "MP"})


def nws_alerts(hit: dict[str, Any]) -> list[str]:
    """Names of the National Weather Service alerts in force at a US place."""
    if hit.get("country_code") not in NWS_PLACES:
        return []
    data = net.get_json(
        "https://api.weather.gov/alerts/active",
        "the National Weather Service",
        params={"point": f"{hit['latitude']:.4f},{hit['longitude']:.4f}"},
    )
    names: list[str] = []
    for feature in (data or {}).get("features") or []:
        props = feature.get("properties") or {}
        if props.get("status") != "Actual" or props.get("messageType") == "Cancel":
            continue
        name = str(props.get("event") or "").lower()
        if name and name not in names:
            names.append(name)
    return names


def with_alerts(hit: dict[str, Any], reply: str) -> str:
    try:
        alerts = ec_alerts(hit) + nws_alerts(hit)
    except SourceError:
        return f"{reply}. Couldn't check for weather alerts"
    return f"{reply}. ALERT: {', '.join(alerts)}" if alerts else reply


@command(
    "weather",
    "w",
    "wx",
    help="weather <place>: current conditions and alerts, like 'weather Tofino' or 'w here'. "
    "Also accepts coordinates like 'w 49.15,-125.90'.",
    loose=True,
)
def weather(place: str) -> str | None:
    hit = find(place)
    if not hit:
        return None
    data = open_meteo(
        hit,
        current="temperature_2m,apparent_temperature,relative_humidity_2m,"
        "wind_speed_10m,wind_direction_10m,wind_gusts_10m,weather_code",
    )
    now = (data or {}).get("current")
    if not now or now.get("temperature_2m") is None:
        return None
    temp = f"{now['temperature_2m']:.0f}C"
    feels = now.get("apparent_temperature")
    if feels is not None:
        temp += f" (feels {feels:.0f}C)"
    wind_parts = []
    if now.get("wind_speed_10m") is not None:
        wind_text = f"wind {now['wind_speed_10m']:.0f}km/h"
        direction = _compass(now.get("wind_direction_10m"))
        if direction:
            wind_text += f" {direction}"
        gusts = now.get("wind_gusts_10m")
        if isinstance(gusts, int | float) and gusts >= now["wind_speed_10m"] + 10:
            wind_text += f" (gust {gusts:.0f})"
        wind_parts.append(wind_text)
    if now.get("relative_humidity_2m") is not None:
        wind_parts.append(f"humidity {now['relative_humidity_2m']:.0f}%")
    tail = ", ".join([temp, *wind_parts])
    reply = f"{place_label(hit)}: {WMO_CODES.get(now.get('weather_code'), 'unknown')}, {tail}"
    return with_alerts(hit, reply)


@command(
    "forecast",
    "fc",
    help="forecast <place>: three days of highs, lows, rain and wind from Open-Meteo, plus "
    "any alerts in Canada or the US.",
    loose=True,
)
def forecast(place: str) -> str | None:
    hit = find(place)
    if not hit:
        return None
    data = open_meteo(
        hit,
        days=3,
        daily="weather_code,temperature_2m_max,temperature_2m_min,"
        "precipitation_probability_max,precipitation_sum,wind_speed_10m_max",
    )
    daily = (data or {}).get("daily") or {}
    days = []
    for i, date in enumerate(daily.get("time") or []):
        try:
            high, low = daily["temperature_2m_max"][i], daily["temperature_2m_min"][i]
            chance, rain = daily["precipitation_probability_max"][i], daily["precipitation_sum"][i]
            wind = daily["wind_speed_10m_max"][i]
            sky = WMO_CODES.get(daily["weather_code"][i], "unknown")
        except (KeyError, IndexError):
            break
        if high is None or low is None:
            break
        day = f"{datetime.fromisoformat(date):%a} {sky} {high:.0f}/{low:.0f}C"
        if chance:
            day += f", {chance:.0f}% {rain or 0:.0f}mm"
        elif rain and rain >= 1:
            day += f", {rain:.0f}mm"
        days.append(f"{day}, wind {wind or 0:.0f}km/h")
    if not days:
        return None
    return with_alerts(hit, f"{place_label(hit)}: {'. '.join(days)}")


@command(
    "sun",
    "sunrise",
    "sunset",
    help="sun <place>: today's sunrise and sunset in that place's time zone.",
    loose=True,
)
def sun(place: str) -> str | None:
    hit = find(place)
    if not hit:
        return None
    data = open_meteo(hit, daily="sunrise,sunset") or {}
    daily = data.get("daily") or {}
    try:
        sunrise, sunset = daily["sunrise"][0], daily["sunset"][0]
    except (KeyError, IndexError):
        return None
    if not sunrise or not sunset:  # null above the Arctic Circle in midsummer and midwinter
        return None
    # Open-Meteo abbreviates Pacific time as GMT-7, so the name comes from zoneinfo.
    zone = f"{net.now().astimezone(zone_for(hit)):%Z}" if hit.get("timezone") else ""
    zone = zone or data.get("timezone_abbreviation", "local")
    return f"{place_label(hit)}: sunrise {sunrise[11:16]}, sunset {sunset[11:16]} ({zone})"


@command(
    "aqi",
    "smoke",
    help="aqi <place>: current air quality (US AQI) and PM2.5 smoke level from Open-Meteo.",
    loose=True,
    listed=False,
)
def air_quality(place: str) -> str | None:
    hit = find(place)
    if not hit:
        return None
    data = net.get_json(
        "https://air-quality-api.open-meteo.com/v1/air-quality",
        "Open-Meteo Air Quality",
        params={
            "latitude": hit["latitude"],
            "longitude": hit["longitude"],
            "current": "us_aqi,pm2_5,pm10",
            "timezone": "auto",
        },
    )
    now = (data or {}).get("current") if isinstance(data, dict) else None
    if not isinstance(now, dict) or now.get("us_aqi") is None:
        return None
    aqi = float(now["us_aqi"])
    parts = [f"AQI {aqi:.0f} ({_aqi_label(aqi)})"]
    if now.get("pm2_5") is not None:
        parts.append(f"PM2.5 {now['pm2_5']:.0f}ug/m3")
    if now.get("pm10") is not None:
        parts.append(f"PM10 {now['pm10']:.0f}ug/m3")
    return f"{place_label(hit)}: {', '.join(parts)}"
