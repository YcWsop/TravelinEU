"""travel-local-systems MCP server: shared travel data and cost tools for Claude, Codex and others.

Run: <venv python> -X utf8 server.py   (stdio transport)
"""
import hashlib
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Literal

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcp.server.mcpserver import MCPServer  # noqa: E402

import fare_compare  # noqa: E402
import flight_scan  # noqa: E402
import gateways  # noqa: E402
import night_trains as ontd  # noqa: E402
import osm  # noqa: E402
import route_options  # noqa: E402
import stay_scan  # noqa: E402
import transitous  # noqa: E402

SNAPSHOTS = transitous.CACHE / "flight-snapshots"
gateways.CACHE = transitous.CACHE / "scheduled-airports-v2.json"
ontd.CACHE = transitous.CACHE / "ontd.json"

mcp = MCPServer(
    name="travel",
    version=transitous.VERSION,
    instructions=(
        "Door-to-door travel search for budget, car-free trips. Typical order: find_place → "
        "reachable_hubs (both ends; discovers 'position via X' options) → plan_journey / night_trains "
        "→ nearby_airports + scan_flights → scan_stays for forced overnights → combine_options to rank; "
        "local_places for what is open on the ground. "
        "Ground results are timetables without fares; Kiwi and trivago return search quotes, not final "
        "prices. Keep missing prices as gaps, never as zero."),
)


def _coords(place):
    """'lat,lon' or text → (lat, lon, label)."""
    match = transitous._COORDS.match(place or "")
    if match:
        return float(match[1]), float(match[2]), place
    rows = transitous.geocode(place, limit=1)
    if not rows:
        raise ValueError(f"No place found for {place!r}")
    return rows[0]["lat"], rows[0]["lon"], rows[0]["name"]


@mcp.tool()
def find_place(text: str, kind: Literal["STOP", "ADDRESS", "PLACE"] | None = None,
               near: str | None = None, limit: int = 6) -> dict:
    """Geocode stations, stops, addresses or POIs anywhere Transitous covers (Europe and beyond).

    Returns ids and coordinates. Pass an id or 'lat,lon' to the other tools when a name is
    ambiguous (same-name stations, airport vs. city station). near='lat,lon' biases results.
    Use local-language names (Köln Hbf, Milano Centrale) for best matches.
    """
    bias = None
    if near:
        lat, lon, _ = _coords(near)
        bias = (lat, lon)
    return {"results": transitous.geocode(text, kind=kind, near=bias, limit=max(1, min(limit, 15))),
            "source": transitous.ATTRIBUTION}


@mcp.tool()
def plan_journey(origin: str, destination: str, when: str = "now", arrive_by: bool = False,
                 via: list[str] | None = None, via_stay_minutes: int | None = None,
                 max_transfers: int | None = None, results: int = 5, window_hours: float = 4,
                 walk_minutes: int = 30, modes: list[str] | None = None,
                 max_hours: float | None = None, page: str | None = None,
                 detail: bool = False) -> dict:
    """Public-transport journeys between two places: trains incl. night trains, coaches (FlixBus),
    regional buses, ferries, with walking transfers. Multi-country, real timetables, no fares.

    origin/destination: stop id from find_place, 'lat,lon', or a name (auto-geocoded; check the
    resolved name in the reply). when: ISO time; naive times are local to the origin (or to the
    destination when arrive_by=true). arrive_by=true searches backwards from a deadline (catching a
    flight, last train home). via: up to 2 stops to force a positioning hub, optional
    via_stay_minutes. window_hours widens the departure window. walk_minutes caps the walk at each
    end (default 30 ≈ 2 km). modes filters transit modes, e.g. ["RAIL","COACH"], ["NIGHT_RAIL"].
    page: next_page/previous_page cursor from an earlier reply. Legs come as one line each
    (local times, date shown when it changes); detail=true returns full JSON legs with stop ids.
    """
    return transitous.plan(origin, destination, when, arrive_by, max_transfers, results,
                           window_hours, via, via_stay_minutes, modes, walk_minutes, max_hours,
                           page, detail)


@mcp.tool()
def reachable_hubs(origin: str, when: str = "now", max_minutes: int = 180, arrive_by: bool = False,
                   max_transfers: int = 2, name_filter: str | None = None,
                   include_airports: bool = True, limit: int = 40) -> dict:
    """Discover every long-distance hub and airport reachable from origin within max_minutes
    (or, with arrive_by=true, every hub from which origin is reachable by `when`).

    This is the tool for 'where could I position first?' questions: which airports, night-train
    stops or coach hubs are in range from home before an early flight, or which hubs can still
    get me home tonight. Run it from both ends of a trip and intersect with flights/night trains.
    name_filter is a regex on stop names (e.g. 'Airport|Flughafen|Luchthaven') and then also
    keeps local stops. One heavy request; avoid looping it over many times.
    """
    airports = gateways.load_airports()["rows"] if include_airports else None
    return transitous.reachable(origin, when, max_minutes, arrive_by, max_transfers, 30,
                                name_filter, include_airports, max(1, min(limit, 150)), airports)


