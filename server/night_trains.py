"""Discover European night trains in ONTD. No fares or live availability."""
import argparse
import json
import math
import os
import re
import sys
import unicodedata
import tempfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date as Date, datetime, timedelta, timezone
from pathlib import Path
from urllib.request import urlopen


SOURCE = "https://back-on-track-eu.github.io/night-train-data/data/latest/"
CACHE = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".cache")) / "travel-local-systems" / "cache" / "ontd.json"
ATTRIBUTION = ("Night train data © Back-on-Track Europe, https://back-on-track.eu/ "
               "Open Night Train Database (ODbL 1.0, individual contents DbCL 1.0)")
WEEK = "monday tuesday wednesday thursday friday saturday sunday".split()
ALIASES = {"cologne": "koln", "koeln": "koln", "vienna": "wien", "munich": "munchen",
           "milan": "milano", "brussels": "bruxelles", "zurich": "zurich",
           "科隆": "koln", "米兰": "milano", "阿纳姆": "arnhem", "苏黎世": "zurich",
           "埃因霍温": "eindhoven", "杜塞尔多夫": "dusseldorf", "阿姆斯特丹": "amsterdam"}


def _download(table):
    with urlopen(SOURCE + table + ".json", timeout=30) as response:
        rows = json.load(response)
    if not isinstance(rows, dict) or (not rows and table != "calendar_dates"):
        raise ValueError(f"Unexpected ONTD table: {table}")
    return rows


def load_data(refresh=False):
    """Fetch once per planning run and reuse across routing hypotheses."""
    names = ["stops", "trips", "trip_stop", "calendar", "calendar_dates", "routes"]
    now = datetime.now(timezone.utc)
    if not refresh and CACHE.exists():
        try:
            data = json.loads(CACHE.read_text(encoding="utf-8"))
            age = now - datetime.fromisoformat(data["retrieved_at"])
            if timedelta() <= age < timedelta(hours=12) and all(isinstance(data.get(k), dict) for k in names):
                return data
        except (OSError, KeyError, ValueError, TypeError):
            pass
    with ThreadPoolExecutor(max_workers=4) as pool:
        data = dict(zip(names, pool.map(_download, names)))
    data["retrieved_at"] = now.isoformat(timespec="seconds")
    # Keep only stations served by these trains in the snapshot.
    ids = {row["stop_id"] for row in data["trip_stop"].values()}
    data["stops"] = {key: value for key, value in data["stops"].items() if key in ids}
    try:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=CACHE.parent, delete=False, encoding="utf-8") as temp:
            json.dump(data, temp, ensure_ascii=False)
        os.replace(temp.name, CACHE)
    except OSError:
        pass  # A read-only filesystem still permits in-memory search.
    return data


def _clean(text):
    text = unicodedata.normalize("NFKD", text.casefold())
    return "".join(char for char in text if not unicodedata.combining(char)).strip()


def _location(value):
    if value is None:
        return None
    if isinstance(value, str):
        if not value.strip():
            raise ValueError("Empty station name")
        if not re.match(r"^\s*[+-]?[0-9.]+\s*,", value):
            name = _clean(value)
            return ALIASES.get(name, name)
        value = value.split(",")
    lat, lon = map(float, value)
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("Invalid latitude or longitude")
    return lat, lon


def _distance(location, station):
    if location is None:
        return 0
    if isinstance(location, str):
        fields = ("stop_id", "stop_name", "stop_cityname", "stop_name_romanized",
                  "stop_cityname_romanized", "stop_name_alt", "stop_cityname_alt")
        return 0 if any(location in _clean(str(station.get(k, ""))) for k in fields) else math.inf
    try:
        lat, lon = math.radians(float(station["stop_lat"])), math.radians(float(station["stop_lon"]))
    except (ValueError, KeyError, TypeError):
        return math.inf
    a, b = map(math.radians, location)
    h = math.sin((lat - a) / 2) ** 2 + math.cos(a) * math.cos(lat) * math.sin((lon - b) / 2) ** 2
    return 12742 * math.asin(math.sqrt(min(1, h)))


def _clock(raw):
    # ONTD stores local wall clocks as spreadsheet times anchored to 1899.
    match = re.search(r"(?:T|^)([01]?\d|2[0-3])[:.]([0-5]\d)", str(raw))
    return f"{int(match[1]):02}:{match[2]}" if match else None


def _timeline(stops):
    day, previous = 0, None
    for stop in sorted(stops, key=lambda s: int(s["stop_sequence"])):
        times = {}
        for field in ("arrival_time", "departure_time"):
            clock = _clock(stop.get(field))
            if clock and previous and clock < previous:
                # Do not silently add an entire day for a one-hour time zone change.
                if int(previous[:2]) - int(clock[:2]) >= 6:
                    day += 1
            if clock:
                previous = clock
                times[field] = (clock, day)
        yield stop, times


def _day(raw):
    value = str(raw or "")[:10]
    if re.fullmatch(r"\d{8}", value):
        return f"{value[:4]}-{value[4:6]}-{value[6:]}"
    return value if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) else ""


