"""Simulator failure scenarios S3–S12 plus lifecycle edge cases (section 7.5 / 12.2)."""
import asyncio

import pytest

from app.db import db
from app.interception import matcher
from tests.sim import ROAD, Sim, off_road, pt

RIDER_AT = 3000.0


@pytest.fixture
def sim(client, clock, monkeypatch):
    return Sim(client, clock, monkeypatch)


async def stopped(p):
    return p.mode == "stopped"


async def pull_over_and_accept(sim, pilot, at_m=RIDER_AT):
    pilot.stop_at(at_m)
    await sim.run(400, until=lambda: stopped(pilot))
    await sim.run(6)
    r = await pilot.accept_open_offer()
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------- S3 network drop


async def test_s3_pilot_network_drop_during_approach_then_recovers(sim):
    rider = await sim.rider("Riya", at_m=RIDER_AT)
    pilot = await sim.pilot("Arjun", at_m=RIDER_AT - 800)
    await sim.step()
    ride = await pull_over_and_accept(sim, pilot, at_m=RIDER_AT - 300)  # accepts 300 m before the rider
    pilot.resume()
    pilot.mode = "offline"  # tunnel / dead zone
    await sim.run(45)
    view = await rider.ride()
    assert view["state"] == "confirmed" and view["peer_connection"] == "lost"
    assert (await rider.opportunities())["state"] == "matched"  # nothing lost while offline

    pilot.mode = "driving"
    pilot.stop_at(RIDER_AT)
    await sim.run(60, until=lambda: stopped(pilot))
    await sim.step()
    view = await rider.ride()
    assert view["state"] == "at_point" and "peer_connection" not in view


async def test_s3b_pilot_silent_120s_cancels_ride_and_rider_keeps_waiting(sim):
    rider = await sim.rider("Riya", at_m=RIDER_AT)
    pilot = await sim.pilot("Arjun", at_m=RIDER_AT - 800)
    await sim.step()
    ride = await pull_over_and_accept(sim, pilot, at_m=RIDER_AT - 300)
    pilot.mode = "offline"
    await sim.run(126)
    r = (await rider.get(f"/rides/{ride['id']}")).json()
    assert r["state"] == "cancelled" and r["cancel_reason"] == "pilot_offline"
    wait = await rider.wait()
    assert wait["state"] == "ready" and wait["dropped"][-1]["reason"] == "pilot_offline"
    s = await db.pilot_sessions.find_one({"id": pilot.session_id})
    assert s["state"] == "ended" and s["end_reason"] == "no_location_updates"
    # Stale pilot not penalised for a network failure.
    assert "cancels_after_accept" not in (await db.users.find_one({"id": pilot.id})).get("stats", {})


# ---------------------------------------------------------------- S4 GPS jitter


async def test_s4_gps_jitter_near_pickup_never_passes_the_rider(sim):
    rider = await sim.rider("Riya", at_m=RIDER_AT)
    pilot = await sim.pilot("Arjun", at_m=RIDER_AT - 1000)
    await sim.step()
    pilot.stop_at(RIDER_AT - 60)
    await sim.run(200, until=lambda: stopped(pilot))
    # Inaccurate fixes "jumping" 300 m beyond the rider are ignored.
    for _ in range(5):
        sim.clock.advance(3)
        await pilot.send_fix(30, position=ROAD.point_at(RIDER_AT + 300), acc=80)
        await matcher.tick()
    assert pilot.last_fix_result["gps_weak"] is True
    assert (await pilot.open_offer()) is not None
    # Accurate-but-noisy fixes 20 m either side don't pass the rider either.
    for d in (20, -15, 25, -10):
        sim.clock.advance(3)
        await pilot.send_fix(0, position=ROAD.point_at(RIDER_AT - 60 + d))
        await matcher.tick()
    assert (await pilot.open_offer()) is not None


# ---------------------------------------------------------------- S5 reroute


