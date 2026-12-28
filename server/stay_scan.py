"""Read-only accommodation quotes from the public trivago MCP, for one adult."""

import argparse
import json
import math
import re
import sys
from datetime import date, datetime, timezone
from http.client import HTTPException
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


ENDPOINT = "https://mcp.trivago.com/mcp"
MARKETS = {"EUR": ("NL", "€", "total_eur"), "CNY": ("CN", "¥", "total_cny")}  # market, sign, field
ATTRIBUTES = {
    "freeCancellation", "nonRefundable", "roomOnly", "breakfastIncluded",
    "halfBoard", "fullBoard", "allInclusive", "payAtProperty",
    "payInInstalments", "trivagoMemberExclusive",
}


def _reply(response, ident):
    if response.headers.get_content_type() == "application/json":
        return json.load(response)
    if response.headers.get_content_type() != "text/event-stream":
        raise RuntimeError("Unexpected trivago response type")
    data = []
    deadline = monotonic() + 30
    for line in response:
        if monotonic() > deadline:
            raise RuntimeError("trivago response timed out")
        line = line.rstrip(b"\r\n")
        if line.startswith(b"data:"):
            data.append(line[5:])
        elif not line and data:
            message = json.loads(b"\n".join(data))
            if isinstance(message, dict) and message.get("id") == ident:
                return message
            data.clear()
    raise RuntimeError("Incomplete trivago event stream")


def _rpc(headers, method, params, ident=None):
    message = {"jsonrpc": "2.0", "method": method, "params": params}
    if ident is not None:
        message["id"] = ident
    request = Request(ENDPOINT, data=json.dumps(message, allow_nan=False).encode(), headers=headers)
    with urlopen(request, timeout=30) as response:
        if ident is None:
            return
        if response.headers.get("Mcp-Session-Id"):
            headers["Mcp-Session-Id"] = response.headers["Mcp-Session-Id"]
        packet = _reply(response, ident)
    if not isinstance(packet, dict) or packet.get("id") != ident or "error" in packet:
        raise RuntimeError(f"trivago rejected {method}")
    result = packet.get("result")
    if not isinstance(result, dict) or result.get("isError"):
        raise RuntimeError(f"trivago {method} failed; verify dates and location")
    return result


def _search(location, arrival, departure, currency="EUR"):
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
               "User-Agent": "TravelinEU/0.2"}
    init = _rpc(headers, "initialize", {
        "protocolVersion": "2025-03-26", "capabilities": {},
        "clientInfo": {"name": "TravelinEU", "version": "0.2"},
    }, 1)
    if init.get("protocolVersion") not in ("2025-03-26", "2025-06-18", "2025-11-25"):
        raise RuntimeError("Unsupported trivago MCP version")
    headers["MCP-Protocol-Version"] = init["protocolVersion"]
    _rpc(headers, "notifications/initialized", {})
    tool = "trivago-accommodation-radius-search" if "latitude" in location else "trivago-accommodation-search"
    args = dict(location, arrival=arrival, departure=departure, adults=1, rooms=1,
                country=MARKETS[currency][0], currency=currency, language="EN_GB")
    result = _rpc(headers, "tools/call", {"name": tool, "arguments": args}, 2)
    # Ignore all presentation instructions, free text, media and unknown payloads.
    structured = result.get("structuredContent")
    if not isinstance(structured, dict):
        raise RuntimeError("Missing structured response from trivago")
    rows = structured.get("accommodations", structured.get("output"))
    if isinstance(rows, str):
        rows = json.loads(rows)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise RuntimeError("Missing or ambiguous accommodation data; try coordinates")
    return rows


def _amount(value, sign="€"):
    # EN_GB formatted totals, e.g. €1,045 or €84.50. Never multiply rounded nightly prices.
    if not isinstance(value, str):
        return None
    match = re.fullmatch(sign + r"\s*([0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.([0-9]{2}))?", value.strip())
    if not match:
        return None
    amount = float(value.strip()[1:].replace(",", "").strip())
    return amount if math.isfinite(amount) and amount > 0 else None


def _point(lat, lon):
    if any(type(n) not in (int, float) for n in (lat, lon)):
        return None
    if -90 <= lat <= 90 and -180 <= lon <= 180:
        return lat, lon


def _distance(start, end):
    lat, lon, other_lat, other_lon = map(math.radians, (*start, *end))
    a = math.sin((other_lat - lat) / 2) ** 2
    a += math.cos(lat) * math.cos(other_lat) * math.sin((other_lon - lon) / 2) ** 2
    return 12742 * math.asin(math.sqrt(min(1, a)))


