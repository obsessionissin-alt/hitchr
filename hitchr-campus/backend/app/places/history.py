"""Trip history and GPS trails: what Hitchr learns from (suggestions, speed metrics, a future rider pass).

  trips            one per rider wait and per pilot Live session: origin, destination, local time,
                   outcome, rides and their shared distance. Kept until the user deletes their data.
  location_trails  every GPS fix (pilot and rider), deleted TRAIL_RETENTION_DAYS after it was recorded.

The interception code calls the hooks at the end of its functions. Hooks never raise: recording data
must never break a ride. sync_trip() also runs when the pilot's session ends, when the owner lists
their trips, and with scripts/export_metrics.py --sync-trips, to catch up anything a hook missed.

Recording is opt-in (India's DPDP Act: consent before collection). Only users who accepted the
one-line notice at login (users.data_consent == True) are recorded; users who declined or never
answered are not.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple

from bson import ObjectId
from pymongo.errors import DuplicateKeyError, OperationFailure

from app.clock import now
from app.config import get_settings
from app.db import db
from app.engine.routing import Route
from app.interception import common as c
from app.places.ttl_cache import TTLCache

logger = logging.getLogger(__name__)

TRIPS = "trips"
TRAILS = "location_trails"
SAVED_PLACES = "saved_places"
TRAIL_TTL_INDEX = "trail_ttl"
SAVED_LABEL_INDEX = "user_label_unique"
LOCAL_UTC_OFFSET = timedelta(hours=5, minutes=30)  # IST: time-of-day and weekday are local
CONSENT_CACHE_S = 60  # consent lookups for GPS fixes are cached this long (cleared on change)
COMPLETED_RIDE_STATES = ("ended", "settled")
OPEN = "open"

_consent_cache = TTLCache(CONSENT_CACHE_S, 10_000)


def local_time(t: datetime) -> Tuple[float, int]:
    """(hour of day as a float, weekday 0=Mon) in local (IST) time for a naive-UTC datetime."""
    lt = t + LOCAL_UTC_OFFSET
    return round(lt.hour + lt.minute / 60.0, 2), lt.weekday()


# ------------------------------------------------------------------ consent


async def collecting(user_id: str) -> bool:
    """True only for users who accepted data collection. Not answered yet (None) counts as no."""
    hit = _consent_cache.get(user_id)
    if hit is None:
        user = await db.users.find_one({"id": user_id}, {"_id": 0, "data_consent": 1})
        hit = bool(user) and user.get("data_consent") is True
        _consent_cache.put(user_id, hit)
    return hit


def forget_consent(user_id: str) -> None:
    _consent_cache.pop(user_id)


# ------------------------------------------------------------------ hooks (never raise)


def _point(doc: Optional[Dict[str, Any]], **extra: Any) -> Optional[Dict[str, Any]]:
    if not doc or doc.get("lat") is None or doc.get("lng") is None:
        return None
    out = {"lat": round(float(doc["lat"]), 7), "lng": round(float(doc["lng"]), 7)}
    out.update({k: v for k, v in extra.items() if v is not None})
    return out


async def _start_trip(user_id: str, role: str, ref_id: str, origin, destination, started_at: datetime,
                      **extra: Any) -> None:
    hour, weekday = local_time(started_at)
    trip = {
        "id": str(ObjectId()),
        "user_id": user_id,
        "role": role,
        "ref_id": ref_id,
        "origin": _point(origin),
        "destination": _point(destination, name=(destination or {}).get("name")),
        "started_at": started_at,
        "local_hour": hour,
        "weekday": weekday,
        "outcome": OPEN,
        "ended_at": None,
        "rides": [],
        "rides_completed": 0,
        "shared_distance_m": 0.0,
        **extra,
    }
    try:
        await db[TRIPS].insert_one(trip)
    except DuplicateKeyError:
        pass  # already recorded (hooks are idempotent)


async def wait_created(wait: Dict[str, Any]) -> None:
    """riders.create_wait: a rider is ready for pickup."""
    try:
        if not await collecting(wait["user_id"]):
            return
        await _start_trip(wait["user_id"], "rider", wait["id"], wait.get("last_fix"), wait.get("destination"),
                          wait.get("created_at") or now(), pickup=_point(wait.get("pickup")),
                          walk_s=wait.get("walk_s"))
        await _record_fixes(wait["user_id"], "rider", wait["id"], [wait.get("last_fix") or {}])
    except Exception:
        logger.exception("trip record failed (rider wait)")


async def pilot_started(session: Dict[str, Any]) -> None:
    """pilots.start_session: a pilot went Live."""
    try:
        if not await collecting(session["user_id"]):
            return
        await _start_trip(session["user_id"], "pilot", session["id"], session.get("origin"),
                          session.get("destination"), session.get("created_at") or now(),
                          vehicle_type=session.get("vehicle_type"), seats=session.get("seats_total"),
                          route_m=_route_m(session.get("route")))
        await _record_fixes(session["user_id"], "pilot", session["id"], [session.get("origin") or {}])
    except Exception:
        logger.exception("trip record failed (pilot session)")


def _route_m(route_doc: Optional[Dict[str, Any]]) -> Optional[int]:
    try:
        return round(Route.from_doc(route_doc).distance_m)
    except Exception:
        return None


async def _record_fixes(user_id: str, role: str, ref_id: str, fixes: Iterable[Dict[str, Any]]) -> None:
    t = now()
    docs = []
    for f in fixes:
        p = _point(f, acc=f.get("acc"), speed_kmh=f.get("speed_kmh"))
        if p is not None:
            docs.append({"user_id": user_id, "role": role, "ref_id": ref_id, **p, "at": t})
    if docs:
        await db[TRAILS].insert_many(docs, ordered=False)


async def pilot_fixes(session: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
    """pilots.apply_fixes: every fix the pilot's phone sent (weak ones too, with their accuracy)."""
    try:
        if await collecting(session["user_id"]):
            await _record_fixes(session["user_id"], "pilot", session["id"], fixes)
    except Exception:
        logger.exception("trail record failed (pilot)")


