"""Turning a town's name or GPS coordinates into a place, for every command that takes one."""

import math
import re
from collections.abc import Iterable
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import net
from .text import words

LEADING_PREPOSITION = ("in ", "at ", "for ", "near ")
# The postal codes for the states and provinces, as in "Portland OR".
REGION_CODES = {
    "al": "alabama", "ak": "alaska", "az": "arizona", "ar": "arkansas", "ca": "california",
    "co": "colorado", "ct": "connecticut", "de": "delaware", "dc": "district of columbia",
    "fl": "florida", "ga": "georgia", "hi": "hawaii", "id": "idaho", "il": "illinois",
    "in": "indiana", "ia": "iowa", "ks": "kansas", "ky": "kentucky", "la": "louisiana",
    "me": "maine", "md": "maryland", "ma": "massachusetts", "mi": "michigan", "mn": "minnesota",
    "ms": "mississippi", "mo": "missouri", "mt": "montana", "ne": "nebraska", "nv": "nevada",
    "nh": "new hampshire", "nj": "new jersey", "nm": "new mexico", "ny": "new york",
    "nc": "north carolina", "nd": "north dakota", "oh": "ohio", "ok": "oklahoma",
    "or": "oregon", "pa": "pennsylvania", "ri": "rhode island", "sc": "south carolina",
    "sd": "south dakota", "tn": "tennessee", "tx": "texas", "ut": "utah", "vt": "vermont",
    "va": "virginia", "wa": "washington", "wv": "west virginia", "wi": "wisconsin",
    "wy": "wyoming", "ab": "alberta", "bc": "british columbia", "mb": "manitoba",
    "nb": "new brunswick", "nl": "newfoundland and labrador", "ns": "nova scotia",
    "nt": "northwest territories", "nu": "nunavut", "on": "ontario",
    "pe": "prince edward island", "qc": "quebec", "sk": "saskatchewan", "yt": "yukon",
    "uk": "gb", "usa": "us",
}  # fmt: skip
REGION_KEYS = ("admin1", "country", "country_code")

# Decimal coordinates: "49.15,-125.90", "49.15 -125.90", "N49.15 W125.90", "Lat 49.15 Lon -125.90"
DECIMAL_COORDS = re.compile(
    r"^\s*(lat(?:itude)?[:\s=]*)?"
    r"([NS])?\s*([+-]?\d{1,2}(?:\.\d+)?)\s*°?\s*([NS])?"
    r"[\s,;]+(lon(?:g(?:itude)?)?[:\s=]*)?"
    r"([EW])?\s*([+-]?\d{1,3}(?:\.\d+)?)\s*°?\s*([EW])?\s*$",
    re.IGNORECASE,
)
# DMS coordinates: 49°09'12"N 125°54'22"W or 49 09 12 N, 125 54 22 W
DMS_COORDS = re.compile(
    r"^\s*(\d{1,2})\s*[°d\s]\s*(\d{1,2}(?:\.\d+)?)\s*['\u2032m]?\s*"
    r"(?:(\d{1,2}(?:\.\d+)?)\s*[\"\u2033s]?\s*)?"
    r"([NS])[\s,;]+(\d{1,3})\s*[°d\s]\s*(\d{1,2}(?:\.\d+)?)\s*['\u2032m]?\s*"
    r"(?:(\d{1,2}(?:\.\d+)?)\s*[\"\u2033s]?\s*)?([EW])\s*$",
    re.IGNORECASE,
)
# Coordinates inside Google/Apple/Garmin map URLs or inReach footers.
EMBEDDED_COORDS = re.compile(
    r"(?:(?:@|[?&](?:q|ll|query)=|lat[:=\s]+)"
    r"([+-]?\d{1,2}\.\d+)[,\s]+(?:lon(?:g)?[:=\s]+)?([+-]?\d{1,3}\.\d+))",
    re.IGNORECASE,
)
FOOTER_COORDS = re.compile(
    r"\(?\s*lat(?:itude)?[:=\s]+([+-]?\d{1,2}\.\d+)[,\s]+lon(?:g(?:itude)?)?[:=\s]+"
    r"([+-]?\d{1,3}\.\d+)\s*\)?",
    re.IGNORECASE,
)


def parse_coords(text: str) -> tuple[float, float] | None:
    """Parse decimal, DMS, or map-URL coordinates as (lat, lon), or None."""
    m = DECIMAL_COORDS.match(text)
    if m:
        lat_lbl, ns1, lat_s, ns2, lon_lbl, ew1, lon_s, ew2 = m.groups()
        # Require a decimal point or explicit hemisphere/lat-lon labels so "1 99" isn't GPS.
        has_marker = bool(lat_lbl or lon_lbl or ns1 or ns2 or ew1 or ew2)
        if not has_marker and "." not in lat_s and "." not in lon_s:
            return None
        lat, lon = float(lat_s), float(lon_s)
        ns, ew = (ns1 or ns2 or "").upper(), (ew1 or ew2 or "").upper()
        if ns == "S":
            lat = -abs(lat)
        elif ns == "N":
            lat = abs(lat)
        if ew == "W":
            lon = -abs(lon)
        elif ew == "E":
            lon = abs(lon)
        if -90 <= lat <= 90 and -180 <= lon <= 180:
            return lat, lon
        return None
    m = DMS_COORDS.match(text)
    if m:
        d1, m1, s1, ns, d2, m2, s2, ew = m.groups()
        lat = float(d1) + float(m1) / 60 + float(s1 or 0) / 3600
        lon = float(d2) + float(m2) / 60 + float(s2 or 0) / 3600
        if ns.upper() == "S":
            lat = -lat
        if ew.upper() == "W":
            lon = -lon
        if -90 <= lat <= 90 and -180 <= lon <= 180:
            return lat, lon
        return None
    m = EMBEDDED_COORDS.search(text)
    if m:
        lat, lon = float(m.group(1)), float(m.group(2))
        if -90 <= lat <= 90 and -180 <= lon <= 180:
            return lat, lon
    return None


