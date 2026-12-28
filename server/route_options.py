"""Combine explicit, dated transport and stay offers for one scenario."""
import json
import sys
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from heapq import merge
from itertools import islice
from pathlib import Path


def instant(value):
    time = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if time.utcoffset() is None:
        raise ValueError(f"Timezone required: {value}")
    return time.astimezone(timezone.utc)


def cheapest(request, limit=30):
    """The `limit` cheapest feasible chains, and how many feasible ones there are in all.

    What can follow a leg depends on that leg and the via stops already passed, not on how one got
    there. So every leg keeps only its `limit` cheapest ways in. Listing every chain instead filled
    the memory at seven cities; twelve cities now take milliseconds.
    """
    earliest = instant(request["earliest"])
    latest = instant(request["latest"])
    if earliest > latest:
        raise ValueError("Inverted travel window")
    ends = set(request["ends"])
    via = request.get("via", [])
    enabled = set(request.get("enabled", []))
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
    for key, (leg, *_) in legs.items():
        for previous, minutes in leg["after"].items():
            if previous != "START" and previous not in legs:
                raise ValueError(f"Unknown connection: {previous}")
            if not isinstance(minutes, int) or minutes < 0:
                raise ValueError(f"Invalid buffer for {key}")

    # leg -> via stops passed -> (its cheapest chains, number of all its chains).
    # A chain is (cost, leg ids, tightest change in minutes).
    reached = {"START": {0: ([(Decimal(0), (), None)], 1)}}
    # Whatever a leg can follow has arrived before it leaves, so by departure is a safe order.
    for key, (leg, leave, arrive, price) in sorted(legs.items(), key=lambda item: item[1][1]):
        if arrive > latest or ("if" in leg and leg["if"] not in enabled):
            continue
        ways, totals = defaultdict(list), defaultdict(int)
        for previous, buffer in leg["after"].items():
            if previous not in reached:
                continue
            if previous == "START":
                place, now = request["start"], earliest
            else:
                place, now = legs[previous][0]["to"], legs[previous][2]
            slack = int((leave - now).total_seconds() // 60) - buffer
            if place != leg["from"] or slack < 0:
                continue
            for passed, (chains, total) in reached[previous].items():
                stops = passed + (passed < len(via) and leg["to"] == via[passed])
                totals[stops] += total
                ways[stops].append([
                    (cost + price, path + (key,),
                     None if not path else slack if spare is None else min(spare, slack))
                    for cost, path, spare in chains])
        if ways:
            reached[key] = {stops: (list(islice(merge(*lists), limit)), totals[stops])
                            for stops, lists in ways.items()}

    found, per_end = [], {end: [0, None] for end in ends}
    for key, table in reached.items():
        if key == "START" or legs[key][0]["to"] not in ends or len(via) not in table:
            continue
        leg, _, arrive, _ = legs[key]
        chains, total = table[len(via)]
        found.append([(cost, arrive, path, spare) for cost, path, spare in chains])
        end = per_end[leg["to"]]
        end[0] += total
        end[1] = chains[0][0] if end[1] is None else min(end[1], chains[0][0])
    result = {"count": sum(total for total, _ in per_end.values()), "routes": [
        {"end": legs[path[-1]][0]["to"], "cost": str(cost), "legs": path,
         "depart": legs[path[0]][0]["depart"], "arrive": legs[path[-1]][0]["arrive"],
         "min_spare_minutes": spare}
        for cost, _, path, spare in islice(merge(*found), limit)]}
    if len(ends) > 1:       # a dear end may not make the list; that must not look like "no way there"
        result["by_end"] = {end: {"count": total, "cheapest": None if best is None else str(best)}
                            for end, (total, best) in sorted(per_end.items())}
    return result


if __name__ == "__main__":
    raw = Path(sys.argv[1]).read_text(encoding="utf-8-sig") if len(sys.argv) > 1 else sys.stdin.read()
    print(json.dumps(cheapest(json.loads(raw, parse_float=Decimal)), ensure_ascii=False, indent=2))
