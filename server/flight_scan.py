"""Scan one-way Kiwi offers by airport and local date, then reprice locally."""
import argparse
import json
import math
import re
import sys
from datetime import date, datetime, timedelta, timezone
from itertools import product
from pathlib import Path
from urllib.parse import quote

import polite
from fare_compare import compare
from kiwi_client import search_flights

FRESH = 1800        # seconds a fare quote may be reused


def locations(values, airports=False):
    if not isinstance(values, list) or not values:
        raise ValueError("Provide non-empty origins and destinations arrays")
    result = []
    for value in values:
        if not isinstance(value, str) or not value.strip() or len(value) > 100:
            raise ValueError("Invalid origin or destination")
        name = value.strip()
        if airports:
            name = name.upper()
            if not re.fullmatch("[A-Z]{3}", name):
                raise ValueError("Use exact three-letter origin airport codes")
        if name not in result:
            result.append(name)
    return result


def search_grid(query):
    origins = locations(query["origins"], airports=True)
    destinations = locations(query["destinations"])
    start = date.fromisoformat(query["start"])
    end = date.fromisoformat(query.get("end", query["start"]))
    days = (end - start).days + 1
    if days < 1:
        raise ValueError("end must be on or after start")
    hand = query.get("cabin_bags", 0)
    hold = query.get("checked_bags", 0)
    stops = query.get("max_stops", 0)
    currency = query.get("currency", "EUR")
    if not isinstance(currency, str) or not re.fullmatch("[A-Z]{3}", currency):
        raise ValueError("currency must be a three-letter code such as EUR or CNY")
    for name, value, limit in (("cabin_bags", hand, 1), ("checked_bags", hold, 2),
                               ("max_stops", stops, 2)):
        if type(value) is not int or not 0 <= value <= limit:
            raise ValueError(f"{name} must be an integer from 0 to {limit}")
    nights = query.get("nights")
    if nights is not None and not (isinstance(nights, (list, tuple)) and len(nights) == 2
                                   and all(type(n) is int for n in nights)
                                   and 0 < nights[0] <= nights[1] <= 90):
        raise ValueError("nights must be [min, max] nights at the destination, 1 to 90")
    pairs = [(a, b) for a, b in product(origins, destinations) if a != b.upper()]
    if not pairs or len(pairs) * days > 60:
        raise ValueError("Use 1–60 airport / destination / day cells per scan")
    for (origin, destination), offset in product(pairs, range(days)):
        day = start + timedelta(days=offset)
        cell = {
            "flyFrom": origin, "flyTo": destination,
            "departureDate": day.strftime("%d/%m/%Y"), "currency": currency,
            "adults": 1, "adults_hand_bags": [hand], "adults_hold_bags": [hold],
            "max_sector_stopovers": stops, "allow_self_transfer": False,
            "allow_overnight_stopovers": False, "allow_diff_airport_connection": False,
        }
        if nights:
            cell.update(nights_in_dst_from=nights[0], nights_in_dst_to=nights[1], sort="price")
        yield cell


def normalize(offer, params):
    outbound = offer["outbound"]
    route = outbound["route"]
    back = offer.get("inbound") if "nights_in_dst_from" in params else None
    if offer["tripType"] != ("return" if back else "oneway") or not isinstance(route, list) or len(route) < 2:
        raise ValueError("Unexpected Kiwi itinerary")
    if not all(isinstance(code, str) and re.fullmatch("[A-Z]{3}", code) for code in route):
        raise ValueError("Invalid airport in offer")
    if route[0] != params["flyFrom"] or len(route) - 2 > params["max_sector_stopovers"]:
        raise ValueError("Airport or stop count outside requested scope")
    departure = datetime.fromisoformat(outbound["departureTime"])
    arrival = datetime.fromisoformat(outbound["arrivalTime"])
    if departure.strftime("%d/%m/%Y") != params["departureDate"]:
        raise ValueError("Departure outside requested local date")
    amount = float(offer["price"])
    if not math.isfinite(amount) or amount < 0 or params["currency"] not in offer["priceFormatted"]:
        raise ValueError(f"Invalid or non-{params['currency']} fare")
    bags = offer["baggage"]
    if (bags["cabinBag"] < params["adults_hand_bags"][0]
            or bags["checkedBag"] < params["adults_hold_bags"][0]):
        raise ValueError("Baggage allowance below requested amount")
    row = {
        "origin": route[0], "destination": route[-1], "route": route,
        "depart": departure.isoformat(), "arrive": arrival.isoformat(), "fare": amount,
        "numbers": [leg["flightNumber"] for leg in outbound["segments"]],
        "baggage": bags, "booking_url": offer.get("bookingUrl"),
    }
    if "nights_in_dst_from" in params:
        if not back or back["route"][-1] != params["flyFrom"] \
                or len(back["route"]) - 2 > params["max_sector_stopovers"]:
            raise ValueError("Return flight outside requested scope")
        row["back"] = {"route": back["route"], "depart": back["departureTime"],
                       "arrive": back["arrivalTime"],
                       "numbers": [leg["flightNumber"] for leg in back["segments"]]}
    return row


def scan(params, session=None, refresh=False):
    """One grid cell, from the disk cache when it was asked within FRESH seconds."""
    return polite.remember("fares", params, 0 if refresh else FRESH, lambda: _scan(params, session),
                           keep=lambda cell: cell["offers"] or not cell["errors"])[0]


