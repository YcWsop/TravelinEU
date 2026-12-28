"""Live smoke test: start the MCP server over stdio and call each tool once.

Usage: .venv/Scripts/python.exe -X utf8 tests/smoke_mcp.py [tool ...]
Makes a handful of real requests (Transitous, Kiwi, trivago, OurAirports, Back-on-Track).
"""
import asyncio
import json
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]
CASES = {
    "find_place": {"text": "Eindhoven Centraal", "kind": "STOP", "limit": 3},
    "plan_journey": {"origin": "Nijmegen", "destination": "Milano Centrale",
                     "when": "2027-01-14T16:00", "results": 4, "window_hours": 6},
    "reachable_hubs": {"origin": "Nijmegen", "when": "2027-01-15T05:00", "max_minutes": 150,
                       "limit": 15},
    "nearby_airports": {"place": "51.8432,5.8530", "radius_km": 110, "limit": 8},
    "night_trains": {"origin": "Eindhoven", "destination": "Milano", "date": "2027-01-14"},
    "scan_flights": {"origins": ["EIN", "DUS"], "destinations": ["MIL"], "start": "2027-01-16"},
    "scan_flights return": {"origins": ["AMS"], "destinations": ["CAN"], "start": "2027-01-12",
                            "nights": [13, 15], "checked_bags": 1},
    "scan_stays": {"stays": [["2027-01-15", "2027-01-16"]], "place": "51.2197,6.7943", "limit": 3},
    "local_places": {"place": "45.4642,9.1900", "categories": ["restaurant", "market", "bookshop"],
                     "radius_m": 1500, "min_m": 600, "at": "2027-01-17T13:00", "open_only": True,
                     "limit": 5},
    "plan_tour": {"start": "home", "first_day": "2027-01-15", "last_day": "2027-01-24", "days": [5, 6],
                  "places": {n: {"bed": 45, "nights": [1, 2]} for n in ("Köln", "Bonn", "Koblenz", "Trier", "Luxembourg")},
                  "visit": {"Rheinland": ["Köln", "Bonn"], "Mosel": ["Trier", "Koblenz"], "Luxembourg": ["Luxembourg"]},
                  "moves": [{"from": "home", "to": n, "hours": 3, "estimate": 25, "both_ways": True} for n in ("Köln", "Luxembourg")],
                  "fill_per_hour": 9, "day_trip_hours": 1.5},
    "combine_options": {
        "start": "home", "ends": ["Milano"], "earliest": "2027-01-14T12:00:00+01:00",
        "latest": "2027-01-15T23:00:00+01:00",
        "legs": [
            {"id": "s66", "from": "home", "to": "Breda", "depart": "2027-01-14T17:47:00+01:00",
             "arrive": "2027-01-14T19:05:00+01:00", "cost": 18.5, "after": {"START": 0}},
            {"id": "es", "from": "Breda", "to": "Milano", "depart": "2027-01-14T19:11:00+01:00",
             "arrive": "2027-01-15T10:16:00+01:00", "cost": 69.99, "after": {"s66": 5}},
            {"id": "bus", "from": "home", "to": "Milano", "depart": "2027-01-14T22:45:00+01:00",
             "arrive": "2027-01-15T15:52:00+01:00", "cost": 79, "after": {"START": 0}}]},
}


async def main(selected):
    params = StdioServerParameters(command=sys.executable,
                                   args=["-X", "utf8", str(ROOT / "server" / "server.py")])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            print("tools:", [t.name for t in tools.tools])
            for name in selected or CASES:
                result = await session.call_tool(name.split()[0], CASES[name], read_timeout_seconds=240)
                text = "".join(getattr(c, "text", "") for c in result.content)
                flag = "ERROR" if result.is_error else "ok"
                print(f"\n=== {name}: {flag} ({len(text)} chars)")
                print(text[:4000])


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