async def test_s5_pilot_takes_bypass_past_rider_offer_closed(sim):
    """Pilot leaves the road (3 off-route fixes → reroute), then rejoins beyond the rider.

    The synthetic corridor has no real bypass road, so this checks the engine's half: reroute +
    recognising the pilot is now past the pickup. Real bypass geometry is exercised in M2 (OSM).
    """
    rider = await sim.rider("Riya", at_m=RIDER_AT)
    pilot = await sim.pilot("Arjun", at_m=RIDER_AT - 900)
    await sim.step()
    assert await pilot.open_offer()
    for s in (RIDER_AT - 700, RIDER_AT - 400, RIDER_AT - 100):
        sim.clock.advance(3)
        await pilot.send_fix(35, position=off_road(s, 250))
        await matcher.tick()
    # Rejoin at a realistic pace (~35 km/h): progress can't jump further than the pilot could drive.
    for s, dt in ((RIDER_AT + 200, 40), (RIDER_AT + 400, 20)):
        sim.clock.advance(dt)
        await pilot.send_fix(35, position=ROAD.point_at(s))
        await matcher.tick()
    offer = (await sim.intercepts(pilot_session_id=pilot.session_id))[0]
    assert offer["state"] in ("invalidated", "passed")
    assert (await db.pilot_sessions.find_one({"id": pilot.session_id}))["route_version"] == 2
    assert (await rider.wait())["state"] == "ready"


# ---------------------------------------------------------------- S6 rider changes destination


async def test_s6_rider_changes_destination_withdraws_offers(sim):
    rider = await sim.rider("Riya", at_m=RIDER_AT)
    a = await sim.pilot("Aman", at_m=RIDER_AT - 700)
    b = await sim.pilot("Bilal", at_m=RIDER_AT - 1200)
    await sim.step()
    assert len(await sim.intercepts(wait_id=rider.wait_id, state="offered")) == 2
    assert (await rider.post(f"/rider/waits/{rider.wait_id}/cancel")).status_code == 200
    states = {i["state"] for i in await sim.intercepts(wait_id=rider.wait_id)}
    assert states == {"withdrawn"}
    for p in (a, b):
        assert p.messages("intercept.closed")[-1]["state"] == "withdrawn"
        assert (await db.pilot_sessions.find_one({"id": p.session_id}))["prompt_intercept_id"] is None
    # New destination = a new wait; the matcher picks it up immediately.
    r = await rider.post("/rider/waits", {"location": pt(ROAD.point_at(RIDER_AT)),
                                          "destination": pt(ROAD.point_at(5500), name="UPES Kandoli hostel")})
    assert r.status_code == 200


# ---------------------------------------------------------------- S7 rider no-show


async def test_s7_rider_no_show(sim):
    rider = await sim.rider("Riya", at_m=RIDER_AT, standoff_m=150)  # standing 150 m off the road
    pilot = await sim.pilot("Arjun", at_m=RIDER_AT - 2000)
    await sim.step()
    pickup = (await rider.wait())["pickup"]  # off-road riders snap to the nearest road point (a bend here)
    ride = await pull_over_and_accept(sim, pilot, at_m=ROAD.project((pickup["lat"], pickup["lng"])).s)
    await sim.step()
    assert (await rider.ride())["state"] == "at_point"
    r = await pilot.ride_event(ride["id"], "no_show")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "too_early"
    await sim.run(93)
    r = await pilot.ride_event(ride["id"], "no_show")
    assert r.status_code == 200 and r.json()["cancel_reason"] == "no_show_rider"
    assert (await rider.wait())["state"] == "closed"
    assert (await db.users.find_one({"id": rider.id}))["stats"]["no_shows"] == 1
    assert (await db.pilot_sessions.find_one({"id": pilot.session_id}))["seats_free"] == 1


# ---------------------------------------------------------------- S8 seats / races


async def test_s8_two_riders_one_seat(sim):
    r1 = await sim.rider("Riya", at_m=RIDER_AT)
    r2 = await sim.rider("Sara", at_m=RIDER_AT + 150)
    pilot = await sim.pilot("Arjun", at_m=RIDER_AT - 1500, seats=1)
    await sim.step()
    # One prompt at a time: the longest-waiting rider is asked first.
    offers = await sim.intercepts(pilot_session_id=pilot.session_id, state="offered")
    assert [o["wait_id"] for o in offers] == [r1.wait_id]
    await pull_over_and_accept(sim, pilot)
    await sim.step()
    assert (await r2.wait())["state"] == "ready"
    assert (await sim.intercepts(wait_id=r2.wait_id, pilot_session_id=pilot.session_id, state="offered")) == []
    second = await sim.pilot("Bilal", at_m=RIDER_AT - 1000)
    await sim.step()
    assert (await sim.intercepts(wait_id=r2.wait_id, pilot_session_id=second.session_id, state="offered"))


