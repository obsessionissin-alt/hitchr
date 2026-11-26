"""Rider planning and "Ready for pickup" waits (v1). State machine: section 7.2.

  ready ──(pilot accepts)──▶ matched ──(ride ends)──▶ closed
    ▲                           │
    └──(ride cancelled before meeting: pilot cancelled / missed / went offline)
  ready ──(rider cancels / 30 min expiry)──▶ closed

Pickup points: on corridors where students wait anywhere along the road (UPES), the pickup is
the rider's own position snapped to the road, tagged with the direction they want to travel.
Curated points (gates, chowks) are added in M2.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any, Dict, List, Optional

from bson import ObjectId
from fastapi import HTTPException

from app.clock import now
from app.db import db
from app.engine.geo import haversine_m
from app.engine.matching import WaitView, evaluate
from app.engine.routing import get_routing_provider
from app.events import record_event
from app.interception import common as c

WAIT_TTL_S = 30 * 60
AWAY_FROM_PICKUP_M = 300
DIRECTION_PROBE_M = 200
MAX_WALK_S = 15 * 60


def wait_view(wait: Dict[str, Any]) -> WaitView:
    p = wait["pickup"]
    return WaitView(
        wait_id=wait["id"],
        user_id=wait["user_id"],
        pickup=c.latlng(p),
        pickup_bearing=p["bearing"],
        destination=c.latlng(wait["destination"]),
        walk_s=wait.get("walk_s", 0.0),
    )


def plan_pickups(location: Dict, destination: Dict) -> List[Dict[str, Any]]:
    provider = get_routing_provider()
    here, dest = c.latlng(location), c.latlng(destination)
    snap = provider.snap(here)
    if snap is None:
        raise HTTPException(status_code=422, detail="You're not near a supported road yet")
    poly = snap.road.polyline
    forward = haversine_m(poly.point_at(snap.s + DIRECTION_PROBE_M), dest)
    backward = haversine_m(poly.point_at(snap.s - DIRECTION_PROBE_M), dest)
    bearing = poly.bearing_at(snap.s) if forward <= backward else (poly.bearing_at(snap.s) + 180) % 360
    walk_s = provider.walk_seconds(here, snap.point)
    if walk_s > MAX_WALK_S:
        raise HTTPException(status_code=422, detail="The nearest pickup road is too far to walk")
    return [{
        "pickup": c.point_doc(snap.point, bearing=round(bearing, 1), road_id=snap.road.id,
                              name=f"{snap.road.name} (where you are)"),
        "walk_s": round(walk_s),
        "kind": "on_road",
    }]


async def live_supply(option: Dict[str, Any], destination: Dict, user_id: str) -> Optional[Dict[str, Any]]:
    """Only real, current pilots count. Returns None when nobody is approaching."""
    from app.interception.pilots import pilot_view

    probe = WaitView(wait_id="plan", user_id=user_id, pickup=c.latlng(option["pickup"]),
                     pickup_bearing=option["pickup"]["bearing"], destination=c.latlng(destination),
                     walk_s=option["walk_s"])
    sessions = [s async for s in db[c.PILOT_SESSIONS].find({"state": "active"}, {"_id": 0})]
    users = await c.users_by_id(s["user_id"] for s in sessions)
    etas = []
    for s in sessions:
        cand = evaluate(pilot_view(s, users.get(s["user_id"], {})), probe)
        if cand.eligible:
            etas.append(cand.eta_s)
    if not etas:
        return None
    return {"pilots_approaching": len(etas), "next_eta_s": round(min(etas))}


async def active_wait_for(user_id: str) -> Optional[Dict[str, Any]]:
    return await db[c.RIDER_WAITS].find_one({"user_id": user_id, "state": {"$in": ["ready", "matched"]}}, {"_id": 0})


async def create_wait(user: Dict[str, Any], location: Dict, destination: Dict,
                      pickup: Optional[Dict] = None) -> Dict[str, Any]:
    c.require_profile(user)
    uid = user["id"]
    if await active_wait_for(uid):
        raise c.Conflict("already_waiting", "You're already waiting for a ride")
    if await db[c.PILOT_SESSIONS].find_one({"user_id": uid, "state": "active"}):
        raise c.Conflict("pilot_live", "Go offline as a pilot before waiting for a ride")

    if pickup is None:
        option = plan_pickups(location, destination)[0]
        pickup, walk_s = option["pickup"], option["walk_s"]
    else:
        walk_s = round(get_routing_provider().walk_seconds(c.latlng(location), c.latlng(pickup)))
        if "bearing" not in pickup:
            raise HTTPException(status_code=422, detail="pickup.bearing is required (use /rider/plans)")

    t = now()
    wait = {
        "id": str(ObjectId()),
        "user_id": uid,
        "state": "ready",
        "destination": c.point_doc(c.latlng(destination), name=destination.get("name")),
        "pickup": pickup,
        "walk_s": walk_s,
        "last_fix": c.point_doc(c.latlng(location)),
        "last_fix_at": t,
        "away_from_pickup": False,
        "opportunities": [],
        "dropped": [],
        "ride_id": None,
        "created_at": t,
        "expires_at": t + timedelta(seconds=WAIT_TTL_S),
    }
    await db[c.RIDER_WAITS].insert_one(dict(wait))
    await record_event("rider.ready", actor_id=uid, entity="rider_wait", entity_id=wait["id"],
                       data={"walk_s": walk_s, "destination": wait["destination"].get("name")})
    return wait


async def rider_fix(wait_id: str, user_id: str, fix: Dict[str, Any]) -> Dict[str, Any]:
    from app.interception import rides

    wait = await db[c.RIDER_WAITS].find_one({"id": wait_id, "user_id": user_id}, {"_id": 0})
    if not wait or wait["state"] not in ("ready", "matched"):
        raise c.Conflict("not_waiting", "You're not waiting for a ride")
    pos = (fix["lat"], fix["lng"])
    pickup = c.latlng(wait["pickup"])
    walk_s = round(get_routing_provider().walk_seconds(pos, pickup))
    away = haversine_m(pos, pickup) > AWAY_FROM_PICKUP_M
    await db[c.RIDER_WAITS].update_one(
        {"id": wait_id},
        {"$set": {"last_fix": c.point_doc(pos, acc=fix.get("acc")), "last_fix_at": now(),
                  "walk_s": walk_s, "away_from_pickup": away}},
    )
    if wait["state"] == "matched" and wait.get("ride_id"):
        await rides.on_rider_fix(wait["ride_id"], pos)
    return {"walk_s": walk_s, "away_from_pickup": away, "state": wait["state"]}


async def close_wait(wait: Dict[str, Any], reason: str) -> bool:
    """ready → closed (rider cancel / expiry). Withdraws open offers."""
    from app.interception import intercepts

    res = await db[c.RIDER_WAITS].update_one(
        {"id": wait["id"], "state": "ready"},
        {"$set": {"state": "closed", "closed_reason": reason, "closed_at": now()}},
    )
    if res.modified_count != 1:
        return False
    async for offer in db[c.INTERCEPTS].find({"wait_id": wait["id"], "state": "offered"}, {"_id": 0}):
        await intercepts.close_offer(offer, "withdrawn", reason)
    await record_event("rider.wait_closed", actor_id=wait["user_id"], entity="rider_wait", entity_id=wait["id"],
                       data={"reason": reason})
    return True


async def cancel_wait(wait_id: str, user_id: str) -> Dict[str, Any]:
    from app.interception import rides

    wait = await db[c.RIDER_WAITS].find_one({"id": wait_id, "user_id": user_id}, {"_id": 0})
    if not wait:
        raise HTTPException(status_code=404, detail="Not found")
    if wait["state"] == "matched" and wait.get("ride_id"):
        ride = await db[c.RIDES].find_one({"id": wait["ride_id"]}, {"_id": 0})
        if ride and ride["state"] in ("confirmed", "at_point"):
            await rides.cancel_ride(ride, "cancelled_by_rider", actor_id=user_id, rider_keeps_waiting=False)
            return {"ok": True}
        raise c.Conflict("ride_in_progress", "You're already in the ride")
    if not await close_wait(wait, "rider_cancelled"):
        raise c.Conflict("not_waiting", "You're not waiting for a ride")
    return {"ok": True}


async def extend_wait(wait_id: str, user_id: str) -> Dict[str, Any]:
    t = now()
    res = await db[c.RIDER_WAITS].update_one(
        {"id": wait_id, "user_id": user_id, "state": "ready"},
        {"$set": {"expires_at": t + timedelta(seconds=WAIT_TTL_S)}},
    )
    if res.modified_count != 1:
        raise c.Conflict("not_waiting", "You're not waiting for a ride")
    return {"ok": True, "expires_at": t + timedelta(seconds=WAIT_TTL_S)}


async def reopen_wait(wait_id: str, reason: str) -> None:
    """matched → ready after a ride fell through before the meeting. Same pickup, offers resume."""
    t = now()
    await db[c.RIDER_WAITS].update_one(
        {"id": wait_id, "state": "matched"},
        {"$set": {"state": "ready", "ride_id": None, "opportunities": [],
                  "expires_at": t + timedelta(seconds=WAIT_TTL_S)},
         "$push": {"dropped": {"$each": [{"reason": reason, "at": t}], "$slice": -5}}},
    )
