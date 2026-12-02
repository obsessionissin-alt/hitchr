"""Pilot Live sessions (v1). State machine: docs/INTERCEPTION_ARCHITECTURE.md section 7.1.

  active ──(no fix 20 s)──▶ hidden from riders (derived, still active)
         ──(no fix 120 s / 3 h max / arrived / go offline)──▶ ended
  Fixes for a session that isn't active are rejected; nothing ever revives a session.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any, Dict, List, Optional

from bson import ObjectId
from fastapi import HTTPException
from pymongo import ReturnDocument

from app.clock import now
from app.db import db
from app.engine.geo import bearing_deg, haversine_m
from app.engine.graphhopper import PROFILES
from app.engine.matching import FRESH_FIX_S, PilotView
from app.engine.routing import Route, get_routing_provider
from app.events import record_event
from app.interception import common as c
from app.places import history as trip_log

SESSION_END_AFTER_S = 120
SESSION_MAX_HOURS = 3
ARRIVED_M = 200
OFF_ROUTE_M = 60
OFF_ROUTE_FIXES_TO_REROUTE = 3
MAX_FIX_ACCURACY_M = 50
STOPPED_SPEED_MPS = 8 / 3.6
STOPPED_HOLD_S = 3
SPEED_EWMA_ALPHA = 0.4
BACKTRACK_WINDOW_M = 100
# Progress can't jump further ahead than the pilot could have driven: directed routes loop round the
# block and pass within metres of earlier points, and GPS noise must not teleport progress onto them.
FORWARD_WINDOW_MIN_M = 150
FORWARD_SPEED_CAP_MPS = 20.0
FORWARD_WINDOW_SLACK = 1.5
ROUTE_START_WINDOW_M = 50  # a fresh route starts at the pilot's snapped position
HEADING_MIN_MOVE_M = 10  # movement needed between fixes to trust the travel heading


def forward_window_m(speed_mps: Optional[float], dt_s: float) -> float:
    return max(FORWARD_WINDOW_MIN_M, max(speed_mps or 0.0, FORWARD_SPEED_CAP_MPS) * max(dt_s, 0.0)
               * FORWARD_WINDOW_SLACK)


def fix_age_s(session: Dict[str, Any]) -> float:
    last = session.get("last_fix_at")
    return float("inf") if last is None else (now() - last).total_seconds()


def is_stopped(session: Dict[str, Any]) -> bool:
    since = session.get("stopped_since")
    return (
        since is not None
        and (now() - since).total_seconds() >= STOPPED_HOLD_S
        and fix_age_s(session) <= FRESH_FIX_S
    )


def route_profile(vehicle_type: Optional[str]) -> Optional[str]:
    """Routing profile for the pilot's vehicle: bike/scooter -> two_wheeler (never on expressways), car -> car.
    None (an old session without a vehicle): the router's default."""
    return PROFILES.get(vehicle_type) if vehicle_type else None


def pilot_view(session: Dict[str, Any], user: Dict[str, Any]) -> PilotView:
    return PilotView(
        session_id=session["id"],
        user_id=session["user_id"],
        route=Route.from_doc(session["route"]),
        progress_m=session.get("progress_m", 0.0),
        speed_mps=session.get("speed_mps"),
        fix_age_s=fix_age_s(session),
        seats_free=session.get("seats_free", 0),
        wait_window_s=session.get("wait_window_s", 0),
        trust=c.trust_of(user),
        reliability=c.reliability_of(user),
        route_version=session.get("route_version", 1),
        profile=route_profile(session.get("vehicle_type")),
    )


