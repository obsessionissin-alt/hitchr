"""Routing anywhere (R1): GraphHopper client, road tiles, HybridRouter and provider selection.

Unit tests need neither GraphHopper nor the real tiles: GraphHopper's HTTP is faked and a tiny
tile file is built from a synthetic network with the real build code (scripts/build_tiles.py).
The live tests at the end run only when GraphHopper answers and the real tiles exist
(scripts/setup_router.ps1, scripts/router.ps1 -Action start); otherwise they are skipped.
"""
import sqlite3
import sys
import time
from pathlib import Path

import pytest
import requests

from app.engine import routing
from app.engine.geo import angle_diff_deg, haversine_m
from app.engine.graphhopper import PICKUP_SNAP_PREVENTIONS, GraphHopperClient, route_from_response
from app.engine.hybrid import PREFETCH_MAX, SAME_PLACE_M, HybridRouter, join_routes
from app.engine.routing import CorridorRouter, Route, UNNAMED_ROUTE_LABEL
from app.engine.tiles import TileStore, tile_of

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
import build_tiles  # noqa: E402
from osm_rules import place_kind, road_kind  # noqa: E402

# ---------------------------------------------------------------- a synthetic Faridabad block
#
#   7 ─────── 6            lane (two-way, unnamed residential) 5-6-7, a market at 7
#             │
#   3 ──▶──── 5 ──▶──── 4   Mathura Road eastbound (one-way)
#   │                   │   U-turn gaps 2-3 and 4-1 (two-way)
#   2 ────◀──────◀───── 1   Mathura Road westbound (one-way)
#
LAT, LNG = 28.4000, 77.3000
N = {
    1: (LAT, LNG + 0.0100), 2: (LAT, LNG), 3: (LAT + 0.0002, LNG), 4: (LAT + 0.0002, LNG + 0.0100),
    5: (LAT + 0.0002, LNG + 0.0050), 6: (LAT + 0.0030, LNG + 0.0050), 7: (LAT + 0.0030, LNG + 0.0020),
    8: (LAT + 0.0030, LNG + 0.0080), 9: (LAT + 0.0002, LNG + 0.0080),
}


def _way(wid, nodes, **tags):
    return (wid, tags, list(nodes), [N[n] for n in nodes])


WAYS = [
    _way(101, [1, 2], highway="primary", name="Mathura Road", oneway="yes"),
    _way(102, [3, 5, 9, 4], highway="primary", name="Mathura Road", oneway="yes"),
    _way(103, [2, 3], highway="primary"),
    _way(104, [4, 1], highway="primary"),
    _way(105, [5, 6, 7], highway="residential"),
    _way(106, [6, 8, 9], highway="residential"),
]
PLACES = [("market", 3, "Sector 15 Market", (N[7][0] + 0.0001, N[7][1]), False),
          ("station", 0, "Old Faridabad Metro Station", (LAT - 0.0002, LNG + 0.0060), False)]


