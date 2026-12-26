"""Road events outside BC, from Quebec's open data and the 511 sites on one shared platform.

Most provinces and many states run their 511 site on the same software. Its map pages
read two JSON endpoints with no key, where one lists the events and the other places
them. They are the sites' own and undocumented, so a site can change them without
notice.
"""

import json
import re
from typing import Any, NamedTuple

from . import net
from .places import REGION_CODES, km_between
from .text import html_to_text, words

NEAR_KM = 30  # how far from a town an event still counts as near it
PAGE = 100  # the most rows the list endpoint gives at once
MOST_PAGES = 3
MAJOR = frozenset({"major", "high"})
QUEBEC = "https://ws.mapserver.transports.gouv.qc.ca/swtq"


class Site(NamedTuple):
    name: str
    host: str
    layers: tuple[str, ...]  # the ones holding closures and incidents


INCIDENTS = ("Incidents", "Closures")
# Georgia, Wisconsin and New England split closures by cause, and Ontario only maps
# the construction ones.
SPLIT = ("Incidents", "IncidentClosures", "ConstructionClosures")
NEW_ENGLAND = Site("New England 511", "newengland511.org", SPLIT)
# By country and the region name Open-Meteo's geocoder gives, from what each site served
# when they were checked in November 2026.
SITES: dict[tuple[str, str], Site] = {
    ("CA", "Alberta"): Site("511 Alberta", "511.alberta.ca", INCIDENTS),
    ("CA", "Ontario"): Site("Ontario 511", "511on.ca", ("Incidents", "ConstructionClosures")),
    ("CA", "Saskatchewan"): Site("Saskatchewan Highway Hotline", "hotline.gov.sk.ca", INCIDENTS),
    ("CA", "New Brunswick"): Site("New Brunswick 511", "511.gnb.ca", INCIDENTS),
    ("CA", "Nova Scotia"): Site("511 Nova Scotia", "511.novascotia.ca", INCIDENTS),
    ("CA", "Newfoundland and Labrador"): Site("511 NL", "511nl.ca", INCIDENTS),
    ("CA", "Yukon"): Site("511 Yukon", "511yukon.ca", INCIDENTS),
    ("US", "Alaska"): Site("Alaska 511", "511.alaska.gov", INCIDENTS),
    ("US", "Arizona"): Site("AZ511", "az511.gov", INCIDENTS),
    ("US", "Connecticut"): Site("CTroads", "ctroads.org", INCIDENTS),
    ("US", "Florida"): Site("FL511", "fl511.com", INCIDENTS),
    ("US", "Georgia"): Site("Georgia 511", "511ga.org", SPLIT),
    ("US", "Idaho"): Site("Idaho 511", "511.idaho.gov", INCIDENTS),
    ("US", "Louisiana"): Site("511 Louisiana", "511la.org", INCIDENTS),
    ("US", "Maine"): NEW_ENGLAND,
    ("US", "Nevada"): Site("NVRoads", "nvroads.com", INCIDENTS),
    ("US", "New Hampshire"): NEW_ENGLAND,
    ("US", "Pennsylvania"): Site("511PA", "511pa.com", INCIDENTS),
    ("US", "Utah"): Site("UDOT Traffic", "udottraffic.utah.gov", ("Incidents",)),
    ("US", "Vermont"): NEW_ENGLAND,
    ("US", "Wisconsin"): Site("511 Wisconsin", "511wi.gov", SPLIT),
}
BC = ("CA", "British Columbia")
QC = ("CA", "Quebec")
# Every region a highway can be named in, as in "hwy 2 alberta" or "I-75 GA".
REGIONS = {r.lower(): (c, r) for c, r in (*SITES, BC, QC)}


def region(text: str) -> tuple[str, str] | None:
    asked = " ".join(words(text))
    return REGIONS.get(REGION_CODES.get(asked, asked))


def numbers(road: str) -> list[str]:
    """The route numbers in a road name, like 25 in HWY-25 or 75 and 85 in I-75/I-85."""
    cleaned = re.sub(r"\b(?:exit|km|mile|mp)\s*\d+[A-Z]?\b", "", road.upper(), flags=re.IGNORECASE)
    found: list[str] = []
    for token in re.findall(r"\d+[A-Z]?", cleaned):
        found.append(token)
        # "I-75N" or "HWY 2E" carries a direction suffix; also match the bare route number.
        if token[-1] in "NSEW" and token[:-1].isdigit():
            found.append(token[:-1])
    return found


def on(label: str) -> str:
    """ "Highway 25" as "on Highway 25", for saying there's nothing there."""
    return label.replace("Highway", "on Highway", 1)


