"""Everyday places from OpenStreetMap (Overpass API) with opening hours evaluated locally.

OSM lists places by what they are, not by tourist popularity, which is the point: markets,
bookshops, libraries, bakeries, free toilets, drinking water. It has no quality signal, and
hours can be stale. Data © OpenStreetMap contributors, ODbL.
"""
import json
import math
import time
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import opening_hours

from transitous import user_agent

ENDPOINTS = ("https://overpass-api.de/api/interpreter",
             "https://overpass.private.coffee/api/interpreter",
             "https://maps.mail.ru/osm/tools/overpass/api/interpreter")
ATTRIBUTION = "© OpenStreetMap contributors (ODbL), via Overpass API"
# Each category is a list of tag patterns: value str = exact, tuple = any of, None = key present.
CATEGORIES = {
    "market": [{"amenity": "marketplace"}],
    "bookshop": [{"shop": "books"}],
    "secondhand": [{"shop": ("second_hand", "antiques", "charity")}],
    "library": [{"amenity": "library"}],
    "bakery": [{"shop": ("bakery", "pastry")}],
    "cafe": [{"amenity": "cafe"}],
    "restaurant": [{"amenity": "restaurant"}],
    "fast_food": [{"amenity": "fast_food"}],
    "supermarket": [{"shop": ("supermarket", "convenience")}],
    "toilets": [{"amenity": "toilets"}],
    "water": [{"amenity": "drinking_water"}, {"amenity": "fountain", "drinking_water": "yes"}],
    "viewpoint": [{"tourism": "viewpoint"}],
    "museum": [{"tourism": "museum"}],
    "gallery": [{"tourism": "gallery"}, {"shop": "art"}],
    "heritage": [{"historic": ("industrial", "ruins", "castle", "fort", "archaeological_site",
                               "manor", "city_gate")},
                 {"man_made": ("windmill", "watermill", "lighthouse", "mineshaft", "works"),
                  "historic": None}],
    "worship": [{"amenity": "place_of_worship",
                 "building": ("cathedral", "church", "mosque", "synagogue", "temple", "chapel",
                              "basilica")}],
    "park": [{"leisure": ("park", "garden", "nature_reserve")}],
    "laundry": [{"shop": "laundry"}, {"amenity": "laundry"}],
}


def _selector(pattern):
    parts = []
    for key, value in pattern.items():
        if value is None:
            parts.append(f'["{key}"]')
        elif isinstance(value, tuple):
            parts.append(f'["{key}"~"^({"|".join(value)})$"]')
        else:
            parts.append(f'["{key}"="{value}"]')
    return "".join(parts)


def _matches(tags, pattern):
    for key, value in pattern.items():
        have = tags.get(key)
        if have is None or (isinstance(value, tuple) and have not in value) \
                or (isinstance(value, str) and have != value):
            return False
    return True


UNNAMED_OK = {"toilets", "water", "viewpoint"}
FOOD = {"restaurant", "cafe", "fast_food", "bakery"}
KEEP = ("cuisine", "fee", "charge", "second_hand", "website", "contact:website", "phone",
        "wheelchair", "diet:vegetarian", "outdoor_seating", "access", "changing_table",
        "drinking_water", "level", "check_date", "check_date:opening_hours")


def _query(text):
    """Public Overpass servers queue and shed load; back off, then try the next mirror."""
    data = urlencode({"data": text}).encode()
    errors = []
    for attempt, url in enumerate(ENDPOINTS * 2):
        if attempt >= len(ENDPOINTS):
            time.sleep(4 * (attempt - len(ENDPOINTS) + 1))
        request = Request(url, data=data, headers={"User-Agent": user_agent()})
        try:
            with urlopen(request, timeout=75) as response:
                body = response.read()
            return json.loads(body)
        except HTTPError as exc:
            errors.append(f"{url.split('/')[2]} HTTP {exc.code}")
        except (OSError, ValueError) as exc:
            errors.append(f"{url.split('/')[2]} {type(exc).__name__}")
    raise RuntimeError("Overpass busy or unreachable: " + "; ".join(errors))