def _build_tile_file(out, ways):
    roads, dropped = build_tiles.build_roads(ways, min_component=3)
    assert dropped == 0
    db = sqlite3.connect(str(out))
    build_tiles.write_tiles(db, roads)
    db.executemany("INSERT INTO meta VALUES (?, ?)", [("format", "1"), ("regions", '["ncr"]')])
    db.commit()
    store = TileStore(out)
    kept = build_tiles.build_places(store, PLACES)
    db.executemany("INSERT INTO places VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   ((n, k, rk, la, ln, rd, *tile_of((la, ln))) for n, k, rk, la, ln, rd in kept))
    db.commit()
    db.close()
    return out


@pytest.fixture(scope="module")
def tiles_path(tmp_path_factory):
    return _build_tile_file(tmp_path_factory.mktemp("tiles") / "tiles.sqlite", WAYS)


@pytest.fixture
def store(tiles_path):
    return TileStore(tiles_path)


# The same block plus a trunk road (NH19) running south from node 1.
N[10] = (LAT - 0.0060, LNG + 0.0100)


@pytest.fixture(scope="module")
def trunk_store(tmp_path_factory):
    ways = WAYS + [_way(107, [1, 10], highway="trunk", name="NH19")]
    return TileStore(_build_tile_file(tmp_path_factory.mktemp("trunk_tiles") / "tiles.sqlite", ways))


class FakeGH:
    """GraphHopperClient stand-in: a straight two-point route, records every call."""

    def __init__(self, up=True):
        self.up = up
        self.calls = []

    def available(self):
        return self.up

    def route(self, points, profile="car", headings=None, snap_preventions=()):
        self.calls.append({"points": list(points), "profile": profile, "headings": headings,
                           "snap_preventions": tuple(snap_preventions)})
        if not self.up:
            return None
        from app.engine.geo import Polyline
        poly = Polyline(points)
        return Route(polyline=poly, durations=[s / 10.0 for s in poly.cum], road_id="Mathura Road")


# ---------------------------------------------------------------- OSM rules and tile build

def test_lanes_are_roads_private_and_parking_are_not():
    assert road_kind({"highway": "residential"}) == "residential"
    assert road_kind({"highway": "living_street"}) == "living_street"
    assert road_kind({"highway": "service"}) == "service"
    assert road_kind({"highway": "service", "service": "alley"}) == "service"
    assert road_kind({"highway": "service", "service": "parking_aisle"}) is None
    assert road_kind({"highway": "residential", "access": "private"}) is None
    assert road_kind({"highway": "footway"}) is None
    assert place_kind({"name": "Royal Stay PG", "tourism": "hostel"}) == ("hostel", 3)
    assert place_kind({"name": "Sector 15", "place": "neighbourhood"}) == ("area", 3)
    assert place_kind({"amenity": "hospital"}) is None  # no name


def test_build_roads_keeps_one_way_rules_and_lanes(store):
    roads = {r.id: r for r in store.window(N[5]).roads}
    east = [r for r in roads.values() if r.name == "Mathura Road" and r.oneway
            and angle_diff_deg(r.polyline.bearing_at(0), 90) < 10]
    assert east and all(r.pickup_ok for r in east)
    lane = [r for r in roads.values() if r.kind == "residential"]
    assert lane and all(not r.oneway and r.pickup_ok and r.name == "residential" for r in lane)
    # the U-turn gaps are unnamed primary roads: shown as their type, routed as roads
    assert any(r.name == "primary" for r in roads.values())


def test_places_snap_to_pickup_roads(store):
    near = store.places_near(N[7], 300)
    assert [p.name for p, _ in near][:1] == ["Sector 15 Market"]
    assert near[0][1] < 30


# ---------------------------------------------------------------- GraphHopper client

GH_DOC = {"paths": [{
    "distance": 220.0, "time": 30000,
    "points": {"type": "LineString", "coordinates": [[77.30, 28.40], [77.301, 28.40], [77.301, 28.40],
                                                     [77.302, 28.40]]},
    "details": {"time": [[0, 1, 10000], [1, 3, 20000]],
                "street_name": [[0, 1, "Mathura Road"], [1, 3, ""]],
                "street_ref": [[0, 3, "NH19"]]},
}]}


def test_route_from_graphhopper_json():
    route = route_from_response(GH_DOC)
    assert len(route.polyline.coords) == 3  # the duplicate point is dropped
    assert route.durations[0] == 0 and route.duration_s == pytest.approx(30.0)
    assert route.durations[1] == pytest.approx(10.0)
    assert route.road_id == "Mathura Road+NH19"
    assert route_from_response({"paths": []}) is None


class _Resp:
    def __init__(self, status, doc):
        self.status_code, self._doc, self.text = status, doc, str(doc)

    def json(self):
        return self._doc


class _Session:
    def __init__(self, status=200, doc=GH_DOC, fail=False):
        self.status, self.doc, self.fail, self.calls = status, doc, fail, []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params))
        if self.fail:
            raise requests.ConnectionError("refused")
        return _Resp(self.status, self.doc)


def test_client_params_cache_and_down():
    s = _Session()
    gh = GraphHopperClient("http://127.0.0.1:1", session=s)
    route = gh.route([(28.40, 77.30), (28.40, 77.302)], profile="scooter", headings=[90.0, None],
                     snap_preventions=PICKUP_SNAP_PREVENTIONS)
    assert route is not None and route.road_id
    params = s.calls[0][1]
    assert ("profile", "two_wheeler") in params
    assert ("heading", "90") in params and ("heading", "NaN") in params
    assert ("ch.disable", "true") in params  # GraphHopper 11 takes headings only without CH
    assert ("snap_prevention", "trunk") in params
    gh.route([(28.40, 77.30), (28.40, 77.303)])
    assert ("ch.disable", "true") not in s.calls[-1][1]  # no heading: speed mode
    gh.route([(28.40, 77.30), (28.40, 77.302)], profile="scooter", headings=[90.0, None],
             snap_preventions=PICKUP_SNAP_PREVENTIONS)
    assert len(s.calls) == 2  # the repeat came from the cache

    down = GraphHopperClient("http://127.0.0.1:1", session=_Session(fail=True))
    assert down.route([(28.40, 77.30), (28.41, 77.30)]) is None
    assert not down.available()  # no more calls (and timeouts) until DOWN_RETRY_S has passed
    assert down.route([(28.40, 77.30), (28.42, 77.30)]) is None
    assert len(down.session.calls) == 1

    none = GraphHopperClient("http://127.0.0.1:1", session=_Session(status=400, doc={"message": "no route"}))
    assert none.route([(28.40, 77.30), (28.41, 77.30)]) is None
    assert none.available()  # "no route" is an answer, not an outage

    busy = GraphHopperClient("http://127.0.0.1:1", session=_Session(status=503, doc={"message": "busy"}))
    assert busy.route([(28.40, 77.30), (28.41, 77.30)]) is None
    assert not busy.available()  # 5xx: the server is in trouble


