"""Shared helpers for the interception system (v1)."""
from __future__ import annotations

from typing import Any, Dict, Iterable, Optional, Set, Tuple

from fastapi import HTTPException

from app.db import db
from app.realtime import notification_hub

# Collections
PILOT_SESSIONS = "pilot_sessions"
RIDER_WAITS = "rider_waits"
INTERCEPTS = "intercepts"
RIDES = "rides"


class Conflict(HTTPException):
    """409 with a machine-readable code the app can switch on."""

    def __init__(self, code: str, detail: str):
        super().__init__(status_code=409, detail={"code": code, "message": detail})


async def notify(user_id: str, type: str, **payload: Any) -> None:
    await notification_hub.send_user(user_id, {"type": type, **payload})


def first_name(user: Optional[Dict[str, Any]]) -> str:
    name = ((user or {}).get("name") or "").strip()
    return name.split()[0] if name else "Hitchr member"


def _stats(user: Dict[str, Any]) -> Dict[str, Any]:
    return user.get("stats") or {}


def rating_of(user: Dict[str, Any]) -> Tuple[Optional[float], int]:
    s = _stats(user)
    count = int(s.get("rating_count", 0))
    return (round(s.get("rating_sum", 0) / count, 2) if count else None), count


def trust_of(user: Dict[str, Any]) -> float:
    """0..1 trust feature for ranking. Verification first; ratings refine it."""
    score = 0.5 if user.get("phone_verified") else 0.0
    rating, count = rating_of(user)
    score += 0.5 * (rating / 5.0) if rating is not None else 0.25
    return round(min(score, 1.0), 3)


def reliability_of(user: Dict[str, Any]) -> float:
    """Share of accepted pickups that ended in a meeting, with a prior of 4/5."""
    s = _stats(user)
    return round((s.get("accepts_met", 0) + 4) / (s.get("accepts", 0) + 5), 3)


def profile_card(user: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """What a stranger may see before and during a match. Never phone numbers or plates."""
    user = user or {}
    rating, count = rating_of(user)
    s = _stats(user)
    return {
        "user_id": user.get("id"),
        "first_name": first_name(user),
        "avatar": user.get("avatar"),
        "phone_verified": bool(user.get("phone_verified")),
        "college": user.get("college") or None,
        "workplace": user.get("workplace") or None,
        "rating": rating,
        "rating_count": count,
        "rides_as_pilot": s.get("rides_as_pilot", 0),
        "rides_as_rider": s.get("rides_as_rider", 0),
        "badges": user.get("badges", []),
    }


async def users_by_id(ids: Iterable[str]) -> Dict[str, Dict[str, Any]]:
    ids = list(set(ids))
    if not ids:
        return {}
    return {u["id"]: u async for u in db.users.find({"id": {"$in": ids}}, {"_id": 0})}


async def blocked_pairs(user_ids: Iterable[str]) -> Set[frozenset]:
    ids = list(set(user_ids))
    if not ids:
        return set()
    pairs = set()
    async for b in db.blocks.find({"$or": [{"blocker_id": {"$in": ids}}, {"blocked_id": {"$in": ids}}]}, {"_id": 0}):
        pairs.add(frozenset((b["blocker_id"], b["blocked_id"])))
    return pairs


async def bump_stats(user_id: str, **inc: float) -> None:
    await db.users.update_one({"id": user_id}, {"$inc": {f"stats.{k}": v for k, v in inc.items()}})


def require_profile(user: Dict[str, Any]) -> None:
    if not (user.get("name") or "").strip():
        raise Conflict("profile_incomplete", "Add your name before going live or waiting for a ride")


def latlng(doc: Dict[str, Any]) -> Tuple[float, float]:
    return float(doc["lat"]), float(doc["lng"])


def point_doc(p: Tuple[float, float], **extra: Any) -> Dict[str, Any]:
    return {"lat": round(p[0], 7), "lng": round(p[1], 7), **extra}
