"""Combine explicit, dated transport and stay offers for one scenario."""
import json
import sys
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path


def instant(value):
    time = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if time.utcoffset() is None:
        raise ValueError(f"Timezone required: {value}")
    return time.astimezone(timezone.utc)


def routes(request):
    earliest = instant(request["earliest"])
    latest = instant(request["latest"])
    if earliest > latest:
        raise ValueError("Inverted travel window")
    ends = set(request["ends"])
    via = request.get("via", [])
    enabled = set(request.get("enabled", []))
    departures = defaultdict(list)
    legs = {}
    for leg in request["legs"]:
        key = leg["id"]
        if key == "START" or key in legs:
            raise ValueError(f"Duplicate or reserved id: {key}")
        leave, arrive = instant(leg["depart"]), instant(leg["arrive"])
        price = Decimal(str(leg["cost"]))
        if leave >= arrive or not price.is_finite():
            raise ValueError(f"Invalid time or price: {key}")
        legs[key] = (leg, leave, arrive, price)

    for key, (leg, leave, arrive, price) in legs.items():
        for previous, minutes in leg["after"].items():
            if previous != "START" and previous not in legs:
                raise ValueError(f"Unknown connection: {previous}")
            if not isinstance(minutes, int) or minutes < 0:
                raise ValueError(f"Invalid buffer for {key}")
            if arrive <= latest and ("if" not in leg or leg["if"] in enabled):
                departures[previous].append((key, minutes))

    # Positive durations and chronological connections make cycles impossible.
    pending = [(request["start"], earliest, (), Decimal(0), 0, None)]
    found = []
    while pending:
        place, now, path, total, visited, margin = pending.pop()
        previous = path[-1] if path else "START"
        if path and place in ends and visited == len(via):
            found.append((place, total, now, path, margin))
        for key, buffer in departures[previous]:
            leg, leave, arrive, price = legs[key]
            slack = int((leave - now).total_seconds() // 60) - buffer
            if place != leg["from"] or slack < 0:
                continue
            next_margin = margin
            if path:
                next_margin = slack if margin is None else min(margin, slack)
            next_stop = visited
            if visited < len(via) and leg["to"] == via[visited]:
                next_stop += 1
            pending.append((leg["to"], arrive, path + (key,), total + price,
                            next_stop, next_margin))

    for place, total, _, path, margin in sorted(found):
        yield {"end": place, "cost": str(total), "legs": path,
               "depart": legs[path[0]][0]["depart"], "arrive": legs[path[-1]][0]["arrive"],
               "min_spare_minutes": margin}


if __name__ == "__main__":
    raw = Path(sys.argv[1]).read_text(encoding="utf-8-sig") if len(sys.argv) > 1 else sys.stdin.read()
    query = json.loads(raw, parse_float=Decimal)
    print(json.dumps(list(routes(query)), ensure_ascii=False, indent=2))
