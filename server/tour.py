"""Order the stops of a tour: which places of each region, in what order, how many nights in each.

The search is exact. native/tour.cpp does it fast; _search() below is the same thing in plain Python,
for computers without a C++ compiler and as a check on the other. Build it once: python server/tour.py
"""
import ctypes
import hashlib
import os
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

import transitous

SOURCE = Path(__file__).resolve().parent / "native" / "tour.cpp"
_NUMBERS = "regions places days moves trips starts tickets shortest longest anywhere".split()
_TABLES = "bits least most bed move trip start ticket".split()


class Problem:
    """The tour in numbers, as native/tour.cpp wants it. Place len(places) is the start, +1 the end."""

    def __init__(self, regions, days, shortest, longest, anywhere, bits, least, most, bed, move, trip,
                 start, ticket):
        self.regions, self.days, self.anywhere = regions, days, anywhere
        self.shortest, self.longest = shortest, longest
        self.bits, self.least, self.most = bits, least, most    # per place
        self.bed = bed          # per place, per day: cents for the night after it
        self.move = move        # (day, from, to, nights on board, cents, minutes)
        self.trip = trip        # (base, regions, cents, minutes)
        self.start = start      # (day, first place if a return ticket fixes it, else -1)
        self.ticket = ticket    # (start, last place, day back, cents, minutes)


class _Native(ctypes.Structure):
    _fields_ = ([(name, ctypes.c_int32) for name in _NUMBERS]
                + [(name, ctypes.POINTER(ctypes.c_int32)) for name in _TABLES])


def _binary():
    """Named after the source, so an old build is never used with new code."""
    mark = hashlib.sha1(SOURCE.read_bytes().replace(b"\r\n", b"\n")).hexdigest()[:10]
    return SOURCE.parent / "build" / f"tour-{mark}{'.dll' if os.name == 'nt' else '.so'}"


def build():
    """Compile native/tour.cpp with Visual Studio's C++ tools, or c++ elsewhere."""
    target = _binary()
    if target.exists():
        return target
    target.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as work:
        made = Path(work) / target.name
        if os.name == "nt":
            where = Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)"),
                         "Microsoft Visual Studio/Installer/vswhere.exe")
            studio = where.exists() and subprocess.run(
                [where, "-latest", "-products", "*", "-property", "installationPath", "-requires",
                 "Microsoft.VisualStudio.Component.VC.Tools.x86.x64"],
                capture_output=True, text=True).stdout.strip()
            if not studio:
                raise RuntimeError("No C++ compiler: install 'Desktop development with C++' from "
                                   "Visual Studio Build Tools")
            script = Path(work) / "build.bat"
            script.write_text(f'@call "{studio}\\VC\\Auxiliary\\Build\\vcvars64.bat" >nul 2>nul\n'
                              f'@cl /nologo /O2 /EHsc /std:c++17 /MT /LD "{SOURCE}" /Fe:"{made}"\n',
                              encoding="mbcs")
            done = subprocess.run([os.environ.get("ComSpec", "cmd.exe"), "/c", str(script)], cwd=work,
                                  capture_output=True, text=True, errors="replace")
        else:
            done = subprocess.run(["c++", "-O3", "-std=c++17", "-shared", "-fPIC", "-pthread",
                                   str(SOURCE), "-o", str(made)], capture_output=True, text=True)
        if done.returncode or not made.exists():
            raise RuntimeError(f"Compiling {SOURCE.name} failed:\n{done.stdout}{done.stderr}")
        os.replace(made, target) if made.drive == target.drive else target.write_bytes(made.read_bytes())
    return target


def _best_native(p, per_cent, per_minute, library):
    tables = {name: [n for row in getattr(p, name) for n in row] for name in _TABLES[3:]}
    tables.update({name: getattr(p, name) for name in _TABLES[:3]})
    data = {name: (ctypes.c_int32 * len(values))(*values) for name, values in tables.items()}
    problem = _Native(p.regions, len(p.bits), p.days, len(p.move), len(p.trip), len(p.start),
                      len(p.ticket), p.shortest, p.longest, p.anywhere, *(data[name] for name in _TABLES))
    result, steps = (ctypes.c_int32 * 3)(), (ctypes.c_int32 * (4 * p.longest + 4))()
    call = library.best_tour
    call.restype = ctypes.c_int64
    call.argtypes = [ctypes.POINTER(_Native), ctypes.c_int64, ctypes.c_int64,
                     ctypes.POINTER(ctypes.c_int32), ctypes.POINTER(ctypes.c_int32)]
    weight = call(ctypes.byref(problem), per_cent, per_minute, result, steps)
    if weight < 0:
        return None
    return weight, result[0], result[1], [(steps[2 * i], steps[2 * i + 1]) for i in range(result[2])]


