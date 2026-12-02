# Routing anywhere: Delhi NCR + Dehradun

Hitchr used to route only on two hand-built road networks (UPES Dehradun, Gurugram Sector 43).
With the **hybrid router** the engine routes, snaps pickups and finds places anywhere in:

| Region     | Box (S, W, N, E)             | Covers                                              |
|------------|------------------------------|-----------------------------------------------------|
| `ncr`      | 28.20, 76.80, 28.95, 77.65   | Delhi, Gurugram, Faridabad, Noida, Ghaziabad        |
| `dehradun` | 30.20, 77.85, 30.50, 78.20   | Dehradun city, Premnagar, UPES Bidholi and Kandoli  |

Road data is cut with a 3 km margin round each box (`app/engine/regions.py`).
Road data © OpenStreetMap contributors, ODbL 1.0.

## How it works

```
             riders.py / pilots.py (unchanged)
                          │  drive, route_from, snap_candidates, points_near, ...
                    HybridRouter  (app/engine/hybrid.py)
        ┌─────────────────┼───────────────────────────┐
  GraphHopper 11      road tiles                  curated networks
  (long routes)       (local logic)               (UPES, Gurugram S43)
  127.0.0.1:8989      tiles.sqlite, 1 km tiles    outside the tiles' regions;
  car, two_wheeler,   loaded lazily, LRU-cached   their places are listed too
  foot (CH)           CorridorRouter per 3x3
```

* **GraphHopper** (self-hosted, `graphhopper-web-11.1.jar`, JDK 17) answers every drive and
  pickup route. Profiles in `backend/scripts/router/`:
  * `car` and `two_wheeler` use turn costs: OSM turn restrictions apply, no U-turn in the middle of a
    road, 60 s (car) / 30 s (two-wheeler) for a U-turn at a junction. `two_wheeler` never uses
    expressways (`motorway`): bikes and scooters are banned on them in NCR.
  * Speeds are **city speeds incl. signals and traffic** (primary 35 km/h, residential 15, lanes 10),
    the same table as the tile network, so an ETA does not change when GraphHopper is down.
  * `foot` (4.5 km/h, footways included) times walks longer than 300 m (walls, drains and the
    railway make straight lines wrong); shorter walks keep the straight-line estimate.
* **Road tiles** (`app/engine/tiles.py`, built by `scripts/build_tiles.py`) hold the same OSM roads as
  a directed network, using the curated networks' rules (`build_area_network.py`): one-way carriageways,
  flyovers/underpasses/slip roads/highways routable but never pickups, plus **residential lanes, living
  streets and public service roads** (riders wait in lanes: flats, PGs, hostels). Private and no-access
  roads, car parks and drive-throughs are left out. Named places (metro stations, malls, hospitals,
  colleges, markets, residential societies and sectors, hostels/PGs, offices, bus stops, schools) are
  projected onto the nearest pickup road. A request only loads the tiles round its points.
* **Pickups start exactly on the chosen carriageway.** A pickup point lies on the tile road's OSM
  geometry, so GraphHopper snaps onto the same road: a one-way carriageway needs no heading (it can
  only be driven forwards; a start on a junction moves 3 m into the chosen road), and pickups never snap onto a flyover, tunnel, expressway or highway (`snap_prevention`).
  GraphHopper applies `snap_prevention` to every point of a request, so when the rider's destination
  lies on a motorway or trunk road (tiles' `destination_snaps`), that request keeps only the usual
  tunnel/bridge/ferry preventions and the destination is not moved to another road.
  With a travel heading (reroute) the tiles choose the carriageway that fits it, as before.
* **Start far from any tile road** (more than 40 m): GraphHopper snaps the start itself. A route whose
  first point is more than 400 m (`MAX_SNAP_M`, as the tile snap) from the origin is refused: no route.
* **GraphHopper down:** one warning in the API log, then Python routing on the tiles: every road within
  1.5 km of both ends, main roads (unclassified and up) in between. Correct but slower (seconds for a
  cross-city trip). The client retries GraphHopper every 30 s. Only a connection error or an HTTP 5xx
  counts as down; one request that times out (5 s read) is "no route" for that request only.

## Set up (once, and after new map data)

```powershell
cd hitchr-campus\backend
powershell -ExecutionPolicy Bypass -File scripts\setup_router.ps1
```

Inputs in `%USERPROFILE%\.hitchr-dev\router` (downloaded by hand, never by the script):

* `osm\northern-zone-latest.osm.pbf` + `.md5` and `osm\central-zone-latest.osm.pbf` + `.md5` from
  <https://download.geofabrik.de/asia/india/> (Delhi and Haryana are in the northern zone; Noida,
  Ghaziabad and Dehradun in the central zone).
