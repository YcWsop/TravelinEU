"""Offline checks, no network: .venv/Scripts/python.exe -X utf8 tests/test_offline.py"""
import gzip
import io
import json
import os
import random
import subprocess
import sys
import tempfile
import threading
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request

os.environ["TRAVEL_MCP_CACHE"] = tempfile.mkdtemp(prefix="travel-test-")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))

import flight_scan  # noqa: E402
import kiwi_client  # noqa: E402
import osm  # noqa: E402
import polite  # noqa: E402
import route_options  # noqa: E402
import tour  # noqa: E402
import transitous  # noqa: E402


def raises(kind, call):
    try:
        call()
    except kind as exc:
        return str(exc)
    raise AssertionError(f"expected {kind.__name__}")


def test_mirrors():
    osm.HEDGE, osm.PAUSE, osm.DEADLINE = 0.2, 0.1, 1.5
    good = {"elements": [{"id": 1}]}

    def answers(plan):
        asked = []

        def ask(url, data):
            asked.append(url)
            wait, reply = plan[url.split("/")[2]]
            time.sleep(wait)
            if isinstance(reply, Exception):
                raise reply
            return reply
        osm._ask, osm._best = ask, None
        return asked

    a, b, c = (url.split("/")[2] for url in osm.ENDPOINTS)
    asked = answers({a: (5, good), b: (0, good), c: (0, good)})
    start = time.monotonic()
    assert osm._query("x") == good and len(asked) == 2 and time.monotonic() - start < 1
    asked = answers({a: (0, RuntimeError("Query timed out")), b: (0, good), c: (0, good)})
    start = time.monotonic()
    assert osm._query("x") == good and time.monotonic() - start < 0.15, "a quick failure moves on at once"
    assert osm._query("x") == good and asked[-1].split("/")[2] == b, "the mirror that worked is asked first"
    asked = answers({a: (0, RuntimeError("504")), b: (0, RuntimeError("504")), c: (0, good)})
    assert osm._query("x") == good and asked[-1].split("/")[2] == c and osm._best is None, \
        "the last resort helps out but never becomes the first choice"
    answers({a: (0, good), b: (0, good), c: (0, good)})
    assert osm._query("x") == good
    bad = RuntimeError("504")
    asked = answers({m: (0.3, bad) for m in (a, b, c)})
    osm.DEADLINE = 9
    raises(RuntimeError, lambda: osm._query("x"))
    assert [u.split("/")[2] for u in asked] == [a, b, c] * 2, "every mirror gets two chances"
    osm.DEADLINE = 1.5
    answers({m: (9, good) for m in (a, b, c)})
    start = time.monotonic()
    raises(RuntimeError, lambda: osm._query("x"))
    assert time.monotonic() - start < 2, "gives up at the deadline"


def test_cache_and_gate():
    calls = []

    def fetch():
        calls.append(1)
        return {"n": len(calls)}
    assert polite.remember("t", "k", 60, fetch)[0] == {"n": 1}
    assert polite.remember("t", "k", 60, fetch)[0] == {"n": 1} and len(calls) == 1
    assert polite.remember("t", "k", 0, fetch)[0] == {"n": 2}

    def broken():
        raise RuntimeError("down")
    assert polite.remember("t", "k", 0, broken, stale=60)[0] == {"n": 2}, "old copy beats an error"
    raises(RuntimeError, lambda: polite.remember("t", "k", 0, broken))
    polite.remember("t", "bad", 60, lambda: {"offers": []}, keep=lambda r: r["offers"])
    assert polite.remember("t", "bad", 60, lambda: {"offers": [1]})[0] == {"offers": [1]}, "errors are not kept"

    gate = polite.Gate("test", spacing=0.05, parallel=1, cooldown=60)
    start = time.monotonic()
    for _ in range(4):
        with gate:
            pass
    assert time.monotonic() - start >= 0.14
    gate.refused()
    other = polite.Gate("test", spacing=0, parallel=1, cooldown=60)
    assert "nothing sent" in raises(polite.Busy, other.__enter__), "another client sees the refusal"
    raises(polite.Busy, other.__enter__)    # and the slot was given back


