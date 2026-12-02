"""Residential lanes are first-class (docs/LANES_AND_DETOURS.md).

Gurugram Sector 43 (OpenStreetMap): Sushant Lok's residential lanes (15 km/h) north of the
August Kranti Marg -> Golf Course Road corridor (25-30 km/h). A rider waits inside a lane; a pilot
driving the corridor makes a short detour (at most 3 min extra) to fetch them, and may drop a
rider inside their destination lane the same way.
"""
import time

import pytest

from app.db import db
from app.engine import detours, routing
from app.engine.corridors import gurugram_router
from app.engine.geo import haversine_m
from app.engine.matching import (
    MAX_DROPOFF_DETOUR_S,
    MAX_PICKUP_DETOUR_S,
    Candidate,
    PilotView,
    Route,
    WaitView,
    join_routes,
    slice_route,
)
from app.engine.routing import is_generic_road_name
from app.interception import matcher, riders
from app.interception.intercepts import announce_text, extra_time_text
from tests.sim import Sim, pt

R = gurugram_router()
WEST = (28.4497, 77.0780)  # August Kranti Marg
GENPACT = (28.450549, 77.098774)  # Genpact Chowk, on Golf Course Road
CORRIDOR = R.drive(WEST, GENPACT)  # ~2.4 km: August Kranti Marg -> Golf Course Road
LANE_NEAR = (28.451107, 77.085876)  # inside a lane ~150 m off the corridor (Paras Hospital)
LANE_FAR = (28.452348, 77.085173)  # deeper in, ~300 m off: a detour of ~3.5 min
LANE_HOME = (28.451123, 77.090854)  # a lane ~125 m off the corridor further east (drop-off)
ROF_LANE = (28.453343, 77.08363)  # residential lane near ROF Portico, ~450 m from any main road


@pytest.fixture(autouse=True)
def gurugram(monkeypatch):
    monkeypatch.setattr(routing, "_provider", R)
    detours.clear()
    yield
    detours.clear()


@pytest.fixture
def sim(client, clock, monkeypatch):
    return Sim(client, clock, monkeypatch)


def _wait_view(option, dest, wait_id="w1"):
    p = option["pickup"]
    return WaitView(wait_id, "rider", (p["lat"], p["lng"]), p["bearing"], dest, option["walk_s"])


def _pilot_view(progress_m=0.0, session_id="s1", route=CORRIDOR):
    return PilotView(session_id, "pilot", route, progress_m, 8.0, 0.0, 1)


# ---------------------------------------------------------------- pickup choice (pure)


def test_rider_inside_a_lane_waits_in_that_lane():
    options = riders.plan_pickups(pt(LANE_NEAR), pt(GENPACT))
    first = options[0]
    road = next(r for r in R.roads if r.id == first["pickup"]["road_id"])
    assert detours.is_lane_road(road) and first["in_lane"]
    assert first["walk_s"] <= 10 and "(where you are)" in first["pickup"]["name"]
    assert not is_generic_road_name(first["pickup"]["name"].split(" (")[0])

    # The busier road is an extra option, with an honest note; never the default.
    busier = [o for o in options if o["kind"] == "busier_road"]
    assert len(busier) == 1 and options.index(busier[0]) == 1
    b = busier[0]
    main = next(r for r in R.roads if r.id == b["pickup"]["road_id"])
    assert not detours.is_lane_road(main) and not b["in_lane"]
    assert b["note"].startswith("More pilots pass here,") and b["note"].endswith("min walk")
    assert 60 < b["walk_s"] < 300 and "walk about" in b["pickup"]["name"]
    assert not is_generic_road_name(b["pickup"]["name"].split(" (")[0])