def _search(p, per_cent, per_minute):
    """best_tour() of native/tour.cpp in plain Python: -> (weight, start, ticket or -1, steps) or None.

    Steps come in travel order: (0, move) or (1, day trip made on that day, or -1) for each night.
    """
    never = float("inf")
    rides, outings = defaultdict(dict), defaultdict(list)
    for index, (day, origin, to, nights, cents, minutes) in enumerate(p.move):
        weight, there = cents * per_cent + minutes * per_minute, rides[day, origin]
        if weight < there.get((to, nights), (never,))[0]:
            there[to, nights] = (weight, index)
    for index, (base, bits, cents, minutes) in enumerate(p.trip):
        outings[base].append((bits, cents * per_cent + minutes * per_minute, index))
    end, full, best = len(p.bits) + 1, (1 << p.regions) - 1, None

    def reach(states, state, weight, way):
        if state not in states or weight < states[state][0]:
            states[state] = (weight, way)

    for start, (first, forced) in enumerate(p.start):
        today, tomorrow = {}, {}            # (regions, place, nights) -> (weight, (earlier way, step))
        if forced >= 0:
            today[p.bits[forced], forced, 0] = (0, None)
        else:
            for (to, nights), (weight, index) in rides[first, end - 1].items():
                if to < end - 1:
                    reach(tomorrow if nights else today, (p.bits[to], to, 0), weight, (None, (0, index)))
        for day in range(min(p.longest, p.days - first)):
            leaving = {}
            for (mask, place, nights), found in today.items():
                if nights >= p.least[place]:
                    reach(leaving, (mask, place), *found)
            for (mask, place), (weight, way) in leaving.items():
                ends = []
                if mask == full and day + 1 >= p.shortest:
                    if p.anywhere and forced < 0:
                        ends.append((weight, -1, way))
                    ends += [(weight + t[3] * per_cent + t[4] * per_minute, i, way)
                             for i, t in enumerate(p.ticket) if t[:3] == (start, place, first + day)]
                for (to, nights), (extra, index) in rides[first + day, place].items():
                    onward = (way, (0, index))
                    if to < end - 1:
                        reach(tomorrow if nights else today, (mask | p.bits[to], to, 0), weight + extra, onward)
                    elif (mask == full and forced < 0 and p.shortest <= day + nights + 1 <= p.longest
                          and first + day + nights < p.days):
                        ends.append((weight + extra, -1, onward))
                for total, ticket, last in ends:
                    if best is None or total < best[0]:
                        best = (total, start, ticket, last)
            if day + 1 == p.longest or first + day + 1 == p.days:
                break
            for (mask, place, nights), (weight, way) in today.items():
                if nights >= p.most[place]:
                    continue
                weight += p.bed[place][first + day] * per_cent
                reach(tomorrow, (mask, place, nights + 1), weight, (way, (1, -1)))
                for bits, extra, index in outings[place] if nights else ():
                    reach(tomorrow, (mask | bits, place, nights + 1), weight + extra, (way, (1, index)))
            today, tomorrow = tomorrow, {}
    if best is None:
        return None
    steps, way = [], best[3]
    while way:
        way, step = way
        steps.append(step)
    return *best[:3], steps[::-1]


def replay(p, start, ticket, steps):
    """Walk a found tour and add it up. -> (cents, minutes, [(day, place, step)])"""
    day, place = p.start[start]
    cents, minutes, walk = 0, 0, []
    for kind, index in steps:
        walk.append((day, place, (kind, index)))
        if kind:
            cents += p.bed[place][day]
            day += 1
            if index >= 0:
                cents, minutes = cents + p.trip[index][2], minutes + p.trip[index][3]
        else:
            _, _, place, nights, price, took = p.move[index]
            cents, minutes, day = cents + price, minutes + took, day + nights
    if ticket >= 0:
        cents, minutes = cents + p.ticket[ticket][3], minutes + p.ticket[ticket][4]
    return cents, minutes, walk


