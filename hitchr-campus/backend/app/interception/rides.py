"""Rides created by interception. Section 7.4 / 7.5.

  confirmed ──pilot within 40 m of pickup (auto) or "arrived"──▶ at_point
  confirmed|at_point ──pilot enters rider's PIN──▶ met ──"start"──▶ in_ride ──"end"──▶ ended
  ended ──contribution submitted──▶ settled
  confirmed|at_point ──▶ cancelled  (cancelled_by_pilot | cancelled_by_rider | missed_pickup |
                                     pilot_offline | no_show_rider)

Every cancellation before the meeting puts the rider straight back to "ready" at the same pickup
(unless the rider cancelled or didn't show), so the rolling matcher picks up the next pilot.
"""
from __future__ import annotations

import secrets
from datetime import timedelta
from typing import Any, Dict, Optional

from fastapi import HTTPException

from app.clock import now
from app.db import db
from app.engine.geo import haversine_m
from app.engine.matching import pickup_still_reachable
from app.engine.routing import Route
from app.events import record_event
from app.interception import common as c

AT_POINT_M = 40
MISSED_BEYOND_M = 150
MISSED_GRACE_S = 90
FREE_CANCEL_S = 30
NO_SHOW_WAIT_S = 90
PIN_MAX_ATTEMPTS = 5
CONTRIBUTION_PER_KM = 5
MAX_CONTRIBUTION = 2000
PRE_MEET = ("confirmed", "at_point")
ACTIVE = ("confirmed", "at_point", "met", "in_ride")


async def create_ride(ride_id: str, it: Dict[str, Any], session: Dict[str, Any], wait: Dict[str, Any],
                      s_pickup: float) -> Dict[str, Any]:
    t = now()
    ride = {
        "id": ride_id,
        "intercept_id": it["id"],
        "wait_id": wait["id"],
        "pilot_session_id": session["id"],
        "pilot_id": session["user_id"],
        "rider_id": wait["user_id"],
        "vehicle_type": session.get("vehicle_type"),
        "state": "confirmed",
        "pickup": wait["pickup"],
        "s_pickup": s_pickup,
        "route_version": session.get("route_version", 1),
        "rider_destination": wait["destination"],
        "dropoff_planned": it.get("dropoff"),
        "meet_pin": f"{secrets.randbelow(10_000):04d}",
        "pin_attempts": 0,
        "free_cancel_until": t + timedelta(seconds=FREE_CANCEL_S),
        "pilot_arrived_at": None,
        "rider_at_point": False,
        "missed_at": None,
        "distance_m": 0.0,
        "contribution": {"suggested": None, "amount": None, "status": "pending"},
        "ratings": {"by_pilot": None, "by_rider": None},
        "created_at": t,
    }
    await db[c.RIDES].insert_one(dict(ride))
    await record_event("ride.confirmed", actor_id=session["user_id"], entity="ride", entity_id=ride_id,
                       data={"intercept_id": it["id"], "rider_id": wait["user_id"]})
    await c.notify(ride["rider_id"], "ride.updated", ride_id=ride_id, state="confirmed", meet_pin=ride["meet_pin"])
    await c.notify(ride["pilot_id"], "ride.updated", ride_id=ride_id, state="confirmed")
    return ride


async def _set_state(ride: Dict[str, Any], from_states, to_state: str, extra: Optional[Dict] = None,
                     actor_id: Optional[str] = None) -> bool:
    res = await db[c.RIDES].update_one(
        {"id": ride["id"], "state": {"$in": list(from_states)}},
        {"$set": {"state": to_state, f"{to_state}_at": now(), **(extra or {})}},
    )
    if res.modified_count != 1:
        return False
    ride["state"] = to_state
    await record_event(f"ride.{to_state}", actor_id=actor_id, entity="ride", entity_id=ride["id"], data=extra or {})
    for uid in (ride["pilot_id"], ride["rider_id"]):
        await c.notify(uid, "ride.updated", ride_id=ride["id"], state=to_state)
    return True


