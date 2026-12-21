"""Compare one-way EUR offers to the same final destination, by scenario."""
import re
from datetime import datetime, time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP


def _airport(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Z]{3}", value):
        raise ValueError(f"Expected a three-letter IATA airport code, got {value!r}")
    return value


def _money(value):
    if value is None:
        return None
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        amount = Decimal(str(value))
        if amount.is_finite() and amount >= 0:
            try:
                return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            except InvalidOperation:
                pass
    raise ValueError(f"Expected a nonnegative EUR amount, got {value!r}")


def _clock(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{2}:[0-9]{2}", value):
        raise ValueError(f"Expected local HH:MM, got {value!r}")
    return time.fromisoformat(value)


def _local_time(value):
    if not isinstance(value, str) or not re.match(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", value):
        raise ValueError(f"Expected a local ISO date and time, got {value!r}")
    return datetime.fromisoformat(value).time()


def _mapping(scenario, field, convert):
    values = scenario.get(field, {})
    if not isinstance(values, dict):
        raise ValueError(f"{field} must be a mapping keyed by airport")
    return {_airport(code): convert(value) for code, value in values.items()}


def _offers(flights, scenario, baseline):
    allowed = {"name", "access", "egress", "extra", "earliest", "latest", "overnight"}
    unknown = set(scenario) - allowed
    if unknown:
        raise ValueError(f"Unknown scenario settings: {sorted(unknown)}")
    access = _mapping(scenario, "access", _money)
    egress = _mapping(scenario, "egress", _money)
    extra = _mapping(scenario, "extra", _money)
    earliest = _mapping(scenario, "earliest", _clock)
    latest = _mapping(scenario, "latest", _clock)
    overnight = _mapping(scenario, "overnight", _money)
    if not overnight.keys() <= earliest.keys():
        raise ValueError("An overnight option needs a same-day earliest time")
    priced = []
    excluded = []
    cheapest = {}
    for flight in flights:
        if not isinstance(flight, dict):
            raise ValueError("Each flight must be an object")
        origin = _airport(flight.get("origin"))
        destination = _airport(flight.get("destination"))
        depart = _local_time(flight.get("depart"))
        arrive = _local_time(flight.get("arrive"))
        fare = _money(flight.get("fare"))
        row = dict(flight, scenario=scenario["name"], status="ok", reason="",
                   total=None, break_even_fare=None)
        if fare is not None:
            row["fare"] = float(fare)
        conflicts = []
        early = origin in earliest and depart < earliest[origin]
        row["overnight_required"] = early and origin in overnight
        if early and origin not in overnight:
            conflicts.append(f"{origin} departure before {earliest[origin]:%H:%M}")
        if destination in latest and arrive > latest[destination]:
            conflicts.append(f"{destination} arrival after {latest[destination]:%H:%M}")
        costs = {"fare": fare, f"access {origin}": access.get(origin),
                 f"egress {destination}": egress.get(destination),
                 f"extra {origin}": extra.get(origin, 0)}
        if row["overnight_required"]:
            costs[f"overnight {origin}"] = overnight[origin]
        missing = [key for key, value in costs.items() if value is None]
        if conflicts or missing:
            row["status"] = "infeasible" if conflicts else "incomplete"
            if missing:
                conflicts.append("Missing price: " + ", ".join(missing))
            row["reason"] = "; ".join(conflicts)
            excluded.append(row)
            continue
        total = sum(costs.values())
        cheapest[origin] = min(total, cheapest.get(origin, total))
        priced.append((total, total - fare, row))

    # Only the two best distinct origins can be a flight's cheapest alternative.
    rivals = sorted(cheapest, key=cheapest.get)[:2]
    for total, ground, row in sorted(priced, key=lambda item: item[0]):
        target = baseline
        if target is None:
            target = next((cheapest[key] for key in rivals if key != row["origin"]), None)
        row["total"] = float(total)
        if target is not None:
            row["break_even_fare"] = float(target - ground)
        yield row
    yield from sorted(excluded, key=lambda row: row["status"])


def compare(flights, scenarios, baseline=None):
    """Rank complete offers first. Negative break-even means even flying free loses.

    Times are recurring local clock limits at each airport. Include airport
    buffers before supplying them. Missing access/egress is unknown, never free.
    """
    if not isinstance(flights, list) or not isinstance(scenarios, list):
        raise ValueError("Flights and scenarios must be arrays")
    target = _money(baseline)
    names = set()
    rows = []
    for scenario in scenarios:
        name = scenario.get("name") if isinstance(scenario, dict) else None
        if not isinstance(name, str) or not name.strip() or name in names:
            raise ValueError("Give each scenario a unique, nonempty name")
        names.add(name)
        rows.extend(_offers(flights, scenario, target))
    return rows
