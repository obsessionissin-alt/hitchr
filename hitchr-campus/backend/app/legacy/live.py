"""Live interception v0 (/api/live/*), hardened in M0.

Request/response shapes are unchanged so the current Flutter app keeps working.
M0 fixes (see docs/INTERCEPTION_ARCHITECTURE.md section 1):
  * Location updates never (re)activate a session. After Stop or suspension they get 409.
  * Radar only shows pilots with a fix in the last LIVE_FRESH_SECONDS.
  * No [0,0] placeholder location: a pilot is invisible until their first real fix.
  * Heading/speed state lives on the session document (survives restarts, multi-worker safe).
  * Expiry is enforced by the DB-driven sweeper (sweep_once), not asyncio.sleep, so a
    restart can't leave a request stuck in "pending".
  * Pending intercepts are expired (with a reason) when the pilot stops or goes stale.

This module is superseded by the M2/M3 pilot-session + rider-wait system and will be
removed once Flutter migrates.
"""
import logging
from datetime import timedelta
from typing import Any, Dict, Optional

from bson import ObjectId
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.clock import now
from app.db import db
from app.events import record_event
from app.legacy.models import _angle_diff_deg, _bearing_deg, _haversine_km
from app.realtime import notification_hub

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/live", tags=["live"])

LIVE_FRESH_SECONDS = 20  # hidden from radar after this long without a fix
LIVE_SUSPEND_SECONDS = 120  # session ended by the sweeper after this long without a fix
INTERCEPT_TTL_SECONDS = 15  # legacy accept window (M3 replaces with geometric expiry)
MIN_MOVE_FOR_HEADING_KM = 0.005  # ignore GPS jitter below 5 m when computing heading
SESSION_PURGE_DAYS = 7
MAX_RADAR_RADIUS_KM = 10.0


class LiveStartRequest(BaseModel):
    pilot_id: str = Field(..., min_length=1)
    seats_available: int = Field(..., ge=1, le=8)


class LiveStopRequest(BaseModel):
    pilot_id: str = Field(..., min_length=1)


class LiveLocationUpdateRequest(BaseModel):
    pilot_id: str = Field(..., min_length=1)
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)


class LiveRequestRequest(BaseModel):
    rider_id: str = Field(..., min_length=1)
    pilot_id: str = Field(..., min_length=1)


class LiveAcceptRequest(BaseModel):
    pilot_id: str = Field(..., min_length=1)
    rider_id: str = Field(..., min_length=1)


# ---------------------------------------------------------------- helpers


def _fresh_cutoff():
    return now() - timedelta(seconds=LIVE_FRESH_SECONDS)


async def _expire_intercept(req: Dict[str, Any], reason: str) -> bool:
    """pending -> expired, exactly once. Notifies the rider. Returns True if this call expired it."""
    result = await db.intercept_requests.update_one(
        {"id": req["id"], "status": "pending"},
        {"$set": {"status": "expired", "expired_reason": reason, "expired_at": now()}},
    )
    if result.modified_count != 1:
        return False
    await notification_hub.send_user(
        req["rider_id"],
        {"type": "intercept_expired", "pilot_id": req["pilot_id"], "request_id": req["id"], "reason": reason},
    )
    await record_event(
        "intercept.expired", actor_id=None, entity="intercept", entity_id=req["id"],
        data={"reason": reason, "pilot_id": req["pilot_id"], "rider_id": req["rider_id"]},
    )
    return True


async def _end_session(pilot_id: str, reason: str) -> bool:
    """Live -> ended, exactly once. Expires the pilot's pending intercepts."""
    t = now()
    result = await db.live_sessions.update_one(
        {"pilot_id": pilot_id, "is_live": True},
        {
            "$set": {
                "is_live": False,
                "state": "ended",
                "ended_at": t,
                "end_reason": reason,
                "purge_at": t + timedelta(days=SESSION_PURGE_DAYS),
            }
        },
    )
    if result.modified_count != 1:
        return False

    pending = await db.intercept_requests.find({"pilot_id": pilot_id, "status": "pending"}, {"_id": 0}).to_list(100)
    for req in pending:
        await _expire_intercept(req, "pilot_offline")

    if reason != "pilot_stopped":
        await notification_hub.send_user(pilot_id, {"type": "live_ended", "reason": reason})
    await record_event("live.ended", actor_id=pilot_id, entity="live_session", entity_id=pilot_id, data={"reason": reason})
    return True


# ---------------------------------------------------------------- endpoints


