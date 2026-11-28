"""Pure engine tests: geometry, routing on the UPES network, pair evaluation. No database."""
import pytest

from app.engine.corridors import BIDHOLI, KANDOLI, KANDOLI_CHOWK, PONDHA, upes_router, upes_through_road
from app.engine.geo import Polyline, angle_diff_deg, bearing_deg, haversine_m
from app.engine.matching import PilotView, WaitView, evaluate, locate_pickup, p_reach

ROUTER = upes_router()  # UPES-only: these tests check its exact shape
ROAD = upes_through_road()  # Pondha → Kandoli Chowk → Bidholi


def test_haversine_and_bearing():
    a, b = (30.0, 78.0), (30.01, 78.0)
    assert 1100 < haversine_m(a, b) < 1120
    assert angle_diff_deg(bearing_deg(a, b), 0) < 0.5
    assert angle_diff_deg(350, 10) == 20


def test_projection_and_point_at_roundtrip():
    poly = ROAD.polyline
    assert 5300 < poly.length < 5600  # OSM: 2091 m + 3371 m
    for s in (0, 1000, 3333, poly.length):
        pt = poly.point_at(s)
        pr = poly.project(pt)
        assert abs(pr.s - s) < 1.0 and pr.lateral < 0.5


def test_projection_window_avoids_earlier_pass():
    # Out-and-back route: the same physical point appears twice.
    out = [(30.0, 78.0), (30.01, 78.0)]
    poly = Polyline(out + [(30.0, 78.0001)])
    mid = (30.005, 78.0)
    assert poly.project(mid).s < 600
    assert poly.project(mid, s_min=1200).s > 1500


def test_slice_reverses():
    poly = ROAD.polyline
    rev = poly.slice(poly.length, 0)
    assert abs(rev.length - poly.length) < 1
    assert haversine_m(rev.coords[0], BIDHOLI) < 1


def test_corridor_router_drive_both_directions():
    north = ROUTER.drive(PONDHA, BIDHOLI)
    south = ROUTER.drive(BIDHOLI, KANDOLI)
    assert north and south
    assert abs(north.distance_m - ROAD.polyline.length) < 1
    shared = ROAD.polyline.point_at(3000)  # on the Bidholi arm, used by both trips
    assert angle_diff_deg(north.polyline.project(shared).bearing, south.polyline.project(shared).bearing) > 170
    assert north.duration_s == pytest.approx(north.distance_m / ROAD.speed_mps, rel=1e-4)
    assert ROUTER.drive((28.6, 77.2), BIDHOLI) is None  # Delhi isn't on this corridor


def test_network_routes_through_kandoli_chowk():
    # Campus to campus: Kandoli → Chowk → Bidholi. Mappls measures this trip at 3.9 km.
    trip = ROUTER.drive(KANDOLI, BIDHOLI)
    assert trip and 3700 < trip.distance_m < 4000
    assert trip.road_id == "kandoli-arm+bidholi-arm"
    assert trip.polyline.project(KANDOLI_CHOWK).lateral < 1  # passes through the junction
    # Pondha → Kandoli never touches the Bidholi arm.
    side = ROUTER.drive(PONDHA, KANDOLI)
    assert side and side.distance_m < 2600 and "bidholi-arm" not in side.road_id
    # Durations add up across legs.
    assert trip.duration_s == pytest.approx(trip.distance_m / ROUTER.roads[0].speed_mps, rel=1e-3)
    # Same arm still slices directly.
    assert ROUTER.drive(BIDHOLI, ROAD.polyline.point_at(3000)).road_id == "bidholi-arm"


def test_named_points_are_on_the_road():
    assert len(ROUTER.points) == 9
    for p in ROUTER.points:
        assert ROUTER.snap(p.point).lateral < 1, p.name
    near = ROUTER.points_near(KANDOLI_CHOWK, 60)
    assert [p.name for p, _ in near][:2] == ["Kandoli Chowk", "Kandoli Chowk bus stand"]


def test_pickup_at_the_chowk_serves_pilots_from_both_arms():
    to_bidholi = ROUTER.drive(KANDOLI_CHOWK, BIDHOLI)
    bearing = to_bidholi.polyline.bearing_at(0)
    for origin in (PONDHA, KANDOLI):
        route = ROUTER.drive(origin, BIDHOLI)
        where, _ = locate_pickup(route, 0, KANDOLI_CHOWK, bearing)
        assert where == "ahead", origin