def test_rider_deep_in_a_lane_is_not_moved_to_a_main_road():
    # ROF Portico: the nearest main road is ~450 m away. Before 2026-12-03 a 90 s "quiet road"
    # penalty pushed lane pickups towards busier roads; now the rider waits where they are.
    first = riders.plan_pickups(pt(ROF_LANE), pt(GENPACT))[0]
    assert first["in_lane"] and first["walk_s"] <= 10 and "(where you are)" in first["pickup"]["name"]
    assert first["pickup"]["name"].startswith("Near ROF Portico")


def test_rider_at_a_main_road_still_gets_the_carriageway_going_their_way():
    here = CORRIDOR.polyline.point_at(500)
    first = riders.plan_pickups(pt(here), pt(GENPACT))[0]
    road = next(r for r in R.roads if r.id == first["pickup"]["road_id"])
    assert not detours.is_lane_road(road) and not first["in_lane"]
    assert CORRIDOR.polyline.project((first["pickup"]["lat"], first["pickup"]["lng"])).lateral < 5


# ---------------------------------------------------------------- detour planning (pure)


def test_join_and_slice_routes_keep_timings():
    head = slice_route(CORRIDOR, 0, 800)
    tail = slice_route(CORRIDOR, 800, CORRIDOR.distance_m)
    joined = join_routes([head, tail])
    assert abs(joined.distance_m - CORRIDOR.distance_m) < 1.0
    assert abs(joined.duration_s - CORRIDOR.duration_s) < 1.0
    assert all(b >= a for a, b in zip(joined.durations, joined.durations[1:]))
    assert len(joined.durations) == len(joined.polyline.coords)
    assert abs(joined.duration_at(800) - CORRIDOR.duration_at(800)) < 1.0
    assert slice_route(CORRIDOR, 100, 100.2) is None


def test_lane_pickup_is_reached_with_a_short_detour():
    option = riders.plan_pickups(pt(LANE_NEAR), pt(GENPACT))[0]
    wv = _wait_view(option, GENPACT)
    assert matcher.evaluate(_pilot_view(), wv).reason == "off_route"  # not on the route: old behaviour

    budget = detours.Budget(10)
    cand = detours.plan_pair(R, _pilot_view(), wv, budget)
    assert cand.eligible and cand.kind == "pickup_detour", cand.reason
    assert 60 < cand.detour_s <= MAX_PICKUP_DETOUR_S
    assert 100 < cand.pickup_off_m < 200 and cand.detour.pickup_in_lane
    assert cand.in_offer_window and cand.progress > 0.9  # drops the rider at their destination
    assert budget.used == 2  # head + tail

    # The head really goes into the lane to the rider; the extra time is head + tail - rest of route.
    det = cand.detour
    assert haversine_m(det.head.polyline.coords[-1], wv.pickup) < 5
    assert abs(det.head.duration_s + det.tail.duration_s - CORRIDOR.duration_s - cand.detour_s) < 1.0

    # Cached: later ticks cost no routing, and the ETA follows the pilot along the head.
    later = detours.plan_pair(R, _pilot_view(progress_m=400), wv, budget)
    assert budget.used == 2 and later.eligible and later.eta_s < cand.eta_s - 30


def test_detours_are_routed_for_the_pilots_vehicle():
    """A scooter's detour (head, tail, drop-off legs) uses the two_wheeler profile: no expressways."""
    profiles = []

    class Recording:
        def __getattr__(self, name):
            return getattr(R, name)

        def drive(self, origin, destination, heading=None, profile=None):
            profiles.append(profile)
            return R.drive(origin, destination, heading=heading, profile=profile)

    option = riders.plan_pickups(pt(LANE_NEAR), pt(LANE_HOME))[0]
    pilot = PilotView("s1", "pilot", CORRIDOR, 0.0, 8.0, 0.0, 1, profile="two_wheeler")
    detours.plan_pair(Recording(), pilot, _wait_view(option, LANE_HOME), detours.Budget(10))
    assert len(profiles) >= 2 and set(profiles) == {"two_wheeler"}


