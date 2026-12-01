"""Gurugram Sector 43: a directed city grid (OpenStreetMap). Pure routing tests plus field-style
scenarios on Golf Course Road, whose two one-way carriageways run ~40 m apart either side of the
Rapid Metro at Sector 42/43 station."""
import re
import time
from datetime import timedelta

import pytest

from app.db import db
from app.engine import routing
from app.engine.corridors import default_corridor_router, gurugram_router
from app.engine.geo import angle_diff_deg, haversine_m
from app.engine.matching import Candidate, evaluate
from app.engine.routing import UNNAMED_ROUTE_LABEL, _route_from_legs, corridor_from_points, is_generic_road_name
from app.interception import riders
from app.interception.intercepts import announce_text
from app.interception.pilots import pilot_view
from app.interception.riders import best_pickup
from tests.sim import Sim, SimRider, pt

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


# ---------------------------------------------------------------- labels (unnamed OSM roads)


@pytest.mark.parametrize("name", ["residential", "Residential", "tertiary_link", "Tertiary link", "secondary link",
                                  "living street", "living_street", "SERVICE", "road", "motorway_link", "", None])
def test_generic_road_names(name):
    assert is_generic_road_name(name)


@pytest.mark.parametrize("name", ["Golf Course Road", "Sector Road", "Service Road", "Flyover", "Link Road",
                                  "Bhauwala Road: Kandoli Chowk ↔ Pondha", "kandoli-arm"])
def test_real_road_names(name):
    assert not is_generic_road_name(name)


def test_route_labels_skip_unnamed_roads():
    # Field test 2026-11-29: "secondary_link+Golf Course Road+tertiary_link+...".
    for a, b in [(SOUTH, NORTH), (NORTH, SOUTH), (place("Genpact Chowk"), place("DLF Galleria")),
                 (place("Ardee Mall"), NORTH)]:
        label = R.drive(a, b).road_id
        assert label and not any(is_generic_road_name(part) for part in label.split("+")), label
    lanes = [corridor_from_points(f"gur-x{i}", "residential", [(28.45, 77.08 + i * 0.001), (28.45, 77.081 + i * 0.001)],
                                  15, group="residential") for i in range(2)]
    route = _route_from_legs([(r, 0.0, r.polyline.length) for r in lanes])
    assert route.road_id == UNNAMED_ROUTE_LABEL


def test_pickup_on_an_unnamed_road_is_never_called_residential(monkeypatch):
    # Field test 2026-11-29: "residential (where you are)".
    monkeypatch.setattr(routing, "_provider", R)
    roads = {r.id: r for r in R.roads}
    labels = []
    for r in [r for r in R.roads if r.name == "residential" and r.pickup_ok][::60]:
        here = r.polyline.point_at(r.polyline.length / 2)
        name = riders.plan_pickups(pt(here), pt(NORTH))[0]["pickup"]["name"]
        labels.append(name.split(" (")[0])
        assert not is_generic_road_name(labels[-1]), name
    assert "This lane" in labels
    # A lane with no place within 80 m but one within 250 m is named after that place.
    lane = (28.453343, 77.08363)  # residential road ~120 m from ROF Portico
    first = riders.plan_pickups(pt(lane), pt(NORTH))[0]["pickup"]
    assert is_generic_road_name(roads[first["road_id"]].name)
    assert first["name"].startswith("Near ROF Portico")


def test_announce_never_names_an_unnamed_road():
    cand = Candidate(True, along_m=210)
    for name in ("residential (walk about 50 m)", "This lane (where you are)", "This road (walk about 40 m)",
                 "tertiary link"):
        text = announce_text(cand, {"pickup": {"name": name}, "destination": {"name": "DLF Phase 1 Metro"}})
        assert text == "Rider waiting 200 metres ahead, going towards DLF Phase 1 Metro.", text
    text = announce_text(cand, {"pickup": {"name": "Sector 42/43 Metro Station"}, "destination": {}})
    assert text == "Rider waiting 200 metres ahead at Sector 42/43 Metro Station."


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


# ---------------------------------------------------------------- rider's view of an open offer


NB_ROAD = R.drive(SOUTH, NORTH).polyline  # northbound pilots pass the Sector 42/43 station on its NB side


