"""Intercepts: a specific pilot being asked about a specific waiting rider. Section 7.3.

  offered ──pilot accepts (stopped)──▶ confirmed  (creates the ride; auto-confirm, D2)
          ──▶ declined | timed_out | passed | withdrawn | superseded | invalidated

Rider trust preferences filter candidates *before* an offer is made, so every acceptance
is auto-confirmed; the rider keeps a 30 s free cancel.

Re-asking: a pilot is never asked again about a rider they declined, ignored (timed out), drove
past, or already took. If their offer was withdrawn for reasons that weren't theirs (another pilot
accepted and then cancelled, the rider briefly stopped waiting, seats freed up), they can be asked
again. At most one open offer exists per pair (partial unique index).
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any, Dict, Optional

from bson import ObjectId
from fastapi import HTTPException
from pymongo.errors import DuplicateKeyError

from app.clock import now
from app.db import db
from app.engine.matching import (
    OFFER_MIN_ETA_S,
    Candidate,
    evaluate,
    pickup_still_reachable,
)
from app.engine.routing import Route, is_generic_road_name
from app.events import record_event
from app.interception import common as c

OFFER_DEADLINE_S = 90  # minimum; an offer stays open until the pilot should have reached the rider
OFFER_DEADLINE_AFTER_ETA_S = 60
MAX_OFFER_DEADLINE_S = 300
NO_REASK_STATES = ("offered", "declined", "timed_out", "passed", "confirmed")
PILOT_PROMPT_COOLDOWN_S = 90
MAX_OPEN_OFFERS_PER_WAIT = 2
TERMINAL = ("confirmed", "declined", "timed_out", "passed", "withdrawn", "superseded", "invalidated")


def announce_text(cand: Candidate, wait: Dict[str, Any]) -> str:
    from app.interception.riders import PLAIN_ROAD_LABELS

    metres = int(round(cand.along_m / 50.0) * 50) or 50
    where = wait["pickup"].get("name")
    dest = wait["destination"].get("name")
    text = f"Rider waiting {metres} metres ahead"
    label = (where or "").split(" (")[0]  # "Golf Course Road (walk about 50 m)" -> "Golf Course Road"
    # Only name the pickup when it says something: not "residential" or "This lane".
    if where and "(where you are)" not in where and not is_generic_road_name(label) \
            and label not in PLAIN_ROAD_LABELS:
        text += f" at {where}"
    if dest:
        text += f", going towards {dest}"
    return text + "."


async def _claim_prompt_slot(session_id: str, intercept_id: str, enforce_cooldown: bool) -> bool:
    """A pilot has at most one pending prompt, and system prompts are rate-limited."""
    t = now()
    query: Dict[str, Any] = {"id": session_id, "state": "active", "prompt_intercept_id": None}
    if enforce_cooldown:
        query["$or"] = [{"last_prompt_at": None},
                        {"last_prompt_at": {"$lte": t - timedelta(seconds=PILOT_PROMPT_COOLDOWN_S)}}]
    res = await db[c.PILOT_SESSIONS].update_one(
        query, {"$set": {"prompt_intercept_id": intercept_id, "last_prompt_at": t}}
    )
    return res.modified_count == 1


async def _release_prompt_slot(session_id: str, intercept_id: str) -> None:
    await db[c.PILOT_SESSIONS].update_one(
        {"id": session_id, "prompt_intercept_id": intercept_id}, {"$set": {"prompt_intercept_id": None}}
    )


async def create_offer(wait: Dict[str, Any], session: Dict[str, Any], cand: Candidate, initiator: str,
                       rider: Dict[str, Any], enforce_cooldown: bool = True) -> Optional[Dict[str, Any]]:
    """Make the offer, or return None if the pilot can't be prompted right now / pair already used."""
    t = now()
    if await db[c.INTERCEPTS].find_one({"wait_id": wait["id"], "pilot_session_id": session["id"],
                                        "state": {"$in": list(NO_REASK_STATES)}}):
        return None
    deadline_s = min(MAX_OFFER_DEADLINE_S, max(OFFER_DEADLINE_S, cand.eta_s + OFFER_DEADLINE_AFTER_ETA_S))
    intercept = {
        "id": str(ObjectId()),
        "wait_id": wait["id"],
        "rider_id": wait["user_id"],
        "pilot_session_id": session["id"],
        "pilot_id": session["user_id"],
        "initiator": initiator,
        "state": "offered",
        "pickup": wait["pickup"],
        "s_pickup": cand.s_pickup,
        "route_version": session.get("route_version", 1),
        "eta_s_at_offer": round(cand.eta_s),
        "along_m_at_offer": round(cand.along_m),
        "score": cand.score,
        "features": cand.features,
        "dropoff": c.point_doc(cand.dropoff) if cand.dropoff else None,
        "dropoff_s": cand.dropoff_s,
        "announce": announce_text(cand, wait),
        "deadline_at": t + timedelta(seconds=deadline_s),
        "created_at": t,
    }
    try:
        await db[c.INTERCEPTS].insert_one(dict(intercept))
    except DuplicateKeyError:
        return None
    if not await _claim_prompt_slot(session["id"], intercept["id"], enforce_cooldown):
        await db[c.INTERCEPTS].delete_one({"id": intercept["id"], "state": "offered"})
        return None

    await c.notify(session["user_id"], "intercept.offered",
                   intercept_id=intercept["id"], rider=c.profile_card(rider),
                   pickup=wait["pickup"], destination=wait["destination"],
                   along_m=intercept["along_m_at_offer"], eta_s=intercept["eta_s_at_offer"],
                   announce=intercept["announce"], deadline_at=intercept["deadline_at"].isoformat())
    await c.notify(wait["user_id"], "intercept.updated", intercept_id=intercept["id"], state="offered",
                   pilot_session_id=session["id"])
    await record_event("intercept.offered", actor_id=None if initiator == "system" else wait["user_id"],
                       entity="intercept", entity_id=intercept["id"],
                       data={"wait_id": wait["id"], "pilot_session_id": session["id"], "initiator": initiator,
                             "eta_s": intercept["eta_s_at_offer"], "along_m": intercept["along_m_at_offer"],
                             "score": cand.score})
    return intercept