async def on_pilot_fix(session: Dict[str, Any], pos, moved_m: float) -> None:
    # Instantaneous "below 8 km/h" signal (set from the latest fix), not the smoothed speed.
    slow = session.get("stopped_since") is not None
    async for ride in db[c.RIDES].find({"pilot_session_id": session["id"],
                                        "state": {"$in": ["confirmed", "at_point", "in_ride"]}}, {"_id": 0}):
        if ride["state"] == "in_ride":
            await db[c.RIDES].update_one({"id": ride["id"]}, {"$inc": {"distance_m": moved_m}})
            continue
        # Arrival needs the pilot to actually have slowed down at the pickup; driving through
        # the point at speed is not arriving.
        if ride["state"] == "confirmed" and slow and haversine_m(pos, c.latlng(ride["pickup"])) <= AT_POINT_M:
            await _set_state(ride, ["confirmed"], "at_point",
                             {"pilot_arrived_at": now(), "missed_at": None}, actor_id=ride["pilot_id"])
            continue
        if ride.get("missed_at"):
            continue
        progress = session.get("progress_m", 0.0)
        if session.get("route_version", 1) == ride.get("route_version", 1):
            missed = progress > ride["s_pickup"] + MISSED_BEYOND_M
        else:  # rerouted: is the pickup still on the new route, ahead?
            missed = pickup_still_reachable(Route.from_doc(session["route"]), progress,
                                            c.latlng(ride["pickup"]), ride["pickup"]["bearing"]) is None
        if missed:
            await db[c.RIDES].update_one({"id": ride["id"], "missed_at": None}, {"$set": {"missed_at": now()}})
            await c.notify(ride["pilot_id"], "ride.missed_pickup", ride_id=ride["id"], grace_s=MISSED_GRACE_S)
            await c.notify(ride["rider_id"], "ride.updated", ride_id=ride["id"], state=ride["state"],
                           note="pilot_missed_pickup")
            await record_event("ride.missed_pickup_detected", entity="ride", entity_id=ride["id"])


async def on_rider_fix(ride_id: str, pos) -> None:
    ride = await db[c.RIDES].find_one({"id": ride_id}, {"_id": 0})
    if ride and ride["state"] in PRE_MEET and not ride.get("rider_at_point"):
        if haversine_m(pos, c.latlng(ride["pickup"])) <= AT_POINT_M:
            await db[c.RIDES].update_one({"id": ride_id}, {"$set": {"rider_at_point": True, "rider_arrived_at": now()}})
            await c.notify(ride["pilot_id"], "ride.updated", ride_id=ride_id, state=ride["state"], note="rider_at_point")


async def _release_seat(ride: Dict[str, Any]) -> None:
    await db[c.PILOT_SESSIONS].update_one(
        {"id": ride["pilot_session_id"], "state": "active"}, {"$inc": {"seats_free": 1}}
    )


async def cancel_ride(ride: Dict[str, Any], reason: str, actor_id: Optional[str],
                      rider_keeps_waiting: bool) -> bool:
    from app.interception.riders import reopen_wait

    t = now()
    if not await _set_state(ride, PRE_MEET, "cancelled", {"cancel_reason": reason}, actor_id=actor_id):
        return False
    await _release_seat(ride)

    within_grace = t <= ride["free_cancel_until"]
    if reason == "cancelled_by_pilot" and not within_grace:
        await c.bump_stats(ride["pilot_id"], cancels_after_accept=1)
    elif reason == "missed_pickup":
        await c.bump_stats(ride["pilot_id"], missed_pickups=1)
    elif reason == "cancelled_by_rider" and not within_grace:
        await c.bump_stats(ride["rider_id"], late_cancels=1)
    elif reason == "no_show_rider":
        await c.bump_stats(ride["rider_id"], no_shows=1)

    # Back to waiting at the same pickup, unless the rider stopped waiting or didn't show up.
    if rider_keeps_waiting and reason != "no_show_rider":
        await reopen_wait(ride["wait_id"], reason)
    else:
        await db[c.RIDER_WAITS].update_one(
            {"id": ride["wait_id"], "state": "matched"},
            {"$set": {"state": "closed", "closed_reason": reason, "closed_at": t}},
        )
    return True