def test_client_cache_key_includes_the_profile():
    s = _Session()
    gh = GraphHopperClient("http://127.0.0.1:1", session=s)
    pts = [(28.40, 77.30), (28.40, 77.302)]
    gh.route(pts, profile="car")
    gh.route(pts, profile="scooter")  # a scooter's route is never served from a car's
    gh.route(pts, profile="bike")  # ...but bike and scooter share the two_wheeler profile
    assert [dict(p)["profile"] for _, p in s.calls] == ["car", "two_wheeler"]


def test_client_read_timeout_is_no_route_not_down():
    class _Slow(_Session):
        def get(self, url, params=None, timeout=None):
            self.calls.append((url, params))
            if len(self.calls) == 1:
                raise requests.ReadTimeout("slow route")
            return _Resp(self.status, self.doc)

    s = _Slow()
    gh = GraphHopperClient("http://127.0.0.1:1", session=s)
    pts = [(28.40, 77.30), (28.40, 77.302)]
    assert gh.route(pts) is None  # this request: no route
    assert gh.available()  # one slow request is not an outage: no 30 s of fallback routing
    assert gh.route(pts) is not None and len(s.calls) == 2  # not cached: asked again

    refused = GraphHopperClient("http://127.0.0.1:1", session=_Session(fail=True))
    assert refused.route(pts) is None and not refused.available()  # a connection error is


# ---------------------------------------------------------------- HybridRouter

def test_hybrid_route_from_one_way_carriageway_asks_graphhopper_forwards(store):
    gh = FakeGH()
    r = HybridRouter(tiles=store, gh=gh)
    snap = next(c for c in r.snap_candidates((LAT + 0.0003, LNG + 0.003), 60, for_pickup=True) if c.road.oneway)
    route = r.route_from(snap, N[1])
    assert route is not None
    call = gh.calls[-1]
    # Exactly on the carriageway's own geometry: GraphHopper snaps there and can only drive it forwards,
    # so no heading is needed (a heading would cost speed mode).
    assert haversine_m(call["points"][0], snap.point) < 0.5
    assert snap.road.polyline.project(call["points"][0]).lateral < 0.1
    assert call["headings"] is None
    assert call["snap_preventions"] == PICKUP_SNAP_PREVENTIONS  # never start on a flyover or highway

    # A pickup on a junction: the start moves a few metres into the chosen road (else the junction
    # point would belong to every road meeting there).
    at_node = next(c for c in r.snap_candidates(N[5], 5, for_pickup=True)
                   if c.road.oneway and c.s < 1.0)
    r.route_from(at_node, N[1])
    start = gh.calls[-1]["points"][0]
    assert 2.5 < haversine_m(start, N[5]) < 3.5
    assert at_node.road.polyline.project(start).lateral < 0.1


def test_hybrid_two_way_road_with_heading_asks_graphhopper_for_it(store):
    gh = FakeGH()
    r = HybridRouter(tiles=store, gh=gh)
    lane = next(c for c in r.snap_candidates(N[6], 40) if not c.road.oneway)
    r.route_from(lane, N[2], heading=270.0)
    assert gh.calls[-1]["headings"] == [270.0, None]
    r.route_from(lane, N[2])
    assert gh.calls[-1]["headings"] is None


def test_hybrid_drive_with_heading_starts_on_matching_carriageway(store):
    gh = FakeGH()
    r = HybridRouter(tiles=store, gh=gh)
    # GPS fix nearer the westbound carriageway, but travelling east
    r.drive((LAT + 0.00005, LNG + 0.004), N[2], heading=90.0)
    start = gh.calls[-1]["points"][0]
    assert abs(start[0] - (LAT + 0.0002)) < 1e-5  # the eastbound carriageway