def test_too_long_detour_is_not_eligible():
    option = riders.plan_pickups(pt(LANE_FAR), pt(GENPACT))[0]
    cand = detours.plan_pair(R, _pilot_view(), _wait_view(option, GENPACT), detours.Budget(10))
    assert not cand.eligible and cand.reason == "detour_too_long"
    assert cand.detour_s > MAX_PICKUP_DETOUR_S


def test_router_calls_are_capped_and_prefiltered():
    option = riders.plan_pickups(pt(LANE_NEAR), pt(GENPACT))[0]
    wv = _wait_view(option, GENPACT)
    assert detours.plan_pair(R, _pilot_view(), wv, detours.Budget(1)).reason == "detour_pending"
    # A pilot whose route never comes near the rider costs no routing at all.
    south = R.drive((28.4434, 77.0981), (28.4380, 77.0700))
    if south is not None and south.polyline.project(wv.pickup).lateral > detours.PREFILTER_M:
        budget = detours.Budget(10)
        assert detours.plan_pair(R, _pilot_view(session_id="s2", route=south), wv, budget).reason == "off_route"
        assert budget.used == 0


def test_pilot_past_the_turn_no_longer_counts():
    option = riders.plan_pickups(pt(LANE_NEAR), pt(GENPACT))[0]
    wv = _wait_view(option, GENPACT)
    turn = CORRIDOR.polyline.project(wv.pickup).s
    assert detours.plan_pair(R, _pilot_view(progress_m=turn - 300), wv, detours.Budget(10)).eligible
    budget = detours.Budget(10)
    cand = detours.plan_pair(R, _pilot_view(progress_m=turn + 150), wv, budget)
    assert not cand.eligible and cand.reason == "passed_turn" and budget.used == 0  # no re-routing yet
    # Much further on it is planned again: now it would take a U-turn, far too long.
    cand = detours.plan_pair(R, _pilot_view(progress_m=turn + 300), wv, budget)
    assert not cand.eligible and cand.reason in ("detour_too_long", "off_route", "no_detour_route")


def test_dropoff_inside_the_riders_lane():
    here = CORRIDOR.polyline.point_at(500)
    option = riders.plan_pickups(pt(here), pt(LANE_HOME))[0]
    wv = _wait_view(option, LANE_HOME)
    cand = detours.plan_pair(R, _pilot_view(), wv, detours.Budget(10))
    assert cand.eligible and cand.kind == "on_route" and cand.detour is not None
    assert haversine_m(cand.dropoff, LANE_HOME) < 15 and cand.remaining_m < 15
    assert 0 < cand.detour_s <= MAX_DROPOFF_DETOUR_S and cand.dropoff_off_m > 100
    # Without the detour the rider would have walked from the corridor.
    plain = matcher.evaluate(_pilot_view(), wv)
    assert plain.eligible and plain.remaining_m > 100 and plain.detour is None


def test_announcements_state_the_cost_honestly():
    option = riders.plan_pickups(pt(LANE_NEAR), pt(GENPACT))[0]
    cand = detours.plan_pair(R, _pilot_view(), _wait_view(option, GENPACT), detours.Budget(10))
    wait = {"pickup": option["pickup"], "destination": {"name": "Genpact Chowk"}}
    text = announce_text(cand, wait)
    assert text.startswith("Rider waiting in a lane 150 m off your route")
    assert f"adds {extra_time_text(cand.detour_s)}" in text and text.endswith("going towards Genpact Chowk.")
    assert "residential" not in text.lower() and "This lane" not in text

    here = CORRIDOR.polyline.point_at(500)
    option = riders.plan_pickups(pt(here), pt(LANE_HOME))[0]
    cand = detours.plan_pair(R, _pilot_view(), _wait_view(option, LANE_HOME, wait_id="w2"), detours.Budget(10))
    text = announce_text(cand, {"pickup": option["pickup"], "destination": {"name": "Home"}})
    assert "Drop-off in their lane" in text and "off your route, adds about" in text

    assert [extra_time_text(s) for s in (20, 50, 100, 150, 179)] == [
        "under a minute", "about 1 minute", "about 2 minutes", "about 2 minutes", "about 3 minutes"]
    # On-route offers read as before.
    assert announce_text(Candidate(True, along_m=210), {"pickup": {"name": "This lane (where you are)"},
                                                        "destination": {"name": "X"}}) \
        == "Rider waiting 200 metres ahead, going towards X."