def frontier(p, wanted, library=None):
    """Tours that no other beats on both money and time, cheapest first; `wanted` at most.

    Finds the cheapest and the quickest, then keeps looking for one below the line between two
    neighbours. Prices nobody's hours: the caller sees what each saved hour costs.
    """
    def best(per_cent, per_minute):
        found = (_best_native(p, per_cent, per_minute, library) if library
                 else _search(p, per_cent, per_minute))
        return found and (*replay(p, *found[1:]), *found[1:3])
    cheap = best(10 ** 7, 1)
    if cheap is None:
        return []
    if wanted == 1:
        return [cheap]
    quick = best(1, 10 ** 8)
    tours, gaps = [cheap], []
    if quick[:2] != cheap[:2]:
        tours, gaps = [cheap, quick], [(cheap, quick)]
    while gaps and len(tours) < wanted:
        gaps.sort(key=lambda g: (g[1][0] - g[0][0]) * (g[0][1] - g[1][1]))
        a, b = gaps.pop()
        per_cent, per_minute = a[1] - b[1], b[0] - a[0]
        middle = best(per_cent, per_minute)
        if middle[0] * per_cent + middle[1] * per_minute < a[0] * per_cent + a[1] * per_minute:
            tours.append(middle)
            gaps += [(a, middle), (middle, b)]
    return sorted(tours, key=lambda tour: tour[:2])


def _library():
    path = _binary()
    return ctypes.CDLL(str(path)) if path.exists() else None


def _plain(text):
    return "".join(c for c in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(c))


def _euros(cents):
    return round(cents / 100, 2)


def _number(row, field, what, most):
    value = row.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= most:
        raise ValueError(f"{what}: {field} must be a number from 0 to {most}")
    return value


def _price(row, what):
    """-> (cents, True if it is only an estimate). A missing price is an error, never zero."""
    if row.get("cost") is None and row.get("estimate") is None:
        raise ValueError(f"{what} needs a cost (a real quote) or an estimate")
    field = "estimate" if row.get("cost") is None else "cost"
    return round(_number(row, field, what, 20000) * 100), field == "estimate"