def _metres(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    h = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 12742000 * math.asin(math.sqrt(min(1.0, h)))


def _point(element):
    if "lat" in element:
        return element["lat"], element["lon"]
    centre = element.get("center") or {}
    return centre.get("lat"), centre.get("lon")


def _hours(text, lat, lon, at):
    if not text:
        return {}
    try:
        parsed = opening_hours.OpeningHours(text, coords=(lat, lon), auto_country=True,
                                            auto_timezone=True)
    except Exception:  # library raises its own parser and coordinate errors
        return {"opening_hours": text, "open": None, "hours_note": "unparsed"}
    result = {"opening_hours": text}
    try:
        result["open"] = bool(parsed.is_open(at))
        change = parsed.next_change(at)
        if change is not None:
            result["changes_at"] = change.replace(tzinfo=None).isoformat(timespec="minutes")
    except Exception:
        result["open"] = None
    return result


def places(lat, lon, categories, radius_m=1000, at=None, open_only=False, limit=8, min_m=0):
    unknown = set(categories) - set(CATEGORIES)
    if unknown or not categories:
        raise ValueError(f"Unknown categories {sorted(unknown)}; choose from {sorted(CATEGORIES)}")
    radius_m = max(100, min(int(radius_m), 5000))
    lines = []
    for category in categories:
        for pattern in CATEGORIES[category]:
            named = "" if category in UNNAMED_OK else '["name"]'
            lines.append(f"nwr{_selector(pattern)}{named}(around:{radius_m},{lat},{lon});")
    landmark_r = radius_m + 300
    lines.append(f'nwr["tourism"~"^(attraction|museum)$"]["wikidata"](around:{landmark_r},{lat},{lon});')
    text = f"[out:json][timeout:40];({''.join(lines)});out center tags qt;"
    elements = _query(text).get("elements", [])
    # Naive 'at' means local time at the place; default is now (aware, so any tz works).
    moment = datetime.fromisoformat(at) if at else datetime.now(timezone.utc)

    landmarks = []
    for element in elements:
        tags = element.get("tags", {})
        if tags.get("wikidata") and tags.get("tourism") in ("attraction", "museum"):
            p = _point(element)
            if p[0] is not None:
                landmarks.append((tags.get("name", "landmark"), *p))

    grouped = {c: [] for c in categories}
    seen = set()
    for element in elements:
        tags = element.get("tags", {})
        p = _point(element)
        if p[0] is None:
            continue
        for category in categories:
            if not any(_matches(tags, pattern) for pattern in CATEGORIES[category]):
                continue
            key = (category, element["type"], element["id"])
            if key in seen:
                continue
            seen.add(key)
            row = {"name": tags.get("name") or tags.get("description") or category,
                   "m": round(_metres(lat, lon, *p)), "lat": round(p[0], 5), "lon": round(p[1], 5)}
            row.update(_hours(tags.get("opening_hours"), p[0], p[1], moment))
            row.update({k.replace("contact:", ""): v for k, v in tags.items() if k in KEEP})
            if category in FOOD and landmarks:
                name, llat, llon = min(landmarks, key=lambda l: _metres(p[0], p[1], l[1], l[2]))
                gap = _metres(p[0], p[1], llat, llon)
                if gap <= 100:
                    row["near_landmark"] = f"{name} ({round(gap)} m)"
            if open_only and row.get("open") is False:
                continue
            if row["m"] < min_m:
                continue
            grouped[category].append(row)
    for category, rows in grouped.items():
        rows.sort(key=lambda r: ({True: 0, None: 1, False: 2}[r.get("open")], r["m"]))
        grouped[category] = rows[:max(1, min(limit, 40))]
    return {"centre": [lat, lon], "radius_m": radius_m,
            "evaluated_at": at or "now",
            "places": grouped, "source": ATTRIBUTION,
            "note": ("open=null means no or unparsable hours. OSM has no ratings; near_landmark "
                     "flags food within 100 m of a sight that has a Wikidata entry (tourist-price risk; strong only for famous sights).")}