async def _wait_at_station(sim, here):
    """Rider standing at `here` picks the named option "Sector 42/43 Metro Station" (a walk away)."""
    user, token = await sim._user("Riya")
    rider_headers = {"Authorization": f"Bearer {token}"}
    r = await sim.client.post("/api/v1/rider/plans", json={"location": pt(here), "destination": pt(NORTH)},
                              headers=rider_headers)
    assert r.status_code == 200, r.text
    option = next(o for o in r.json()["options"] if o["pickup"]["name"] == "Sector 42/43 Metro Station")
    r = await sim.client.post("/api/v1/rider/waits", headers=rider_headers,
                              json={"location": pt(here), "destination": pt(NORTH, name="DLF Phase 1 Metro"),
                                    "pickup": option["pickup"]})
    assert r.status_code == 200, r.text
    return SimRider(sim, user, token, r.json()), option


async def _rider_fix(rider, at):
    r = await rider.post(f"/rider/waits/{rider.wait_id}/fixes", {"fix": pt(at, acc=8)})
    assert r.status_code == 200, r.text
    return r.json()


async def _reason(pilot, rider):
    """What a fresh evaluation says about this pilot for this rider right now."""
    session = await db.pilot_sessions.find_one({"id": pilot.session_id}, {"_id": 0})
    user = await db.users.find_one({"id": pilot.id}, {"_id": 0})
    return evaluate(pilot_view(session, user), riders.wait_view(await rider.wait())).reason


async def test_open_offer_keeps_pilot_on_riders_list(sim):
    """Field test 2026-11-29: the rider chose the station a ~100 s walk away and stayed where they were;
    as the pilot closed in, slack fell below SLACK_MIN_S and the rider saw "Dropped: cannot_make_it"
    twice while that pilot's offer was still open (and the pilot then accepted). While an offer is
    open the pilot stays on the rider's list with a live ETA; nothing is reported dropped."""
    pickup_guess = NB_ROAD.project(place("Sector 42/43 Metro Station")).s
    here = NB_ROAD.point_at(pickup_guess - 100)  # ~100 m south of the pickup, beside the road
    rider, option = await _wait_at_station(sim, here)
    wait = await rider.wait()
    assert 90 <= wait["walk_s"] <= 120 and wait["walk_s"] == option["walk_s"]
    pickup = (wait["pickup"]["lat"], wait["pickup"]["lng"])
    pickup_s = NB_ROAD.project(pickup).s
    assert NB_ROAD.project(pickup).lateral < 5 and 80 < pickup_s - NB_ROAD.project(here).s < 120

    pilot = await sim.pilot("Syed", at_m=0, road=NB_ROAD, to=NORTH, dest_name="DLF Phase 1 Metro", speed_kmh=30)
    for _ in range(80):
        await _rider_fix(rider, here)
        await sim.step()
        if await pilot.open_offer():
            break
    offer = await pilot.open_offer()
    assert offer and offer["wait_id"] == rider.wait_id
    pilot.stop_at(pickup_s - 85)  # pulls over beside the rider, short of the pickup point

    reasons = set()
    for _ in range(80):
        await _rider_fix(rider, here)
        await sim.step()
        reasons.add(await _reason(pilot, rider))
        opps = await rider.opportunities()
        mine = [o for o in opps["opportunities"] if o["pilot_session_id"] == pilot.session_id]
        assert mine and mine[0]["offer_state"] == "offered", opps
        assert opps["dropped"] == [] and opps["next_eta_s"] is not None
        assert (await pilot.open_offer())["id"] == offer["id"]
        if pilot.mode == "stopped":
            break
    assert pilot.mode == "stopped"
    assert "cannot_make_it" in reasons  # the case being tested really happened: slack < SLACK_MIN_S
    assert (await rider.wait())["live_walk_s"] >= 80  # the rider is still ~100 m from the pickup

    await _rider_fix(rider, here)
    await sim.run(6)
    assert (await rider.opportunities())["dropped"] == []
    r = await pilot.accept_open_offer()
    assert r.status_code == 200, r.text
    wait = await rider.wait()
    assert wait["state"] == "matched" and wait["dropped"] == []