async def get_ride_for(ride_id: str, user_id: str) -> Dict[str, Any]:
    ride = await db[c.RIDES].find_one({"id": ride_id}, {"_id": 0})
    if not ride or user_id not in (ride["pilot_id"], ride["rider_id"]):
        raise HTTPException(status_code=404, detail="Not found")
    return ride


async def ride_event(ride_id: str, user_id: str, type: str, pin: Optional[str] = None) -> Dict[str, Any]:
    ride = await get_ride_for(ride_id, user_id)
    is_pilot = user_id == ride["pilot_id"]
    state = ride["state"]

    if type == "arrived":
        if not is_pilot or not await _set_state(ride, ["confirmed"], "at_point",
                                                {"pilot_arrived_at": now(), "missed_at": None}, user_id):
            raise c.Conflict("bad_state", f"Can't mark arrived now ({state})")

    elif type == "met":
        if not is_pilot or state not in PRE_MEET:
            raise c.Conflict("bad_state", f"Can't confirm the meeting now ({state})")
        if ride["pin_attempts"] >= PIN_MAX_ATTEMPTS:
            raise c.Conflict("pin_locked", "Too many wrong PINs. Cancel this ride and report if something is wrong")
        if pin != ride["meet_pin"]:
            await db[c.RIDES].update_one({"id": ride_id}, {"$inc": {"pin_attempts": 1}})
            await record_event("ride.pin_failed", actor_id=user_id, entity="ride", entity_id=ride_id)
            raise c.Conflict("wrong_pin", "That PIN doesn't match. Ask the rider for the PIN in their app")
        if await _set_state(ride, PRE_MEET, "met", actor_id=user_id):
            await c.bump_stats(ride["pilot_id"], accepts_met=1)

    elif type == "start":
        if not is_pilot or not await _set_state(ride, ["met"], "in_ride", actor_id=user_id):
            raise c.Conflict("bad_state", f"Can't start now ({state})")

    elif type == "end":
        if state != "in_ride":
            raise c.Conflict("bad_state", f"Can't end now ({state})")
        fresh = await db[c.RIDES].find_one({"id": ride_id}, {"_id": 0})
        km = round(fresh.get("distance_m", 0.0) / 1000.0, 2)
        suggested = round(km * CONTRIBUTION_PER_KM)
        if await _set_state(ride, ["in_ride"], "ended",
                            {"shared_distance_km": km, "contribution.suggested": suggested}, user_id):
            await _release_seat(ride)
            await db[c.RIDER_WAITS].update_one(
                {"id": ride["wait_id"], "state": "matched"},
                {"$set": {"state": "closed", "closed_reason": "ride_completed", "closed_at": now()}},
            )
            await c.bump_stats(ride["pilot_id"], rides_as_pilot=1, km_as_pilot=km)
            await c.bump_stats(ride["rider_id"], rides_as_rider=1, km_as_rider=km)

    elif type == "cancel":
        if state not in PRE_MEET:
            raise c.Conflict("bad_state", f"Can't cancel now ({state}). Use SOS if you need help")
        reason = "cancelled_by_pilot" if is_pilot else "cancelled_by_rider"
        # A rider who cancels a specific pilot usually still wants a ride: keep them waiting.
        await cancel_ride(ride, reason, actor_id=user_id, rider_keeps_waiting=True)

    elif type == "no_show":
        if not is_pilot or state != "at_point":
            raise c.Conflict("bad_state", "You can report a no-show only after reaching the pickup")
        waited = (now() - ride["pilot_arrived_at"]).total_seconds()
        if waited < NO_SHOW_WAIT_S or ride.get("rider_at_point"):
            raise c.Conflict("too_early", f"Please wait at least {NO_SHOW_WAIT_S} s for the rider")
        await cancel_ride(ride, "no_show_rider", actor_id=user_id, rider_keeps_waiting=False)
    else:
        raise HTTPException(status_code=422, detail="Unknown event")

    return await db[c.RIDES].find_one({"id": ride_id}, {"_id": 0})


