"""/api/v1 interception endpoints. Identity always comes from the JWT."""
from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.auth.deps import current_user
from app.clock import now
from app.db import db
from app.engine.geo import haversine_m
from app.engine.routing import get_routing_provider
from app.events import record_event
from app.interception import common as c
from app.interception import intercepts, matcher, pilots, riders, rides

router = APIRouter(tags=["interception"])


class Point(BaseModel):
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)
    name: Optional[str] = Field(None, max_length=120)


class PickupPoint(Point):
    bearing: float = Field(..., ge=0, lt=360)
    road_id: Optional[str] = None


class Fix(BaseModel):
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)
    acc: Optional[float] = Field(None, ge=0)
    speed_kmh: Optional[float] = Field(None, ge=0, le=250)


# ---------------------------------------------------------------- places

MAX_PLACES = 80


def _place(p, distance_m: Optional[float] = None) -> Dict[str, Any]:
    lat, lng = p.point
    out: Dict[str, Any] = {"name": p.name, "lat": round(float(lat), 7), "lng": round(float(lng), 7)}
    if distance_m is not None:
        out["distance_m"] = round(distance_m)
    return out


@router.get("/places")
async def places(lat: Optional[float] = Query(None, ge=-90, le=90),
                 lng: Optional[float] = Query(None, ge=-180, le=180),
                 radius_m: float = Query(3000, gt=0, le=10000),
                 user=Depends(current_user)):
    """Known places (gates, chowks, hostels) for destination pickers; nearest first when lat/lng given."""
    if (lat is None) != (lng is None):
        raise HTTPException(status_code=422, detail="Give both lat and lng, or neither")
    provider = get_routing_provider()
    points = list(getattr(provider, "points", None) or [])
    if lat is None:
        return {"places": [_place(p) for p in points[:MAX_PLACES]]}
    here = (lat, lng)
    points_near = getattr(provider, "points_near", None)
    if callable(points_near):
        found = [(p, float(d)) for p, d in points_near(here, radius_m)]
    else:
        found = [(p, haversine_m(here, p.point)) for p in points]
        found = [x for x in found if x[1] <= radius_m]
    found.sort(key=lambda x: x[1])
    return {"places": [_place(p, d) for p, d in found[:MAX_PLACES]]}


# ---------------------------------------------------------------- pilot


class GoLiveBody(BaseModel):
    location: Point
    destination: Point
    seats: int = Field(1, ge=1, le=6)
    vehicle_type: Literal["bike", "scooter", "car"] = "bike"
    wait_window_s: int = Field(0, ge=0, le=120)


class FixesBody(BaseModel):
    fixes: List[Fix] = Field(..., min_length=1, max_length=50)


@router.post("/pilot/sessions")
async def go_live(body: GoLiveBody, user=Depends(current_user)):
    s = await pilots.start_session(user, body.location.model_dump(), body.destination.model_dump(), body.seats,
                                   body.vehicle_type, body.wait_window_s)
    return _session_out(s)


@router.post("/pilot/sessions/{session_id}/fixes")
async def pilot_fixes(session_id: str, body: FixesBody, user=Depends(current_user)):
    return await pilots.apply_fixes(session_id, user["id"], [f.model_dump() for f in body.fixes])


@router.post("/pilot/sessions/{session_id}/end")
async def go_offline(session_id: str, user=Depends(current_user)):
    s = await db[c.PILOT_SESSIONS].find_one({"id": session_id, "user_id": user["id"]}, {"_id": 0})
    if not s:
        raise HTTPException(status_code=404, detail="Not found")
    await pilots.end_session(session_id, "pilot_ended", by_user=user["id"])
    return {"ok": True}


@router.get("/pilot/sessions/{session_id}/opportunities")
async def pilot_opps(session_id: str, user=Depends(current_user)):
    return await matcher.pilot_opportunities(session_id, user["id"])


