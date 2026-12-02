"""/api/v1/me: profile and the single resync endpoint (/me/state)."""
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.auth.deps import current_user
from app.clock import now
from app.db import db
from app.events import record_event
from app.places.history import delete_user_data, forget_consent
from app.users import public_user

router = APIRouter(prefix="/me", tags=["me"])


class MeUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=60)
    college: Optional[str] = Field(None, max_length=100)
    workplace: Optional[str] = Field(None, max_length=100)
    avatar: Optional[str] = Field(None, max_length=500)
    # The one-line notice at login: true = accepted (trips + GPS trails kept), false = declined.
    data_consent: Optional[bool] = None


def _me_view(user: Dict[str, Any]) -> Dict[str, Any]:
    return {**public_user(user), "data_consent": user.get("data_consent"),
            "data_consent_at": user.get("data_consent_at")}


@router.get("")
async def get_me(user: Dict[str, Any] = Depends(current_user)):
    return _me_view(user)


@router.patch("")
async def update_me(body: MeUpdate, user: Dict[str, Any] = Depends(current_user)):
    changes = {k: v.strip() for k, v in body.model_dump(exclude_unset=True).items() if isinstance(v, str)}
    if "name" in changes and not changes["name"]:
        raise HTTPException(status_code=400, detail="Name cannot be empty")
    if "avatar" in changes and changes["avatar"] and not changes["avatar"].startswith("https://"):
        raise HTTPException(status_code=400, detail="Avatar must be an https URL")
    if changes:
        await db.users.update_one({"id": user["id"]}, {"$set": changes})
        await record_event(
            "user.profile_updated", actor_id=user["id"], entity="user", entity_id=user["id"],
            data={"fields": sorted(changes)},
        )
    if body.data_consent is not None and body.data_consent != user.get("data_consent"):
        await db.users.update_one({"id": user["id"]}, {"$set": {
            "data_consent": body.data_consent, "data_consent_at": now() if body.data_consent else None}})
        forget_consent(user["id"])
        await record_event("user.data_consent", actor_id=user["id"], entity="user", entity_id=user["id"],
                           data={"accepted": body.data_consent})
    updated = await db.users.find_one({"id": user["id"]}, {"_id": 0})
    return _me_view(updated)


@router.delete("/data")
async def delete_my_data(user: Dict[str, Any] = Depends(current_user)):
    """"Delete my data": the caller's GPS trails, trip history and saved places. Account and rides stay."""
    counts = await delete_user_data(user["id"])
    await record_event("user.data_deleted", actor_id=user["id"], entity="user", entity_id=user["id"], data=counts)
    return {"ok": True, "deleted": counts}


@router.get("/state")
async def get_state(user: Dict[str, Any] = Depends(current_user)):
    """Everything the client needs to render the current situation after resume/reconnect.

    The server is the source of truth: clients replace local state with this response.
    """
    from app.interception import common as ic
    from app.interception.rides import ACTIVE as ACTIVE_RIDE
    from app.interception.rides import ride_view

    uid = user["id"]

    pilot_session = await db[ic.PILOT_SESSIONS].find_one(
        {"user_id": uid, "state": "active"}, {"_id": 0, "route": 0}
    )
    rider_wait = await db[ic.RIDER_WAITS].find_one(
        {"user_id": uid, "state": {"$in": ["ready", "matched"]}}, {"_id": 0}
    )
    intercepts = await db[ic.INTERCEPTS].find(
        {"state": "offered", "$or": [{"rider_id": uid}, {"pilot_id": uid}]}, {"_id": 0, "features": 0}
    ).sort("created_at", -1).to_list(10)

    # Only an active ride. An ended ride is done for both people (no payment step); the client
    # fetches it with GET /rides/{id} if it wants to offer the optional rating.
    ride = await db[ic.RIDES].find_one(
        {"state": {"$in": list(ACTIVE_RIDE)}, "$or": [{"pilot_id": uid}, {"rider_id": uid}]},
        {"_id": 0},
        sort=[("created_at", -1)],
    )

    legacy_live = await db.live_sessions.find_one(
        {"pilot_id": uid, "is_live": True}, {"_id": 0, "prev_location": 0, "prev_ts": 0}
    )
    legacy_intercepts = await db.intercept_requests.find(
        {"status": "pending", "$or": [{"rider_id": uid}, {"pilot_id": uid}]}, {"_id": 0}
    ).sort("created_at", -1).to_list(20)
    legacy_ride = await db.ride_instances.find_one(
        {"status": {"$in": ["waiting", "active"]}, "$or": [{"rider_id": uid}, {"pilot_id": uid}]},
        {"_id": 0},
        sort=[("created_at", -1)],
    )

    return {
        "server_time": now(),
        "user": public_user(user),
        "pilot_session": pilot_session,
        "rider_wait": rider_wait,
        "intercepts": intercepts,
        "ride": await ride_view(ride, uid) if ride else None,
        # Pre-v1 app flows (frozen); removed when the app migrates.
        "legacy": {"live_session": legacy_live, "intercepts": legacy_intercepts, "ride": legacy_ride},
    }