def _label(value):
    return " ".join(value.split())[:150] if isinstance(value, str) else ""


def _link(value):
    if not isinstance(value, str) or re.search(r'[\s<>\\]', value):
        return None
    try:
        url = urlsplit(value)
    except ValueError:
        return None
    if url.scheme == "https" and url.netloc in ("www.trivago.nl", "www.trivago.com"):
        return value


def _quotes(rows, arrival, departure, coords, radius_km, currency="EUR"):
    _, sign, field = MARKETS[currency]
    for row in rows:
        if row.get("arrival") != arrival or row.get("departure") != departure:
            continue
        point = _point(row.get("latitude"), row.get("longitude"))
        name = _label(row.get("accommodation_name"))
        if not point or not name:
            continue
        distance = _distance(coords, point) if coords else None
        if distance is not None and distance > radius_km:
            continue
        for deal in row.get("deals") or []:
            if not isinstance(deal, dict) or deal.get("currency") != currency:
                continue
            total = _amount(deal.get("price_per_stay"), sign)
            if total is None:
                continue
            attributes = deal.get("price_attributes")
            conditions = [a["id"] for a in attributes or []
                          if isinstance(a, dict) and a.get("id") in ATTRIBUTES]
            yield {"name": name, "location": _label(row.get("country_city")),
                   "coordinates": point, "km": round(distance, 2) if coords else None,
                   field: total, "advertiser": _label(deal.get("advertiser")),
                   "conditions": conditions, "url": _link(deal.get("deal_url"))}


def scan_stays(stays, *, query=None, coords=None, limit=5, radius_km=5, currency="EUR"):
    """Scan (arrival, departure) ISO date pairs. Keep uncertain locations separate."""
    if (query is None) == (coords is None):
        raise ValueError("Choose exactly one of query and coords")
    if coords is not None:
        if len(coords) != 2 or not _point(*coords):
            raise ValueError("Invalid coordinates")
        location = {"latitude": coords[0], "longitude": coords[1]}
    else:
        if not isinstance(query, str) or not query.strip():
            raise ValueError("Empty location")
        location = {"query": query.strip()}
    if not math.isfinite(radius_km) or radius_km <= 0 or limit < 1:
        raise ValueError("Radius and limit must be positive")
    if currency not in MARKETS:
        raise ValueError(f"currency must be one of {sorted(MARKETS)}")
    market, _, field = MARKETS[currency]
    periods = []
    for start, end in stays:
        arrival, departure = date.fromisoformat(start), date.fromisoformat(end)
        if arrival >= departure:
            raise ValueError("Departure must follow arrival")
        periods.append((arrival.isoformat(), departure.isoformat()))
    if not periods:
        raise ValueError("Missing stay dates")
    searches = []
    for start, end in dict.fromkeys(periods):
        record = {"arrival": start, "departure": end, "offers": [],
                  "queried_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        searches.append(record)
        try:
            rows = _search(location, start, end, currency)
            offers = sorted(_quotes(rows, start, end, coords, radius_km, currency),
                            key=lambda offer: offer[field])
            record["offers"] = offers[:limit]
            record["matched_locations"] = sorted({o["location"] for o in offers})
            record["status"] = "ok" if coords else "verify_location"
            if not offers:
                record["status"] = "no_usable_quote"
        except HTTPError as exc:
            record.update(status="error", error=f"HTTP {exc.code}")
        except (OSError, HTTPException, RuntimeError, ValueError, TypeError) as exc:
            record.update(status="error", error=str(exc)[:240])
    return {"source": ENDPOINT, "market": market, "currency": currency, "adults": 1, "rooms": 1,
            "location": location, "radius_km": radius_km if coords else None, "searches": searches}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--query")
    group.add_argument("--coords", type=float, nargs=2, metavar=("LAT", "LON"))
    parser.add_argument("--stay", action="append", required=True, nargs=2, metavar=("IN", "OUT"))
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--radius-km", type=float)
    options = parser.parse_args()
    if options.query and options.radius_km is not None:
        parser.error("--radius-km requires --coords")
    try:
        report = scan_stays(options.stay, query=options.query, coords=options.coords,
                            limit=options.limit, radius_km=5 if options.radius_km is None else options.radius_km)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if any(row["status"] == "error" for row in report["searches"]):
        sys.exit(1)