* `download\graphhopper-web-11.1.jar` from the GraphHopper 11.1 GitHub release
  (SHA-256 `8462f758…ea33`, checked).

The script is idempotent (stamp files): it re-runs only the steps whose inputs changed.

1. `region.osm.pbf`: the service area cut out of both extracts and merged (`scripts/cut_region.py`).
2. `config.yml` and `custom_models\` from `backend/scripts/router/`.
3. `graph-cache\`: GraphHopper import.
4. `tiles\tiles.sqlite`: road tiles and places (`scripts/build_tiles.py`).

## Run

* Field test: `scripts\field_test.ps1` starts GraphHopper (hidden; logs
  `router\graphhopper.out.log`, previous run `*.prev.log`), waits for it, sets `HITCHR_ROUTER=hybrid`
  and stops it on Ctrl+C. Without the road data it warns and serves the curated networks only;
  `-NoRouter` skips the router.
* By hand: `scripts\router.ps1 -Action start|stop|status`, then start the API with
  `$env:HITCHR_ROUTER = "hybrid"`.

Settings (environment, `app/config.py` `load_routing_settings`):

| Variable               | Default                                  |                                        |
|------------------------|------------------------------------------|----------------------------------------|
| `HITCHR_ROUTER`        | `corridor`                               | `hybrid` = anywhere in the regions     |
| `GRAPHHOPPER_URL`      | `http://127.0.0.1:8989`                  |                                        |
| `HITCHR_ROUTER_HOME`   | `%USERPROFILE%\.hitchr-dev\router`       |                                        |
| `HITCHR_TILES`         | `<router home>\tiles\tiles.sqlite`       |                                        |
| `HITCHR_ROUTE_PROFILE` | `car`                                    | default GraphHopper profile            |

Tests never need GraphHopper: `tests/test_routing_anywhere.py` fakes its HTTP and builds a tiny tile
file with the real build code. Its live tests run only when GraphHopper answers and the tiles exist.

## For other engine code

`HybridRouter.drive(origin, destination, heading=None, profile=None)` and `route_from(...)` take an
optional `profile`: the pilot's vehicle (`"bike"`, `"scooter"` → `two_wheeler`, `"car"`). Callers that
don't pass it get `HITCHR_ROUTE_PROFILE`. The pilot's go-live route, every reroute and every detour leg
pass it (`pilots.route_profile(session.vehicle_type)`, carried as `PilotView.profile` into
`engine/detours.py`); the GraphHopper route cache key includes the profile. Rider pickup plans don't
(any vehicle may come), so they use the default. `drive_via(points)` routes through several points in order
(a pilot's detour into a lane: compare it with the direct route for the 180 s limit; HybridRouter
only, use `getattr`). CorridorRouter accepts `profile` too and ignores it, so callers can always pass it.

## Measurements (2026-12-03, this laptop: 7.6 GB RAM, 8 cores, MongoDB + other apps running)

Data: Geofabrik extracts of 2026-12-02. The region cut holds 414k highway ways (284k from the northern
zone, 130k from the central zone). GraphHopper graph: 772k nodes, 1.0M edges, two connected parts
(NCR, Dehradun), 248 MB on disk. Tiles: 773,648 road segments (632,675 of them lanes: residential,
living street, service), 82,733 one-way, 24,667 no-pickup; 9,107 tiles of 0.01°; 9,059 places;
35.6 MB.

| Setup step                 | Time    | Peak memory |
|----------------------------|---------|-------------|
| 1. region cut (2 zones)    | 6.9 min | 2.1 GB      |
| 3. GraphHopper import (CH) | 7.4 min | 1.5 GB      |
| 4. road tiles              | 2.7 min | 1.4 GB      |
| re-run, nothing changed    | 7 s     |             |

GraphHopper serving: about 470 MB at start, 500 MB peak under the benchmark (heap limit 1200 MB).
API process with the hybrid router: +100 MB after the four example trips. With GraphHopper down, the
fallback corridors took it to 240 MB.

Route plus the full pickup plan (`drive` + `riders.plan_pickups`, every GraphHopper route uncached),
milliseconds:

| Trip                                          | km    | Cold (new area) | Warm |
|-----------------------------------------------|-------|-----------------|------|
| Faridabad Sector 15 → Connaught Place         | 34.0  | 187             | 98   |
| Faridabad Sector 15 → Gurugram Cyber City     | 33.5  | 118             | 150  |
| Lane in Faridabad Sector 15 → nearest main road | 0.69 | 70              | 46   |
| Dehradun Clock Tower → UPES Bidholi           | 14.8  | 247             | 145  |

Through the running API (field test, second call): rider plan 12-15 ms, pilot go-live 36 ms.
With GraphHopper stopped (Python fallback): 0.6-2.3 s for the cross-city trips, 40 ms for the
lane trip.

A GraphHopper request costs about 6 ms of HTTP round trip on this laptop however short the route, and a
pickup plan needs about 20 routes. So the router asks for the nearest four of a rider's nearby
carriageways at once (a thread pool; more was mostly wasted requests) and caches routes for 10 minutes. A heading (pilot reroute on a two-way road) skips
speed mode, because GraphHopper 11 refuses headings with CH: 40-120 ms per request.

Distance check against Mappls `route_adv` (driving, car profile):

| Trip                               | GraphHopper     | Mappls          | Distance |
|------------------------------------|-----------------|-----------------|----------|
| Faridabad S15 → Connaught Place    | 33.97 km, 46 min | 35.03 km, 39 min | −3.0 %   |
| Faridabad S15 → Cyber City         | 33.49 km, 66 min | 33.74 km, 49 min | −0.7 %   |
| Dehradun Clock Tower → UPES Bidholi | 14.89 km, 38 min | 14.92 km, 32 min | −0.2 %   |
| Sector 15 lane → main road         | 0.69 km         | 2.01 km         | −66 %    |

GraphHopper's times are longer by design: they use daytime city speeds, while Mappls was asked at 1 am.
For the lane trip, Mappls probably treats the sector's inner lanes as one-way or gated. Check this one on
the ground.

Vehicle profiles, Faridabad Sector 15 (28.3985, 77.3215) → Noida Sector 18 (28.5700, 77.3260), 2026-12-03:

| Vehicle             | Profile       | Distance | Time   | Road classes (km)                                          |
|---------------------|---------------|----------|--------|------------------------------------------------------------|
| car                 | `car`         | 22.72 km | 36 min | motorway 11.69 (DND-KMP), tertiary 3.88, secondary 3.82, trunk 2.03, other 1.31 |
| bike, scooter       | `two_wheeler` | 24.77 km | 43 min | trunk 15.96 (Mathura Road), secondary 4.96, tertiary 2.55, other 1.31, no motorway |

## Fixed after review (2026-12-03)

* Bikes and scooters were routed with the car profile (go-live, reroute, detours): now `two_wheeler`.
* A single GraphHopper read timeout no longer switches every request to the slow fallback for 30 s.
* A start far from any road no longer gets a route that begins kilometres away.
* A pickup's extra snap preventions (motorway, trunk) no longer move the rider's destination.
* Place deduplication in `points_near` is linear per name (2000 places: ~15 ms, was ~265-575 ms).
* Pickup prefetch: at most the nearest 4 candidates. Road tiles kept in memory: 200 (was 400, ~230 MB).
* The tile build stamp includes `app/engine/routing.py` (the `Road` the tiles are decoded into).

## Known limits

* Router calls are synchronous and hold the API's event loop (about 6 ms per GraphHopper request; up
  to seconds per call on the Python fallback). Moving them onto threads is not done.
* With GraphHopper down, the Python fallback ignores the vehicle: a scooter may be routed over an
  expressway until GraphHopper is back.
* A destination on a flyover or in a tunnel is still moved off it by GraphHopper's default
  bridge/tunnel snap prevention (as before); `destination_snaps` already prefers the road beneath.
* `two_wheeler` uses car access rules. OSM `motorcycle=no` is not read (GraphHopper 11 has no
  motorcycle access value); expressways are excluded by road class instead.
* Turn restrictions come from OSM only. Barricaded U-turn gaps and police diversions are not known.
* Gated societies tagged `access=private` are left out: a rider inside one gets a pickup at the gate road.
* Place names are as mapped in OSM, typos included (for example "Clowk Tower").
* NCR and Dehradun are not connected in the graph. A trip between them gets no route.