async def rider_fix(wait: Dict[str, Any], fix: Dict[str, Any]) -> None:
    """riders.rider_fix."""
    try:
        if await collecting(wait["user_id"]):
            await _record_fixes(wait["user_id"], "rider", wait["id"], [fix])
    except Exception:
        logger.exception("trail record failed (rider)")


async def wait_closed(wait_id: str) -> None:
    """riders.close_wait (the rider stopped waiting or the wait expired) and rides.py (the ride ended,
    or a cancellation closed the wait)."""
    try:
        await sync_trip(wait_id)
    except Exception:
        logger.exception("trip sync failed (rider wait)")


async def pilot_ended(session_id: str) -> None:
    """pilots.end_session: settles the pilot's trip and every rider trip that rode with them."""
    try:
        await sync_trip(session_id)
        async for ride in db[c.RIDES].find({"pilot_session_id": session_id}, {"_id": 0, "wait_id": 1}):
            await sync_trip(ride["wait_id"])
    except Exception:
        logger.exception("trip sync failed (pilot session)")


# ------------------------------------------------------------------ outcomes


def ride_distance_m(ride: Dict[str, Any]) -> float:
    km = ride.get("shared_distance_km")
    return float(km) * 1000.0 if km is not None else float(ride.get("distance_m") or 0.0)