def _pilot(progress=0.0, speed=None, **kw):
    route = ROUTER.drive(PONDHA, BIDHOLI)
    base = dict(session_id="s1", user_id="p1", route=route, progress_m=progress, speed_mps=speed,
                fix_age_s=2, seats_free=1)
    base.update(kw)
    return PilotView(**base)


def _wait(at_s=3000.0, walk_s=60.0, dest=BIDHOLI, bearing=None):
    pt = ROAD.polyline.point_at(at_s)
    return WaitView(wait_id="w1", user_id="r1", pickup=pt,
                    pickup_bearing=ROAD.polyline.bearing_at(at_s) if bearing is None else bearing,
                    destination=dest, walk_s=walk_s)


def test_eligible_pilot_ahead():
    c = evaluate(_pilot(progress=1000, speed=9.7), _wait(at_s=3000))
    assert c.eligible and c.reason == "ok"
    assert 1990 < c.along_m < 2010
    assert 205 < c.eta_s < 240  # ~2 km: road model 30 km/h blended with observed 35 km/h
    assert c.progress > 0.9 and c.score > 0


@pytest.mark.parametrize(
    "pilot_kw,wait_kw,reason",
    [
        ({"progress": 3500}, {}, "passed"),
        ({"progress": 2950}, {}, "passed"),  # within AHEAD_MIN of the pickup counts as passed
        ({"fix_age_s": 25}, {}, "stale"),
        ({"seats_free": 0}, {}, "full"),
        ({}, {"bearing": 180.0}, "wrong_direction"),  # rider wants to go south
        ({"progress": 0}, {"walk_s": 900}, "cannot_make_it"),
        ({}, {"dest": PONDHA}, "wrong_direction"),
    ],
)
def test_ineligible_reasons(pilot_kw, wait_kw, reason):
    w = _wait(**wait_kw)
    if reason == "wrong_direction" and "dest" in wait_kw:
        w.pickup_bearing = 180.0
    assert evaluate(_pilot(**pilot_kw), w).reason == reason


def test_off_route_and_too_far():
    w = _wait()
    w.pickup = (30.39, 77.90)  # far west of the road
    assert evaluate(_pilot(), w).reason == "off_route"
    slow = _pilot(progress=0, speed=None)
    slow.route.durations = [d * 5 for d in slow.route.durations]  # crawling traffic
    assert evaluate(slow, _wait(at_s=5000, walk_s=10)).reason == "too_far"


def test_not_useful_when_destination_is_behind_the_route_end():
    # Rider at 1 km wants to go 4 km off-corridor to the west: the pilot barely helps.
    w = _wait(at_s=1000, dest=(30.37, 77.91))
    c = evaluate(_pilot(progress=0), w)
    assert c.reason == "not_useful"


def test_wait_window_lets_slower_walker_make_it():
    tight = evaluate(_pilot(progress=2500), _wait(at_s=3000, walk_s=120))
    assert tight.reason == "cannot_make_it"
    relaxed = evaluate(_pilot(progress=2500, wait_window_s=60), _wait(at_s=3000, walk_s=120))
    assert relaxed.eligible


def test_closer_feasible_pilot_scores_higher_than_risky_one():
    near = evaluate(_pilot(progress=1500), _wait(at_s=3000, walk_s=60))
    risky = evaluate(_pilot(progress=2500), _wait(at_s=3000, walk_s=60))  # ~51 s away, rider needs 60 s
    assert near.eligible and risky.eligible
    assert near.score > risky.score  # risky barely makes it: lower reach probability


def test_p_reach_monotonic():
    assert p_reach(-60) < p_reach(0) == 0.5 < p_reach(60)


def test_locate_pickup_direction_on_return_trip():
    south = ROUTER.drive(BIDHOLI, PONDHA)
    northbound_pickup = ROAD.polyline.point_at(3000)
    where, _ = locate_pickup(south, 0, northbound_pickup, ROAD.polyline.bearing_at(3000))
    assert where == "wrong_direction"