@pytest.mark.parametrize("during_last_tick", [False, True])
async def test_declined_offer_drops_pilot_with_the_offers_reason(sim, during_last_tick):
    pickup_guess = NB_ROAD.project(place("Sector 42/43 Metro Station")).s
    here = NB_ROAD.point_at(pickup_guess - 100)
    rider, _ = await _wait_at_station(sim, here)
    pickup_s = NB_ROAD.project(((await rider.wait())["pickup"]["lat"], (await rider.wait())["pickup"]["lng"])).s
    pilot = await sim.pilot("Syed", at_m=0, road=NB_ROAD, to=NORTH, dest_name="DLF Phase 1 Metro", speed_kmh=30)
    assert await sim.run(240, until=pilot.open_offer)
    # Close in until a fresh evaluation says "cannot_make_it": the open offer still holds the pilot.
    for _ in range(80):
        await sim.step()
        if await _reason(pilot, rider) == "cannot_make_it":
            break
    assert await _reason(pilot, rider) == "cannot_make_it" and NB_ROAD.project(pilot.position).s < pickup_s
    assert (await rider.opportunities())["dropped"] == []
    offer = await pilot.open_offer()
    assert (await pilot.post(f"/intercepts/{offer['id']}/decline")).status_code == 200
    if during_last_tick:  # declined while the last tick was still running: closed before its matched_at_tick
        at = (await rider.wait())["matched_at_tick"] - timedelta(seconds=1)
        await db.intercepts.update_one({"id": offer["id"]}, {"$set": {"closed_at": at}})
    await sim.step()
    opps = await rider.opportunities()
    assert pilot.session_id not in [o["pilot_session_id"] for o in opps["opportunities"]]
    assert [(d["pilot_session_id"], d["reason"]) for d in opps["dropped"]] == [(pilot.session_id, "pilot_declined")]


async def test_rider_at_the_pickup_has_no_walk_left(sim):
    """Planned walk ~100 s, but the rider walks to the pickup: their live walk is 0, so a pilot ~1 min
    away is still a match (with the planned walk it would be "cannot_make_it")."""
    pickup_guess = NB_ROAD.project(place("Sector 42/43 Metro Station")).s
    here = NB_ROAD.point_at(pickup_guess - 100)
    rider, option = await _wait_at_station(sim, here)
    wait = await rider.wait()
    planned = wait["walk_s"]
    pickup = (wait["pickup"]["lat"], wait["pickup"]["lng"])
    pickup_s = NB_ROAD.project(pickup).s

    assert (await _rider_fix(rider, here))["walk_s"] == pytest.approx(planned, abs=10)  # not there yet
    at_pickup = NB_ROAD.point_at(pickup_s - 15)  # standing at the pickup (within the at-point radius)
    assert (await _rider_fix(rider, at_pickup))["walk_s"] == 0
    wait = await rider.wait()
    assert wait["walk_s"] == planned and wait["live_walk_s"] == 0  # planned walk kept as it was
    opps = await rider.opportunities()
    assert opps["walk_s"] == 0 and opps["planned_walk_s"] == planned

    pilot = await sim.pilot("Syed", at_m=pickup_s - 600, road=NB_ROAD, to=NORTH, dest_name="DLF Phase 1 Metro",
                            speed_kmh=30)
    session = await db.pilot_sessions.find_one({"id": pilot.session_id}, {"_id": 0})
    pv = pilot_view(session, await db.users.find_one({"id": pilot.id}, {"_id": 0}))
    planned_view = riders.wait_view({**wait, "live_walk_at": None})
    assert planned_view.walk_s == planned and evaluate(pv, planned_view).reason == "cannot_make_it"
    live = evaluate(pv, riders.wait_view(wait))
    assert live.eligible and live.eta_s < planned

    await _rider_fix(rider, at_pickup)
    await sim.step()
    assert await pilot.open_offer(), "offered: the rider is already at the pickup"
    for _ in range(10):
        await _rider_fix(rider, at_pickup)
        await sim.step()
        assert await _reason(pilot, rider) != "cannot_make_it"
        if pickup_s - NB_ROAD.project(pilot.position).s < 120:
            break

    # Without fresh fixes the matcher goes back to the planned walk.
    sim.clock.advance(riders.LIVE_WALK_FRESH_S + 1)
    assert riders.current_walk_s(await rider.wait()) == planned