async def close_offer(intercept: Dict[str, Any], state: str, reason: str) -> bool:
    """offered → terminal state exactly once; frees the pilot's prompt slot and tells both sides."""
    assert state in TERMINAL and state != "confirmed"
    res = await db[c.INTERCEPTS].update_one(
        {"id": intercept["id"], "state": "offered"},
        {"$set": {"state": state, "reason": reason, "closed_at": now()}},
    )
    if res.modified_count != 1:
        return False
    await _release_prompt_slot(intercept["pilot_session_id"], intercept["id"])
    await c.notify(intercept["pilot_id"], "intercept.closed", intercept_id=intercept["id"], state=state, reason=reason)
    await c.notify(intercept["rider_id"], "intercept.updated", intercept_id=intercept["id"], state=state, reason=reason)
    await record_event(f"intercept.{state}", entity="intercept", entity_id=intercept["id"],
                       data={"reason": reason, "wait_id": intercept["wait_id"],
                             "pilot_session_id": intercept["pilot_session_id"]})
    return True


async def accept(intercept_id: str, pilot_user_id: str) -> Dict[str, Any]:
    from app.interception import pilots, rides

    it = await db[c.INTERCEPTS].find_one({"id": intercept_id, "pilot_id": pilot_user_id}, {"_id": 0})
    if not it:
        raise HTTPException(status_code=404, detail="Not found")
    if it["state"] != "offered":
        raise c.Conflict("not_open", f"This request is no longer open ({it['state']})")
    t = now()
    if it["deadline_at"] <= t:
        await close_offer(it, "timed_out", "deadline")
        raise c.Conflict("not_open", "This request expired")

    session = await db[c.PILOT_SESSIONS].find_one({"id": it["pilot_session_id"]}, {"_id": 0})
    if not session or session["state"] != "active":
        raise c.Conflict("not_live", "You're not live")
    if not pilots.is_stopped(session):
        # Driving safety (D4): accepting needs the vehicle stopped. The offer stays open.
        raise c.Conflict("moving", "Pull over safely to accept")

    route = Route.from_doc(session["route"])
    s_pickup = pickup_still_reachable(route, session.get("progress_m", 0.0), c.latlng(it["pickup"]),
                                      it["pickup"]["bearing"])
    if s_pickup is None:
        await close_offer(it, "passed", "pilot_passed_pickup")
        raise c.Conflict("passed", "You've already passed this rider")

    # 1) claim a seat, 2) claim the rider. Undo 1 if 2 fails.
    seat = await db[c.PILOT_SESSIONS].update_one(
        {"id": session["id"], "state": "active", "seats_free": {"$gt": 0}}, {"$inc": {"seats_free": -1}}
    )
    if seat.modified_count != 1:
        await close_offer(it, "invalidated", "seats_full")
        raise c.Conflict("full", "No seats left")
    ride_id = str(ObjectId())
    claimed = await db[c.RIDER_WAITS].update_one(
        {"id": it["wait_id"], "state": "ready"},
        {"$set": {"state": "matched", "ride_id": ride_id, "opportunities": []}}
    )
    if claimed.modified_count != 1:
        await db[c.PILOT_SESSIONS].update_one({"id": session["id"]}, {"$inc": {"seats_free": 1}})
        await close_offer(it, "superseded", "rider_already_matched")
        raise c.Conflict("taken", "This rider already has a ride")

    await db[c.INTERCEPTS].update_one(
        {"id": it["id"], "state": "offered"},
        {"$set": {"state": "confirmed", "reason": "accepted", "closed_at": t, "ride_id": ride_id}},
    )
    await _release_prompt_slot(session["id"], it["id"])
    await c.bump_stats(pilot_user_id, accepts=1)
    await record_event("intercept.confirmed", actor_id=pilot_user_id, entity="intercept", entity_id=it["id"],
                       data={"ride_id": ride_id, "wait_id": it["wait_id"]})

    # Every other pilot still being asked about this rider is released.
    async for other in db[c.INTERCEPTS].find({"wait_id": it["wait_id"], "state": "offered"}, {"_id": 0}):
        await close_offer(other, "superseded", "rider_matched")

    wait = await db[c.RIDER_WAITS].find_one({"id": it["wait_id"]}, {"_id": 0})
    ride = await rides.create_ride(ride_id, it, session, wait, s_pickup)
    return ride


