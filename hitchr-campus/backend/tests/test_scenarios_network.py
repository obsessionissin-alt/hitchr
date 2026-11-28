"""Scenarios that need the real UPES road network: trips through the Kandoli Chowk junction.

    Pondha ──(2.1 km)── Kandoli Chowk ──(3.4 km)── UPES Bidholi
                             │
                        (0.43 km) UPES Kandoli campus
"""
import pytest

from app.engine.corridors import BIDHOLI, KANDOLI, KANDOLI_CHOWK, PONDHA, default_corridor_router
from tests.sim import ROAD, Sim, pt

ROUTER = default_corridor_router()
KANDOLI_TO_BIDHOLI = ROUTER.drive(KANDOLI, BIDHOLI).polyline
BIDHOLI_TO_PONDHA = ROUTER.drive(BIDHOLI, PONDHA).polyline


def place(name):
    return next(p.point for p in ROUTER.points if p.name == name)


ROYAL_STAY = place("Royal Stay boys hostel")
DPS = place("Dehradun Public School, Upper Kandoli")


@pytest.fixture
def sim(client, clock, monkeypatch):
    return Sim(client, clock, monkeypatch)


async def _names(rider):
    return [o["pilot"]["first_name"] for o in (await rider.opportunities())["opportunities"]]


async def test_campus_to_campus_through_the_chowk(sim):
    """Kandoli campus pilot turns at the Chowk and picks up a hostel rider heading to Bidholi."""
    rider = await sim.rider("Riya", at=ROYAL_STAY)
    pilot = await sim.pilot("Arjun", at_m=0, road=KANDOLI_TO_BIDHOLI)
    pickup_s = KANDOLI_TO_BIDHOLI.project(ROYAL_STAY).s
    assert 2100 < pickup_s < 2300  # 0.43 km to the Chowk + 1.79 km up the Bidholi arm

    assert await sim.run(60, until=pilot.open_offer)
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
    assert (await pilot.ride_event(ride_id, "start")).json()["state"] == "in_ride"
    pilot.resume()
    await sim.run((KANDOLI_TO_BIDHOLI.length - pickup_s) / (35 / 3.6) + 6)
    ended = (await pilot.ride_event(ride_id, "end")).json()
    assert ended["state"] == "ended"
    assert 1.4 <= ended["shared_distance_km"] <= 1.8  # Royal Stay → Bidholi gate ≈ 1.59 km


async def test_rider_at_the_chowk_is_served_from_both_arms(sim):
    rider = await sim.rider("Riya", at=KANDOLI_CHOWK)
    await sim.pilot("Kabir", at_m=0, road=KANDOLI_TO_BIDHOLI)  # from Kandoli campus, 0.43 km away
    await sim.pilot("Pooja", at_m=1200)  # from the Pondha side, ~0.9 km before the Chowk
    await sim.step()
    assert sorted(await _names(rider)) == ["Kabir", "Pooja"]


async def test_rider_at_the_chowk_going_to_pondha_is_not_offered_northbound_pilots(sim):
    rider = await sim.rider("Riya", at=KANDOLI_CHOWK, to=PONDHA, dest_name="Pondha")
    pilot = await sim.pilot("Kabir", at_m=0, road=KANDOLI_TO_BIDHOLI)
    await sim.run(9)
    assert await _names(rider) == []
    assert await pilot.open_offer() is None


async def test_pondha_bound_pilot_carries_a_kandoli_rider_to_the_chowk(sim):
    """Rider at Royal Stay wants Kandoli campus. A pilot heading to Pondha turns off at the Chowk,
    leaving the rider ~0.4 km from campus: still worth offering."""
    rider = await sim.rider("Riya", at=ROYAL_STAY, to=KANDOLI, dest_name="UPES Kandoli")
    pilot = await sim.pilot("Dev", at_m=300, road=BIDHOLI_TO_PONDHA, to=PONDHA, dest_name="Pondha")
    assert await sim.run(30, until=pilot.open_offer)
    opp = (await rider.opportunities())["opportunities"][0]
    assert opp["pilot"]["first_name"] == "Dev"


async def test_plan_names_known_places_and_follows_the_route_direction(sim):
    rider = await sim.rider("Riya", at=ROAD.point_at(100))  # just a user with a profile
    r = await rider.post("/rider/plans", {"location": pt(DPS), "destination": pt(BIDHOLI, name="UPES Bidholi")})
    assert r.status_code == 200, r.text
    options = r.json()["options"]
    assert options[0]["kind"] == "on_road"
    assert options[0]["pickup"]["name"].startswith("Near Dehradun Public School")
    assert "Avalon boys hostel" in [o["pickup"]["name"] for o in options[1:]]  # ~125 m away

    north = (await rider.post("/rider/plans", {"location": pt(KANDOLI_CHOWK), "destination": pt(BIDHOLI)})).json()
    south = (await rider.post("/rider/plans", {"location": pt(KANDOLI_CHOWK), "destination": pt(PONDHA)})).json()
    west = (await rider.post("/rider/plans", {"location": pt(KANDOLI_CHOWK), "destination": pt(KANDOLI)})).json()
    bearings = [o["options"][0]["pickup"]["bearing"] for o in (north, south, west)]
    from app.engine.geo import angle_diff_deg
    assert angle_diff_deg(bearings[0], bearings[1]) > 90  # Bidholi arm vs Pondha arm
    assert angle_diff_deg(bearings[0], bearings[2]) > 90  # Bidholi arm vs Kandoli arm


async def _stopped(pilot):
    return pilot.mode == "stopped"