@router.post("/start")
async def live_start(body: LiveStartRequest):
    """Pilot goes live. No location until the first real fix arrives."""
    t = now()
    await db.live_sessions.update_one(
        {"pilot_id": body.pilot_id},
        {
            "$set": {
                "pilot_id": body.pilot_id,
                "seats_available": body.seats_available,
                "is_live": True,
                "state": "active",
                "heading": None,
                "speed_kmh": None,
                "last_updated_at": t,
                "created_at": t,
            },
            "$unset": {"location": "", "prev_location": "", "prev_ts": "", "ended_at": "", "end_reason": "", "purge_at": ""},
        },
        upsert=True,
    )
    await record_event(
        "live.started", actor_id=body.pilot_id, entity="live_session", entity_id=body.pilot_id,
        data={"seats": body.seats_available},
    )
    return {"ok": True, "pilot_id": body.pilot_id}


@router.post("/stop")
async def live_stop(body: LiveStopRequest):
    """Pilot stops live. Idempotent."""
    await _end_session(body.pilot_id, "pilot_stopped")
    return {"ok": True, "pilot_id": body.pilot_id}


@router.post("/location-update")
async def live_location_update(body: LiveLocationUpdateRequest):
    """Record a fix for an ACTIVE session only. Never creates or revives a session."""
    t = now()
    session = await db.live_sessions.find_one({"pilot_id": body.pilot_id, "is_live": True}, {"_id": 0})
    if not session:
        raise HTTPException(status_code=409, detail="Pilot is not live")

    update: Dict[str, Any] = {
        "location": {"type": "Point", "coordinates": [body.lng, body.lat]},
        "last_updated_at": t,
    }
    prev = session.get("prev_location")
    prev_ts = session.get("prev_ts")
    if prev and prev_ts:
        plng, plat = prev["coordinates"]
        dist_km = _haversine_km(plat, plng, body.lat, body.lng)
        dt_h = (t - prev_ts).total_seconds() / 3600.0
        if dt_h > 0:
            update["speed_kmh"] = round(dist_km / dt_h, 2)
        if dist_km >= MIN_MOVE_FOR_HEADING_KM:
            update["heading"] = _bearing_deg(plat, plng, body.lat, body.lng)
    update["prev_location"] = update["location"]
    update["prev_ts"] = t

    # Conditional on is_live so a concurrent Stop always wins.
    result = await db.live_sessions.update_one({"pilot_id": body.pilot_id, "is_live": True}, {"$set": update})
    if result.matched_count != 1:
        raise HTTPException(status_code=409, detail="Pilot is not live")
    return {"ok": True}


@router.get("/radar")
async def live_radar(
    lat: float = Query(..., ge=-90, le=90, description="Center latitude"),
    lng: float = Query(..., ge=-180, le=180, description="Center longitude"),
    radius_km: float = Query(5.0, gt=0, description="Search radius in km (max 10)"),
    heading: Optional[float] = Query(None, description="Optional heading filter (±45°)"),
):
    """Live, fresh pilots within radius. Stale or never-located pilots are never returned."""
    radius_m = min(radius_km, MAX_RADAR_RADIUS_KM) * 1000.0
    query = {
        "is_live": True,
        "seats_available": {"$gt": 0},
        "last_updated_at": {"$gte": _fresh_cutoff()},
        "location": {
            "$nearSphere": {
                "$geometry": {"type": "Point", "coordinates": [lng, lat]},
                "$maxDistance": radius_m,
            }
        },
    }
    cursor = db.live_sessions.find(query, {"pilot_id": 1, "location": 1, "heading": 1, "seats_available": 1, "_id": 0})
    results = []
    async for doc in cursor:
        plng, plat = doc["location"]["coordinates"]
        pilot_heading = doc.get("heading")
        if heading is not None and pilot_heading is not None and _angle_diff_deg(heading, pilot_heading) > 45:
            continue
        results.append(
            {
                "pilot_id": doc["pilot_id"],
                "lat": plat,
                "lng": plng,
                "heading": pilot_heading,
                "seats_available": doc.get("seats_available", 0),
            }
        )
    return results


@router.post("/request")
async def live_request(body: LiveRequestRequest):
    """Rider requests intercept. Creates a pending request (expiry handled by the sweeper)."""
    if body.rider_id == body.pilot_id:
        raise HTTPException(status_code=400, detail="Cannot intercept yourself")
    session = await db.live_sessions.find_one(
        {"pilot_id": body.pilot_id, "is_live": True, "last_updated_at": {"$gte": _fresh_cutoff()}}
    )
    if not session:
        raise HTTPException(status_code=404, detail="Pilot not live")
    if session.get("seats_available", 0) <= 0:
        raise HTTPException(status_code=400, detail="No seats available")

    t = now()
    existing = await db.intercept_requests.find_one(
        {"pilot_id": body.pilot_id, "rider_id": body.rider_id, "status": "pending", "expires_at": {"$gt": t}},
        {"_id": 0, "id": 1},
    )
    if existing:
        return {"ok": True, "request_id": existing["id"], "deduped": True}

    expires_at = t + timedelta(seconds=INTERCEPT_TTL_SECONDS)
    req = {
        "id": str(ObjectId()),
        "rider_id": body.rider_id,
        "pilot_id": body.pilot_id,
        "status": "pending",
        "created_at": t,
        "expires_at": expires_at,
        "purge_at": expires_at + timedelta(days=1),
    }
    await db.intercept_requests.insert_one(dict(req))
    await notification_hub.send_user(
        body.pilot_id,
        {"type": "intercept_request", "rider_id": body.rider_id, "request_id": req["id"]},
    )
    await record_event(
        "intercept.requested", actor_id=body.rider_id, entity="intercept", entity_id=req["id"],
        data={"pilot_id": body.pilot_id},
    )
    return {"ok": True, "request_id": req["id"]}