# ---------------------------------------------------------------- end to end (real API + matcher)


async def _stopped(pilot):
    return pilot.mode == "stopped"


async def _session(pilot):
    return await db.pilot_sessions.find_one({"id": pilot.session_id}, {"_id": 0})


async def _follow_new_route(pilot):
    """The simulated pilot now drives the session's (switched) route from where they are."""
    route = Route.from_doc((await _session(pilot))["route"])
    pilot.road = route.polyline
    pilot.s = route.polyline.project(pilot.position, s_max=50).s
    return route


async def test_pilot_detours_into_the_lane_and_picks_up(sim):
    rider = await sim.rider("Riya", at=LANE_NEAR, to=GENPACT, dest_name="Genpact Chowk")
    wait = await rider.wait()
    pickup = (wait["pickup"]["lat"], wait["pickup"]["lng"])
    assert wait["pickup"]["road_id"] in {r.id for r in R.roads if detours.is_lane_road(r)}
    pilot = await sim.pilot("Arjun", at_m=0, road=CORRIDOR.polyline, to=GENPACT, dest_name="Genpact Chowk",
                            speed_kmh=30)

    assert await sim.run(30, until=pilot.open_offer)
    offer = await pilot.open_offer()
    assert offer["kind"] == "pickup_detour" and 60 < offer["detour_s"] <= MAX_PICKUP_DETOUR_S
    assert offer["announce"].startswith("Rider waiting in a lane") and "adds about" in offer["announce"]
    prompt = pilot.messages("intercept.offered")[-1]
    assert prompt["kind"] == "pickup_detour" and prompt["detour_s"] == offer["detour_s"]
    opp = (await rider.opportunities())["opportunities"][0]
    assert opp["kind"] == "pickup_detour" and opp["offer_state"] == "offered" and opp["detour_s"] > 0

    # Accepting needs a stop (on the main road, before the turn), as for any offer.
    assert (await pilot.accept_open_offer()).status_code == 409
    pilot.stop_at(pilot.s + 20)
    await sim.run(30, until=lambda: _stopped(pilot))
    await sim.run(6)
    assert (await pilot.open_offer())["id"] == offer["id"]
    r = await pilot.accept_open_offer()
    assert r.status_code == 200, r.text
    ride = r.json()

    # The session route now goes through the rider's lane.
    session = await _session(pilot)
    assert session["route_version"] == 2 and ride["route_version"] == 2
    route = await _follow_new_route(pilot)
    on = route.polyline.project(pickup)
    assert on.lateral < 5 and abs(on.s - ride["s_pickup"]) < 5
    assert any(m.get("reason") == "detour" for m in pilot.messages("pilot.route_changed"))

    pilot.resume()
    pilot.stop_at(ride["s_pickup"])
    assert await sim.run(240, until=lambda: _stopped(pilot))
    await sim.step()
    ride_now = await rider.ride()
    assert ride_now["state"] == "at_point" and ride_now.get("missed_at") is None
    assert (await pilot.ride_event(ride["id"], "met", ride_now["meet_pin"])).status_code == 200
    assert (await pilot.ride_event(ride["id"], "start")).json()["state"] == "in_ride"
    pilot.resume()
    await sim.run((route.distance_m - ride["s_pickup"]) / (30 / 3.6) + 6)
    assert (await _session(pilot))["route_version"] == 2  # never thrown off the detour route
    assert (await pilot.ride_event(ride["id"], "end")).json()["state"] == "ended"


