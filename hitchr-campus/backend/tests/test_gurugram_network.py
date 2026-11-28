"""Gurugram Sector 43: a directed city grid (OpenStreetMap). Pure routing tests plus field-style
scenarios on Golf Course Road, whose two one-way carriageways run ~40 m apart either side of the
Rapid Metro at Sector 42/43 station."""
import re
import time

import pytest

from app.db import db
from app.engine.corridors import default_corridor_router, gurugram_router
from app.engine.geo import angle_diff_deg, haversine_m
from app.interception.riders import best_pickup
from tests.sim import Sim, pt

R = gurugram_router()


def place(name):
    return next(p.point for p in R.points if p.name == name)


STATION = place("Sector 42/43 Metro Station")  # on the southbound carriageway
NORTH = place("DLF Phase 1 Metro Station")
SOUTH = place("Sector 53/54 Metro Station")


def carriageways_at(point):
    """The two Golf Course Road carriageways near a point: (southbound, northbound) snaps."""
    gcr = [c for c in R.snap_candidates(point, 60, for_pickup=True) if c.road.group == "Golf Course Road"]
    sb = next(c for c in gcr if angle_diff_deg(c.road.polyline.bearing_at(c.s), 180) < 45)
    nb = next(c for c in gcr if angle_diff_deg(c.road.polyline.bearing_at(c.s), 0) < 45)
    return sb, nb


SB, NB = carriageways_at(STATION)
MEDIAN = ((SB.point[0] + NB.point[0]) / 2, (SB.point[1] + NB.point[1]) / 2)


# ---------------------------------------------------------------- network


def test_network_shape():
    assert len(R.roads) > 2000
    assert sum(r.oneway for r in R.roads) > 500
    assert any(not r.pickup_ok for r in R.roads)  # flyovers / underpasses / slip roads
    assert 25 < haversine_m(SB.point, NB.point) < 60


MAPPLS_POINTS = {  # the exact coordinates the Mappls routes below were requested between
    "Genpact Chowk": (28.450549, 77.098774),
    "Sector 42/43 bus stop": (28.456854, 77.097286),
    "Millennium City Centre bus stop": (28.459729, 77.07404),
    "DLF Galleria": (28.467763, 77.082046),
}


def test_routes_match_mappls():
    # Measured with the Mappls routing API on 2026-11-28 between the same points.
    for a, b, mappls_m in [("Genpact Chowk", "Sector 42/43 bus stop", 2144),
                           ("Sector 42/43 bus stop", "Genpact Chowk", 897),
                           ("Sector 42/43 bus stop", "Millennium City Centre bus stop", 4482),
                           ("DLF Galleria", "Millennium City Centre bus stop", 2051)]:
        route = R.drive(MAPPLS_POINTS[a], MAPPLS_POINTS[b])
        assert route is not None
        assert abs(route.distance_m - mappls_m) / mappls_m < 0.05, (a, b, route.distance_m)


def test_one_way_roads_are_only_driven_forwards():
    names = ["Sector 42/43 Metro Station", "Genpact Chowk", "Khushboo Chowk", "DLF Galleria", "Ardee Mall",
             "Millennium City Centre Gurugram Metro Station", "Sector 53/54 Metro Station"]
    checked = 0
    for a in names:
        for b in names:
            if a == b:
                continue
            sa, sb = R.snap(place(a)), R.snap(place(b))
            legs = R._network_legs(sa, sb) if sa.road.id != sb.road.id else [(sa.road, sa.s, sb.s)]
            assert legs, (a, b)
            for road, s0, s1 in legs:
                if road.oneway:
                    assert s1 >= s0 - 1e-6, (a, b, road.id, road.name)
                checked += 1
    assert checked > 100


def test_behind_on_a_one_way_road_goes_round_the_block():
    ahead, behind = SB.road.polyline.point_at(SB.s), SB.road.polyline.point_at(max(0.0, SB.s - 30))
    route = R.drive(ahead, behind)  # 30 m back up a one-way carriageway
    assert route is not None and route.distance_m > 300


def test_heading_picks_the_right_carriageway():
    # A GPS fix between the carriageways (the underpass mainline runs in the middle here).
    near_nb = (NB.point[0] + (SB.point[0] - NB.point[0]) * 0.4, NB.point[1] + (SB.point[1] - NB.point[1]) * 0.4)
    for heading in (0, 180):
        snap = R.snap(near_nb, heading=heading)
        assert angle_diff_deg(snap.road.polyline.bearing_at(snap.s), heading) < 45


LAYERED = re.compile(r"underpass|flyover|elevated|overpass", re.I)


def test_pickups_never_on_flyovers_or_underpasses():
    layered = [r for r in R.roads if LAYERED.search(r.name)]
    assert layered and not any(r.pickup_ok for r in layered)
    for r in layered:
        mid = r.polyline.point_at(r.polyline.length / 2)
        assert all(c.road.pickup_ok for c in R.snap_candidates(mid, 50, for_pickup=True))
    roads = {r.id: r for r in R.roads}
    for p in R.points:
        assert roads[p.road_id].pickup_ok and not LAYERED.search(roads[p.road_id].name), p.name