@router.post("/accept")
async def live_accept(body: LiveAcceptRequest):
    """Pilot accepts intercept. Claims a seat atomically, notifies rider."""
    t = now()
    req = await db.intercept_requests.find_one(
        {"pilot_id": body.pilot_id, "rider_id": body.rider_id, "status": "pending", "expires_at": {"$gt": t}},
        {"_id": 0},
        sort=[("created_at", -1)],
    )
    if not req:
        raise HTTPException(status_code=404, detail="No pending intercept request")

    seat_update = await db.live_sessions.update_one(
        {"pilot_id": body.pilot_id, "seats_available": {"$gt": 0}, "is_live": True},
        {"$inc": {"seats_available": -1}},
    )
    if seat_update.modified_count != 1:
        raise HTTPException(status_code=409, detail="No seats available")

    req_update = await db.intercept_requests.update_one(
        {"id": req["id"], "status": "pending"},
        {"$set": {"status": "accepted", "accepted_at": t}},
    )
    if req_update.modified_count != 1:
        await db.live_sessions.update_one({"pilot_id": body.pilot_id}, {"$inc": {"seats_available": 1}})
        raise HTTPException(status_code=409, detail="Request not pending")

    await notification_hub.send_user(
        body.rider_id, {"type": "intercept_accepted", "pilot_id": body.pilot_id, "request_id": req["id"]}
    )
    await record_event(
        "intercept.accepted", actor_id=body.pilot_id, entity="intercept", entity_id=req["id"],
        data={"rider_id": body.rider_id},
    )
    return {"ok": True, "pilot_id": body.pilot_id, "rider_id": body.rider_id}


# ---------------------------------------------------------------- sweeper + indexes


async def sweep_once() -> Dict[str, int]:
    """Enforce every live/intercept deadline that has passed. Safe to call any time, any number of times."""
    t = now()
    expired = 0
    due = await db.intercept_requests.find({"status": "pending", "expires_at": {"$lte": t}}, {"_id": 0}).to_list(500)
    for req in due:
        if await _expire_intercept(req, "timeout"):
            expired += 1

    suspended = 0
    stale_cutoff = t - timedelta(seconds=LIVE_SUSPEND_SECONDS)
    stale = await db.live_sessions.find(
        {"is_live": True, "last_updated_at": {"$lt": stale_cutoff}}, {"_id": 0, "pilot_id": 1}
    ).to_list(500)
    for s in stale:
        if await _end_session(s["pilot_id"], "no_location_updates"):
            suspended += 1
    return {"intercepts_expired": expired, "sessions_ended": suspended}


async def _drop_index_if_exists(collection, name: str) -> None:
    try:
        existing = await collection.index_information()
        if name in existing:
            await collection.drop_index(name)
            logger.info("Dropped legacy index %s on %s", name, collection.name)
    except Exception as e:  # pragma: no cover
        logger.warning("Could not drop index %s: %s", name, e)


async def ensure_live_indexes() -> None:
    # Legacy TTLs deleted live sessions after 60 s and pending requests at expiry, which hid
    # state transitions from the user. Replaced by sweeper-driven ending + delayed purge.
    await _drop_index_if_exists(db.live_sessions, "ttl_last_updated")
    await _drop_index_if_exists(db.intercept_requests, "ttl_expires_at")

    await db.live_sessions.create_index("pilot_id", unique=True)
    await db.live_sessions.create_index([("is_live", 1), ("last_updated_at", 1)])
    await db.live_sessions.create_index([("location", "2dsphere")])
    await db.live_sessions.create_index("purge_at", expireAfterSeconds=0, name="ttl_purge_at")

    await db.intercept_requests.create_index([("pilot_id", 1), ("status", 1)])
    await db.intercept_requests.create_index([("rider_id", 1), ("status", 1)])
    await db.intercept_requests.create_index([("status", 1), ("expires_at", 1)])
    await db.intercept_requests.create_index("purge_at", expireAfterSeconds=0, name="ttl_purge_at")