async def test_detour_geometry_is_never_shown_to_the_rider(sim):
    """The planned detour is the pilot's own route (from where they are to their destination): it is
    kept apart from the intercept doc the rider can read, and deleted when the offer closes."""
    rider = await sim.rider("Riya", at=LANE_NEAR, to=GENPACT, dest_name="Genpact Chowk")
    pilot = await sim.pilot("Arjun", at_m=0, road=CORRIDOR.polyline, to=GENPACT, speed_kmh=30)
    assert await sim.run(30, until=pilot.open_offer)
    offer = await pilot.open_offer()
    assert offer["has_detour"] and await db.intercept_detours.find_one({"_id": offer["id"]})
    seen = (await rider.get(f"/intercepts/{offer['id']}")).json()
    assert seen["kind"] == "pickup_detour" and not ({"detour", "head", "tail", "route"} & set(seen))
    state = (await rider.get("/me/state")).json()
    assert [i["id"] for i in state["intercepts"]] == [offer["id"]]
    assert not ({"detour", "head", "tail", "route"} & set(state["intercepts"][0]))
    assert (await pilot.post(f"/intercepts/{offer['id']}/decline")).status_code == 200
    assert await db.intercept_detours.find_one({"_id": offer["id"]}) is None


async def test_busy_pilot_makes_no_detours(sim):
    """A pilot fetching (or carrying) a rider isn't sent into another rider's lane: switching their
    route could skip the first rider's pickup or drop-off."""
    first = await sim.rider("Asha", at=CORRIDOR.polyline.point_at(1600), to=GENPACT, dest_name="Genpact Chowk")
    pilot = await sim.pilot("Arjun", at_m=0, road=CORRIDOR.polyline, to=GENPACT, speed_kmh=30, seats=2)
    assert await sim.run(30, until=pilot.open_offer)
    assert (await pilot.open_offer())["wait_id"] == first.wait_id
    pilot.stop_at(pilot.s + 10)
    await sim.run(30, until=lambda: _stopped(pilot))
    await sim.run(6)
    assert (await pilot.accept_open_offer()).status_code == 200

    lane = await sim.rider("Riya", at=LANE_NEAR, to=GENPACT, dest_name="Genpact Chowk")
    pilot.resume()
    await sim.run(30)
    assert await db.intercepts.find_one({"wait_id": lane.wait_id}) is None
    listed = (await pilot.get(f"/pilot/sessions/{pilot.session_id}/opportunities")).json()
    assert all(o["kind"] == "on_route" for o in listed)


def test_detour_offer_needs_time_to_decide_before_the_turn():
    """A detour offer must leave the pilot time to pull over and accept BEFORE the turn into the lane,
    not just before the pickup (which is further on, inside the lane)."""
    option = riders.plan_pickups(pt(LANE_NEAR), pt(GENPACT))[0]
    wv = _wait_view(option, GENPACT)
    cand = detours.plan_pair(R, _pilot_view(), wv, detours.Budget(10))
    det = cand.detour
    assert 0 < det.turn_s < det.head.polyline.length - 50  # the turn is well before the pickup
    assert cand.turn_eta_s < cand.eta_s and cand.decide_eta_s == cand.turn_eta_s
    # Close to the turn: still eligible (the rider's list shows it), but no longer offered.
    near_turn = det.turn_s - 8.0 * 20  # 20 s before the turn at 8 m/s
    late = detours.plan_pair(R, _pilot_view(progress_m=near_turn), wv, detours.Budget(10))
    assert late.eligible and late.eta_s >= 45 > late.decide_eta_s and not late.in_offer_window


async def test_too_long_detour_gets_no_offer(sim):
    rider = await sim.rider("Riya", at=LANE_FAR, to=GENPACT, dest_name="Genpact Chowk")
    pilot = await sim.pilot("Arjun", at_m=0, road=CORRIDOR.polyline, to=GENPACT, speed_kmh=30)
    await sim.run(45)
    assert await pilot.open_offer() is None
    assert (await rider.opportunities())["opportunities"] == []