async def submit_contribution(ride_id: str, user_id: str, amount: float, method: Optional[str]) -> Dict[str, Any]:
    ride = await get_ride_for(ride_id, user_id)
    if user_id != ride["rider_id"]:
        raise HTTPException(status_code=403, detail="Only the rider contributes")
    if not 0 <= amount <= MAX_CONTRIBUTION:
        raise HTTPException(status_code=422, detail="Invalid amount")
    status = "waived" if amount == 0 else "paid"
    res = await db[c.RIDES].update_one(
        {"id": ride_id, "state": "ended", "contribution.status": "pending"},
        {"$set": {"contribution.amount": amount, "contribution.status": status, "contribution.method": method,
                  "state": "settled", "settled_at": now()}},
    )
    if res.modified_count != 1:
        raise c.Conflict("bad_state", "Contribution is only possible once, after the ride ends")
    await record_event("ride.settled", actor_id=user_id, entity="ride", entity_id=ride_id,
                       data={"amount": amount, "status": status})
    await c.notify(ride["pilot_id"], "ride.updated", ride_id=ride_id, state="settled", contribution_status=status)
    return await db[c.RIDES].find_one({"id": ride_id}, {"_id": 0})


async def submit_rating(ride_id: str, user_id: str, stars: int, tags: list) -> Dict[str, Any]:
    ride = await get_ride_for(ride_id, user_id)
    if ride["state"] not in ("ended", "settled"):
        raise c.Conflict("bad_state", "You can rate after the ride ends")
    key = "by_pilot" if user_id == ride["pilot_id"] else "by_rider"
    target = ride["rider_id"] if key == "by_pilot" else ride["pilot_id"]
    res = await db[c.RIDES].update_one(
        {"id": ride_id, f"ratings.{key}": None},
        {"$set": {f"ratings.{key}": {"stars": stars, "tags": tags[:5], "at": now()}}},
    )
    if res.modified_count != 1:
        raise c.Conflict("already_rated", "You've already rated this ride")
    await c.bump_stats(target, rating_sum=stars, rating_count=1)
    await record_event("ride.rated", actor_id=user_id, entity="ride", entity_id=ride_id, data={"stars": stars})
    return {"ok": True}


async def sweep_rides() -> None:
    """Missed pickups that the pilot didn't fix within the grace period are cancelled."""
    cutoff = now() - timedelta(seconds=MISSED_GRACE_S)
    async for ride in db[c.RIDES].find({"state": {"$in": list(PRE_MEET)}, "missed_at": {"$ne": None, "$lte": cutoff}},
                                       {"_id": 0}):
        await cancel_ride(ride, "missed_pickup", actor_id=None, rider_keeps_waiting=True)


async def ride_view(ride: Dict[str, Any], viewer_id: str) -> Dict[str, Any]:
    """Role-aware ride payload. Precise peer location only between confirmation and the ride."""
    is_rider = viewer_id == ride["rider_id"]
    peer_id = ride["pilot_id"] if is_rider else ride["rider_id"]
    peer = (await c.users_by_id([peer_id])).get(peer_id, {})
    out = {k: v for k, v in ride.items() if k not in ("meet_pin", "pin_attempts")}
    out["role"] = "rider" if is_rider else "pilot"
    out["peer"] = c.profile_card(peer)
    if is_rider:
        out["meet_pin"] = ride["meet_pin"]
    peer_location = None
    if is_rider and ride["state"] in ACTIVE:
        s = await db[c.PILOT_SESSIONS].find_one({"id": ride["pilot_session_id"]}, {"_id": 0, "last_fix": 1,
                                                                                    "last_fix_at": 1})
        if s and s.get("last_fix"):
            peer_location = {**s["last_fix"], "age_s": round((now() - s["last_fix_at"]).total_seconds())}
    elif not is_rider and ride["state"] in PRE_MEET:
        w = await db[c.RIDER_WAITS].find_one({"id": ride["wait_id"]}, {"_id": 0, "last_fix": 1, "last_fix_at": 1})
        if w and w.get("last_fix"):
            peer_location = {**w["last_fix"], "age_s": round((now() - w["last_fix_at"]).total_seconds())}
    out["peer_location"] = peer_location
    if peer_location and peer_location["age_s"] > 20:
        out["peer_connection"] = "lost"
    return out