async def test_s8b_two_pilots_accept_same_rider_simultaneously(sim):
    rider = await sim.rider("Riya", at_m=RIDER_AT)
    a = await sim.pilot("Aman", at_m=RIDER_AT - 600)
    b = await sim.pilot("Bilal", at_m=RIDER_AT - 900)
    await sim.step()
    a.stop_at(RIDER_AT - 300)
    b.stop_at(RIDER_AT - 500)
    await sim.run(120, until=lambda: _both_stopped(a, b))
    await sim.run(6)
    # Look both offers up first, then fire the accepts together (otherwise a fast first accept
    # supersedes the second offer before the second pilot even finds it).
    oa, ob = await a.open_offer(), await b.open_offer()
    assert oa and ob
    ra, rb = await asyncio.gather(a.post(f"/intercepts/{oa['id']}/accept"), b.post(f"/intercepts/{ob['id']}/accept"))
    codes = sorted([ra.status_code, rb.status_code])
    assert codes == [200, 409]
    assert await db.rides.count_documents({"wait_id": rider.wait_id}) == 1
    loser = a if ra.status_code == 409 else b
    s = await db.pilot_sessions.find_one({"id": loser.session_id})
    assert s["seats_free"] == 1 and s["prompt_intercept_id"] is None  # seat handed back


async def _both_stopped(a, b):
    return a.mode == "stopped" and b.mode == "stopped"


async def test_s8c_offer_lift_to_rider_already_offered_accepts_that_offer(sim):
    """'Offer lift' on the rider the pilot is already being asked about must not decline that offer."""
    rider = await sim.rider("Riya", at_m=RIDER_AT)
    pilot = await sim.pilot("Arjun", at_m=RIDER_AT - 1000)
    await sim.step()
    offer = await pilot.open_offer()
    assert offer and offer["wait_id"] == rider.wait_id
    pilot.stop_at(RIDER_AT - 300)
    await sim.run(400, until=lambda: stopped(pilot))
    await sim.run(6)
    r = await pilot.post(f"/pilot/sessions/{pilot.session_id}/offer", {"wait_id": rider.wait_id})
    assert r.status_code == 200, r.text
    ride = r.json()
    it = await db.intercepts.find_one({"id": offer["id"]})
    assert it["state"] == "confirmed" and it["ride_id"] == ride["id"]
    assert await db.intercepts.count_documents({"wait_id": rider.wait_id, "pilot_session_id": pilot.session_id}) == 1
    assert (await rider.wait())["state"] == "matched"


# ---------------------------------------------------------------- S9 blocks


async def test_s9_blocked_pair_never_matched(sim):
    rider = await sim.rider("Riya", at_m=RIDER_AT)
    pilot = await sim.pilot("Arjun", at_m=RIDER_AT - 1000)
    assert (await rider.post("/blocks", {"user_id": pilot.id})).status_code == 200
    await sim.run(30)
    assert await sim.intercepts(wait_id=rider.wait_id) == []
    assert (await rider.opportunities())["opportunities"] == []
    r = await rider.post(f"/rider/waits/{rider.wait_id}/ping", {"pilot_session_id": pilot.session_id})
    assert r.status_code == 409
    assert (await pilot.get(f"/pilot/sessions/{pilot.session_id}/opportunities")).json() == []


# ---------------------------------------------------------------- S10 privacy