async def decline(intercept_id: str, pilot_user_id: str) -> Dict[str, Any]:
    it = await db[c.INTERCEPTS].find_one({"id": intercept_id, "pilot_id": pilot_user_id}, {"_id": 0})
    if not it:
        raise HTTPException(status_code=404, detail="Not found")
    if not await close_offer(it, "declined", "pilot_declined"):
        raise c.Conflict("not_open", "This request is no longer open")
    return {"ok": True}


async def rider_ping(wait_id: str, rider_user: Dict[str, Any], pilot_session_id: str) -> Dict[str, Any]:
    """Rider asks a specific approaching pilot (moves them to the front of the queue)."""
    from app.interception.pilots import pilot_view
    from app.interception.riders import wait_view

    wait = await db[c.RIDER_WAITS].find_one({"id": wait_id, "user_id": rider_user["id"]}, {"_id": 0})
    if not wait or wait["state"] != "ready":
        raise c.Conflict("not_waiting", "You're not waiting for a ride")
    session = await db[c.PILOT_SESSIONS].find_one({"id": pilot_session_id, "state": "active"}, {"_id": 0})
    if not session:
        raise c.Conflict("not_live", "That pilot is no longer live")
    if frozenset((session["user_id"], rider_user["id"])) in await c.blocked_pairs([rider_user["id"]]):
        raise c.Conflict("unavailable", "That pilot is not available")
    open_count = await db[c.INTERCEPTS].count_documents({"wait_id": wait_id, "state": "offered"})
    if open_count >= MAX_OPEN_OFFERS_PER_WAIT:
        raise c.Conflict("slots_full", f"{MAX_OPEN_OFFERS_PER_WAIT} pilots are already being asked")

    pilot_user = (await c.users_by_id([session["user_id"]])).get(session["user_id"], {})
    cand = evaluate(pilot_view(session, pilot_user), wait_view(wait))
    if not cand.eligible:
        raise c.Conflict(cand.reason, "That pilot can't pick you up")
    if cand.eta_s < OFFER_MIN_ETA_S:
        raise c.Conflict("too_close", "Too close to stop safely; wait for the next pilot")
    intercept = await create_offer(wait, session, cand, "rider", rider_user, enforce_cooldown=False)
    if intercept is None:
        raise c.Conflict("pilot_busy", "That pilot is responding to someone else or was already asked")
    return intercept