def extract_coords_footer(text: str) -> tuple[str, str]:
    """Strip an inReach '(Lat X Lon Y)' footer if present, returning (cleaned, 'lat,lon')."""
    match = FOOTER_COORDS.search(text)
    if not match:
        return text, ""
    lat, lon = float(match.group(1)), float(match.group(2))
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return text, ""
    stripped = (text[: match.start()] + " " + text[match.end() :]).strip()
    return stripped, f"{lat:.5f},{lon:.5f}"


@lru_cache(maxsize=128)
def reverse_coords(lat_r: float, lon_r: float) -> dict[str, Any]:
    """Reverse-geocode rounded coordinates via Nominatim, returning an empty dict on failure."""
    try:
        data = net.get_json(
            "https://nominatim.openstreetmap.org/reverse",
            "OpenStreetMap's Nominatim",
            params={"lat": lat_r, "lon": lon_r, "format": "jsonv2", "zoom": 10},
            gap=1.0,
        )
    except net.SourceError:
        return {}
    return data if isinstance(data, dict) else {}


def _place_from_coords(lat: float, lon: float) -> dict[str, Any]:
    label = f"{lat:.4f},{lon:.4f}"
    rev = reverse_coords(round(lat, 3), round(lon, 3))
    raw_addr = rev.get("address")
    addr: dict[str, Any] = raw_addr if isinstance(raw_addr, dict) else {}
    place_keys = ("city", "town", "village", "hamlet", "municipality", "county")
    name = next((str(addr[k]) for k in place_keys if k in addr), label)
    country_code = str(addr.get("country_code") or "").upper()
    admin1 = str(addr.get("state") or addr.get("province") or addr.get("region") or "")
    return {
        "name": name,
        "admin1": admin1,
        "country": str(addr.get("country") or ""),
        "country_code": country_code,
        "latitude": lat,
        "longitude": lon,
    }


def zone_for(hit: dict[str, Any]) -> ZoneInfo:
    """Safe ZoneInfo for a place hit, falling back to UTC if missing or unknown."""
    tz = str(hit.get("timezone") or "")
    if tz:
        try:
            return ZoneInfo(tz)
        except ZoneInfoNotFoundError:
            pass
    return ZoneInfo("UTC")


def place_words(text: str) -> str:
    """Drop the "in" from "weather in Tofino", since the geocoder wants just the name."""
    lowered = text.lower()
    for word in LEADING_PREPOSITION:
        if lowered.startswith(word):
            return text[len(word) :].strip()
    return text.strip()


# Towns don't move, so each name is looked up once per run.
@lru_cache(maxsize=256)
def geocode(place: str) -> tuple[dict[str, Any], ...]:
    """Every town Open-Meteo's keyless geocoder has for a name, best match first."""
    data = net.get_json(
        "https://geocoding-api.open-meteo.com/v1/search",
        "Open-Meteo's geocoder",
        params={"name": place.strip(), "count": 20, "format": "json"},
    )
    return tuple((data or {}).get("results") or [])


def best(hits: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    # The geocoder can rank a peak or a pass first, like the Tofino in Italy or the Rogers
    # Pass in South Africa, so a town (GeoNames' PPL codes) comes before them.
    hits = list(hits)
    towns = (h for h in hits if str(h.get("feature_code") or "").startswith("PPL"))
    return next(towns, hits[0] if hits else None)


def in_region(hit: dict[str, Any], region: str) -> bool:
    """Whether a place is in a state, province or country given by name or code."""
    asked = " ".join(words(region))
    names = {asked, REGION_CODES.get(asked)}
    return any(" ".join(words(str(hit.get(k) or ""))) in names for k in REGION_KEYS)


def find(text: str) -> dict[str, Any] | None:
    """The place a command's text names, as in "in Tofino", "Paris, France" or "49.15,-125.9"."""
    place = place_words(text).rstrip("?!.")
    if not place:
        return None
    coords = parse_coords(place)
    if coords:
        return _place_from_coords(*coords)
    hit = best(geocode(place))
    if hit and words(str(hit.get("name") or "")) == words(place):
        return hit
    # The geocoder finds nothing for "Brighton UK" and Portland Meadows for "Portland ME",
    # so a name with more after it is also tried as a town and a region.
    split = place.split()
    splits = [(" ".join(split[:-n]), " ".join(split[-n:])) for n in (1, 2, 3) if len(split) > n]
    if "," in place:
        parts = [p.strip() for p in place.split(",") if p.strip()]
        if len(parts) >= 2:
            splits = [(parts[0], region) for region in parts[1:]]
            # Also try all-but-last as town name for multi-part names with trailing region.
            if len(parts) > 2:
                splits.append((", ".join(parts[:-1]), parts[-1]))
    for name, region in splits:
        if not name.strip() or not region.strip():
            continue
        picked = best(h for h in geocode(name.strip()) if in_region(h, region))
        if picked:
            return picked
    return hit


def place_label(hit: dict[str, Any]) -> str:
    """Name a geocoded place closely enough that a wrong match is obvious."""
    parts = [hit.get("name"), hit.get("admin1"), hit.get("country_code")]
    return ", ".join(str(p) for p in parts if p)


def km_between(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in kilometres."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(a))