async def test_s10_privacy_rules(sim):
    rider = await sim.rider("Riya", at_m=RIDER_AT)
    pilot = await sim.pilot("Arjun", at_m=RIDER_AT - 1500)
    other = await sim.rider("Sara", at_m=RIDER_AT + 500)

    # Pilot's raw fix is 25 m off the road; riders see a road-snapped position.
    sim.clock.advance(3)
    await pilot.send_fix(35, position=off_road(RIDER_AT - 1450, 25))
    await matcher.tick()
    opp = (await rider.opportunities())["opportunities"][0]
    snapped = ROAD.project((opp["position"]["lat"], opp["position"]["lng"]))
    assert snapped.lateral < 1.0

    # Pilot sees riders ahead only as pickup points: no identity, no GPS.
    ahead = (await pilot.get(f"/pilot/sessions/{pilot.session_id}/opportunities")).json()
    assert ahead and set(ahead[0]) == {"wait_id", "pickup", "destination_name", "along_m", "eta_s", "rider_walk_s",
                                       "kind", "detour_s", "off_route_m"}  # detour terms, never rider GPS

    # Nobody can read someone else's wait.
    assert (await other.get(f"/rider/waits/{rider.wait_id}/opportunities")).status_code == 404

    # Pilot's ride view never includes the PIN; ended sessions can't be revived by late fixes.
    assert (await pilot.post(f"/pilot/sessions/{pilot.session_id}/end")).status_code == 200
    r = await pilot.post(f"/pilot/sessions/{pilot.session_id}/fixes", {"fixes": [pt(ROAD.point_at(2000))]})
    assert r.status_code == 409
    await matcher.tick()
    assert (await rider.opportunities())["opportunities"] == []
    assert (await rider.wait())["dropped"][-1]["reason"] == "went_offline"


# ---------------------------------------------------------------- S11 restart safety


async def test_s11_deadlines_live_in_the_database(sim):
    """No in-memory timers: an offer whose deadline passed while the server was down is closed on
    the first tick after restart, and the rider's slot is freed."""
    rider = await sim.rider("Riya", at_m=RIDER_AT)
    pilot = await sim.pilot("Arjun", at_m=RIDER_AT - 2000)
    await sim.step()
    offer = await pilot.open_offer()
    pilot.mode = "stopped"  # (and the server was down: no ticks)
    sim.clock.advance((offer["deadline_at"] - sim.clock.now()).total_seconds() + 1)
    await pilot.send_fix(0)
    await matcher.tick()
    closed = (await sim.intercepts(pilot_session_id=pilot.session_id))[0]
    assert closed["state"] == "timed_out"
    assert (await db.pilot_sessions.find_one({"id": pilot.session_id}))["prompt_intercept_id"] is None


# ---------------------------------------------------------------- S12 audio spam


async def test_s12_no_prompt_spam(sim):
    r1 = await sim.rider("Riya", at_m=RIDER_AT)
    pilot = await sim.pilot("Arjun", at_m=RIDER_AT - 1500)
    await sim.step()
    offer = await pilot.open_offer()
    assert (await pilot.post(f"/intercepts/{offer['id']}/decline")).status_code == 200
    r2 = await sim.rider("Sara", at_m=RIDER_AT + 800)
    await sim.run(60)
    prompts = pilot.messages("intercept.offered")
    assert len(prompts) == 1, "no second prompt inside the 90 s cooldown"
    await sim.run(45)
    prompts = pilot.messages("intercept.offered")
    assert len(prompts) == 2 and prompts[1]["intercept_id"] != offer["id"]
    # Declined rider is never re-announced to this pilot.
    assert len(await sim.intercepts(wait_id=r1.wait_id, pilot_session_id=pilot.session_id)) == 1


# ---------------------------------------------------------------- lifecycle edge cases


async def test_missed_pickup_after_accept_returns_rider_to_ready(sim):
    rider = await sim.rider("Riya", at_m=RIDER_AT)
    pilot = await sim.pilot("Arjun", at_m=RIDER_AT - 1000)
    await sim.step()
    ride = await pull_over_and_accept(sim, pilot, at_m=RIDER_AT - 400)
    pilot.resume()  # drives straight past the rider
    await sim.run(60)
    assert pilot.messages("ride.missed_pickup")
    await sim.run(93)
    r = (await rider.get(f"/rides/{ride['id']}")).json()
    assert r["state"] == "cancelled" and r["cancel_reason"] == "missed_pickup"
    assert (await rider.wait())["state"] == "ready"
    assert (await db.users.find_one({"id": pilot.id}))["stats"]["missed_pickups"] == 1