def test_compressed_replies():
    body = json.dumps({"stops": ["Köln Hbf"] * 5000}, ensure_ascii=False).encode()

    class Server(BaseHTTPRequestHandler):
        def do_GET(self):
            packed = gzip.compress(body)
            sent = {"/gzip": packed, "/plain": body, "/cut": packed[:len(packed) // 2]}[self.path]
            asked.append(self.headers["Accept-Encoding"])
            self.send_response(200)
            if self.path != "/plain":
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(sent)))
            self.end_headers()
            self.wfile.write(sent)

        def log_message(self, *_):
            pass
    asked = []
    server = HTTPServer(("127.0.0.1", 0), Server)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    site = f"http://127.0.0.1:{server.server_port}"
    assert polite.read(Request(site + "/gzip"), 5) == body and asked == ["gzip"]
    assert polite.read(Request(site + "/plain"), 5) == body, "a server may ignore the wish"
    assert "cut short" in raises(OSError, lambda: polite.read(Request(site + "/cut"), 5))
    server.shutdown()


def test_short_lived_replies_do_not_evict_the_others():
    polite.remember("mixed", "timetable", 43200, lambda: {"n": 1})
    old, = (polite.CACHE / "mixed").iterdir()
    os.utime(old, (time.time() - 3 * 3600,) * 2)
    polite._pruned.clear()
    polite.remember("mixed", "live delays", 120, lambda: {"n": 2})
    assert polite.remember("mixed", "timetable", 43200, lambda: {"n": 3})[0] == {"n": 1}
    old.write_bytes(old.read_bytes()[:9])
    assert polite.remember("mixed", "timetable", 43200, lambda: {"n": 4})[0] == {"n": 4}, "damaged copy"


def test_coach_search_keeps_city_feeders():
    def ride(*modes):
        stop = {"name": "x", "tz": "Europe/Berlin"}
        return {"duration": 60, "transfers": 0, "legs": [
            {"mode": m, "from": stop, "to": stop, "startTime": "2027-01-08T20:50:00Z",
             "endTime": "2027-01-08T22:10:00Z", "duration": 60} for m in modes]}
    sent = []

    def reply(path, params, heavy=False):
        sent.append(params["transitModes"])
        return {"itineraries": [ride("COACH", "BUS"), ride("BUS", "BUS")]}
    real, transitous._get = transitous._get, reply
    try:
        def count(**kw):
            return len(transitous.plan("50.1,6.1", "50.2,6.2", "2027-01-08T12:00", **kw)["itineraries"])
        assert count(modes=["COACH"]) == 1 and sent[-1] == ["COACH", *transitous.FEEDERS]
        assert count(modes=["BUS"]) == 2 and sent[-1] == ["BUS"]
        assert count(require_mode="COACH") == 1 and sent[-1] is None
        assert count() == 2
    finally:
        transitous._get = real


def test_limit_holds_across_clients():
    """Three servers with three threads each, like three open sessions: never more than 3 at once."""
    client = """if 1:
        import json, sys, threading, time
        sys.path.insert(0, sys.argv[1])
        import polite
        gate, spans = polite.Gate("shared", spacing=0, parallel=3, cooldown=60), []
        def work():
            for _ in range(5):
                with gate:
                    start = time.time()
                    time.sleep(0.03)
                    spans.append((start, time.time()))
        threads = [threading.Thread(target=work) for _ in range(3)]
        [t.start() for t in threads]; [t.join() for t in threads]
        print(json.dumps(spans))"""
    server = str(Path(polite.__file__).parent)
    running = [subprocess.Popen([sys.executable, "-c", client, server], stdout=subprocess.PIPE)
               for _ in range(3)]
    spans = [span for process in running for span in json.loads(process.communicate(timeout=60)[0])]
    assert len(spans) == 45
    most = max(sum(a <= start < b for a, b in spans) for start, _ in spans)
    assert most == 3, f"{most} at once"


def test_kiwi_refusal_stops_the_scan():
    sent = []

    def refuse(request, timeout):
        sent.append(1)
        raise HTTPError(request.full_url, 403, "Forbidden", {}, io.BytesIO())
    kiwi_client.urlopen = refuse
    cells = list(flight_scan.search_grid({"origins": ["AMS"], "destinations": ["CAN"],
                                          "start": "2027-01-01", "end": "2027-01-20"}))
    session = kiwi_client.Session()
    replies = [flight_scan.scan(cell, session) for cell in cells]
    assert len(sent) == 1 and all(r["errors"] and not r["offers"] for r in replies)


def hour(h):
    return (datetime(2027, 4, 1, tzinfo=timezone.utc) + timedelta(hours=h)).isoformat()