class _Trip:
    """What the caller asked for, turned into a Problem, and the found tours turned back into words."""

    def __init__(self, start, first_day, last_day, days, places, visit, end, moves, returns, day_trips):
        self.first = date.fromisoformat(first_day)
        window = (date.fromisoformat(last_day) - self.first).days + 1
        shortest, longest = days
        if not 1 <= shortest <= longest <= 60 or shortest > window > 0 or not 0 < window <= 120:
            raise ValueError("days must be [min, max] within the window; window up to 120 days, tour up to 60")
        self.names, self.start = list(places), start
        self.end = start if end is None else end
        anywhere = self.end == "anywhere"
        if not self.names or start in places or self.end in places:
            raise ValueError("Give at least one place; start and end must not be among the places")
        visit = visit or {name: [name] for name in self.names}
        outings = {row["to"] for row in day_trips}
        for region, options in visit.items():
            strange = [name for name in options if name not in places and name not in outings]
            if strange or not options:
                raise ValueError(f"{region}: {strange or 'empty'} is neither a place nor a day trip")
        self.regions = list(visit)
        self.ticks = {name: sum(1 << i for i, options in enumerate(visit.values()) if name in options)
                      for name in {*self.names, *outings}}
        nights = []
        for name in self.names:
            stay = places[name].get("nights", [1, 3])
            low, high = (stay, stay) if isinstance(stay, int) else stay
            if not 1 <= low <= high <= 30:
                raise ValueError(f"{name}: nights must be [min, max], at least 1")
            nights.append((low, min(high, longest)))
        bed = []
        for name in self.names:
            row = [round(_number(places[name], "bed", name, 20000) * 100)] * window
            for day, price in places[name].get("beds", {}).items():
                row[self._day(day, window)] = round(price * 100)
            bed.append(row)
        self.problem = Problem(len(self.regions), window, shortest, longest, int(anywhere),
                               [self.ticks[name] for name in self.names], [n for n, _ in nights],
                               [n for _, n in nights], bed, [], [], [], [])
        self.notes = {"move": [], "trip": [], "ticket": []}     # (label, estimated) per entry
        for row in moves:
            self._add_move(row)
            if row.get("both_ways"):
                self._add_move(dict(row, **{"from": row["to"], "to": row["from"]}))
        self.problem.start += [(day, -1) for day in range(window - shortest + 1)]
        for row in returns:
            self._add_ticket(row, window)
        for row in day_trips:
            self.add_trip(row)

    def _day(self, text, window=None):
        day = (date.fromisoformat(text) - self.first).days
        if not 0 <= day < (window or self.problem.days):
            raise ValueError(f"{text} is outside the window")
        return day

    def _place(self, name, leaving):
        if name in self.names:
            return self.names.index(name)
        if name == (self.start if leaving else self.end):
            return len(self.names) + (not leaving)
        raise ValueError(f"Unknown place {name!r} in a ride")

    def _add_move(self, row):
        what = f"{row.get('from')} → {row.get('to')}"
        if self.end != self.start and (row.get("to") == self.start or row.get("from") == self.end):
            return              # a ride home is no use to a tour that ends elsewhere
        cents, guess = _price(row, what)
        minutes = round(_number(row, "hours", what, 72) * 60)
        origin, to, night = self._place(row["from"], True), self._place(row["to"], False), int(bool(row.get("overnight")))
        if origin == to or (origin >= len(self.names) and to >= len(self.names)):
            raise ValueError(f"{what} goes nowhere on this tour")
        for day in map(self._day, row["on"]) if row.get("on") else range(self.problem.days):
            if day + night < self.problem.days:
                self.problem.move.append((day, origin, to, night, cents, minutes))
                self.notes["move"].append((row.get("label", ""), guess))

    def _add_ticket(self, row, window):
        what = f"return ticket {row.get('to')} / {row.get('back_from', row.get('to'))}"
        cents, guess = _price(row, what)
        minutes = round((_number(row, "hours", what, 72) + _number(row, "hours_back", what, 72)) * 60)
        begin = (self._day(row["out"], window), self.names.index(row["to"]))
        if begin not in self.problem.start:
            self.problem.start.append(begin)
        self.problem.ticket.append((self.problem.start.index(begin), self.names.index(row.get("back_from", row["to"])),
                                    self._day(row["back"], window), cents, minutes))
        self.notes["ticket"].append((row.get("label", ""), guess))

    def add_trip(self, row):
        what = f"day trip {row.get('base')} → {row.get('to')}"
        cents, guess = _price(row, what)
        self.problem.trip.append((self.names.index(row["base"]), self.ticks[row["to"]], cents,
                                  round(_number(row, "hours", what, 24) * 60)))
        self.notes["trip"].append((row["to"], guess))

    def fill(self, per_hour, max_hours, day_trip_hours, places):
        """Rides you gave no price for: real travel times, priced per hour and marked as estimates."""
        spots = {name: places[name].get("at") for name in self.names}
        spots.update({name: None for name in (self.start, self.end) if name != "anywhere"})
        if len(spots) > 25:
            raise ValueError("Filling in travel times works for up to 25 places at once")
        found = transitous.locate(spots)
        # "home" is a label, not an address: rides from it are filled in only if a town answers to it.
        lost = [name for name in (self.start, self.end) if name in found and _plain(found[name]["name"]) != _plain(name)]
        for name in lost:
            found.pop(name, None)
        order = list(found)
        minutes, day = transitous.times([(found[n]["lat"], found[n]["lon"]) for n in order],
                                        self.first + timedelta(days=self.problem.days // 2), max_hours * 60,
                                        found[order[0]].get("tz"))
        given = {move[:3] for move in self.problem.move}
        for (i, j), took in minutes.items():
            if order[i] not in (*self.names, self.start) or order[j] not in (*self.names, self.end):
                continue
            origin, to = self._place(order[i], True), self._place(order[j], False)
            if origin >= len(self.names) and to >= len(self.names):
                continue
            for date_index in range(self.problem.days):
                if (date_index, origin, to) not in given:
                    self.problem.move.append((date_index, origin, to, 0, round(took * per_hour / 0.6), took))
                    self.notes["move"].append(("", True))
            back = minutes.get((j, i))
            if (to < len(self.names) and origin < len(self.names) and back and max(took, back) <= day_trip_hours * 60
                    and self.ticks[order[j]] & ~self.ticks[order[i]]):
                self.add_trip({"base": order[i], "to": order[j], "hours": (took + back) / 60,
                               "estimate": (took + back) / 60 * per_hour})
        note = {"timetable_day": day.isoformat(), "pairs_with_a_ride": len(minutes), "located": {
            name: f"{spot['name']} {spot.get('country') or ''} {spot['lat']:.3f},{spot['lon']:.3f}"
            for name, spot in found.items()}}
        if lost:
            note["not_filled"] = f"rides to and from {lost[0]}: not a town by that name, give them in moves"
        return note

    def _name(self, place):
        return self.names[place] if place < len(self.names) else self.start if place == len(self.names) else self.end

    def _on(self, day):
        return f"{self.first + timedelta(days=day):%a %m-%d}"

    def words(self, tour, guessed):
        """One found tour, readable. Adds the estimated rides it uses to `guessed`."""
        cents, minutes, walk, start, ticket = tour
        p, lines, route, maybe, beds = self.problem, [], [self.start], 0, 0

        def money(price, guess):
            nonlocal maybe
            maybe += price * guess
            return f"{'~' if guess else ''}€{price / 100:g}"
        if ticket >= 0:
            _, last, back, price, took = p.ticket[ticket]
            label, guess = self.notes["ticket"][ticket]
            first, place = p.start[start]
            lines.append(f"{self._on(first)} {self.start} → {self._name(place)}, back {self._on(back)} from {self._name(last)}"
                         f" · return ticket {money(price, guess)} · {took / 60:.1f} h{' · ' + label if label else ''}")
            route.append(self._name(place))
        stay = None         # [place, nights, cents, day trips, their lines]

        def close():
            if stay:
                name, nights, price, trips, seen = stay
                route[-1] += f" ({nights}{''.join(' +' + t for t in trips)})"
                lines.append(f"{name}, {nights} night{'s' * (nights > 1)} · €{price / 100:g}")
                lines.extend(seen)
        for day, place, (kind, index) in walk:
            if kind:
                price = p.bed[place][day]
                stay = stay or [self._name(place), 0, 0, [], []]
                stay[1], stay[2], beds = stay[1] + 1, stay[2] + price, beds + price
                if index >= 0:
                    _, _, fare, took = p.trip[index]
                    target, guess = self.notes["trip"][index]
                    stay[3].append(target)
                    stay[4].append(f"{self._on(day)} day trip {self._name(place)} → {target} · {money(fare, guess)} · {took / 60:.1f} h")
                continue
            close()
            stay = None
            _, origin, to, night, price, took = p.move[index]
            label, guess = self.notes["move"][index]
            lines.append(f"{self._on(day)} {self._name(origin)} → {self._name(to)} · {money(price, guess)} · {took / 60:.1f} h"
                         f"{' overnight' if night else ''}{' · ' + label if label else ''}")
            route.append(self._name(to))
            if guess:
                guessed[f"{self._name(origin)} → {self._name(to)}"] = f"~€{price / 100:g}, {took / 60:.1f} h"
        close()
        if ticket >= 0:
            route.append(self.end if self.end != "anywhere" else self.start)
        last = walk[-1][0] + (p.move[walk[-1][2][1]][3] if not walk[-1][2][0] else 1)
        return {"total": _euros(cents), "of_it_estimated": _euros(maybe), "rides": _euros(cents - beds), "beds": _euros(beds),
                "hours_on_the_road": round(minutes / 60, 1), "days": last - p.start[start][0] + 1,
                "dates": f"{self.first + timedelta(days=p.start[start][0])} → {self.first + timedelta(days=last)}",
                "route": " → ".join(route), "steps": lines}

    def without(self, tour, library):
        """The cheapest tour again, leaving out each of its places in turn: what is that stop worth?"""
        p, result = self.problem, {}
        used = dict.fromkeys(place for _, place, (kind, _) in tour[2] if kind)
        for place in used:
            keep = [i for i, move in enumerate(p.move) if move[2] != place]
            notes = self.notes["move"]
            self.problem = Problem(**{**vars(p), "move": [p.move[i] for i in keep],
                                      "ticket": [t if (t[1] != place and p.start[t[0]][1] != place) else (-1, *t[1:])
                                                 for t in p.ticket]})
            self.notes["move"] = [notes[i] for i in keep]
            other = frontier(self.problem, 1, library)
            if other:
                words = self.words(other[0], {})
                result[self.names[place]] = (f"€{words['total']:.0f} (+{words['total'] - _euros(tour[0]):.0f}), "
                                             f"{words['hours_on_the_road']} h: {words['route']}")
            else:
                result[self.names[place]] = "no tour without it"
            self.problem, self.notes["move"] = p, notes
        return result

    def why_not(self, library):
        """No tour fits: say what is in the way."""
        p = self.problem
        seen, queue = set(), [len(self.names)] + [place for _, place in p.start if place >= 0]
        while queue:
            place = queue.pop()
            if place not in seen:
                seen.add(place)
                queue += [m[2] for m in p.move if m[1] == place]
        ticked = 0
        for place in seen & set(range(len(self.names))):
            ticked |= p.bits[place] | sum({t[1] for t in p.trip if t[0] == place and not t[1] & ticked})
        missing = [name for i, name in enumerate(self.regions) if not ticked >> i & 1]
        if missing:
            return f"No ride or day trip gets you to: {', '.join(missing)}"
        if not p.anywhere and not p.ticket and len(self.names) + 1 not in seen:
            return f"No ride leads back to {self.end}"
        starts = p.start + [(day, -1) for day in range(p.days) if (day, -1) not in p.start]
        loose = Problem(**{**vars(p), "shortest": 1, "longest": min(p.days, 60), "start": starts})
        found = frontier(loose, 1, library)
        if found:
            days = self.words(found[0], {})["days"]
            return f"Not within {p.shortest}-{p.longest} days; the cheapest tour that visits everything takes {days} days"
        return "The rides, their dates and the nights you allow do not fit into this window"


def plan(start, first_day, last_day, days, places, visit=None, end=None, moves=None, returns=None,
         day_trips=None, fill_per_hour=None, max_hours=6, day_trip_hours=0, plans=5):
    trip = _Trip(start, first_day, last_day, days, places, visit, end, moves or [], returns or [], day_trips or [])
    result = {}
    if fill_per_hour is not None:
        result["filled_from"] = trip.fill(_number({"fill_per_hour": fill_per_hour}, "fill_per_hour", "fill", 500),
                                          max_hours, day_trip_hours, places)
    p = trip.problem
    states = (len(p.bits) * (max(p.most) + 1)) << p.regions
    if p.regions > 20 or states * 8 * (p.longest + 1 + 2 * (os.cpu_count() or 8)) > 2e9:
        raise ValueError(f"{p.regions} regions with {len(p.bits)} places is too much for one search: "
                         "merge regions, drop places or allow fewer nights per place")
    library = _library()
    if not library and (len(p.bits) ** 2 * p.longest * len(p.start)) << p.regions > 2e7:
        raise RuntimeError("This tour needs the compiled search: run `python server/tour.py` once")
    began = time.perf_counter()
    tours, guessed = frontier(p, max(1, min(plans, 10)), library), {}
    if not tours:
        return {**result, "plans": [], "reason": trip.why_not(library)}
    kept = [trip.words(tours[0], guessed)]
    for tour in tours[1:]:
        words = trip.words(tour, {})
        if kept[-1]["hours_on_the_road"] - words["hours_on_the_road"] >= 0.5:     # else not worth reading
            kept.append(trip.words(tour, guessed))
            kept[-1]["against_the_one_before"] = (f"+€{words['total'] - kept[-2]['total']:.0f}, "
                                                  f"{kept[-2]['hours_on_the_road'] - words['hours_on_the_road']:.1f} h less travel")
    return {**result, "plans": kept, "cheapest_without": trip.without(tours[0], library), "still_to_price": guessed,
            "search": f"{'C++' if library else 'Python'}, {time.perf_counter() - began:.2f} s"}


if __name__ == "__main__":
    try:
        print(f"native tour search ready: {build()}")
    except RuntimeError as exc:
        sys.exit(str(exc))