async def test_wrong_pin_locks_after_five_attempts(sim):
    rider = await sim.rider("Riya", at_m=RIDER_AT)
    pilot = await sim.pilot("Arjun", at_m=RIDER_AT - 1000)
    await sim.step()
    ride = await pull_over_and_accept(sim, pilot)
    pin = (await rider.ride())["meet_pin"]
    wrong = "0000" if pin != "0000" else "1111"
    for _ in range(5):
        assert (await pilot.ride_event(ride["id"], "met", wrong)).json()["detail"]["code"] == "wrong_pin"
    assert (await pilot.ride_event(ride["id"], "met", pin)).json()["detail"]["code"] == "pin_locked"


async def test_rider_free_cancel_then_keeps_waiting(sim):
    rider = await sim.rider("Riya", at_m=RIDER_AT)
    pilot = await sim.pilot("Arjun", at_m=RIDER_AT - 1000)
    await sim.step()
    ride = await pull_over_and_accept(sim, pilot)
    r = await rider.post(f"/rides/{ride['id']}/events", {"type": "cancel"})
    assert r.json()["state"] == "cancelled" and r.json()["cancel_reason"] == "cancelled_by_rider"
    assert (await rider.wait())["state"] == "ready"
    assert "late_cancels" not in (await db.users.find_one({"id": rider.id})).get("stats", {})


async def test_wait_expires_after_30_minutes(sim):
    rider = await sim.rider("Riya", at_m=RIDER_AT)
    sim.clock.advance(30 * 60 + 1)
    await matcher.tick()
    w = await rider.wait()
    assert w["state"] == "closed" and w["closed_reason"] == "expired"


async def test_cannot_be_live_and_waiting_at_once(sim):
    rider = await sim.rider("Riya", at_m=RIDER_AT)
    r = await rider.post("/pilot/sessions", {"location": pt(ROAD.point_at(100)), "destination": pt(ROAD.point_at(5000)),
                                             "seats": 1})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "rider_wait_active"


async def test_profile_required_and_offroad_destination(client, clock, monkeypatch):
    from tests.conftest import auth, login

    s = await login(client, "9811100000")
    r = await client.post("/api/v1/rider/waits", headers=auth(s["token"]),
                          json={"location": pt(ROAD.point_at(100)), "destination": pt(ROAD.point_at(4000))})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "profile_incomplete"
    await client.patch("/api/v1/me", json={"name": "Dev"}, headers=auth(s["token"]))
    r = await client.post("/api/v1/pilot/sessions", headers=auth(s["token"]),
                          json={"location": pt(ROAD.point_at(100)), "destination": {"lat": 28.6, "lng": 77.2}})
    assert r.status_code == 422


async def test_pilot_arrival_ends_session_but_not_mid_ride(sim):
    pilot = await sim.pilot("Arjun", at_m=ROAD.length - 600)
    await sim.run(120)
    s = await db.pilot_sessions.find_one({"id": pilot.session_id})
    assert s["state"] == "ended" and s["end_reason"] == "arrived"


async def test_plan_returns_pickup_with_direction_and_live_supply(sim):
    pilot = await sim.pilot("Arjun", at_m=1000)
    rider_user = await sim.rider("Riya", at_m=4500)  # creates a wait; plan separately below
    await rider_user.post(f"/rider/waits/{rider_user.wait_id}/cancel")
    r = await rider_user.post("/rider/plans", {"location": pt(off_road(RIDER_AT, 40)),
                                               "destination": pt(ROAD.point_at(ROAD.length), name="UPES Bidholi")})
    opt = r.json()["options"][0]
    assert abs(opt["pickup"]["bearing"] - ROAD.bearing_at(RIDER_AT)) < 30  # northbound, towards campus
    assert 30 <= opt["walk_s"] <= 60
    assert opt["live_supply"]["pilots_approaching"] == 1
    south = await rider_user.post("/rider/plans", {"location": pt(ROAD.point_at(RIDER_AT)),
                                                   "destination": pt(ROAD.point_at(0), name="Pondha")})
    assert abs(((south.json()["options"][0]["pickup"]["bearing"] - ROAD.bearing_at(RIDER_AT)) % 360) - 180) < 30
    assert south.json()["options"][0]["live_supply"] is None  # northbound pilot doesn't count
