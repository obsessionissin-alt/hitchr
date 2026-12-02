"""Simulator scenarios S1–S12 (docs/INTERCEPTION_ARCHITECTURE.md section 12.2).

All on virtual time against the real API + matcher, on the real UPES road from OpenStreetMap
(Pondha → Kandoli Chowk at 2.09 km → UPES Bidholi at 5.46 km; northbound = towards Bidholi).
Riders at 3000 m are near Dehradun Public School; pilots starting before 2091 m cross the Chowk.
"""
import asyncio

import pytest

from app.db import db
from app.interception import matcher
from tests.sim import ROAD, Sim

RIDER_AT = 3000.0  # metres along the corridor from Pondha


@pytest.fixture
def sim(client, clock, monkeypatch):
    return Sim(client, clock, monkeypatch)


async def meet_and_ride(sim, pilot, rider, ride_id, km_to_drive=1.0):
    """PIN handshake, start, drive, end. Returns the ended ride as the rider sees it."""
    pin = (await rider.ride())["meet_pin"]
    r = await pilot.ride_event(ride_id, "met", pin)
    assert r.status_code == 200 and r.json()["state"] == "met", r.text
    r = await pilot.ride_event(ride_id, "start")
    assert r.json()["state"] == "in_ride"
    pilot.resume()
    await sim.run(km_to_drive * 1000 / (pilot.speed_kmh / 3.6) + 1)
    r = await pilot.ride_event(ride_id, "end")
    assert r.status_code == 200 and r.json()["state"] == "ended", r.text
    return (await rider.get(f"/rides/{ride_id}")).json()


# ------------------------------------------------------------------------------------------ S1


async def test_s1_happy_path_end_to_end(sim):
    rider = await sim.rider("Riya", at_m=RIDER_AT)
    pilot = await sim.pilot("Arjun", at_m=1000)  # ~2 km behind the rider, ~206 s away

    await sim.step()
    offer = await pilot.open_offer()
    assert offer, "pilot should be offered the rider once inside the 4-minute window"
    announce = pilot.messages("intercept.offered")[-1]
    assert announce["announce"].startswith("Rider waiting") and "UPES Bidholi" in announce["announce"]
    assert "phone" not in announce["rider"] and "+91" not in str(announce)  # never a phone number

    opps = await rider.opportunities()
    assert opps["opportunities"][0]["pilot"]["first_name"] == "Arjun"
    assert opps["opportunities"][0]["offer_state"] == "offered"

    # Moving pilots can't accept (driving safety).
    r = await pilot.accept_open_offer()
    assert r.status_code == 409 and r.json()["detail"]["code"] == "moving"

    pilot.stop_at(RIDER_AT)  # pulls over at the rider: natural hitchhiking stop
    await sim.run(400, until=lambda: _stopped(pilot))
    await sim.run(6)
    r = await pilot.accept_open_offer()
    assert r.status_code == 200, r.text
    ride = r.json()
    assert ride["state"] in ("confirmed", "at_point") and "meet_pin" not in ride  # pilot never sees the PIN

    await sim.step()
    assert (await rider.ride())["state"] == "at_point"

    ended = await meet_and_ride(sim, pilot, rider, ride["id"], km_to_drive=2.5)
    assert 2.3 <= ended["shared_distance_km"] <= 2.7
    assert ended["ended_by"] == "pilot" and ended["ended_at"] and ended["in_ride_at"] and ended["met_at"]
    assert "contribution" not in ended  # no payments between riders and pilots

    # Ended is final: neither phone is held by the ride any more, nothing is left to pay.
    assert (await rider.get("/me/state")).json()["ride"] is None
    assert (await pilot.get("/me/state")).json()["ride"] is None
    r = await rider.post(f"/rides/{ride['id']}/contribution", {"amount": 10, "method": "upi"})
    assert r.status_code == 410 and r.json()["detail"]["code"] == "payments_retired"
    assert (await rider.get(f"/rides/{ride['id']}")).json()["state"] == "ended"

    # Ratings stay optional, after the ride.
    assert (await rider.post(f"/rides/{ride['id']}/rating", {"stars": 5, "tags": ["safe"]})).status_code == 200
    assert (await pilot.post(f"/rides/{ride['id']}/rating", {"stars": 4})).status_code == 200

    pilot_user = await db.users.find_one({"id": pilot.id})
    rider_user = await db.users.find_one({"id": rider.id})
    assert pilot_user["stats"]["rides_as_pilot"] == 1 and pilot_user["stats"]["rating_count"] == 1
    assert pilot_user["stats"]["accepts"] == 1 and pilot_user["stats"]["accepts_met"] == 1
    assert rider_user["stats"]["rides_as_rider"] == 1 and rider_user["stats"]["rating_sum"] == 4
    assert (await rider.wait())["state"] == "closed"

    types = [e["type"] for e in await sim.events("ride.")]
    for expected in ("ride.confirmed", "ride.at_point", "ride.met", "ride.in_ride", "ride.ended", "ride.rated"):
        assert expected in types
    assert "ride.settled" not in types


