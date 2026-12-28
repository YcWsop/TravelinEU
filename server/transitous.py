"""Thin client for the public Transitous (MOTIS 2) API: geocoding, journeys, reachability.

Transitous is community-run, free and non-commercial. Its usage policy asks every
client to send a User-Agent with name, version and contact, to stay well below
~720 heavy requests (plan, one-to-all) per day, and to credit its sources.
See https://transitous.org/api/ . No fares: it is a timetable router.
"""
import json
import math
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request
from zoneinfo import ZoneInfo

import polite

API = "https://api.transitous.org/api"
VERSION = "0.2"
CACHE = polite.CACHE
GATE = polite.Gate("transitous", spacing=0.4, parallel=3, cooldown=60)
DAILY_LIMIT = int(os.environ.get("TRAVEL_MCP_TRANSITOUS_DAILY_LIMIT", "300"))
DEFAULT_TZ = os.environ.get("TRAVEL_MCP_TZ", "Europe/Amsterdam")
ATTRIBUTION = ("Timetables via Transitous https://transitous.org/sources/ "
               "(routing MOTIS; map data © OpenStreetMap contributors). No fares.")
LONG_DISTANCE = {"HIGHSPEED_RAIL", "LONG_DISTANCE", "NIGHT_RAIL", "COACH", "AIRPLANE", "FERRY"}
FEEDERS = ["BUS", "TRAM", "SUBWAY", "SUBURBAN"]
AREAS = {"country", "state", "region", "province", "county", "district"}     # Luxembourg is also a town
_ID = re.compile(r"^[a-z]{2,3}-[^\s_]+_")
_COORDS = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$")


def user_agent():
    contact = os.environ.get("TRAVEL_MCP_CONTACT", "").strip()
    extra = f"; {contact}" if contact else ""
    return f"TravelinEU/{VERSION} (personal non-commercial{extra})"


def _count_heavy():
    """Local guard so a runaway agent loop cannot hammer a volunteer service."""
    path = CACHE / "transitous-usage.json"
    today = datetime.now(timezone.utc).date().isoformat()
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    if state.get("day") != today:
        state = {"day": today, "heavy": 0}
    if state["heavy"] >= DAILY_LIMIT:
        raise RuntimeError(f"Transitous daily budget of {DAILY_LIMIT} heavy requests used up; "
                           "resume tomorrow or ask Transitous before raising it")
    state["heavy"] += 1
    try:
        CACHE.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state), encoding="utf-8")
    except OSError:
        pass


def _get(path, params, heavy=False):
    """Reply from the disk cache, or from the service. Timetables more than a day ahead keep for
    12 hours; anything sooner may carry live delays, so only two minutes."""
    if heavy:
        ahead = datetime.fromisoformat(params["time"].replace("Z", "+00:00")) - datetime.now(timezone.utc)
        fresh = 43200 if ahead.total_seconds() > 86400 else 120
    else:
        fresh = 30 * 86400
    return polite.remember("transitous" if heavy else "geocode", [path, params], fresh,
                           lambda: _fetch(path, params, heavy))[0]


def _fetch(path, params, heavy):
    if heavy:
        _count_heavy()
    query = {}
    for key, value in params.items():
        if value is None:
            continue
        if isinstance(value, bool):
            value = "true" if value else "false"
        elif isinstance(value, (list, tuple)):
            value = ",".join(map(str, value))
        query[key] = value
    url = f"{API}/{path}?{urlencode(query)}"
    request = Request(url, headers={"User-Agent": user_agent(), "Accept": "application/json"})
    try:
        for attempt in range(2):
            try:
                with GATE:
                    return json.loads(polite.read(request, 60))
            except HTTPError as exc:
                if exc.code != 429:
                    raise
                if attempt:
                    GATE.refused()
                    raise
                wait = exc.headers.get("Retry-After") or ""
                time.sleep(min(int(wait) if wait.isdigit() else 6, 20))
    except HTTPError as exc:
        body = exc.read(400).decode("utf-8", "replace")
        raise RuntimeError(f"Transitous {path}: HTTP {exc.code} {body}") from exc
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Transitous {path}: {exc}") from exc


def geocode(text, kind=None, near=None, limit=6):
    params = {"text": text, "type": kind, "numResults": limit}
    if near:
        params["place"] = f"{near[0]},{near[1]}"
    rows = _get("v1/geocode", params) or []
    return [{"name": r.get("name"), "id": r.get("id"), "type": r.get("type"), "category": r.get("category"),
             "lat": round(r["lat"], 5), "lon": round(r["lon"], 5), "country": r.get("country"),
             "tz": r.get("tz"), "modes": r.get("modes"),
             "area": ", ".join(a.get("name", "") for a in (r.get("areas") or [])[:2]) or None}
            for r in rows[:limit]]