@router.post("/pilot/sessions/{session_id}/offer")
async def pilot_offer(session_id: str, body: Dict[str, str], user=Depends(current_user)):
    if not body.get("wait_id"):
        raise HTTPException(status_code=422, detail="wait_id required")
    ride = await intercepts.pilot_offer(session_id, user, body["wait_id"])
    return await rides.ride_view(ride, user["id"])


def _session_out(s: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in s.items() if k not in ("_id",)}


# ---------------------------------------------------------------- rider


class PlanBody(BaseModel):
    location: Point
    destination: Point


class WaitBody(BaseModel):
    location: Point
    destination: Point
    pickup: Optional[PickupPoint] = None


class RiderFixBody(BaseModel):
    fix: Fix


@router.post("/rider/plans")
async def plan(body: PlanBody, user=Depends(current_user)):
    options = riders.plan_pickups(body.location.model_dump(), body.destination.model_dump())
    for o in options:
        o["live_supply"] = await riders.live_supply(o, body.destination.model_dump(), user["id"])
    return {"options": options}


@router.post("/rider/waits")
async def ready_for_pickup(body: WaitBody, user=Depends(current_user)):
    wait = await riders.create_wait(user, body.location.model_dump(), body.destination.model_dump(),
                                    body.pickup.model_dump() if body.pickup else None)
    return wait


@router.post("/rider/waits/{wait_id}/fixes")
async def rider_fixes(wait_id: str, body: RiderFixBody, user=Depends(current_user)):
    return await riders.rider_fix(wait_id, user["id"], body.fix.model_dump())


@router.get("/rider/waits/{wait_id}/opportunities")
async def rider_opps(wait_id: str, user=Depends(current_user)):
    wait = await db[c.RIDER_WAITS].find_one({"id": wait_id, "user_id": user["id"]}, {"_id": 0})
    if not wait:
        raise HTTPException(status_code=404, detail="Not found")
    if wait["state"] != "ready":
        return {"state": wait["state"], "ride_id": wait.get("ride_id"), "opportunities": [], "dropped": []}
    opps = wait.get("opportunities", [])
    return {
        "state": "ready",
        "pickup": wait["pickup"],
        "walk_s": round(riders.current_walk_s(wait)),  # live while the rider's fixes are fresh
        "planned_walk_s": wait.get("walk_s"),
        "away_from_pickup": wait.get("away_from_pickup", False),
        "opportunities": opps,
        "next_eta_s": min((o["eta_s"] for o in opps), default=None),
        "dropped": wait.get("dropped", []),
        "expires_at": wait["expires_at"],
    }


@router.post("/rider/waits/{wait_id}/cancel")
async def stop_waiting(wait_id: str, user=Depends(current_user)):
    return await riders.cancel_wait(wait_id, user["id"])


@router.post("/rider/waits/{wait_id}/extend")
async def extend(wait_id: str, user=Depends(current_user)):
    return await riders.extend_wait(wait_id, user["id"])


@router.post("/rider/waits/{wait_id}/ping")
async def ping_pilot(wait_id: str, body: Dict[str, str], user=Depends(current_user)):
    if not body.get("pilot_session_id"):
        raise HTTPException(status_code=422, detail="pilot_session_id required")
    it = await intercepts.rider_ping(wait_id, user, body["pilot_session_id"])
    return {"intercept_id": it["id"], "state": it["state"]}


# ---------------------------------------------------------------- intercepts


@router.get("/intercepts/{intercept_id}")
async def get_intercept(intercept_id: str, user=Depends(current_user)):
    it = await db[c.INTERCEPTS].find_one({"id": intercept_id}, {"_id": 0, "features": 0})
    if not it or user["id"] not in (it["pilot_id"], it["rider_id"]):
        raise HTTPException(status_code=404, detail="Not found")
    if user["id"] == it["pilot_id"]:
        rider = (await c.users_by_id([it["rider_id"]])).get(it["rider_id"], {})
        it["rider"] = c.profile_card(rider)
    return it