async def test_detour_offer_closes_when_the_pilot_drives_past_the_turn(sim):
    rider = await sim.rider("Riya", at=LANE_NEAR, to=GENPACT, dest_name="Genpact Chowk")
    pickup = ((await rider.wait())["pickup"]["lat"], (await rider.wait())["pickup"]["lng"])
    pilot = await sim.pilot("Arjun", at_m=0, road=CORRIDOR.polyline, to=GENPACT, speed_kmh=30)
    assert await sim.run(30, until=pilot.open_offer)
    offer = await pilot.open_offer()
    turn = CORRIDOR.polyline.project(pickup).s
    await sim.run(240, until=lambda: _past(pilot, turn + 200))
    closed = await db.intercepts.find_one({"id": offer["id"]}, {"_id": 0})
    assert closed["state"] == "passed" and closed["reason"] == "pilot_passed_pickup"
    assert (await rider.wait())["state"] == "ready"


async def _past(pilot, s):
    return pilot.s >= s


async def test_pilot_offers_a_lift_to_a_rider_in_a_lane(sim):
    """The pilot's own list shows riders a short detour away; offering a lift switches the route."""
    rider = await sim.rider("Riya", at=LANE_NEAR, to=GENPACT, dest_name="Genpact Chowk")
    pilot = await sim.pilot("Arjun", at_m=0, road=CORRIDOR.polyline, to=GENPACT, speed_kmh=30)
    pilot.mode = "stopped"
    await pilot.send_fix(0)
    sim.clock.advance(4)
    await pilot.send_fix(0)
    listed = (await pilot.get(f"/pilot/sessions/{pilot.session_id}/opportunities")).json()
    assert [(o["wait_id"], o["kind"]) for o in listed] == [(rider.wait_id, "pickup_detour")]
    assert 0 < listed[0]["detour_s"] <= MAX_PICKUP_DETOUR_S and listed[0]["off_route_m"] > 100
    r = await pilot.post(f"/pilot/sessions/{pilot.session_id}/offer", {"wait_id": rider.wait_id})
    assert r.status_code == 200, r.text
    assert (await _session(pilot))["route_version"] == 2
    assert (await rider.wait())["state"] == "matched"


async def test_pilot_offer_to_a_lane_rider_without_a_detour_says_why(sim, monkeypatch):
    """A lane rider the pilot can't (yet) reach by a detour is off the route, not "behind you"."""
    rider = await sim.rider("Riya", at=LANE_NEAR, to=GENPACT, dest_name="Genpact Chowk")
    pilot = await sim.pilot("Arjun", at_m=0, road=CORRIDOR.polyline, to=GENPACT, speed_kmh=30)
    pilot.mode = "stopped"
    await pilot.send_fix(0)
    sim.clock.advance(4)
    await pilot.send_fix(0)

    async def offer():
        r = await pilot.post(f"/pilot/sessions/{pilot.session_id}/offer", {"wait_id": rider.wait_id})
        assert r.status_code == 409, r.text
        return r.json()["detail"]

    monkeypatch.setattr(detours, "ROUTES_PER_REQUEST", 0)  # no router budget left: not planned yet
    assert await offer() == {"code": "detour_pending", "message": "Still checking that rider, try again in a moment"}
    monkeypatch.setattr(detours, "PREFILTER_M", 50)  # too far off the route to plan a detour at all
    assert await offer() == {"code": "off_route", "message": "That rider is too far off your route"}


