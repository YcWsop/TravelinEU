"""Discover scheduled airports worldwide and candidate European night trains."""
import argparse
import csv
import io
import json
import math
import os
import tempfile
import threading
from datetime import date as Date, datetime, timedelta, timezone
from http.client import HTTPException
from pathlib import Path
from urllib.request import Request

import polite


SOURCE = "https://davidmegginson.github.io/ourairports-data/airports.csv"
CACHE = (Path.home() / ("AppData/Local" if os.name == "nt" else ".cache")
         / "travel-local-systems/cache/scheduled-airports-v2.json")
FAILURES = (OSError, ValueError, KeyError, TypeError, HTTPException, csv.Error)


def load_airports(refresh=False):
    now = datetime.now(timezone.utc)
    if not refresh and CACHE.exists():
        try:
            data = json.loads(CACHE.read_text(encoding="utf-8"))
            age = now - datetime.fromisoformat(data["retrieved_at"])
            if timedelta() <= age < timedelta(days=30) and data["rows"]:
                if age >= timedelta(days=7):
                    threading.Thread(target=load_airports, args=(True,), daemon=True).start()
                return data
        except FAILURES:
            pass

    rows = []
    text = polite.read(Request(SOURCE), 40).decode("utf-8-sig")
    for item in csv.DictReader(io.StringIO(text, newline="")):
        code = item["iata_code"].strip().upper()
        if not item["type"].endswith("_airport") or item["scheduled_service"] != "yes":
            continue
        if len(code) != 3 or not code.isalpha():
            continue
        lat, lon = float(item["latitude_deg"]), float(item["longitude_deg"])
        if -90 <= lat <= 90 and -180 <= lon <= 180:
            rows.append(dict(iata=code, name=item["name"], lat=lat, lon=lon,
                             country=item["iso_country"], municipality=item["municipality"]))
    if not rows:
        raise ValueError("No scheduled airports in OurAirports response")
    data = {"retrieved_at": now.isoformat(timespec="seconds"), "rows": rows}
    tmp = None
    try:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=CACHE.parent, delete=False, encoding="utf-8") as out:
            tmp = Path(out.name)
            json.dump(data, out, ensure_ascii=False)
        os.replace(tmp, CACHE)
    except OSError:
        if tmp:
            tmp.unlink(missing_ok=True)
    return data


def nearby(location, rows, radius_km):
    lat, lon = map(math.radians, location)
    found = []
    for row in rows:
        a, b = math.radians(row["lat"]), math.radians(row["lon"])
        h = math.sin((a - lat) / 2) ** 2 + math.cos(lat) * math.cos(a) * math.sin((b - lon) / 2) ** 2
        km = 12742 * math.asin(math.sqrt(min(1, h)))
        if km <= radius_km:
            found.append(dict(row, km=round(km, 1)))
    return sorted(found, key=lambda a: (a["km"], a["iata"]))


def discover(origin=None, destination=None, date=None, radius_km=120, limit=8, refresh=False):
    locations = {"origin": origin, "destination": destination}
    if origin is None and destination is None:
        raise ValueError("Provide at least one endpoint")
    for point in locations.values():
        if point is not None and not (len(point) == 2 and -90 <= point[0] <= 90 and -180 <= point[1] <= 180):
            raise ValueError("Expected latitude and longitude in degrees")
    if not math.isfinite(radius_km) or radius_km < 0 or limit < 1:
        raise ValueError("Expected nonnegative radius and positive result limit")
    if date:
        Date.fromisoformat(date)

    airports = {"source": SOURCE, "attribution": "OurAirports (public domain)"}
    trains, errors = {}, {}
    try:
        data = load_airports(refresh)
        airports["retrieved_at"] = data["retrieved_at"]
        for side, point in locations.items():
            if point is not None:
                matches = nearby(point, data["rows"], radius_km)
                airports[side] = matches[:limit]
                airports[side + "_count"] = len(matches)
    except FAILURES as exc:
        errors["airports"] = str(exc)
    try:
        import night_trains
        trains.update(source=night_trains.SOURCE, attribution=night_trains.ATTRIBUTION)
        data = night_trains.load_data(refresh=refresh)
        candidates = night_trains.search(origin=origin, destination=destination, date=date,
                                         radius_km=radius_km, data=data)
        trains.update(retrieved_at=data["retrieved_at"], count=len(candidates),
                      results=candidates[:limit])
    except FAILURES + (ImportError, RuntimeError) as exc:
        errors["night_trains"] = str(exc)
    return {"airports": airports, "night_trains": trains, "errors": errors}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for endpoint in ("--origin", "--destination"):
        parser.add_argument(endpoint, nargs=2, type=float, metavar=("LAT", "LON"))
    parser.add_argument("--date", help="Night train boarding date (YYYY-MM-DD)")
    parser.add_argument("--radius-km", type=float, default=120)
    parser.add_argument("--limit", type=int, default=8, help="Results per endpoint and source")
    parser.add_argument("--refresh", action="store_true")
    try:
        result = discover(**vars(parser.parse_args()))
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if len(result["errors"]) == 2:
        raise SystemExit(1)