@router.post("/intercepts/{intercept_id}/accept")
async def accept(intercept_id: str, user=Depends(current_user)):
    ride = await intercepts.accept(intercept_id, user["id"])
    return await rides.ride_view(ride, user["id"])


@router.post("/intercepts/{intercept_id}/decline")
async def decline(intercept_id: str, user=Depends(current_user)):
    return await intercepts.decline(intercept_id, user["id"])


# ---------------------------------------------------------------- rides


class RideEventBody(BaseModel):
    type: Literal["arrived", "met", "start", "end", "cancel", "no_show"]
    pin: Optional[str] = Field(None, min_length=4, max_length=4)


class RatingBody(BaseModel):
    stars: int = Field(..., ge=1, le=5)
    tags: List[str] = Field(default_factory=list, max_length=5)


@router.get("/rides/{ride_id}")
async def get_ride(ride_id: str, user=Depends(current_user)):
    return await rides.ride_view(await rides.get_ride_for(ride_id, user["id"]), user["id"])


@router.post("/rides/{ride_id}/events")
async def ride_event(ride_id: str, body: RideEventBody, user=Depends(current_user)):
    ride = await rides.ride_event(ride_id, user["id"], body.type, body.pin)
    return await rides.ride_view(ride, user["id"])


# Retired 2026-12-03: riders never pay pilots during the build phase; a ride is done when it ends.
# Old clients that still call it get 410 with a code they can switch on.
PAYMENTS_RETIRED = {"code": "payments_retired",
                    "message": "Riders don't pay pilots in Hitchr. Your ride is complete, there is nothing to pay."}


@router.post("/rides/{ride_id}/contribution", include_in_schema=False)
async def contribution_retired(ride_id: str):
    raise HTTPException(status_code=410, detail=PAYMENTS_RETIRED)


@router.post("/rides/{ride_id}/rating")
async def rating(ride_id: str, body: RatingBody, user=Depends(current_user)):
    return await rides.submit_rating(ride_id, user["id"], body.stars, body.tags)


# ---------------------------------------------------------------- safety (minimal P0)


class BlockBody(BaseModel):
    user_id: str


class ReportBody(BaseModel):
    user_id: Optional[str] = None
    ride_id: Optional[str] = None
    reason: str = Field(..., min_length=3, max_length=500)


class SosBody(BaseModel):
    ride_id: Optional[str] = None
    location: Optional[Point] = None


@router.post("/blocks")
async def block(body: BlockBody, user=Depends(current_user)):
    if body.user_id == user["id"]:
        raise HTTPException(status_code=422, detail="You can't block yourself")
    await db.blocks.update_one(
        {"blocker_id": user["id"], "blocked_id": body.user_id},
        {"$setOnInsert": {"blocker_id": user["id"], "blocked_id": body.user_id, "created_at": now()}},
        upsert=True,
    )
    await record_event("safety.blocked", actor_id=user["id"], entity="user", entity_id=body.user_id)
    return {"ok": True}


@router.post("/reports")
async def report(body: ReportBody, user=Depends(current_user)):
    doc = {**body.model_dump(), "reporter_id": user["id"], "created_at": now(), "status": "open"}
    await db.reports.insert_one(doc)
    await record_event("safety.reported", actor_id=user["id"], entity="ride" if body.ride_id else "user",
                       entity_id=body.ride_id or body.user_id, data={"reason": body.reason[:100]})
    return {"ok": True}


@router.post("/safety/sos")
async def sos(body: SosBody, user=Depends(current_user)):
    # P1: alert trusted contacts, share a live link, connect to a helpline. Recorded for review now.
    await db.sos_alerts.insert_one({**body.model_dump(), "user_id": user["id"], "created_at": now(), "status": "open"})
    await record_event("safety.sos", actor_id=user["id"], entity="ride", entity_id=body.ride_id)
    return {"ok": True, "message": "SOS recorded. If you are in danger, call 112."}