async def pilot_offer(session_id: str, pilot_user: Dict[str, Any], wait_id: str) -> Dict[str, Any]:
    """A stopped pilot offers a lift to a rider waiting ahead. Equivalent to offer + accept."""
    from app.interception import pilots
    from app.interception.pilots import pilot_view
    from app.interception.riders import wait_view

    session = await db[c.PILOT_SESSIONS].find_one({"id": session_id, "user_id": pilot_user["id"]}, {"_id": 0})
    if not session or session["state"] != "active":
        raise c.Conflict("not_live", "You're not live")
    if not pilots.is_stopped(session):
        raise c.Conflict("moving", "Pull over safely to offer a lift")
    wait = await db[c.RIDER_WAITS].find_one({"id": wait_id, "state": "ready"}, {"_id": 0})
    if not wait:
        raise c.Conflict("not_waiting", "That rider isn't waiting any more")
    if frozenset((session["user_id"], wait["user_id"])) in await c.blocked_pairs([pilot_user["id"]]):
        raise c.Conflict("unavailable", "That rider is not available")
    # Already being asked about this very rider: offering a lift is just accepting that offer.
    # (Declining it first would burn the pair: a declined pair is never asked again.)
    open_offer = await db[c.INTERCEPTS].find_one(
        {"wait_id": wait_id, "pilot_session_id": session_id, "state": "offered"}, {"_id": 0})
    if open_offer:
        return await accept(open_offer["id"], pilot_user["id"])
    # A pair already used up (declined / timed out / passed) can't be asked again: refuse before
    # touching the pilot's current prompt, so a doomed tap doesn't cost them that other offer.
    if await db[c.INTERCEPTS].find_one({"wait_id": wait_id, "pilot_session_id": session_id,
                                        "state": {"$in": list(NO_REASK_STATES)}}):
        raise c.Conflict("already_asked", "You were already matched with this rider once")

    cand = evaluate(pilot_view(session, pilot_user), wait_view(wait))
    route = Route.from_doc(session["route"])
    s_pickup = pickup_still_reachable(route, session.get("progress_m", 0.0), c.latlng(wait["pickup"]),
                                      wait["pickup"]["bearing"])
    if s_pickup is None:
        raise c.Conflict("passed", "That rider is behind you")
    if not cand.eligible and cand.reason not in ("passed", "cannot_make_it"):
        raise c.Conflict(cand.reason, "This lift doesn't work for that rider")
    if not cand.eligible:  # pilot is right at the rider: build the candidate from the relaxed check
        cand = Candidate(True, "ok", s_pickup=s_pickup, along_m=max(0.0, s_pickup - session.get("progress_m", 0.0)))
    rider = (await c.users_by_id([wait["user_id"]])).get(wait["user_id"], {})
    if session.get("prompt_intercept_id"):
        prev = await db[c.INTERCEPTS].find_one({"id": session["prompt_intercept_id"]}, {"_id": 0})
        if prev:
            await close_offer(prev, "declined", "pilot_chose_another_rider")
    intercept = await create_offer(wait, session, cand, "pilot", rider, enforce_cooldown=False)
    if intercept is None:
        raise c.Conflict("already_asked", "You were already matched with this rider once")
    return await accept(intercept["id"], pilot_user["id"])