def test_hybrid_drive_tries_a_tied_road_just_past_the_start_radius(store):
    """Without a heading every road about as near as the nearest is tried (as CorridorRouter.drive):
    also one a few metres past START_SNAP_M (here: Mathura Road at ~39 m, the lane at ~41 m)."""
    gh = FakeGH()
    r = HybridRouter(tiles=store, gh=gh)
    origin = (N[5][0] + 0.00035, N[5][1] + 0.00042)
    cands = r.snap_candidates(origin, 60)
    assert 35 < cands[0].lateral < 40 < cands[1].lateral < cands[0].lateral + 8
    r.drive(origin, N[2])
    assert len(gh.calls) == 2
    roads = {store.window(origin).snap(c["points"][0]).road.kind for c in gh.calls}
    assert roads == {"primary", "residential"}


def test_hybrid_drive_rejects_a_graphhopper_start_far_from_the_origin(store):
    """Far from any tile road GraphHopper snaps the start itself, with no distance limit (a point on the
    Yamuna floodplain got a route starting kilometres away). Such a route is no route."""
    class FarStart(FakeGH):
        def route(self, points, **kw):
            return super().route([(points[0][0] - 0.03, points[0][1])] + list(points[1:]), **kw)

    origin = (LAT - 0.0100, LNG + 0.0050)  # ~1.1 km south of Mathura Road: no tile road near
    assert not HybridRouter(tiles=store, gh=None).snap_candidates(origin, 100)
    assert HybridRouter(tiles=store, gh=FarStart()).drive(origin, N[2]) is None
    near = HybridRouter(tiles=store, gh=FakeGH()).drive(origin, N[2])  # starts at the origin: fine
    assert near is not None and haversine_m(near.polyline.coords[0], origin) < 1


def test_pickup_preventions_never_move_a_destination_off_a_highway(trunk_store):
    """GraphHopper applies snap_prevention to every point. A pickup never snaps onto a trunk road, but a
    rider going to a point on NH19 must not have their destination moved to some other road."""
    gh = FakeGH()
    r = HybridRouter(tiles=trunk_store, gh=gh)
    pickup = next(c for c in r.snap_candidates(N[6], 40, for_pickup=True) if c.road.kind == "residential")
    on_nh19 = ((N[1][0] + N[10][0]) / 2, N[1][1] + 0.00005)  # ~5 m off the trunk road
    r.route_from(pickup, on_nh19)
    call = gh.calls[-1]
    assert call["points"][-1] == on_nh19
    assert not {"trunk", "motorway"} & set(call["snap_preventions"])
    assert {"bridge", "tunnel"} <= set(call["snap_preventions"])  # GraphHopper's defaults still hold
    r.route_from(pickup, N[2])  # a destination on an ordinary road: the pickup keeps every prevention
    assert gh.calls[-1]["snap_preventions"] == PICKUP_SNAP_PREVENTIONS


def test_route_from_prefetches_only_the_nearest_candidates(store):
    gh = FakeGH()
    r = HybridRouter(tiles=store, gh=gh)
    cands = r.snap_candidates(N[5], 400, for_pickup=True)
    assert len(cands) > PREFETCH_MAX
    r.route_from(cands[0], N[1])
    # The nearest PREFETCH_MAX side by side (cands[0] among them), then cands[0] itself: FakeGH has no cache.
    assert len(gh.calls) == PREFETCH_MAX + 1
    near = {c.road.id for c in cands[:PREFETCH_MAX]}
    assert {store.window(N[5]).snap(c["points"][0]).road.id for c in gh.calls} <= near


def test_hybrid_falls_back_to_tile_routing_when_graphhopper_is_down(store):
    r = HybridRouter(tiles=store, gh=FakeGH(up=False))
    # From the lane to the west end: east on the lane's carriageway is one-way, so the route must go
    # down the lane, east, round the U-turn gap at 4-1 and back west.
    route = r.drive(N[7], N[2])
    assert route is not None
    lngs = [c[1] for c in route.polyline.coords]
    assert max(lngs) > LNG + 0.0095  # went round via the east U-turn gap
    assert route.duration_s > 0 and route.road_id != UNNAMED_ROUTE_LABEL

    no_gh = HybridRouter(tiles=store, gh=None)
    assert no_gh.drive(N[7], N[2]).distance_m == pytest.approx(route.distance_m, rel=1e-6)