async def test_dropoff_detour_into_the_riders_lane(sim):
    here = CORRIDOR.polyline.point_at(500)
    rider = await sim.rider("Riya", at=here, to=LANE_HOME, dest_name="Home")
    wait = await rider.wait()
    pickup = (wait["pickup"]["lat"], wait["pickup"]["lng"])
    pickup_s = CORRIDOR.polyline.project(pickup).s
    pilot = await sim.pilot("Arjun", at_m=0, road=CORRIDOR.polyline, to=GENPACT, speed_kmh=30)

    assert await sim.run(30, until=pilot.open_offer)
    offer = await pilot.open_offer()
    planned = await db.intercept_detours.find_one({"_id": offer["id"]})
    assert offer["kind"] == "on_route" and offer["has_detour"] and planned["detour"]["dropoff"] is not None
    assert 0 < offer["detour_s"] <= MAX_DROPOFF_DETOUR_S and "Drop-off in their lane" in offer["announce"]
    pilot.stop_at(pickup_s)
    assert await sim.run(120, until=lambda: _stopped(pilot))
    await sim.run(6)
    r = await pilot.accept_open_offer()
    assert r.status_code == 200, r.text
    ride = r.json()
    assert haversine_m((ride["dropoff_planned"]["lat"], ride["dropoff_planned"]["lng"]), LANE_HOME) < 15
    assert (await _session(pilot))["route_version"] == 2
    await sim.step()
    ride_now = await rider.ride()
    assert ride_now["state"] == "at_point"  # the pickup itself is unchanged
    assert (await pilot.ride_event(ride["id"], "met", ride_now["meet_pin"])).status_code == 200
    assert (await pilot.ride_event(ride["id"], "start")).status_code == 200

    route = await _follow_new_route(pilot)
    drop_s = route.polyline.project(LANE_HOME).s
    assert route.polyline.project(LANE_HOME).lateral < 15
    pilot.resume()
    pilot.stop_at(drop_s)
    assert await sim.run(240, until=lambda: _stopped(pilot))
    assert haversine_m(pilot.position, LANE_HOME) < 15  # dropped inside the lane, at their door
    assert (await _session(pilot))["route_version"] == 2
    ended = (await pilot.ride_event(ride["id"], "end")).json()
    assert ended["state"] == "ended"


# ---------------------------------------------------------------- performance


async def test_matcher_tick_stays_fast_with_20_pilots_and_20_waits(sim):
    lanes = [r for r in R.roads if detours.is_lane_road(r) and r.pickup_ok
             and 60 < CORRIDOR.polyline.project(r.polyline.point_at(r.polyline.length / 2)).lateral < 400]
    spots = [r.polyline.point_at(r.polyline.length / 2) for r in lanes[::max(1, len(lanes) // 14)]][:14]
    spots += [CORRIDOR.polyline.point_at(s) for s in (300, 700, 1100, 1500, 1900, 2100)]
    for i, spot in enumerate(spots[:20]):
        await sim.rider(f"Rider{i}", at=spot, to=GENPACT if i % 3 else WEST, dest_name="X")
    back = R.drive(GENPACT, WEST).polyline
    for i in range(20):
        road, length = (CORRIDOR.polyline, CORRIDOR.distance_m) if i % 2 == 0 else (back, back.length)
        dest = road.coords[-1]
        await sim.pilot(f"Pilot{i}", at_m=(i * 97) % (length * 0.6), road=road, to=dest, speed_kmh=30)
    assert len(sim.pilots) == 20

    timings = []
    for _ in range(8):
        sim.clock.advance(2)
        for p in sim.pilots:
            await p.advance(2)
        started = time.perf_counter()
        await matcher.tick()
        timings.append(time.perf_counter() - started)
    assert max(timings) < 1.0, [round(t, 3) for t in timings]  # tick interval: 2 s
    # Router calls are spread over ticks by the per-tick cap; the cache serves the rest.
    # (Measured 2026-12-03 on the dev laptop: ~0.3-0.55 s per tick, 0.27 s of it without any routing.)
    assert sorted(timings)[len(timings) // 2] < 0.75, [round(t, 3) for t in timings]