async def _stopped(pilot):
    return pilot.mode == "stopped"


# ------------------------------------------------------------------------------------------ S2


async def test_s2_three_pilots_one_passes_one_cancels_one_completes(sim):
    """The founder's acceptance scenario. The rider never has to restart."""
    rider = await sim.rider("Riya", at_m=RIDER_AT)
    a = await sim.pilot("Aman", at_m=RIDER_AT - 700)   # ~72 s away: will drive past
    b = await sim.pilot("Bilal", at_m=RIDER_AT - 1200)  # ~123 s: accepts, then cancels
    c = await sim.pilot("Chetan", at_m=RIDER_AT - 2500)  # ~257 s: completes

    await sim.step()
    offered = {i["pilot_session_id"] for i in await sim.intercepts(wait_id=rider.wait_id, state="offered")}
    assert offered == {a.session_id, b.session_id}, "best two pilots are asked first, C waits its turn"

    b.stop_at(RIDER_AT - 10)
    # A ignores the prompt and drives past the rider.
    await sim.run(200, until=lambda: _state_of(rider, a, "passed"))
    a_offer = (await sim.intercepts(wait_id=rider.wait_id, pilot_session_id=a.session_id))[0]
    c_offers = await sim.intercepts(wait_id=rider.wait_id, pilot_session_id=c.session_id)
    assert a_offer["state"] == "passed"
    assert c_offers and c_offers[0]["created_at"] == a_offer["closed_at"], "C is asked in the same tick A passes"

    # B pulls over at the rider and accepts.
    await sim.run(200, until=lambda: _stopped(b))
    await sim.run(6)
    r = await b.accept_open_offer()
    assert r.status_code == 200, r.text
    ride_b = r.json()["id"]
    assert (await sim.intercepts(pilot_session_id=c.session_id))[-1]["state"] == "superseded"

    # ...then cancels after the 30 s grace period.
    await sim.run(36)
    r = await b.ride_event(ride_b, "cancel")
    assert r.json()["state"] == "cancelled"
    wait = await rider.wait()
    assert wait["state"] == "ready" and wait["dropped"][-1]["reason"] == "cancelled_by_pilot"
    assert (await db.users.find_one({"id": b.id}))["stats"]["cancels_after_accept"] == 1

    # C (whose earlier offer was superseded through no fault of theirs) is asked again as soon as
    # their 90 s prompt cooldown allows; B is never re-asked.
    assert await sim.run(15, until=lambda: _has_open_offer(c))
    c_prompts = [m["_t"] for m in c.messages("intercept.offered")]
    assert len(c_prompts) == 2 and (c_prompts[1] - c_prompts[0]).total_seconds() >= 90
    assert len(await sim.intercepts(wait_id=rider.wait_id, pilot_session_id=b.session_id)) == 1

    c.stop_at(RIDER_AT)
    await sim.run(300, until=lambda: _stopped(c))
    await sim.run(6)
    r = await c.accept_open_offer()
    assert r.status_code == 200, r.text
    ride_c = r.json()["id"]
    await sim.step()
    ended = await meet_and_ride(sim, c, rider, ride_c, km_to_drive=2.0)
    assert ended["state"] == "ended"

    # The rider's single wait carried them through all three pilots.
    assert (await rider.wait())["state"] == "closed"
    rider_waits = await db.rider_waits.count_documents({"user_id": rider.id})
    assert rider_waits == 1
    reasons = [d["reason"] for d in (await rider.wait())["dropped"]]
    assert "cancelled_by_pilot" in reasons


async def _has_open_offer(pilot):
    return (await pilot.open_offer()) is not None


async def _state_of(rider, pilot, state):
    its = [i async for i in db.intercepts.find({"wait_id": rider.wait_id, "pilot_session_id": pilot.session_id})]
    return any(i["state"] == state for i in its)