@mcp.tool()
def nearby_airports(place: str, radius_km: float = 120, limit: int = 12) -> dict:
    """Scheduled-service airports (IATA) within a straight-line radius of a place or 'lat,lon'.

    Source: OurAirports (public domain), cached 7 days. Use the IATA codes with scan_flights and
    check real access times with plan_journey or reachable_hubs.
    """
    lat, lon, label = _coords(place)
    rows = gateways.load_airports()["rows"]
    found = gateways.nearby((lat, lon), rows, radius_km)
    return {"place": label, "lat": lat, "lon": lon, "count": len(found),
            "airports": found[:max(1, min(limit, 60))], "source": "OurAirports (public domain)"}


@mcp.tool()
def night_trains(origin: str | None = None, destination: str | None = None,
                 date: str | None = None, radius_km: float = 50, limit: int = 20) -> dict:
    """European night trains from the Open Night Train Database (Back-on-Track, ODbL).

    origin/destination: station or city name (local spelling) or 'lat,lon'; either may be
    omitted to list everything from/to one side. date = boarding date (YYYY-MM-DD) at origin.
    Returns ordered boarding/alighting pairs including intermediate stops, coach classes and
    the operator link. The database lags new lines and stops (e.g. it missed European Sleeper's
    Eindhoven/Breda–Milano stops), so when origin, destination and date are all given the
    tool also asks Transitous for same-day timetables between them that use a night train
    ('timetable_check', feeder trains included).
    Fares are not included.
    """
    data = ontd.load_data()
    found = ontd.search(origin=origin, destination=destination, date=date,
                        radius_km=radius_km, data=data)
    reply = {"count": len(found), "results": found[:max(1, min(limit, 100))],
             "retrieved_at": data.get("retrieved_at"), "attribution": ontd.ATTRIBUTION}
    if origin and destination and date:
        try:
            check = transitous.plan(origin, destination, f"{date}T12:00", results=8,
                                    window_hours=14, max_hours=24, walk_minutes=20,
                                    require_mode="NIGHT_RAIL")
            reply["timetable_check"] = {k: check[k] for k in ("origin", "destination", "itineraries")}
            reply["timetable_check"]["source"] = transitous.ATTRIBUTION
        except (RuntimeError, ValueError) as exc:
            reply["timetable_check"] = {"error": str(exc)}
    return reply


@mcp.tool()
def scan_flights(origins: list[str], destinations: list[str], start: str, end: str | None = None,
                 cabin_bags: int = 0, checked_bags: int = 0, max_stops: int = 0,
                 scenarios: list[dict] | None = None, baseline: float | None = None,
                 replay: str | None = None) -> dict:
    """One-way, one-adult flight quotes from Kiwi's official MCP over an airport × destination ×
    day grid (≤60 cells), plus optional full-trip cost scenarios and break-even fares.

    origins: IATA codes. destinations: cities or IATA codes. start/end: local dates (YYYY-MM-DD).
    Default direct flights with only a personal item; self-transfer and airport changes are off.
    scenarios: [{"name", "access": {IATA: EUR}, "egress": {IATA: EUR}, "extra": {IATA: EUR},
    "earliest": {IATA: "HH:MM"}, "latest": {IATA: "HH:MM"}, "overnight": {IATA: EUR}}].
    Missing access/egress makes a row 'incomplete', never free. 'earliest' is the first departure
    reachable from home that day; 'overnight' is the cost of going the evening before.
    baseline: a verified door-to-door alternative (e.g. night train) to compute break-even fares.
    Every live scan is saved; pass replay=<snapshot> to re-price offline with new scenarios.
    Matrix status 'empty' means Kiwi answered with no flights; 'error' means the cell is unknown.
    """
    query = {"origins": origins, "destinations": destinations, "start": start,
             "cabin_bags": cabin_bags, "checked_bags": checked_bags, "max_stops": max_stops}
    if end:
        query["end"] = end
    if scenarios:
        query["scenarios"] = scenarios
        fare_compare.compare([], scenarios, baseline)
    if baseline is not None:
        if not scenarios:
            raise ValueError("A baseline needs at least one cost scenario")
        query["baseline"] = baseline
    grid = list(flight_scan.search_grid(query))
    if replay:
        path = SNAPSHOTS / Path(replay).name
        cells = json.loads(path.read_text(encoding="utf-8"))
        if [cell["query"] for cell in cells] != grid:
            raise ValueError("Snapshot covers different airports, dates, stops or bags")
        snapshot = path.name
    else:
        with ThreadPoolExecutor(max_workers=4) as pool:
            cells = list(pool.map(flight_scan.scan, grid))
        digest = hashlib.sha1(json.dumps(grid, sort_keys=True).encode()).hexdigest()[:8]
        snapshot = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{digest}.json"
        try:
            SNAPSHOTS.mkdir(parents=True, exist_ok=True)
            (SNAPSHOTS / snapshot).write_text(json.dumps(cells, ensure_ascii=False), encoding="utf-8")
        except OSError:
            snapshot = None
    result = flight_scan.summarize(query, cells)
    result.update(snapshot=snapshot, source="Kiwi.com MCP search quotes (re-check on the booking page)")
    return result