def resolve(value):
    """Return (MOTIS place parameter, label). Accepts stop id, 'lat,lon' or free text."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Empty place")
    value = value.strip()
    match = _COORDS.match(value)
    if match:
        lat, lon = float(match[1]), float(match[2])
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError(f"Bad coordinates: {value}")
        return f"{lat},{lon}", {"name": value, "lat": lat, "lon": lon, "tz": None}
    if _ID.match(value):
        return value, {"name": value, "id": value, "tz": None}
    rows = geocode(value, kind="STOP", limit=5) or geocode(value, limit=5)
    if not rows:
        raise ValueError(f"No place found for {value!r}; try find_place or 'lat,lon'")
    best = rows[0]
    param = best["id"] if best.get("type") == "STOP" and best.get("id") else f"{best['lat']},{best['lon']}"
    return param, dict(best, resolved_from=value, alternatives=[r["name"] for r in rows[1:4]])


def to_utc(when, tz=None):
    """ISO time with offset, naive local time (in tz), or 'now' -> RFC 3339 UTC."""
    if when in (None, "", "now"):
        moment = datetime.now(timezone.utc)
    else:
        moment = datetime.fromisoformat(str(when).replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=ZoneInfo(tz or DEFAULT_TZ))
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _local(stamp, tz):
    if not stamp:
        return None
    moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    try:
        moment = moment.astimezone(ZoneInfo(tz or DEFAULT_TZ))
    except (KeyError, ValueError):
        pass
    return moment.isoformat(timespec="minutes")


def _leg(raw):
    src, dst = raw["from"], raw["to"]
    leg = {"mode": raw["mode"],
           "from": src.get("name"), "depart": _local(raw.get("startTime"), src.get("tz")),
           "to": dst.get("name"), "arrive": _local(raw.get("endTime"), dst.get("tz")),
           "minutes": round(raw.get("duration", 0) / 60)}
    if raw["mode"] == "WALK":
        if raw.get("distance"):
            leg["metres"] = round(raw["distance"])
        return leg
    leg.update(line=raw.get("displayName") or raw.get("routeShortName") or raw.get("tripShortName"),
               operator=raw.get("agencyName"), headsign=raw.get("headsign"),
               from_id=src.get("stopId"), to_id=dst.get("stopId"))
    if raw.get("realTime"):
        leg["realtime"] = True
    if raw.get("cancelled"):
        leg["cancelled"] = True
    url = raw.get("agencyFareUrl") or raw.get("agencyUrl")
    if url:
        leg["operator_url"] = url
    return {k: v for k, v in leg.items() if v not in (None, "")}


def _brief(leg, last_day):
    """One line per leg: '01-14 16:39 Nijmegen → 17:40 Breda · IC36 (NS)'."""
    if leg["mode"] == "WALK":
        metres = f" / {leg['metres']} m" if leg.get("metres") else ""
        if leg["from"] == leg["to"] or leg["minutes"] <= 5:
            return f"walk {leg['minutes']} min{metres}", last_day
        return f"walk {leg['minutes']} min{metres}: {leg['from']} → {leg['to']}", last_day
    day = (leg["depart"] or "")[5:10]
    stamp = f"{day} " if day != last_day else ""
    end_day = (leg["arrive"] or "")[5:10]
    arrive = (f"{end_day} " if end_day != day else "") + (leg["arrive"] or "")[11:16]
    flags = " CANCELLED" if leg.get("cancelled") else ""
    line = f"{stamp}{(leg['depart'] or '')[11:16]} {leg['from']} → {arrive} {leg['to']}"
    return f"{line} · {leg.get('line') or leg['mode']} ({leg.get('operator', '?')}){flags}", end_day


def plan(origin, destination, when=None, arrive_by=False, max_transfers=None, results=5,
         window_hours=4, via=None, via_stay_minutes=None, modes=None, walk_minutes=30,
         max_hours=None, page=None, detail=False, require_mode=None):
    origin_param, origin_label = resolve(origin)
    dest_param, dest_label = resolve(destination)
    tz = (dest_label if arrive_by else origin_label).get("tz")
    via_params, via_labels = [], []
    for stop in via or []:
        param, label = resolve(stop)
        via_params.append(param)
        via_labels.append(label.get("name"))
    params = {"fromPlace": origin_param, "toPlace": dest_param, "time": to_utc(when, tz),
              "arriveBy": bool(arrive_by), "numItineraries": max(1, min(int(results), 10)),
              "maxTransfers": max_transfers, "searchWindow": int(window_hours * 3600),
              "maxPreTransitTime": int(walk_minutes * 60), "maxPostTransitTime": int(walk_minutes * 60),
              "maxTravelTime": int(max_hours * 60) if max_hours else None,
              "transitModes": modes, "pageCursor": page}
    if via_params:
        params["via"] = via_params
        if via_stay_minutes:
            params["viaMinimumStay"] = [int(via_stay_minutes)] * len(via_params)
    wanted = {require_mode} if require_mode else set()
    if modes and set(modes) <= LONG_DISTANCE:
        # Coach and night train stops are often out of town: let city transport reach them.
        wanted, params["transitModes"] = set(modes), [*modes, *FEEDERS]
    data = _get("v6/plan", params, heavy=True)
    itineraries = []
    for it in data.get("itineraries", []):
        legs = [_leg(raw) for raw in it.get("legs", [])]
        rides = [leg for leg in legs if leg["mode"] != "WALK"]
        if wanted and not any(leg["mode"] in wanted for leg in rides):
            continue
        entry = {"depart": legs[0]["depart"] if legs else None,
                 "arrive": legs[-1]["arrive"] if legs else None,
                 "minutes": round(it.get("duration", 0) / 60), "transfers": it.get("transfers")}
        if detail:
            entry["legs"] = legs
        else:
            lines, day = [], None
            for leg in legs:
                text, day = _brief(leg, day)
                lines.append(text)
            entry["legs"] = lines
        entry["_rides"] = rides
        itineraries.append(entry)
    operators = {leg["operator"]: leg.get("operator_url")
                 for entry in itineraries for leg in entry.pop("_rides") if leg.get("operator")}
    keep = ("name", "id", "lat", "lon", "country", "tz", "alternatives")
    origin_label = {k: v for k, v in origin_label.items() if k in keep and v}
    dest_label = {k: v for k, v in dest_label.items() if k in keep and v}
    return {"origin": origin_label, "destination": dest_label, "via": via_labels or None,
            "itineraries": itineraries,
            "operators": operators, "next_page": data.get("nextPageCursor"),
            "previous_page": data.get("previousPageCursor"), "source": ATTRIBUTION,
            "note": "Schedules only: check fares, reservations and same-day changes with operators."}


def _haversine(a_lat, a_lon, b_lat, b_lon):
    p1, p2 = math.radians(a_lat), math.radians(b_lat)
    h = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(b_lon - a_lon) / 2) ** 2)
    return 12742 * math.asin(math.sqrt(min(1.0, h)))


def locate(names):
    """Coordinates for places that belong to one trip: {name: "lat,lon", other name or None}.

    Many towns share a name (Córdoba, Toledo), so each name takes its best-ranked town that is not
    far off the others; nearest alone would pick a street of that name in the next city.
    """
    options = {}
    for name, at in names.items():
        fixed = _COORDS.match(at or "")
        if fixed:
            options[name] = [{"name": name, "lat": float(fixed[1]), "lon": float(fixed[2])}]
        else:
            rows = geocode(at or name, limit=10)
            towns = [r for r in rows if r["type"] == "PLACE"]
            options[name] = ([r for r in towns if r.get("category") not in AREAS] or towns
                             or [r for r in rows if r["type"] == "STOP"] or rows)
        if not options[name]:
            raise ValueError(f"No place found for {name!r}; give it \"at\": \"lat,lon\"")

    def off(name, spot):        # mean km to the other places
        return sum(min(_haversine(spot["lat"], spot["lon"], o["lat"], o["lon"]) for o in rows)
                   for other, rows in options.items() if other != name) / max(1, len(options) - 1)
    chosen = {}
    for name, rows in options.items():
        scores = [off(name, spot) for spot in rows]
        chosen[name] = next(spot for spot, score in zip(rows, scores) if score <= min(scores) + 300)
    return chosen


def times(points, day, max_minutes, tz=None):
    """Door-to-door minutes between all points, leaving at 8:00. -> ({(i, j): minutes}, timetable day)

    One request per point. Some railways publish only two or three weeks ahead (Renfe in December
    2026) and are silently missing after that, so for later days the same weekday 10 to 16 days from
    now stands in.
    """
    many = [f"{lat};{lon}" for lat, lon in points]
    near = date.today() + timedelta(days=10)
    if day > near + timedelta(days=6):
        day = near + timedelta(days=(day.weekday() - near.weekday()) % 7)

    def row(i):
        reply = _get("experimental/one-to-many-intermodal", {
            "one": many[i], "many": many, "time": to_utc(f"{day}T08:00", tz), "maxTravelTime": int(max_minutes),
            "maxPreTransitTime": 1800, "maxPostTransitTime": 1800, "maxMatchingDistance": 800}, heavy=True)
        return {(i, j): round(min(way["duration"] for way in ways) / 60)
                for j, ways in enumerate(reply.get("transit_durations", [])) if ways and j != i}

    found = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        for more in pool.map(row, range(len(points))):
            found.update(more)
    return {pair: took for pair, took in found.items() if took <= max_minutes}, day


def reachable(origin, when=None, max_minutes=180, arrive_by=False, max_transfers=2,
              walk_minutes=30, name_filter=None, include_airports=True, limit=40, airports=None):
    """Long-distance hubs (and airports) reachable from origin, or that reach it (arrive_by)."""
    param, label = resolve(origin)
    data = _get("v6/one-to-all", {
        "one": param, "time": to_utc(when, label.get("tz")), "arriveBy": bool(arrive_by),
        "maxTravelTime": int(max_minutes), "maxTransfers": max_transfers,
        "maxPreTransitTime": int(walk_minutes * 60), "maxPostTransitTime": int(walk_minutes * 60),
    }, heavy=True)
    places = data.get("all", [])
    pattern = re.compile(name_filter, re.I) if name_filter else None
    hubs = {}
    for row in places:
        place = row.get("place", {})
        name = place.get("name") or ""
        modes = set(place.get("modes") or [])
        if pattern:
            if not pattern.search(name):
                continue
        elif not modes & LONG_DISTANCE:
            continue
        key = re.sub(r"[^a-z0-9]", "", name.lower())[:40]
        stamp = place.get("departure" if arrive_by else "arrival")
        entry = {"name": name, "minutes": row.get("duration"), "transfers": row.get("k"),
                 "time": _local(stamp, place.get("tz")), "lat": round(place["lat"], 4),
                 "lon": round(place["lon"], 4), "modes": sorted(modes & LONG_DISTANCE) or sorted(modes)}
        if key not in hubs or (entry["minutes"] or 0) < (hubs[key]["minutes"] or 0):
            hubs[key] = entry
    # One station often appears under several stop names (rail, coach bays, operators).
    rail = {"HIGHSPEED_RAIL", "LONG_DISTANCE", "NIGHT_RAIL"}

    def rank(hub):  # prefer a rail stop's name, then the shortest
        return (not rail & set(hub["modes"]), len(hub["name"]))

    clusters = []
    for hub in sorted(hubs.values(), key=lambda h: (h["minutes"] or 0, h["name"])):
        home = next((c for c in clusters
                     if _haversine(c["lat"], c["lon"], hub["lat"], hub["lon"]) <= 0.5), None)
        if home is None:
            clusters.append(dict(hub, best=rank(hub)))
            continue
        home["modes"] = sorted(set(home["modes"]) | set(hub["modes"]))
        if rank(hub) < home["best"]:
            home.update(name=hub["name"], best=rank(hub))
    result = [{k: v for k, v in c.items() if k != "best"} for c in clusters]
    airport_rows = []
    if include_airports and airports:
        # An airport is reachable when any stop (bus stops included) lies within 2 km of it.
        lat0, lon0 = (label.get("lat"), label.get("lon"))
        grid = {}
        for row in places:
            place = row.get("place", {})
            grid.setdefault((round(place["lat"], 1), round(place["lon"], 1)), []).append(row)
        for airport in airports:
            if lat0 is not None and _haversine(lat0, lon0, airport["lat"], airport["lon"]) > max_minutes * 2.2:
                continue
            best = None
            cells = [(round(airport["lat"], 1) + dy / 10, round(airport["lon"], 1) + dx / 10)
                     for dy in (-1, 0, 1) for dx in (-1, 0, 1)]
            for cell in cells:
                for row in grid.get((round(cell[0], 1), round(cell[1], 1)), []):
                    place = row["place"]
                    km = _haversine(airport["lat"], airport["lon"], place["lat"], place["lon"])
                    if km <= 2.0 and (best is None or row["duration"] < best[0]["duration"]):
                        best = (row, km)
            if best:
                row, km = best
                stamp = row["place"].get("departure" if arrive_by else "arrival")
                airport_rows.append({"iata": airport["iata"], "airport": airport["name"],
                                     "minutes": row["duration"], "transfers": row.get("k"),
                                     "via_stop": row["place"].get("name"), "stop_km": round(km, 1),
                                     "time": _local(stamp, row["place"].get("tz"))})
        airport_rows.sort(key=lambda a: a["minutes"])
    label = {k: v for k, v in label.items() if k in ("name", "id", "lat", "lon", "tz") and v}
    return {"origin": label, "direction": "arrive_by" if arrive_by else "depart_at",
            "max_minutes": max_minutes, "max_transfers": max_transfers,
            "hub_count": len(result), "hubs": result[:limit], "airports": airport_rows[:limit],
            "source": ATTRIBUTION,
            "note": ("minutes = earliest door time to that stop; use plan_journey for concrete "
                     "connections. Hubs = stops served by long-distance, night, coach or air.")}