def test_golf_course_road_mainline_survives_the_bbox_edge():
    # The signal-free carriageways leave the box at its north edge; they used to be cut as dead ends.
    for heading in (0, 180):
        mainline = [r for r in R.roads if r.oneway and "Golf Course Road" in r.name and not r.pickup_ok
                    and any(28.455 < lat < 28.470 for lat, _ in r.polyline.coords)
                    and angle_diff_deg(r.polyline.bearing_at(r.polyline.length / 2), heading) < 45]
        assert sum(r.polyline.length for r in mainline) > 800, heading


def test_starting_on_a_junction_doesnt_go_round_the_block():
    # Every road meeting at a junction ties; a one-way slip road starting there used to win the tie
    # and force a loop. drive() must be as good as the best of the tied roads.
    checked = 0
    for r in R.roads[::40]:
        node = r.polyline.coords[0]
        tied = [c for c in R.snap_candidates(node, 5) if c.lateral < 0.5]
        if len(tied) < 3 or not any(c.road.oneway for c in tied):
            continue
        route = R.drive(node, NORTH)
        options = [x for x in (R.route_from(c, NORTH) for c in tied) if x is not None]
        if route is None or not options:
            continue
        assert route.duration_s <= min(o.duration_s for o in options) + 1.0
        checked += 1
    assert checked > 10


def test_destination_on_a_junction_is_reachable_from_every_road():
    for r in [r for r in R.roads if r.oneway][::60]:
        end = r.polyline.coords[-1]
        route = R.drive(SOUTH, end)
        if route is None:
            continue
        straight = haversine_m(SOUTH, end)
        assert route.distance_m < 3 * straight + 1500, (r.id, route.distance_m, straight)


def test_known_heading_turns_round_only_when_it_pays(monkeypatch):
    # A moving pilot on a two-way road: the route may start with a U-turn only if carrying on is
    # slower by more than the U-turn penalty (before the fix, half of all reroutes started backwards).
    import app.engine.routing as routing
    started_backwards = checked = 0
    for r in R.roads:
        if r.oneway or r.polyline.length < 150 or checked >= 60:
            continue
        s = r.polyline.length / 2
        heading = r.polyline.bearing_at(s)
        route = R.drive(r.polyline.point_at(s), NORTH, heading=heading)
        if route is None or route.distance_m < 100:
            continue
        checked += 1
        if angle_diff_deg(route.polyline.bearing_at(3), heading) > 90:
            started_backwards += 1
            with monkeypatch.context() as m:
                m.setattr(routing, "U_TURN_PENALTY_S", 1e6)
                onwards = R.route_from(R.snap(r.polyline.point_at(s), heading=heading), NORTH, heading=heading)
            assert onwards is None or onwards.duration_s >= route.duration_s + routing.U_TURN_PENALTY_S - 1
    assert checked >= 40 and started_backwards < checked // 2


def test_destination_beside_an_underpass_ends_on_the_surface_road():
    hits = 0
    for r in [r for r in R.roads if not r.pickup_ok and LAYERED.search(r.name)]:
        pin = r.polyline.point_at(r.polyline.length / 2)
        surface = R.snap_candidates(pin, 25, for_pickup=True)
        if surface:
            assert R.destination_snaps(pin)[0].road.pickup_ok
            hits += 1
    assert hits > 3


def test_rider_on_the_median_waits_on_the_carriageway_going_their_way():
    north_snap, north_bearing, _ = best_pickup(R, MEDIAN, NORTH, walk_from=MEDIAN)
    south_snap, south_bearing, _ = best_pickup(R, MEDIAN, SOUTH, walk_from=MEDIAN)
    assert north_snap.road.id == NB.road.id and angle_diff_deg(north_bearing, 0) < 45
    assert south_snap.road.id == SB.road.id and angle_diff_deg(south_bearing, 180) < 45


def test_rider_on_the_wrong_side_is_told_to_cross():
    snap, bearing, other_side = best_pickup(R, STATION, NORTH, walk_from=STATION)  # standing on the southbound side
    assert snap.road.id == NB.road.id and other_side


def test_far_carriageway_is_considered_even_with_many_roads_nearby():
    # Rider on the northbound side wanting to go south: lanes and junction pieces crowd the nearest
    # few candidates; the southbound carriageway must still be found.
    here = (28.454105, 77.097599)
    snap, bearing, other_side = best_pickup(R, here, SOUTH, walk_from=here)
    assert angle_diff_deg(bearing, 180) < 45 and other_side


