# TravelinEU

English · [中文](README.zh-CN.md)

Travel in Europe the way people there live: on public transport, on a budget, eating where the
neighbourhood eats. TravelinEU is an agent **skill** plus a local **MCP server** for Claude Code and
Codex. The skill holds the judgement (how to compare, how to travel); the server holds the data and the
arithmetic.

## The idea: live like a local

- **A few days of ordinary life.** The neighbourhood market, the weekday lunch menu office workers
  eat, the library, the second-hand bookshop, the regional bus. Plans follow the local rhythm: lunch
  hours, Sunday closures, market days, the last train home.
- **No tourist prices.** Places are found by what they are (OpenStreetMap), not by popularity
  rankings. Food right next to a famous sight is flagged. Each city gets a local price benchmark
  (supermarket, bakery, lunch menu) so a tourist price is easy to spot, and quality is judged from
  reviews in the local language.
- **Prepared improvisation.** Instead of a timetable, a one-page menu: the few things that must be
  fixed in advance (bookings, closing days, the last connection) and, per district, options to pick
  from on the day. On the ground, ask "what now?" and get three places open right now that still let
  you get back.
- **Getting there counts.** A €60 flight is not cheap if it needs a €33 transfer, a hostel night and a
  4 a.m. start. Routes are compared on the full door-to-door cost, sleep, usable time and the price of
  a missed connection, including ways you would not think of: positioning through a hub first, or a
  night train from a station two towns away.
- **Rest matters.** Hostels, guesthouses and hotels are compared on total price and sleep; when a room
  costs only a little more than a bed, it usually wins.

## How it is built

```
skill/     SKILL.md + references: comparison method, local-life guide (no code)
           profile.example.md: template for your own profile.md (never committed)
server/    MCP server (stdio); every lookup and calculation lives here
           native/tour.cpp: the tour search in C++, compiled by install.ps1 if Visual Studio's C++
           tools are there (otherwise plan_tour runs the same search in Python, for small tours)
scripts/   install.ps1: environment, skill links, registration in Claude Code and Codex
cache/     downloaded data and flight snapshots (git-ignored, shared by both clients)
tests/     test_offline.py: offline checks; smoke_mcp.py starts the server over stdio and calls each tool live
```