def test_hybrid_points_merge_curated_and_tile_places(store):
    from app.engine.routing import NamedPoint

    curated = CorridorRouter(points=[NamedPoint(name="Sector 15 Market", point=(N[7][0] + 0.0002, N[7][1]))])
    r = HybridRouter(tiles=store, gh=None, curated=curated)
    names = [p.name for p, _ in r.points_near(N[7], 500)]
    assert names.count("Sector 15 Market") == 1  # the curated one wins, no duplicate
    assert [p.name for p in r.points] == ["Sector 15 Market"]


def test_points_near_dedups_2000_places_fast():
    """places_near returns up to 2000 rows (PLACE_QUERY_LIMIT) in a dense area: deduplicating them by
    name must not compare every pair (it took ~575 ms)."""
    from app.engine.routing import NamedPoint

    here = (LAT, LNG)
    rows = []
    for i in range(2000):  # a 50 x 40 grid, ~110 m x ~100 m apart; many repeated names
        p = (LAT + (i % 50) * 0.001, LNG + (i // 50) * 0.001)
        name = "Bus Stop" if i % 10 == 0 else f"Place {i % 600}"
        rows.append((NamedPoint(name=name, point=p), haversine_m(here, p)))
    rows.sort(key=lambda x: x[1])
    curated = CorridorRouter(points=[NamedPoint(name=" place 7", point=(LAT + 0.007, LNG + 0.0005))])

    class _Tiles:
        def covers(self, point):
            return True

        def places_near(self, point, radius_m):
            return list(rows)

    def reference():  # the old pairwise rule
        found = list(curated.points_near(here, 1e9))
        for p, d in rows:
            if not any(q.name.strip().lower() == p.name.strip().lower() and haversine_m(q.point, p.point) < SAME_PLACE_M
                       for q, _ in found):
                found.append((p, d))
        found.sort(key=lambda x: x[1])
        return found

    r = HybridRouter(tiles=_Tiles(), gh=None, curated=curated)
    took = []
    for _ in range(3):
        t0 = time.perf_counter()
        got = r.points_near(here, 1e9)
        took.append(time.perf_counter() - t0)
    assert [(p.name, p.point) for p, _ in got] == [(p.name, p.point) for p, _ in reference()]
    assert 100 < len(got) < 2000  # bus stops within SAME_PLACE_M of a listed one are dropped
    sevens = [p.point for p, _ in got if p.name.strip().lower() == "place 7"]
    assert (LAT + 0.007, LNG + 0.0005) in sevens and (LAT + 7 * 0.001, LNG + 0 * 0.001) not in sevens  # curated wins
    assert min(took) < 0.05, f"{min(took) * 1000:.0f} ms"


async def test_pilot_routes_use_their_vehicle_profile(client, clock, monkeypatch, store):
    """Bikes and scooters are routed as two_wheeler (no expressways), at go-live and on a reroute."""
    from app.engine.geo import Polyline
    from tests.sim import Sim

    gh = FakeGH()
    monkeypatch.setattr(routing, "_provider", HybridRouter(tiles=store, gh=gh))
    sim = Sim(client, clock, monkeypatch)
    road = Polyline([N[3], N[5], N[9], N[4]])  # Mathura Road eastbound
    scooter = await sim.pilot("Sana", at_m=0, road=road, to=N[4], vehicle="scooter")
    assert gh.calls[-1]["profile"] == "two_wheeler"
    for lng in (N[7][1], N[7][1] + 0.0003, N[7][1] + 0.0006):  # down the lane, ~300 m off the route
        await scooter.send_fix(20, position=(N[7][0], lng))
    assert scooter.last_fix_result["route_version"] == 2  # rerouted...
    assert gh.calls[-1]["profile"] == "two_wheeler"  # ...still as a two-wheeler
    await sim.pilot("Kabir", at_m=0, road=road, to=N[4], vehicle="car")
    assert gh.calls[-1]["profile"] == "car"


def test_hybrid_outside_tiles_uses_curated_network(store):
    from app.engine.corridors import BIDHOLI, KANDOLI_CHOWK, upes_router

    upes = upes_router()
    r = HybridRouter(tiles=store, gh=FakeGH(), curated=upes)
    route = r.drive(KANDOLI_CHOWK, BIDHOLI)  # the test tiles hold Faridabad only
    assert route is not None and route.distance_m == pytest.approx(upes.drive(KANDOLI_CHOWK, BIDHOLI).distance_m)


def test_hybrid_plans_a_pickup_in_a_lane(store):
    """riders.plan_pickups works unchanged on the hybrid router (lane pickup, place label)."""
    from app.interception import riders

    saved = routing._provider
    routing.set_routing_provider(HybridRouter(tiles=store, gh=None))
    try:
        here = (N[6][0], N[6][1] - 0.0008)  # standing in the lane
        options = riders.plan_pickups({"lat": here[0], "lng": here[1]}, {"lat": N[2][0], "lng": N[2][1]})
    finally:
        routing.set_routing_provider(saved)
    first = options[0]["pickup"]
    assert haversine_m(here, (first["lat"], first["lng"])) < 20
    assert "Sector 15 Market" in first["name"] or "lane" in first["name"].lower()


def test_join_routes():
    a = FakeGH().route([(LAT, LNG), (LAT, LNG + 0.001)])
    b = FakeGH().route([(LAT, LNG + 0.001), (LAT + 0.001, LNG + 0.001)])
    j = join_routes([a, b])
    assert j.distance_m == pytest.approx(a.distance_m + b.distance_m, rel=1e-4)  # local projections differ slightly
    assert j.duration_s == pytest.approx(a.duration_s + b.duration_s, rel=1e-6)


# ---------------------------------------------------------------- provider selection

def test_provider_selection(monkeypatch, tiles_path, tmp_path):
    monkeypatch.setenv("GRAPHHOPPER_URL", "http://127.0.0.1:9")  # nothing listens there
    monkeypatch.delenv("HITCHR_ROUTER", raising=False)
    assert isinstance(routing.make_routing_provider(), CorridorRouter)

    monkeypatch.setenv("HITCHR_ROUTER", "hybrid")
    monkeypatch.setenv("HITCHR_TILES", str(tmp_path / "missing.sqlite"))
    assert isinstance(routing.make_routing_provider(), CorridorRouter)  # warns, serves curated networks

    monkeypatch.setenv("HITCHR_TILES", str(tiles_path))
    p = routing.make_routing_provider()
    assert isinstance(p, HybridRouter) and p.describe()["graphhopper_up"] is False
    assert p.drive(N[7], N[2]) is not None  # Python routing on the tiles


# ---------------------------------------------------------------- live (GraphHopper + real tiles)

LIVE_TIMING_S = 0.3
EXAMPLES = {  # (from, to)
    "Faridabad Sector 15 -> Connaught Place": ((28.3960, 77.3260), (28.6315, 77.2167)),
    "Faridabad -> Gurugram Cyber City": ((28.4089, 77.3178), (28.4950, 77.0890)),
    "Faridabad sector lane -> main road": ((28.3985, 77.3215), (28.3962, 77.3122)),
    "Dehradun Clock Tower -> UPES Bidholi": ((30.3243, 78.0418), (30.4166, 77.9677)),
}


@pytest.fixture(scope="module")
def live():
    from app.config import load_routing_settings

    rs = load_routing_settings()
    gh = GraphHopperClient(rs.graphhopper_url)
    if not Path(rs.tiles_path).is_file() or not gh.healthy():
        pytest.skip("GraphHopper not running or no road tiles (scripts/setup_router.ps1, router.ps1 -Action start)")
    from app.engine.corridors import all_networks_router

    router = HybridRouter(tiles=TileStore(rs.tiles_path), gh=gh, curated=all_networks_router())
    for a, b in EXAMPLES.values():  # warm GraphHopper's JIT right after a start (first requests are slow)
        router.drive(b, a)
        router.drive(b, a, heading=0.0)
    return router


@pytest.mark.parametrize("name", list(EXAMPLES))
def test_live_route_and_pickup_plan_fast(live, name):
    from app.interception import riders

    a, b = EXAMPLES[name]
    saved = routing._provider
    routing.set_routing_provider(live)
    try:
        riders.plan_pickups({"lat": a[0], "lng": a[1]}, {"lat": b[0], "lng": b[1]})  # warm the tiles
        live.gh._cache.clear()
        t0 = time.perf_counter()
        route = live.drive(a, b)
        options = riders.plan_pickups({"lat": a[0], "lng": a[1]}, {"lat": b[0], "lng": b[1]})
        took = time.perf_counter() - t0
    finally:
        routing.set_routing_provider(saved)
    assert route is not None and options
    assert route.distance_m >= haversine_m(a, b) * 0.95
    assert took < LIVE_TIMING_S, f"{name}: {took * 1000:.0f} ms"