def _scan(params, session):
    cell = {"query": params, "offers": [], "errors": []}
    try:
        offers = search_flights(params, session)
    except RuntimeError as error:
        cell["errors"].append(str(error))
    else:
        for offer in offers:
            try:
                cell["offers"].append(normalize(offer, params))
            except (KeyError, ValueError, TypeError, IndexError) as error:
                cell["errors"].append(f"Skipped invalid offer: {error}")
    cell["checked_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return cell


def summarize(query, cells):
    matrix = []
    groups = {}
    for cell in cells:
        params = cell["query"]
        place = params["flyTo"]
        flights = cell["offers"]
        cheapest = min((item["fare"] for item in flights), default=None)
        status = "ok" if flights else "empty"
        if cell["errors"]:
            status = "partial" if flights else "error"
        matrix.append({"from": params["flyFrom"], "to": place,
                       "day": params["departureDate"], "status": status,
                       "count": len(flights), "min_fare": cheapest,
                       "checked_utc": cell["checked_utc"], "errors": cell["errors"]})
        group = groups.setdefault(place, [])
        for flight in flights:
            group.append({**flight, "checked_utc": cell["checked_utc"]})
    result = {"currency": query.get("currency", "EUR"), "matrix": matrix, "destinations": {}}
    scenarios = query.get("scenarios")
    for place, flights in groups.items():
        if scenarios:
            rows = compare(flights, scenarios, query.get("baseline"))
        else:
            rows = sorted(flights, key=lambda flight: flight["fare"])
        result["destinations"][place] = rows
    return result


def _hop(route, depart, arrive, numbers):
    day = arrive[5:10] + " " if arrive[:10] != depart[:10] else ""
    via = f" via {','.join(route[1:-1])}" if len(route) > 2 else ""
    return (f"{depart[5:10]} {depart[11:16]} {route[0]} → {day}{arrive[11:16]} {route[-1]}{via}"
            f" · {'+'.join(numbers)}")


def google_link(params, row, currency):
    """Same trip on Google Flights: Kiwi often misses the airline's own return fare."""
    trip = f"flights from {row['origin']} to {row['destination']} on {row['depart'][:10]}"
    if "back" in row:
        trip += f" through {row['back']['depart'][:10]}"
    else:
        trip = "one way " + trip
    if params["max_stops"] == 0:
        trip += " nonstop"
    return f"https://www.google.com/travel/flights?q={quote(trip)}&curr={currency}&hl=en"


def brief(query, result):
    """Every offer of the result, written shorter: one line per flight instead of ten fields."""
    matrix = []
    for cell in result["matrix"]:
        day = "-".join(reversed(cell["day"].split("/")))
        row = {"from": cell["from"], "to": cell["to"], "day": day, "min_fare": cell["min_fare"],
               "count": cell["count"]}
        if cell["status"] != "ok":
            row["status"] = cell["status"]
        if cell["errors"]:
            row["errors"] = {text: cell["errors"].count(text) for text in dict.fromkeys(cell["errors"])}
        matrix.append(row)
    places = {}
    for place, rows in result["destinations"].items():
        offers = []
        for row in rows:
            bags = row["baggage"]
            offer = {"fare": row["fare"],
                     "out": _hop(row["route"], row["depart"], row["arrive"], row["numbers"])}
            if "back" in row:
                offer["back"] = _hop(**row["back"])
            offer["bags"] = f"{bags['cabinBag']} cabin, {bags['checkedBag']} checked"
            offer.update({k: row[k] for k in ("scenario", "total", "break_even_fare", "reason")
                          if row.get(k) not in (None, "")})
            if row.get("overnight_required"):
                offer["overnight_required"] = True
            if row.get("status", "ok") != "ok":
                offer["status"] = row["status"]
            offer["book"] = row["booking_url"]
            offers.append(offer)
        places[place] = {"offers": offers}
        if rows:
            best = min(rows, key=lambda r: r["fare"])
            places[place]["check_cheapest"] = google_link(
                {"max_stops": query.get("max_stops", 0)}, best, result["currency"])
    checked = [cell["checked_utc"] for cell in result["matrix"]]
    return {"currency": result["currency"], "checked_utc": min(checked, default=None),
            "matrix": matrix, "destinations": places}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", nargs="?", help="JSON file, otherwise stdin")
    files = parser.add_mutually_exclusive_group()
    files.add_argument("--save", type=Path, help="Save a new snapshot without overwriting")
    files.add_argument("--replay", type=Path, help="Reprice saved quotes without network access")
    args = parser.parse_args()
    if args.request:
        raw = Path(args.request).read_text(encoding="utf-8-sig")
    else:
        raw = sys.stdin.read()
    query = json.loads(raw)
    if not isinstance(query, dict):
        raise ValueError("Expected a JSON object")
    allowed = {"origins", "destinations", "start", "end", "cabin_bags", "checked_bags",
               "max_stops", "scenarios", "baseline", "currency", "nights"}
    unknown = set(query) - allowed
    if unknown:
        raise ValueError(f"Unknown settings: {sorted(unknown)}")
    grid = list(search_grid(query))
    if "baseline" in query and not query.get("scenarios"):
        raise ValueError("A full-trip baseline needs at least one cost scenario")
    if "scenarios" in query:
        compare([], query["scenarios"], query.get("baseline"))
    if args.replay:
        cells = json.loads(args.replay.read_text(encoding="utf-8"))
        if [cell["query"] for cell in cells] != grid:
            raise ValueError("Snapshot has different dates, airports, stops or bags")
    else:
        if args.save and args.save.exists():
            raise FileExistsError(args.save)
        cells = [scan(params) for params in grid]
    result = summarize(query, cells)
    if args.save:
        with args.save.open("x", encoding="utf-8") as output:
            json.dump(cells, output, ensure_ascii=False)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    return 1 if any(cell["errors"] for cell in cells) else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, KeyError, TypeError, OSError) as exc:
        sys.exit(f"flight_scan: {exc}")