async def sync_trip(ref_id: str) -> Optional[Dict[str, Any]]:
    """Copy the current outcome, rides and shared distance from the wait/session onto its trip."""
    trip = await db[TRIPS].find_one({"ref_id": ref_id}, {"_id": 0, "role": 1})
    if not trip:
        return None
    if trip["role"] == "rider":
        src = await db[c.RIDER_WAITS].find_one({"id": ref_id}, {"_id": 0, "state": 1, "closed_reason": 1,
                                                                 "closed_at": 1})
        rides_q = {"wait_id": ref_id}
        is_open = bool(src) and src["state"] in ("ready", "matched")
        outcome = OPEN if is_open else ((src or {}).get("closed_reason") or "closed")
        ended_at = None if is_open else (src or {}).get("closed_at")
    else:
        src = await db[c.PILOT_SESSIONS].find_one({"id": ref_id}, {"_id": 0, "state": 1, "end_reason": 1,
                                                                    "ended_at": 1})
        rides_q = {"pilot_session_id": ref_id}
        is_open = bool(src) and src["state"] == "active"
        outcome = OPEN if is_open else ((src or {}).get("end_reason") or "ended")
        ended_at = None if is_open else (src or {}).get("ended_at")
    rides = [r async for r in db[c.RIDES].find(rides_q, {"_id": 0, "id": 1, "state": 1, "distance_m": 1,
                                                         "shared_distance_km": 1, "vehicle_type": 1})]
    done = [r for r in rides if r["state"] in COMPLETED_RIDE_STATES]
    update = {
        "outcome": outcome,
        "ended_at": ended_at,
        "rides": [{"id": r["id"], "state": r["state"], "shared_distance_m": round(ride_distance_m(r), 1),
                   "vehicle_type": r.get("vehicle_type")} for r in rides],
        "rides_completed": len(done),
        "shared_distance_m": round(sum(ride_distance_m(r) for r in done), 1),
    }
    await db[TRIPS].update_one({"ref_id": ref_id}, {"$set": update})
    return update


async def sync_open_trips(user_id: Optional[str] = None, limit: int = 1000) -> int:
    q: Dict[str, Any] = {"outcome": OPEN}
    if user_id is not None:
        q["user_id"] = user_id
    n = 0
    async for t in db[TRIPS].find(q, {"_id": 0, "ref_id": 1}).limit(limit):
        await sync_trip(t["ref_id"])
        n += 1
    return n


async def list_trips(user_id: str, limit: int = 50) -> List[Dict[str, Any]]:
    await sync_open_trips(user_id, limit=20)
    return [t async for t in db[TRIPS].find({"user_id": user_id}, {"_id": 0}).sort("started_at", -1).limit(limit)]


# ------------------------------------------------------------------ privacy


async def delete_user_data(user_id: str) -> Dict[str, int]:
    """DELETE /me/data: the caller's GPS trails, trips and saved places."""
    counts = {}
    for name in (TRAILS, TRIPS, SAVED_PLACES):
        res = await db[name].delete_many({"user_id": user_id})
        counts[name] = res.deleted_count
    forget_consent(user_id)
    return counts


# ------------------------------------------------------------------ indexes


async def ensure_indexes() -> None:
    await db[TRAILS].create_index([("user_id", 1), ("at", -1)])
    await db[TRAILS].create_index([("ref_id", 1), ("at", 1)])
    await db[TRIPS].create_index("ref_id", unique=True)
    await db[TRIPS].create_index([("user_id", 1), ("started_at", -1)])
    await db[TRIPS].create_index([("outcome", 1), ("started_at", -1)])
    await db[SAVED_PLACES].create_index("id", unique=True)
    await db[SAVED_PLACES].create_index([("user_id", 1), ("kind", 1)])
    await _ensure_unique_labels()
    # TTL last: if updating it fails, the indexes above (unique trips, fast suggestions) still exist.
    retention_s = int(get_settings().trail_retention_days) * 86400
    try:
        await db[TRAILS].create_index("at", name=TRAIL_TTL_INDEX, expireAfterSeconds=retention_s)
    except OperationFailure:
        # Retention changed since the index was made: update it in place.
        await db.command("collMod", TRAILS, index={"name": TRAIL_TTL_INDEX, "expireAfterSeconds": retention_s})


async def _ensure_unique_labels() -> None:
    """One place per label per user, ignoring case (saved.py upserts on this key). The index is partial
    (documents with label_lower), so places saved before label_lower existed are backfilled after it is
    made; a duplicate left over from before is logged and stays out of the index instead of failing startup."""
    await db[SAVED_PLACES].create_index([("user_id", 1), ("label_lower", 1)], name=SAVED_LABEL_INDEX, unique=True,
                                        partialFilterExpression={"label_lower": {"$exists": True}})
    async for p in db[SAVED_PLACES].find({"label_lower": {"$exists": False}}, {"_id": 1, "label": 1}):
        try:
            await db[SAVED_PLACES].update_one({"_id": p["_id"]}, {"$set": {"label_lower": str(p["label"]).lower()}})
        except DuplicateKeyError:
            logger.warning("saved place %s repeats a label of the same user; left out of the unique index", p["_id"])