def leg(key, start, end, leave, arrive, cost, after):
    return {"id": key, "from": start, "to": end, "depart": hour(leave), "arrive": hour(arrive),
            "cost": cost, "after": after}


def every_chain(query):
    """Slow but obvious: walk every feasible chain, then sort."""
    at, latest = route_options.instant, route_options.instant(query["latest"])

    def walk(place, now, path, cost, passed, spare):
        if path and place in query["ends"] and passed == len(query["via"]):
            yield cost, now, path, spare, place
        for step in query["legs"]:
            buffer = step["after"].get(path[-1] if path else "START")
            if buffer is None or step["from"] != place or at(step["arrive"]) > latest \
                    or ("if" in step and step["if"] not in query["enabled"]):
                continue
            slack = int((at(step["depart"]) - now).total_seconds() // 60) - buffer
            if slack >= 0:
                yield from walk(step["to"], at(step["arrive"]), path + (step["id"],),
                                cost + Decimal(str(step["cost"])),
                                passed + (query["via"][passed:passed + 1] == [step["to"]]),
                                None if not path else slack if spare is None else min(spare, slack))
    return sorted(walk(query["start"], at(query["earliest"]), (), Decimal(0), 0, None))


def test_cheapest_chains_match_a_full_listing():
    rng, seen = random.Random(7), 0
    for _ in range(400):
        places, legs = "ABCD"[:rng.randint(2, 4)], []
        for i in range(rng.randint(1, 18)):
            leave = rng.uniform(0, 80)
            legs.append(leg(f"L{rng.randint(0, 9)}{i}", *rng.choices(places, k=2), leave,
                            leave + rng.uniform(.3, 5), rng.choice([0, 5, 9.99, 10, 25.5]), {}))
            if rng.random() < .1:
                legs[-1]["if"] = "host"
        for step in legs:
            names = ["START"] + [other["id"] for other in legs if other is not step]
            step["after"] = {name: rng.choice([0, 30, 90]) for name in names if rng.random() < .9}
        query = {"start": rng.choice(places), "ends": rng.sample(places, rng.randint(1, 2)),
                 "earliest": hour(0), "latest": hour(rng.uniform(40, 90)), "legs": legs,
                 "via": rng.sample(places, rng.choice([0, 0, 1, 2])),
                 "enabled": rng.choice([[], ["host"]])}
        full, limit = every_chain(query), rng.choice([1, 3, 30])
        found = route_options.cheapest(query, limit)
        assert found["count"] == len(full)
        assert [(Decimal(r["cost"]), r["legs"], r["min_spare_minutes"], r["end"])
                for r in found["routes"]] == [(c, p, s, e) for c, _, p, s, e in full[:limit]]
        seen += len(full)
    assert seen > 2000, "the random trips must actually connect"


def test_cheap_end_is_not_crowded_out():
    legs = [leg("a", "home", "Barcelona", 8, 10, 200, {"START": 0}),
            leg("b", "home", "Barcelona", 8, 10, 150, {"START": 0}),
            leg("c", "home", "Valencia", 8, 10, 19, {"START": 0})]
    query = {"start": "home", "ends": ["Barcelona", "Valencia", "Madrid"], "earliest": hour(0),
             "latest": hour(24), "legs": legs}
    found = route_options.cheapest(query, 1)
    assert [r["end"] for r in found["routes"]] == ["Valencia"] and found["count"] == 3
    assert found["by_end"] == {"Barcelona": {"count": 2, "cheapest": "150"},
                               "Madrid": {"count": 0, "cheapest": None},
                               "Valencia": {"count": 1, "cheapest": "19"}}


def test_grand_tour_is_quick():
    """Twelve cities, eight rides into and five beds in each: 40 ** 12 chains."""
    legs, before, place = [], {"START": 0}, "home"
    for city in range(12):
        day, name = 48 * city, f"city{city}"
        rides = [leg(f"r{city}-{i}", place, name, day + 6 + i, day + 9 + i, 10 + 7 * i % 31, before)
                 for i in range(8)]
        beds = [leg(f"b{city}-{i}", name, name, day + 18, day + 52, 30 + 9 * i % 23,
                    {ride["id"]: 30 for ride in rides}) for i in range(5)]
        legs, before, place = legs + rides + beds, {bed["id"]: 30 for bed in beds}, name
    start = time.monotonic()
    found = route_options.cheapest({"start": "home", "ends": [place], "earliest": hour(0),
                                    "latest": hour(48 * 13), "legs": legs, "via": ["city3"]}, 30)
    assert time.monotonic() - start < 2 and len(found["routes"]) == 30
    assert found["count"] == 8 * 40 ** 11 + 40 ** 12, "arriving counts, and so does staying the night"
    assert found["routes"][0]["cost"] == str(12 * (10 + 30) - 30)


def random_tour(rng, places, days):
    """Rides, day trips, return tickets and nights on board, all at random."""
    regions, home, end = rng.randint(1, min(3, places)), places, places + 1
    bits = [1 << rng.randrange(regions) for _ in range(places)]
    least = [rng.randint(1, 2) for _ in bits]
    move = [(day, a, b, night, rng.randint(500, 9000), rng.randint(30, 600))
            for a in range(places + 1) for b in (*range(places), end) if a != b and (a, b) != (home, end)
            for day in range(days) for night in (0, 1) if rng.random() < (.1 if night else .5) and day + night < days]
    trip = [(rng.randrange(places), 1 << rng.randrange(regions), rng.randint(0, 4000), 90)
            for _ in range(rng.choice([0, 1, 2]))]
    shortest = rng.randint(1, days)
    start, ticket = [(day, -1) for day in range(days - shortest + 1)], []
    for _ in range(rng.choice([0, 0, 2])):
        out = rng.randrange(days)
        begin = (out, rng.randrange(places))
        if begin not in start:
            start.append(begin)
        ticket.append((start.index(begin), rng.randrange(places), rng.randint(out, days - 1),
                       rng.randint(0, 9000), rng.randint(60, 700)))
    return tour.Problem(regions, days, shortest, rng.randint(shortest, days), int(rng.random() < .2), bits, least,
                        [n + rng.randint(0, 2) for n in least],
                        [[rng.randint(0, 9000) for _ in range(days)] for _ in bits], move, trip, start, ticket)


def every_tour(p, per_cent, per_minute):
    """Slow but obvious: try every ride, night and day trip, day by day."""
    home, full, totals = len(p.bits), (1 << p.regions) - 1, []

    def go(start, day, place, slept, seen, weight):
        first, forced = p.start[start]
        length = day - first + 1
        if length > p.longest or day >= p.days:
            return
        free = place == home or slept >= p.least[place]
        if free and place != home and seen == full and length >= p.shortest:
            if p.anywhere and forced < 0:
                totals.append(weight)
            totals.extend(weight + t[3] * per_cent + t[4] * per_minute
                          for t in p.ticket if t[:3] == (start, place, day))
        for date_index, origin, to, night, cents, minutes in p.move if free else ():
            if (date_index, origin) != (day, place):
                continue
            total = weight + cents * per_cent + minutes * per_minute
            if to < home:
                go(start, day + night, to, 0, seen | p.bits[to], total)
            elif seen == full and forced < 0 and p.shortest <= length + night <= p.longest and day + night < p.days:
                totals.append(total)
        if place != home and slept < p.most[place]:
            weight += p.bed[place][day] * per_cent
            go(start, day + 1, place, slept + 1, seen, weight)
            for base, bits, cents, minutes in p.trip:
                if base == place and slept:
                    go(start, day + 1, place, slept + 1, seen | bits, weight + cents * per_cent + minutes * per_minute)
    for start, (day, forced) in enumerate(p.start):
        go(start, day, *((forced, 0, p.bits[forced], 0) if forced >= 0 else (home, 0, 0, 0)))
    return min(totals, default=None)


def test_tour_search_is_exact():
    rng, library, solved = random.Random(3), tour._library(), 0
    for size in [(3, 5)] * 150 + [(5, 9)] * 60:
        p = random_tour(rng, *size)
        for prices in ((10 ** 7, 1), (1, 10 ** 8), (rng.randint(1, 500), rng.randint(1, 5000))):
            found = tour._search(p, *prices)
            if size == (3, 5):
                assert (found and found[0]) == every_tour(p, *prices)
            if found:
                solved += 1
                cents, minutes, _ = tour.replay(p, *found[1:])
                assert cents * prices[0] + minutes * prices[1] == found[0], "the steps add up"
            if library:
                fast = tour._best_native(p, *prices, library)
                assert (fast and fast[0]) == (found and found[0]), "C++ and Python agree"
    assert solved > 200
    if not library:
        print("   (C++ search not built, only the Python one was checked)")


def test_plan_tour_in_words():
    """With the compiled search if there is one, and always with the Python one."""
    built = tour._library
    try:
        plan_a_tour()
        tour._library = lambda: None
        plan_a_tour()
    finally:
        tour._library = built


def plan_a_tour():
    ride = dict(both_ways=True)
    ask = dict(
        start="home", first_day="2027-02-01", last_day="2027-02-14", days=[8, 11],
        places={"Barcelona": {"bed": 50}, "València": {"bed": 40}, "Granada": {"bed": 35},
                "Sevilla": {"bed": 45, "beds": {"2027-02-08": 120}}, "Málaga": {"bed": 41}},
        visit={"Catalunya": ["Barcelona"], "Levante": ["València"], "Córdoba": ["Córdoba"],
               "Andalucía": ["Granada", "Sevilla", "Málaga"]},
        moves=[{"from": "home", "to": "Barcelona", "hours": 5, "cost": 45, "on": ["2027-02-02"]},
               {"from": "Málaga", "to": "home", "hours": 5, "cost": 38, "on": ["2027-02-11"]},
               {"from": "Barcelona", "to": "València", "hours": 3.5, "cost": 22, **ride},
               {"from": "València", "to": "Granada", "hours": 7, "estimate": 45, **ride},
               {"from": "València", "to": "Sevilla", "hours": 4.2, "estimate": 80, **ride},
               {"from": "Granada", "to": "Málaga", "hours": 1.8, "cost": 12, **ride},
               {"from": "Sevilla", "to": "Málaga", "hours": 2.2, "cost": 24, **ride}],
        returns=[{"to": "Barcelona", "back_from": "Málaga", "out": "2027-02-02", "back": "2027-02-10",
                  "cost": 70, "hours": 5, "hours_back": 5}],
        day_trips=[{"base": "Sevilla", "to": "Córdoba", "hours": 1.6, "cost": 30},
                   {"base": "Granada", "to": "Córdoba", "hours": 4.5, "cost": 34}])
    reply = tour.plan(**ask)
    best = reply["plans"][0]
    assert best["route"] == "home → Barcelona (1) → València (3) → Granada (3 +Córdoba) → Málaga (1) → home"
    assert (best["total"], best["of_it_estimated"], best["beds"]) == (499, 45, 316) and best["days"] == 9
    assert best["steps"][0].startswith("Tue 02-02 home → Barcelona, back Wed 02-10 from Málaga · return ticket €70")
    assert "València → Granada · ~€45" in best["steps"][4], "estimates are marked"
    assert "València → Granada" in reply["still_to_price"]
    hours = [p["hours_on_the_road"] for p in reply["plans"]]
    assert len(hours) > 1 and hours == sorted(hours, reverse=True), "each dearer tour travels less"
    assert reply["cheapest_without"]["Barcelona"] == "no tour without it"
    assert "Sevilla" in reply["cheapest_without"]["Granada"]
    singles = tour.plan(**dict(ask, returns=[]))["plans"][0]
    assert singles["days"] == 10 and singles["steps"][0] == "Tue 02-02 home → Barcelona · €45 · 5.0 h"
    assert tour.plan(**dict(ask, returns=[], end="anywhere"))["plans"][0]["route"].endswith("Córdoba)")
    assert "takes 9 days" in tour.plan(**dict(ask, days=[4, 5]))["reason"]
    assert tour.plan(**dict(ask, day_trips=[{"base": "Granada", "to": "Ronda", "hours": 5, "cost": 9}],
                            visit={"Ronda": ["Ronda"], "Girona": ["Girona"]},
                            places=dict(ask["places"], Girona={"bed": 9})))["reason"].endswith("Girona")
    for wrong, why in ((dict(moves=[{"from": "home", "to": "Barcelona", "hours": 5}]), "needs a cost"),
                       (dict(places={"Barcelona": {}}, visit=None), "bed must be"),
                       (dict(days=[12, 9]), "days must be"), (dict(visit={"X": ["Narnia"]}), "neither a place")):
        assert why in raises(ValueError, lambda: tour.plan(**dict(ask, **wrong)))


def test_filling_in_travel_times():
    towns = {"Córdoba": [("AR", -31.4, -64.2), ("ES", 37.9, -4.8)], "Sevilla": [("ES", 37.4, -6.0), ("CO", 4.3, -75.9)],
             "Málaga": [("ES", 36.7, -4.4)], "home": [("FR", 49.3, -0.2)]}
    asked = []

    def geocode(name, **_):
        return [{"name": "Le Home" if name == "home" else name, "type": "PLACE", "country": country, "lat": lat, "lon": lon}
                for country, lat, lon in towns[name]] + [{"name": f"C. {name}", "type": "STOP", "lat": 37.0, "lon": -5.0}]

    def with_province(name, **_):
        return [dict(geocode(name)[-2], category="province", lat=37.5, lon=-4.0), *geocode(name)]

    def reply(path, params, heavy=False):
        asked.append(params)
        return {"transit_durations": [[] if spot == params["one"] else [{"duration": 7200}, {"duration": 5400}]
                                      for spot in params["many"]]}
    kept, transitous.geocode, transitous._get = (transitous.geocode, transitous._get), with_province, reply
    try:
        far = date.today() + timedelta(days=80)
        out = tour.plan("home", far.isoformat(), (far + timedelta(days=9)).isoformat(), [4, 8],
                        {name: {"bed": 40, "nights": [1, 2]} for name in ("Sevilla", "Córdoba", "Málaga")},
                        moves=[{"from": "home", "to": "Málaga", "hours": 6, "cost": 50, "both_ways": True}],
                        fill_per_hour=10, day_trip_hours=1.5)
    finally:
        transitous.geocode, transitous._get = kept
    assert out["filled_from"]["located"]["Córdoba"] == "Córdoba ES 37.900,-4.800", "not the one in Argentina"
    assert "home" in out["filled_from"]["not_filled"] and len(asked) == 3
    used = date.fromisoformat(out["filled_from"]["timetable_day"])
    assert 10 <= (used - date.today()).days <= 16 and used.weekday() == (far + timedelta(days=5)).weekday()
    best = out["plans"][0]      # Málaga, the two others, Málaga again: the only town with a ride home
    assert (best["total"], best["of_it_estimated"]) == (2 * 50 + 4 * 40 + 3 * 15, 3 * 15)
    assert best["route"].startswith("home → Málaga (1) → ") and best["route"].endswith(" → Málaga (1) → home")


def offer(price, back=None):
    def leg(a, b, start, end, number):
        return {"route": [a, b], "departureTime": start, "arrivalTime": end,
                "segments": [{"flightNumber": number}]}
    row = {"tripType": "oneway", "price": price, "priceFormatted": f"{price} EUR", "bookingUrl": "u",
           "baggage": {"personalItem": 1, "cabinBag": 1, "checkedBag": 1},
           "outbound": leg("AMS", "CAN", "2027-01-12T21:40:00", "2027-01-13T16:00:00", "CZ308")}
    if back:
        row.update(tripType="return",
                   inbound=leg("CAN", back, "2027-01-27T13:40:00", "2027-01-27T19:10:00", "CZ307"))
    return row


def test_flights():
    query = {"origins": ["AMS"], "destinations": ["CAN"], "start": "2027-01-12", "checked_bags": 1}
    single, = flight_scan.search_grid(query)
    assert "nights_in_dst_from" not in single and "back" not in flight_scan.normalize(offer(500), single)
    raises(ValueError, lambda: flight_scan.normalize(offer(900, "AMS"), single))
    query["nights"] = [13, 15]
    trip, = flight_scan.search_grid(query)
    row = flight_scan.normalize(offer(900, "AMS"), trip)
    assert row["back"]["numbers"] == ["CZ307"]
    raises(ValueError, lambda: flight_scan.normalize(offer(900), trip))
    raises(ValueError, lambda: flight_scan.normalize(offer(900, "BRU"), trip))
    raises(ValueError, lambda: list(flight_scan.search_grid(dict(query, nights=[9, 3]))))
    cell = {"query": trip, "offers": [row] * 12, "errors": [], "checked_utc": "2026-12-26T00:00:00+00:00"}
    short = flight_scan.brief(query, flight_scan.summarize(query, [cell]))
    place = short["destinations"]["CAN"]
    assert len(place["offers"]) == 12, "shorter lines, never fewer offers"
    assert place["offers"][0]["back"] == "01-27 13:40 CAN → 19:10 AMS · CZ307"
    assert "through%202027-01-27" in place["check_cheapest"] and short["matrix"][0]["day"] == "2027-01-12"


for name, test in list(globals().items()):
    if name.startswith("test_"):
        test()
        print("ok", name)