@mcp.tool()
def scan_stays(stays: list[list[str]], place: str, radius_km: float = 5, limit: int = 5) -> dict:
    """Hotel/hostel quotes from trivago's official MCP for one or more [check_in, check_out]
    date pairs (local dates), 1 adult, 1 room, EUR, NL market.

    place: 'lat,lon' (preferred: station, airport or district coordinates) or a text query
    (results flagged verify_location). Offers within radius_km, cheapest first, total_eur for
    the whole stay. Hostel dorm beds are poorly covered: check hostel sites separately. Quotes
    are not final; verify taxes, room type, cancellation and latest check-in.
    """
    pairs = [tuple(pair) for pair in stays]
    match = transitous._COORDS.match(place or "")
    where = ({"coords": (float(match[1]), float(match[2]))} if match else {"query": place})
    result = stay_scan.scan_stays(pairs, limit=max(1, limit) * 6, radius_km=radius_km, **where)
    for search in result["searches"]:
        hotels = {}
        for offer in search.get("offers", []):  # cheapest first; fold other sellers in
            hotel = hotels.get(offer["name"])
            if hotel is None:
                hotels[offer["name"]] = dict(offer, other_quotes=[])
            else:
                hotel["other_quotes"].append(f"{offer['advertiser']} €{offer['total_eur']:g}")
        search["offers"] = list(hotels.values())[:limit]
    return result


@mcp.tool()
def local_places(place: str, categories: list[str], radius_m: int = 1000, at: str | None = None,
                 open_only: bool = False, limit: int = 8, min_m: int = 0) -> dict:
    """Everyday places near a point from OpenStreetMap, with opening hours evaluated for `at`
    (local time at the place; default now, public holidays included).

    categories: any of market, bookshop, secondhand, library, bakery, cafe, restaurant,
    fast_food, supermarket, toilets, water, viewpoint, museum, gallery, heritage, worship, park,
    laundry. place: name or 'lat,lon' (a district, station or lodging). radius_m ≤ 5000.
    Use it to build an on-the-ground menu (what is open now / on that day near here), to find
    free toilets and drinking water, and to look past tourist rankings. OSM has no ratings:
    judge quality with local-language reviews. Food within 100 m of a sight is flagged
    near_landmark; min_m skips the inner ring (e.g. place=the cathedral, min_m=600,
    radius_m=1500 to eat where locals do). Hours can be stale; check_date shows when a mapper
    last verified them.
    """
    lat, lon, label = _coords(place)
    result = osm.places(lat, lon, categories, radius_m, at, open_only, limit, min_m)
    result["place"] = label
    return result


@mcp.tool()
def combine_options(start: str, ends: list[str], earliest: str, latest: str, legs: list[dict],
                    via: list[str] | None = None, enabled: list[str] | None = None,
                    limit: int = 30) -> dict:
    """Enumerate every feasible chain of explicit, priced legs (trains, flights, buses, stays,
    waits) from start to any of ends inside [earliest, latest], cheapest first.

    Times must be ISO 8601 with UTC offset. Each leg: {"id", "from", "to", "depart", "arrive",
    "cost", "after": {"START" or previous leg id: minimum minutes between them}, optional "if":
    condition}. Legs connect only at identical place names. Model a night somewhere as its own
    priced stay leg (a friend's couch costs 0 but needs "if": "host" and enabled=["host"]).
    Run once per scenario. Unpriced legs belong in a separate gap list, not here.
    """
    request = {"start": start, "ends": ends, "earliest": earliest, "latest": latest,
               "legs": legs, "via": via or [], "enabled": enabled or []}
    request = json.loads(json.dumps(request), parse_float=Decimal)
    found = list(route_options.routes(request))
    return {"count": len(found), "routes": found[:max(1, min(limit, 200))]}


def main():
    mcp.run("stdio")


if __name__ == "__main__":
    main()