async def switch_route(session: Dict[str, Any], route: Route, reason: str,
                       data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Give a live pilot a new route that starts where they are now (e.g. through a rider's lane
    after accepting a detour). route_version + 1; returns the updated session."""
    updated = await db[c.PILOT_SESSIONS].find_one_and_update(
        {"id": session["id"], "state": "active"},
        {"$set": {"route": route.to_doc(), "progress_m": 0.0, "off_route_count": 0},
         "$inc": {"route_version": 1}},
        projection={"_id": 0}, return_document=ReturnDocument.AFTER,
    )
    if updated is None:
        return session
    await record_event("pilot.rerouted", actor_id=session["user_id"], entity="pilot_session",
                       entity_id=session["id"],
                       data={"route_version": updated["route_version"], "reason": reason, **(data or {})})
    await c.notify(session["user_id"], "pilot.route_changed", route_version=updated["route_version"],
                   reason=reason, route=updated["route"])
    return updated


async def active_session_for(user_id: str) -> Optional[Dict[str, Any]]:
    return await db[c.PILOT_SESSIONS].find_one({"user_id": user_id, "state": "active"}, {"_id": 0})


async def start_session(user: Dict[str, Any], location: Dict, destination: Dict, seats: int,
                        vehicle_type: str, wait_window_s: int) -> Dict[str, Any]:
    c.require_profile(user)
    uid = user["id"]
    if await active_session_for(uid):
        raise c.Conflict("already_live", "You're already live")
    if await db[c.RIDER_WAITS].find_one({"user_id": uid, "state": {"$in": ["ready", "matched"]}}):
        raise c.Conflict("rider_wait_active", "Stop waiting for a ride before going live")

    origin, dest = c.latlng(location), c.latlng(destination)
    route = get_routing_provider().drive(origin, dest, profile=route_profile(vehicle_type))
    if route is None:
        raise HTTPException(status_code=422, detail="No drivable route to that destination on supported roads yet")

    t = now()
    start = route.polyline.project(origin, s_max=ROUTE_START_WINDOW_M)
    session = {
        "id": str(ObjectId()),
        "user_id": uid,
        "state": "active",
        "destination": c.point_doc(dest, name=destination.get("name")),
        "origin": c.point_doc(origin),
        "vehicle_type": vehicle_type,
        "seats_total": seats,
        "seats_free": seats,
        "wait_window_s": wait_window_s,
        "route": route.to_doc(),
        "route_version": 1,
        "progress_m": start.s,
        "speed_mps": None,
        "last_fix": c.point_doc(origin, acc=None),
        "last_fix_at": t,
        "gps_weak": False,
        "stopped_since": None,
        "off_route_count": 0,
        "prompt_intercept_id": None,
        "last_prompt_at": None,
        "created_at": t,
        "expires_at": t + timedelta(hours=SESSION_MAX_HOURS),
    }
    await db[c.PILOT_SESSIONS].insert_one(dict(session))
    await record_event("pilot.live_started", actor_id=uid, entity="pilot_session", entity_id=session["id"],
                       data={"seats": seats, "vehicle": vehicle_type, "route_m": round(route.distance_m)})
    await trip_log.pilot_started(session)  # trip history (app/places), never raises
    return session


async def apply_fixes(session_id: str, user_id: str, fixes: List[Dict[str, Any]],
                      _retry: bool = False) -> Dict[str, Any]:
    from app.interception import rides  # local import: rides imports pilots

    session = await db[c.PILOT_SESSIONS].find_one({"id": session_id, "user_id": user_id}, {"_id": 0})
    if not session or session["state"] != "active":
        raise c.Conflict("not_live", "You're not live")

    t = now()
    route = Route.from_doc(session["route"])
    prev = session.get("last_fix")
    prev_at = session.get("last_fix_at")
    update: Dict[str, Any] = {"last_fix_at": t}
    moved_m = 0.0
    progress = session.get("progress_m", 0.0)
    speed = session.get("speed_mps")
    off_route = session.get("off_route_count", 0)
    stopped_since = session.get("stopped_since")
    pos = c.latlng(prev) if prev else None
    gps_weak = False

    for fix in fixes:
        if fix.get("acc") is not None and fix["acc"] > MAX_FIX_ACCURACY_M:
            gps_weak = True  # keeps the pilot "connected" but never moves them
            continue
        gps_weak = False
        new_pos = (fix["lat"], fix["lng"])
        if pos is not None:
            moved_m += haversine_m(pos, new_pos)
        pos = new_pos

    if pos is not None and not gps_weak:
        # Speed: device GPS speed if given, else from displacement since the last fix.
        last = fixes[-1]
        if last.get("speed_kmh") is not None:
            observed = max(0.0, last["speed_kmh"] / 3.6)
        elif prev and prev_at and (t - prev_at).total_seconds() > 0:
            observed = haversine_m(c.latlng(prev), pos) / (t - prev_at).total_seconds()
        else:
            observed = None
        if observed is not None:
            speed = observed if speed is None else SPEED_EWMA_ALPHA * observed + (1 - SPEED_EWMA_ALPHA) * speed
            stopped_since = (stopped_since or t) if observed < STOPPED_SPEED_MPS else None

        good_at = session.get("last_good_fix_at") or prev_at  # weak-GPS fixes don't move the pilot
        dt = (t - good_at).total_seconds() if good_at else 0.0
        pr = route.polyline.project(pos, s_min=max(0.0, progress - BACKTRACK_WINDOW_M),
                                    s_max=progress + forward_window_m(speed, dt))
        if pr.lateral <= OFF_ROUTE_M:
            progress = max(progress, pr.s)  # monotonic: GPS jitter never "un-passes" a point
            off_route = 0
        else:
            off_route += 1
            if off_route >= OFF_ROUTE_FIXES_TO_REROUTE:
                # Travel heading picks the right carriageway on divided roads (GPS may sit nearer the other one).
                heading = (bearing_deg(c.latlng(prev), pos)
                           if prev and haversine_m(c.latlng(prev), pos) >= HEADING_MIN_MOVE_M else None)
                new_route = get_routing_provider().drive(pos, c.latlng(session["destination"]), heading=heading,
                                                         profile=route_profile(session.get("vehicle_type")))
                if new_route is not None:
                    route = new_route
                    progress = new_route.polyline.project(pos, s_max=ROUTE_START_WINDOW_M).s
                    update["route"] = new_route.to_doc()
                    update["route_version"] = session.get("route_version", 1) + 1
                    off_route = 0
                    await record_event("pilot.rerouted", actor_id=user_id, entity="pilot_session",
                                       entity_id=session_id, data={"route_version": update["route_version"]})
        update.update({
            "last_fix": c.point_doc(pos, acc=fixes[-1].get("acc")),
            "last_good_fix_at": t,
            "progress_m": progress,
            "speed_mps": speed,
            "stopped_since": stopped_since,
            "off_route_count": off_route,
        })
    update["gps_weak"] = gps_weak

    # Only onto the route this progress was measured on: accepting a detour may have switched the
    # route (switch_route) while these fixes were being processed. Then redo them on the new route.
    same_route = session["route_version"] if "route_version" in session else {"$exists": False}
    result = await db[c.PILOT_SESSIONS].update_one({"id": session_id, "state": "active", "route_version": same_route},
                                                   {"$set": update})
    if result.matched_count != 1:
        if not _retry and await db[c.PILOT_SESSIONS].find_one({"id": session_id, "state": "active"}, {"_id": 1}):
            return await apply_fixes(session_id, user_id, fixes, _retry=True)
        raise c.Conflict("not_live", "You're not live")
    session.update(update)

    if not gps_weak and pos is not None:
        await rides.on_pilot_fix(session, pos, moved_m)
        if haversine_m(pos, c.latlng(session["destination"])) <= ARRIVED_M:
            busy = await db[c.RIDES].find_one({"pilot_session_id": session_id, "state": {"$in": ["met", "in_ride"]}})
            if not busy:
                await end_session(session_id, "arrived")
                session["state"] = "ended"

    await trip_log.pilot_fixes(session, fixes)  # GPS trail (app/places), never raises
    return {
        "state": session["state"],
        "gps_weak": gps_weak,
        "progress_m": round(session.get("progress_m", 0.0), 1),
        "route_version": session.get("route_version", 1),
        "stopped": is_stopped(session),
        "prompt_intercept_id": session.get("prompt_intercept_id"),
    }


async def end_session(session_id: str, reason: str, by_user: Optional[str] = None) -> bool:
    """active → ended exactly once; closes the pilot's open offers and pre-meeting rides."""
    from app.interception import intercepts, rides

    session = await db[c.PILOT_SESSIONS].find_one({"id": session_id}, {"_id": 0})
    if not session or session["state"] != "active":
        return False
    if by_user is not None:
        carrying = await db[c.RIDES].find_one({"pilot_session_id": session_id, "state": {"$in": ["met", "in_ride"]}})
        if carrying:
            raise c.Conflict("ride_in_progress", "End the ride before going offline")

    t = now()
    res = await db[c.PILOT_SESSIONS].update_one(
        {"id": session_id, "state": "active"},
        {"$set": {"state": "ended", "ended_at": t, "end_reason": reason, "prompt_intercept_id": None}},
    )
    if res.modified_count != 1:
        return False

    async for offer in db[c.INTERCEPTS].find({"pilot_session_id": session_id, "state": "offered"}, {"_id": 0}):
        await intercepts.close_offer(offer, "invalidated", "pilot_offline")
    ride_reason = "cancelled_by_pilot" if reason == "pilot_ended" else "pilot_offline"
    async for ride in db[c.RIDES].find({"pilot_session_id": session_id, "state": {"$in": ["confirmed", "at_point"]}},
                                       {"_id": 0}):
        await rides.cancel_ride(ride, ride_reason, actor_id=by_user, rider_keeps_waiting=True)

    if reason != "pilot_ended":
        await c.notify(session["user_id"], "pilot.live_ended", reason=reason)
    await record_event("pilot.live_ended", actor_id=session["user_id"], entity="pilot_session",
                       entity_id=session_id, data={"reason": reason})
    await trip_log.pilot_ended(session_id)  # trip outcome + shared distance (app/places), never raises
    return True