| Tool | What it answers | Source |
|---|---|---|
| `find_place` | stations, stops, addresses, coordinates | [Transitous](https://transitous.org) geocoder |
| `plan_journey` | timetable journeys incl. night trains and FlixBus; `via` forces a positioning hub | Transitous (MOTIS 2), no fares |
| `reachable_hubs` | every long-distance hub and airport reachable from (or reaching) a place within N minutes | Transitous one-to-all + OurAirports |
| `night_trains` | night trains near both ends, with a same-day timetable check | [Open Night Train Database](https://github.com/Back-on-Track-eu/night-train-data) + Transitous |
| `nearby_airports` | scheduled airports within a radius | [OurAirports](https://ourairports.com/data/) |
| `scan_flights` | one-way or return quotes over an airport × destination × day grid, cost scenarios, break-even fares | [Kiwi.com MCP](https://www.kiwi.com/en/pages/mcp/) (keyless) |
| `scan_stays` | hotel, guesthouse and hostel quotes | [trivago MCP](https://mcp.trivago.com/docs) (keyless) |
| `local_places` | markets, bookshops, bakeries, restaurants, free toilets and water open at a given time; food next to sights flagged | [OpenStreetMap](https://www.openstreetmap.org) via Overpass + [opening-hours-rs](https://github.com/remi-dupre/opening-hours-rs) |
| `combine_options` | the cheapest feasible chains of priced legs, and how many there are in all | local |
| `plan_tour` | the best order for a loop, round trip or open-ended tour through several regions: which places, how many nights, which day trips, and what each saved hour or swapped stop costs | local (C++), Transitous for travel times |

## Install (Windows)

Needs Python 3.10+ and Claude Code and/or Codex.

```powershell
git clone https://github.com/YcWsop/TravelinEU.git
cd TravelinEU
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install.ps1
.venv\Scripts\python.exe -X utf8 tests\smoke_mcp.py
```

The script creates `.venv`, copies `skill/profile.example.md` to `skill/profile.md` on first run, links
`~/.claude/skills/travel-local-systems` and
`~/.codex/skills/travel-local-systems` to `skill/`, and registers the `travel` MCP server in both
clients. It is safe to re-run: after moving or renaming the folder, close Claude and Codex and run it
again from the new place. Start a new session afterwards.

**Your profile.** Fill in `skill/profile.md`: where you usually start from, how you travel, budget and
lodging trade-offs, interests, food and pace. It stays on your machine (git-ignored) and the skill reads
it before every plan. Leave a field in brackets and the assistant treats it as unknown and asks when it
matters.

The cache lives in the repository rather than in AppData because Claude and Codex are packaged
Windows apps with private views of AppData; a folder next to the code is the one place both can see.

## Transitous and the contact field

[Transitous](https://transitous.org/api/) is a free, volunteer-run routing service. Its policy asks
every client to:

- send a User-Agent with the application name, version **and a way of contact** (e-mail or URL);
- stay low-volume: more than about 720 `plan` / `one-to-all` requests a day needs coordination;
- credit https://transitous.org/sources/ and OpenStreetMap;
- stay non-commercial and publish its source code under an open-source licence.

The server sends `TravelinEU/<version> (personal non-commercial)` and keeps a local budget of 300 heavy
requests a day (`TRAVEL_MCP_TRANSITOUS_DAILY_LIMIT`). Transitous and Kiwi each get at most 3 requests
at once from the whole computer, however many sessions are open. **Whether to add a contact is each
user's own decision.** It is empty by default. With a contact, Transitous can write to you if your client
misbehaves instead of simply blocking it; the price is that the address appears in their server logs.
Without one, everything works the same, but a misbehaving anonymous client can only be blocked. If
requests suddenly start failing (blocked, 403), adding a contact is the first thing to try.

```powershell
claude mcp remove travel -s user
claude mcp add --scope user travel -e TRAVEL_MCP_CONTACT=you@example.org -- "<repo>\.venv\Scripts\python.exe" -X utf8 "<repo>\server\server.py"
```

```toml
# ~/.codex/config.toml
[mcp_servers.travel.env]
TRAVEL_MCP_CONTACT = "you@example.org"
```

Like Transitous, TravelinEU is open source, under the [MIT licence](LICENSE).

## Design principles

1. **Free, official or open data only.** No tools that read browser cookies or work around bot
   protection (for example trvl). Such tools send requests with your own logged-in sessions, so any
   penalty lands on your accounts; one third-party program would hold every site session; and the
   approach breaks whenever a site changes its defences.
2. **Fares the open data cannot see are checked by a person.** Ground fares (DB, ÖBB, FlixBus,
   Trenitalia, European Sleeper) have no open API. The tools narrow dozens of options to two or three;
   for each finalist the assistant lists operator, date, train and section, seat or berth class,
   booking link and break-even price. You quote the real fare and `combine_options` recomputes.
3. **Models.** Writing or changing the skill and the server: a stronger model (Claude Opus, Codex
   Astra). Everyday planning and lookups: Claude Sonnet (or Codex Sol, medium effort). Have a stronger
   model review open-destination searches, interlocking bookings, mid-trip replanning with refunds and
   expensive non-refundable purchases.

## Data licences

Timetables via Transitous (see its source list) · map data © OpenStreetMap contributors (ODbL) · night
train data © Back-on-Track Europe (ODbL 1.0, contents DbCL 1.0) · airports: OurAirports (public
domain) · flight and hotel quotes under the Kiwi.com and trivago MCP terms.

## Licence

Code and skill text: [MIT](LICENSE). The data the tools fetch keeps its own licence, listed above.
