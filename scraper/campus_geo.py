"""
campus_geo.py — where things are, for the schedule-aware "what's nearby" view.

Two things need coordinates that NetNutrition and the dining site never give
you: each dining hall, and the classroom buildings a student picks when they
enter their schedule. Same constraint as places.py — free, no API key, no
billing account — so this is OpenStreetMap via Overpass again: one query for
every named building inside the campus bbox, then dining halls are matched
against that list by name with the same normalize/fuzzy approach places.py
uses for restaurants.
"""

import re

import requests

from . import config
from .places import haversine_km, normalize

# Matches a dining hall's own fuzzy fallback: tight on purpose, because a wrong
# match here points someone at the wrong building, not just the wrong address.
_BUILDING_FUZZ = 0.82


def fetch_buildings() -> list:
    """Every named building/POI inside the campus bbox. One Overpass query.

    `building=*` catches classroom buildings and residence halls; the dining
    halls themselves are also `amenity=*` points in many cases, so both are
    pulled and de-duplicated by name, keeping whichever has a tighter geometry
    (a node over a way's centroid) when both exist.
    """
    south, west, north, east = config.CAMPUS_BBOX
    query = f"""
[out:json][timeout:{config.PLACES_TIMEOUT}];
(
  way["building"]["name"]({south},{west},{north},{east});
  node["amenity"]["name"]({south},{west},{north},{east});
);
out center tags;
"""
    resp = requests.post(
        config.OVERPASS_URL,
        data={"data": query},
        headers={"User-Agent": config.OVERPASS_UA},
        timeout=config.PLACES_TIMEOUT + 15,
    )
    resp.raise_for_status()
    elements = resp.json().get("elements", [])

    found = {}
    for el in elements:
        tags = el.get("tags") or {}
        name = (tags.get("name") or "").strip()
        if not name:
            continue
        lat = el.get("lat", (el.get("center") or {}).get("lat"))
        lon = el.get("lon", (el.get("center") or {}).get("lon"))
        if lat is None or lon is None:
            continue
        key = normalize(name)
        if not key:
            continue
        # A node (exact point) beats a way's centroid for the same name.
        if key in found and found[key]["_is_node"] and el.get("type") != "node":
            continue
        found[key] = {
            "name": name, "lat": lat, "lon": lon,
            "_norm": key, "_is_node": el.get("type") == "node",
        }

    return list(found.values())


def _ratio(a: str, b: str) -> float:
    from difflib import SequenceMatcher
    return SequenceMatcher(None, a, b).ratio()


def match_building(name: str, buildings: list):
    """Find the building whose name best matches `name`, anchored to campus."""
    target = normalize(name)
    if len(target) < 3 or not buildings:
        return None

    def nearest(cands):
        best = min(
            cands,
            key=lambda b: haversine_km(config.CAMPUS_LAT, config.CAMPUS_LON, b["lat"], b["lon"]),
        )
        if haversine_km(config.CAMPUS_LAT, config.CAMPUS_LON, best["lat"], best["lon"]) > config.CAMPUS_MAX_KM:
            return None
        return best

    exact = [b for b in buildings if b["_norm"] == target]
    if exact:
        return nearest(exact)

    contains = [
        b for b in buildings
        if len(b["_norm"]) >= 4 and len(target) >= 4
        and (b["_norm"] in target or target in b["_norm"])
    ]
    if contains:
        return nearest(contains)

    scored = [(( _ratio(target, b["_norm"])), b) for b in buildings]
    scored = [(r, b) for r, b in scored if r >= _BUILDING_FUZZ]
    if not scored:
        return None
    best = max(r for r, _ in scored)
    return nearest([b for r, b in scored if r == best])


def locate_halls(halls: list, buildings: list) -> list:
    """Attach lat/lon to each dining hall dict it can be matched to. New list.

    Best-effort: a hall OSM doesn't know about (or know under a very different
    name) is simply published without coordinates, and the front-end treats
    that as "distance unknown" rather than guessing (main.py then fills in last
    run's point, via fill_from_previous, if it had one). A hand-checked override in
    config.DINING_HALL_COORDS always wins — OSM's point for a dining hall is
    sometimes the building entrance rather than the servery, and a few halls
    (food-truck stops, the Munchie Marts) aren't named buildings at all.
    """
    out = []
    matched = 0
    for hall in halls:
        row = dict(hall)
        host = config.HALL_LOCATED_IN.get(hall["name"])
        override = (config.DINING_HALL_COORDS.get(hall["name"])
                    or (host and config.DINING_HALL_COORDS.get(host)))
        if not override and host and buildings:
            place = match_building(host, buildings)
            if place:
                override = (round(place["lat"], 6), round(place["lon"], 6))
        if override:
            row["lat"], row["lon"] = override
            matched += 1
        else:
            place = match_building(hall["name"], buildings) if buildings else None
            if place:
                row["lat"] = round(place["lat"], 6)
                row["lon"] = round(place["lon"], 6)
                matched += 1
        out.append(row)

    print(f"Campus geo: {matched}/{len(halls)} dining halls located")
    return out


def fill_from_previous(halls: list, buildings: list, names: list, previous: dict) -> tuple:
    """Carry last run's coordinates forward for anything this run missed.

    Overpass is a free shared service and fails now and then; when it did,
    every hall without a hand override lost its location and the Nearby view
    emptied out until the next good run. A hall or building that was located
    last time and isn't now has almost certainly not moved, so the previous
    menu.json's point is reused rather than publishing nothing. A fresh match
    always wins. Returns (halls, buildings), both new lists; `buildings` keeps
    the order of `names`, as locate_buildings does.
    """
    prev_halls = {
        h.get("name"): (h["lat"], h["lon"])
        for h in previous.get("halls") or []
        if isinstance(h, dict) and h.get("lat") is not None and h.get("lon") is not None
    }
    reused_halls = []
    out_halls = []
    for hall in halls:
        row = dict(hall)
        if (row.get("lat") is None or row.get("lon") is None) and row.get("name") in prev_halls:
            row["lat"], row["lon"] = prev_halls[row["name"]]
            reused_halls.append(row["name"])
        out_halls.append(row)

    prev_buildings = {
        b.get("name"): b
        for b in previous.get("buildings") or []
        if isinstance(b, dict) and b.get("lat") is not None and b.get("lon") is not None
    }
    have = {b["name"]: b for b in buildings}
    reused_buildings = []
    out_buildings = []
    for name in names:
        if name in have:
            out_buildings.append(have[name])
        elif name in prev_buildings:
            old = prev_buildings[name]
            out_buildings.append({"name": name, "lat": old["lat"], "lon": old["lon"]})
            reused_buildings.append(name)

    if reused_halls:
        print(f"Campus geo: reused last run's location for {len(reused_halls)} hall(s): "
              + ", ".join(reused_halls))
    if reused_buildings:
        print(f"Campus geo: reused last run's location for {len(reused_buildings)} "
              f"building(s): " + ", ".join(reused_buildings))
    return out_halls, out_buildings


def locate_buildings(names: list, buildings: list) -> list:
    """Resolve a curated list of building names to {name, lat, lon}, for the
    schedule picker. Skips anything OSM doesn't know rather than guessing."""
    out = []
    for name in names:
        override = config.DINING_HALL_COORDS.get(name)
        if override:
            out.append({"name": name, "lat": override[0], "lon": override[1]})
            continue
        place = match_building(name, buildings)
        if place:
            out.append({"name": name, "lat": round(place["lat"], 6), "lon": round(place["lon"], 6)})
    return out