def test_destination_off_the_network_still_faces_the_right_way():
    cyber_hub = (28.4950, 77.0890)  # north, outside the area
    snap, bearing, _ = best_pickup(R, STATION, cyber_hub, walk_from=STATION)
    assert angle_diff_deg(bearing, 0) < 45
    assert not snap.road.oneway or angle_diff_deg(snap.road.polyline.bearing_at(snap.s), bearing) < 45


def test_next_piece_of_road_is_not_the_other_side():
    # UPES Kandoli Chowk is an undivided T: walking to the Pondha arm isn't "crossing the road".
    from app.engine.corridors import KANDOLI_CHOWK, PONDHA, upes_router
    upes = upes_router()
    here = (KANDOLI_CHOWK[0] - 50 / 111_320, KANDOLI_CHOWK[1] + 20 / 97_900)
    assert best_pickup(upes, here, PONDHA, walk_from=here)[2] is False


def test_routing_is_fast_enough_for_the_api():
    router = default_corridor_router()  # UPES + Gurugram together
    names = ["Genpact Chowk", "Khushboo Chowk", "DLF Galleria", "Ardee Mall", "Sector 53/54 Metro Station"]
    started = time.perf_counter()
    for a in names:
        for b in names:
            if a != b:
                assert router.drive(place(a), place(b)) is not None
    assert time.perf_counter() - started < 3.0  # 20 routes


# ---------------------------------------------------------------- scenarios (real API + matcher)


@pytest.fixture
def sim(client, clock, monkeypatch):
    return Sim(client, clock, monkeypatch)


async def _stopped(pilot):
    return pilot.mode == "stopped"


async def test_golf_course_road_pickup_end_to_end(sim):
    """Rider at Sector 42/43 metro (southbound side) wants DLF Phase 1 (north). The pickup moves to
    the northbound carriageway; a northbound pilot from Sector 53/54 is offered, stops, picks up."""
    rider = await sim.rider("Riya", at=STATION, to=NORTH, dest_name="DLF Phase 1 Metro")
    wait = await rider.wait()
    pickup = (wait["pickup"]["lat"], wait["pickup"]["lng"])
    assert "other side of the road" in wait["pickup"]["name"]
    assert haversine_m(pickup, NB.point) < 15

    road = R.drive(SOUTH, NORTH).polyline
    pickup_s = road.project(pickup).s
    assert road.project(pickup).lateral < 5 and 800 < pickup_s < 2500
    pilot = await sim.pilot("Arjun", at_m=0, road=road, to=NORTH, dest_name="DLF Phase 1 Metro", speed_kmh=30)

    assert await sim.run(240, until=pilot.open_offer)
    pilot.stop_at(pickup_s)
    await sim.run(400, until=lambda: _stopped(pilot))
    await sim.run(6)
    r = await pilot.accept_open_offer()
    assert r.status_code == 200, r.text
    ride_id = r.json()["id"]
    await sim.step()
    assert (await rider.ride())["state"] == "at_point"
    pin = (await rider.ride())["meet_pin"]
    assert (await pilot.ride_event(ride_id, "met", pin)).status_code == 200


async def test_gps_noise_cant_teleport_progress_onto_the_return_pass(sim):
    """Pilot on the southbound side heading north: the route goes south, turns, and comes back up the
    northbound side ~40 m away. A noisy fix nearer the return pass must not jump progress there."""
    road = R.drive(SB.point, NORTH).polyline
    back = road.project(NB.point, s_min=200)
    assert back.lateral < 15 and back.s > 500  # the route really does come back past here
    pilot = await sim.pilot("Arjun", at_m=0, road=road, to=NORTH, dest_name="DLF Phase 1 Metro", speed_kmh=30)
    noisy = (SB.point[0] + (NB.point[0] - SB.point[0]) * 0.7, SB.point[1] + (NB.point[1] - SB.point[1]) * 0.7)
    sim.clock.advance(3)
    await pilot.send_fix(30, position=noisy)
    session = await db.pilot_sessions.find_one({"id": pilot.session_id})
    assert session["progress_m"] < 150 and session.get("route_version", 1) == 1


async def test_rider_going_the_other_way_is_not_offered(sim):
    rider = await sim.rider("Sara", at=MEDIAN, to=SOUTH, dest_name="Sector 53/54 Metro")
    road = R.drive(SOUTH, NORTH).polyline
    pilot = await sim.pilot("Arjun", at_m=0, road=road, to=NORTH, dest_name="DLF Phase 1 Metro", speed_kmh=30)
    await sim.run(60)
    assert await pilot.open_offer() is None
    assert (await rider.opportunities())["opportunities"] == []


async def test_plan_offers_landmarks_in_gurugram(sim):
    rider = await sim.rider("Riya", at=MEDIAN, to=NORTH)
    r = await rider.post("/rider/plans", {"location": pt(MEDIAN), "destination": pt(NORTH)})
    assert r.status_code == 200, r.text
    first = r.json()["options"][0]
    assert first["pickup"]["name"].startswith("Near Sector 42/43")
    assert first["pickup"]["road_id"] == NB.road.id