def format_events(source: str, label: str, notes: list[str], *, empty_kind: str = "events") -> str:
    """Deduplicate, count and join road event notes consistently across every 511 source."""
    unique = [n for n in dict.fromkeys(notes) if n]
    if not unique:
        return f"No {source} {empty_kind} {on(label)} right now."
    count = f"{len(unique)} event{'s' if len(unique) != 1 else ''}"
    return f"{source}, {label}, {count}: " + " / ".join(unique)


def _valid_coords(pair: Any) -> tuple[float, float] | None:
    if (
        isinstance(pair, list | tuple)
        and len(pair) >= 2
        and isinstance(pair[0], int | float)
        and isinstance(pair[1], int | float)
    ):
        return float(pair[0]), float(pair[1])
    return None


def _iter_points(coords: Any) -> list[tuple[float, float]]:
    """Flatten GeoJSON Point, LineString, or MultiLineString coordinates into (lon, lat) pairs."""
    if not isinstance(coords, list) or not coords:
        return []
    pair = _valid_coords(coords)
    if pair is not None:
        return [pair]
    points: list[tuple[float, float]] = []
    for item in coords:
        points.extend(_iter_points(item))
    return points


def where(row: dict[str, Any]) -> str:
    return " ".join(str(row.get(k) or "") for k in ("city", "county", "locationDescription"))


def site_events(site: Site) -> list[dict[str, Any]]:
    """Every event in the site's layers, with ``at`` set to its (lat, lon) when it's mapped."""
    rows: list[dict[str, Any]] = []
    for layer in site.layers:
        icons = net.cached_json(f"https://{site.host}/map/mapIcons/{layer}", site.name, ttl=300)
        placed: dict[str, tuple[float, float]] = {}
        for i in (icons or {}).get("item2") or []:
            if not isinstance(i, dict):
                continue
            coords = _valid_coords(i.get("location"))
            if coords is not None:
                placed[str(i.get("itemId"))] = coords
        for page in range(MOST_PAGES):
            query = {
                "columns": [{"name": "sortId", "s": True}],
                "order": [{"column": 0, "dir": "asc"}],
                "start": page * PAGE,
                "length": PAGE,
                "search": {"value": ""},
            }
            listed = net.cached_json(
                f"https://{site.host}/List/GetData/{layer}",
                site.name,
                ttl=300,
                params={"query": json.dumps(query), "lang": "en"},
            )
            data = (listed or {}).get("data") or []
            rows += [r | {"at": placed.get(str(r.get("id")))} for r in data if isinstance(r, dict)]
            if len(data) < PAGE:
                break
    return rows


def site_answer(site: Site, label: str, rows: list[dict[str, Any]]) -> str:
    rows = sorted(
        rows,
        key=lambda r: (not r.get("isFullClosure"), str(r.get("severity")).lower() not in MAJOR),
    )
    notes = [html_to_text(str(r.get("description") or "")) for r in rows]
    return format_events(site.name, label, notes, empty_kind="closures or incidents")


def near_place(site: Site, hit: dict[str, Any]) -> str:
    lat, lon, name = hit["latitude"], hit["longitude"], str(hit.get("name") or "")
    rows = [
        r
        for r in site_events(site)
        # An event the site doesn't map can still name the town.
        if (r["at"] and km_between(lat, lon, *r["at"]) <= NEAR_KM)
        or (not r["at"] and name and name.lower() in where(r).lower())
    ]
    return site_answer(site, f"near {name}", rows)


def on_highway(site: Site, number: str) -> str:
    rows = [r for r in site_events(site) if number in numbers(str(r.get("roadwayName") or ""))]
    return site_answer(site, f"Highway {number}", rows)


def quebec(*, hit: dict[str, Any] | None = None, number: str = "") -> str:
    data = net.cached_json(
        QUEBEC,
        "Québec 511",
        ttl=300,
        params={
            "service": "wfs",
            "version": "2.0.0",
            "request": "getfeature",
            "outputformat": "geojson",
            "typename": "ms:evenements",
            "srsName": "EPSG:4326",  # its own default is in metres
        },
    )
    target_town = words(str((hit or {}).get("name") or ""))
    notes = []
    for feature in (data or {}).get("features") or []:
        props = feature.get("properties") or {}
        if number:
            if str(props.get("numeroRoute") or "").upper() != number:
                continue
        elif hit:
            points = _iter_points((feature.get("geometry") or {}).get("coordinates"))
            close = any(
                km_between(hit["latitude"], hit["longitude"], lat, lon) <= NEAR_KM
                for lon, lat in points
            )
            town_words = words(str(props.get("municipalite") or ""))
            if not close and (not target_town or town_words != target_town):
                continue
        place = html_to_text(str(props.get("localisation") or ""))
        what = str(props.get("entrave") or "").strip()
        town = str(props.get("municipalite") or "").strip()
        note = f"{what}: {place}" if what else place
        notes.append(f"{note} ({town})" if town else note)
    label = f"Highway {number}" if number else f"near {(hit or {}).get('name', '')}"
    return format_events("Québec 511", label, notes)