def _service(data, trip, first_day):
    if first_day is None:
        return "unknown"
    key = trip.get("service_id")
    calendar = data["calendar"].get(key, {})
    stamp = first_day.isoformat()
    for exception in data["calendar_dates"].values():
        if exception.get("train_id") and exception["train_id"] != trip["trip_id"]:
            continue
        if exception.get("service_id") and exception["service_id"] != key:
            continue
        start = _day(exception.get("date") or exception.get("date_from"))
        end = _day(exception.get("date_until")) or start
        if start and start <= stamp <= end:
            return {"1": "possible", "2": "excluded"}.get(str(exception["exception_type"]), "unknown")
    start = _day(calendar.get("start_date"))
    end = _day(calendar.get("end_date"))
    if not start or not end or stamp[:4] > end[:4] or stamp[:4] < start[:4]:
        return "unknown"
    changes = re.findall(r"\d{4}-\d\d-\d\d", str(trip.get("irregularities")))
    if any(change <= stamp for change in changes) or "times per week" in str(key):
        return "unknown"
    # The annual timetable can be stale during the December changeover.
    if stamp > end and end[5:7] == "12":
        return "unknown"
    if not start <= stamp <= end:
        return "excluded"
    flags = [str(calendar.get(d)) for d in WEEK]
    if "1" not in flags:
        return "unknown"
    return {"1": "possible", "0": "excluded"}.get(flags[first_day.weekday()], "unknown")


def _stamp(clock, day):
    return f"{day.isoformat()}T{clock}:00" if day else clock


def search(origin=None, destination=None, date=None, radius_km=50, *, data=None):
    """Find ordered station pairs. Date means boarding day at the chosen origin."""
    origin, destination = _location(origin), _location(destination)
    if origin is None and destination is None:
        raise ValueError("Specify origin or destination")
    if not math.isfinite(radius_km) or radius_km < 0:
        raise ValueError("Invalid radius")
    boarding = Date.fromisoformat(date) if date else None
    if data is None:
        data = load_data()
    grouped = defaultdict(list)
    for stop in data["trip_stop"].values():
        if stop.get("stop_id") and str(stop.get("stop_sequence")).isdigit():
            grouped[stop["trip_id"]].append(stop)
    results = []
    for key, stops in grouped.items():
        trip = data["trips"].get(key, {})
        route = data["routes"].get(str(trip.get("route_id")), {})
        if trip.get("is_active") != "Y" or route.get("is_active") == "N":
            continue
        timeline = list(_timeline(stops))
        stations = [data["stops"].get(s["stop_id"], {"stop_id": s["stop_id"]}) for s, _ in timeline]
        for index, (entry, times) in enumerate(timeline[:-1]):
            if str(entry.get("no_entry")) == "1" or not times:
                continue
            start = stations[index]
            access = _distance(origin, start)
            if access > radius_km:
                continue
            depart, offset = times.get("departure_time") or times["arrival_time"]
            first_day = boarding - timedelta(days=offset) if boarding else None
            service = _service(data, trip, first_day)
            if service == "excluded":
                continue
            for j in range(index + 1, len(timeline)):
                exit_stop, arrivals = timeline[j]
                if str(exit_stop.get("no_exit")) == "1" or not arrivals:
                    continue
                end = stations[j]
                egress = _distance(destination, end)
                if egress > radius_km:
                    continue
                arrive, arrival_offset = arrivals.get("arrival_time") or arrivals["departure_time"]
                arrival_day = first_day + timedelta(days=arrival_offset) if first_day else None
                flags = []
                if "departure_time" not in times:
                    flags.append("departure approximated by arrival")
                if "arrival_time" not in arrivals:
                    flags.append("arrival approximated by departure")
                if service == "unknown" and boarding:
                    flags.append("check operator calendar before using these indicative times")
                results.append({
                    "origin": entry["stop_id"], "destination": exit_stop["stop_id"],
                    "origin_lat": start.get("stop_lat"), "origin_lon": start.get("stop_lon"),
                    "destination_lat": end.get("stop_lat"), "destination_lon": end.get("stop_lon"),
                    "access_km": round(access, 1) if isinstance(origin, tuple) else None,
                    "egress_km": round(egress, 1) if isinstance(destination, tuple) else None,
                    "depart": _stamp(depart, boarding), "arrive": _stamp(arrive, arrival_day),
                    "arrival_day_offset": arrival_offset - offset, "train": key,
                    "operator": trip["agency_id"], "classes": trip.get("classes"),
                    "service": service, "calendar": trip.get("service_id"), "fare": None,
                    "notes": trip.get("irregularities", ""), "warnings": flags,
                    "operator_url": route.get("source") or None,
                })
    return sorted(results, key=lambda r: (r["service"] != "possible",
                  (r["access_km"] or 0) + (r["egress_km"] or 0), r["depart"], r["arrive"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", help="Station name or latitude,longitude")
    parser.add_argument("--destination", help="Station name or latitude,longitude")
    parser.add_argument("--date", help="Local boarding date YYYY-MM-DD")
    parser.add_argument("--radius-km", type=float, default=50)
    parser.add_argument("--refresh", action="store_true", help="Bypass the 12-hour cache")
    args = parser.parse_args()
    if not args.origin and not args.destination:
        parser.error("Provide --origin or --destination")
    try:
        data = load_data(refresh=vars(args).pop("refresh"))
        rows = search(**vars(args), data=data)
    except (ValueError, OSError, KeyError, TypeError) as error:
        sys.exit(f"Night train search failed: {error}")
    print(json.dumps({"attribution": ATTRIBUTION, "source": SOURCE,
                      "retrieved_at": data["retrieved_at"], "results": rows}, ensure_ascii=False))


if __name__ == "__main__":
    main()
