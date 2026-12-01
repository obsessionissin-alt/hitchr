"""The rolling matcher. Section 6.

`tick()` runs every MATCH_INTERVAL_S in the background (and is called directly by tests and the
simulator on virtual time). Each tick:

  1. enforce deadlines: silent / expired pilot sessions, expired waits, missed-pickup grace
  2. re-validate every open offer (passed, timed out, pilot offline, route changed, full)
  3. for each waiting rider (longest-waiting first): rank all live pilots, store the top list
     with reasons for anyone who dropped off, and fill free offer slots with the best pilots
     whose ETA is inside the safe prompt window

All state changes are conditional updates, so ticks and API calls can interleave safely.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, Dict, List

from app.clock import now
from app.db import db
from app.engine.matching import (
    OFFER_MAX_ETA_S,
    OFFER_MIN_ETA_S,
    evaluate,
    held_candidate,
    pickup_still_reachable,
)
from app.engine.routing import Route
from app.interception import common as c
from app.interception import intercepts, pilots, riders, rides

logger = logging.getLogger(__name__)

MATCH_INTERVAL_S = 2.0
TOP_N = 3


async def _enforce_deadlines() -> None:
    t = now()
    silent = t - timedelta(seconds=pilots.SESSION_END_AFTER_S)
    async for s in db[c.PILOT_SESSIONS].find({"state": "active", "last_fix_at": {"$lt": silent}}, {"_id": 0, "id": 1}):
        await pilots.end_session(s["id"], "no_location_updates")
    async for s in db[c.PILOT_SESSIONS].find({"state": "active", "expires_at": {"$lte": t}}, {"_id": 0, "id": 1}):
        await pilots.end_session(s["id"], "max_duration")
    async for w in db[c.RIDER_WAITS].find({"state": "ready", "expires_at": {"$lte": t}}, {"_id": 0}):
        await riders.close_wait(w, "expired")
    await rides.sweep_rides()


async def _revalidate_offers(sessions: Dict[str, Dict[str, Any]]) -> None:
    t = now()
    async for it in db[c.INTERCEPTS].find({"state": "offered"}, {"_id": 0}):
        session = sessions.get(it["pilot_session_id"])
        if session is None:
            await intercepts.close_offer(it, "invalidated", "pilot_offline")
            continue
        wait = await db[c.RIDER_WAITS].find_one({"id": it["wait_id"]}, {"_id": 0, "state": 1})
        if not wait or wait["state"] != "ready":
            await intercepts.close_offer(it, "withdrawn", "rider_not_waiting")
            continue
        if session.get("seats_free", 0) <= 0:
            await intercepts.close_offer(it, "invalidated", "seats_full")
            continue
        route = Route.from_doc(session["route"])
        reachable = pickup_still_reachable(route, session.get("progress_m", 0.0), c.latlng(it["pickup"]),
                                           it["pickup"]["bearing"])
        if reachable is None:
            changed = session.get("route_version", 1) != it.get("route_version", 1)
            await intercepts.close_offer(it, "invalidated" if changed else "passed",
                                         "changed_route" if changed else "pilot_passed_pickup")
            continue
        if it["deadline_at"] <= t:
            await intercepts.close_offer(it, "timed_out", "no_response")


def _opportunity(session: Dict[str, Any], user: Dict[str, Any], cand, offer_state) -> Dict[str, Any]:
    route = Route.from_doc(session["route"])
    pos = route.polyline.point_at(session.get("progress_m", 0.0))  # snapped to the road, not raw GPS
    return {
        "pilot_session_id": session["id"],
        "pilot": c.profile_card(user),
        "vehicle_type": session.get("vehicle_type"),
        "seats_free": session.get("seats_free", 0),
        "eta_s": round(cand.eta_s),
        "along_m": round(cand.along_m),
        "score": cand.score,
        "position": c.point_doc(pos, heading=round(route.polyline.bearing_at(session.get("progress_m", 0.0)), 1)),
        "takes_you_pct": round(min(cand.progress, 1.0) * 100),
        "offer_state": offer_state,
    }


async def tick() -> Dict[str, int]:
    await _enforce_deadlines()

    sessions = {s["id"]: s async for s in db[c.PILOT_SESSIONS].find({"state": "active"}, {"_id": 0})}
    await _revalidate_offers(sessions)
    # Re-read: revalidation may have released prompt slots or seats.
    sessions = {s["id"]: s async for s in db[c.PILOT_SESSIONS].find({"state": "active"}, {"_id": 0})}

    waits = [w async for w in db[c.RIDER_WAITS].find({"state": "ready"}, {"_id": 0}).sort("created_at", 1)]
    if not waits:
        return {"waits": 0, "offers": 0}
    users = await c.users_by_id([s["user_id"] for s in sessions.values()] + [w["user_id"] for w in waits])
    blocked = await c.blocked_pairs(users.keys())
    views = {sid: pilots.pilot_view(s, users.get(s["user_id"], {})) for sid, s in sessions.items()}

    offers_made = 0
    for wait in waits:
        wv = riders.wait_view(wait)
        open_by_session: Dict[str, str] = {}
        offer_s: Dict[str, float] = {}
        no_reask: set = set()
        closed: Dict[str, Any] = {}  # session -> (closed_at, reason) of its latest closed offer
        async for it in db[c.INTERCEPTS].find({"wait_id": wait["id"]},
                                              {"_id": 0, "pilot_session_id": 1, "state": 1, "reason": 1,
                                               "closed_at": 1, "s_pickup": 1}):
            sid = it["pilot_session_id"]
            if it["state"] == "offered":
                open_by_session[sid] = "offered"
                offer_s[sid] = it.get("s_pickup", 0.0)
            elif it.get("closed_at"):
                if sid not in closed or it["closed_at"] >= closed[sid][0]:
                    closed[sid] = (it["closed_at"], it.get("reason") or it["state"])
            if it["state"] in intercepts.NO_REASK_STATES:
                no_reask.add(sid)
        ranked: List = []
        reasons: Dict[str, str] = {}
        held: List = []  # open offers whose pilot no longer passes `evaluate` (e.g. cannot_make_it up close)
        for sid, pv in views.items():
            if frozenset((pv.user_id, wait["user_id"])) in blocked:
                continue
            cand = evaluate(pv, wv)
            if cand.eligible:
                ranked.append((cand, sid))
            else:
                reasons[sid] = cand.reason
                if sid in open_by_session:
                    held.append((held_candidate(pv, wv, offer_s[sid]), sid))
        ranked.sort(key=lambda x: x[0].score, reverse=True)

        # Fill free offer slots with the best pilots in the safe prompt window.
        open_offers = len(open_by_session)
        for cand, sid in ranked:
            if open_offers >= intercepts.MAX_OPEN_OFFERS_PER_WAIT:
                break
            if sid in no_reask or not (OFFER_MIN_ETA_S <= cand.eta_s <= OFFER_MAX_ETA_S):
                continue
            session = sessions[sid]
            if session.get("prompt_intercept_id"):
                continue
            rider = users.get(wait["user_id"], {})
            made = await intercepts.create_offer(wait, session, cand, "system", rider)
            if made:
                open_offers += 1
                offers_made += 1
                open_by_session[sid] = "offered"
                session["prompt_intercept_id"] = made["id"]  # one prompt per pilot per tick

        # The rider sees the top pilots plus every pilot being asked about them: a pilot holding an open
        # offer leaves the list only when that offer closes (never "cannot_make_it" while still asked).
        shown = ranked[:TOP_N] + [x for x in ranked[TOP_N:] if x[1] in open_by_session] + held

        # Pilots who were on this rider's list last tick but aren't now: say why. An offer that closed since
        # says why it closed (offered on the last list counts too: it may have closed while that tick ran).
        previous = {o["pilot_session_id"] for o in wait.get("opportunities", [])}
        was_offered = {o["pilot_session_id"] for o in wait.get("opportunities", []) if o.get("offer_state")}
        since = wait.get("matched_at_tick")
        just_closed = {sid: why for sid, (at, why) in closed.items()
                       if sid in was_offered or since is None or at >= since}
        current = {sid for _, sid in shown}
        dropped = [{"pilot_session_id": sid, "at": now(),
                    "reason": "went_offline" if sid not in views else just_closed[sid] if sid in just_closed
                    else reasons.get(sid, "went_offline")}
                   for sid in previous - current]

        opportunities = [_opportunity(sessions[sid], users.get(sessions[sid]["user_id"], {}), cand,
                                      open_by_session.get(sid))
                         for cand, sid in shown]
        update: Dict[str, Any] = {"$set": {"opportunities": opportunities, "matched_at_tick": now()}}
        if dropped:
            update["$push"] = {"dropped": {"$each": dropped, "$slice": -5}}
        await db[c.RIDER_WAITS].update_one({"id": wait["id"], "state": "ready"}, update)
        old_ids = [o["pilot_session_id"] for o in wait.get("opportunities", [])]
        if dropped or old_ids != [o["pilot_session_id"] for o in opportunities]:
            await c.notify(wait["user_id"], "opportunities.updated", wait_id=wait["id"])
    return {"waits": len(waits), "offers": offers_made}


async def pilot_opportunities(session_id: str, user_id: str) -> List[Dict[str, Any]]:
    """Riders waiting ahead on the pilot's route. Pickup points only, never rider GPS or identity."""
    session = await db[c.PILOT_SESSIONS].find_one({"id": session_id, "user_id": user_id, "state": "active"},
                                                  {"_id": 0})
    if not session:
        raise c.Conflict("not_live", "You're not live")
    me = (await c.users_by_id([user_id])).get(user_id, {})
    pv = pilots.pilot_view(session, me)
    waits = [w async for w in db[c.RIDER_WAITS].find({"state": "ready"}, {"_id": 0})]
    blocked = await c.blocked_pairs([user_id])
    out = []
    for w in waits:
        if frozenset((user_id, w["user_id"])) in blocked:
            continue
        cand = evaluate(pv, riders.wait_view(w))
        if cand.eligible:
            out.append({
                "wait_id": w["id"],
                "pickup": {k: w["pickup"][k] for k in ("lat", "lng", "name") if k in w["pickup"]},
                "destination_name": w["destination"].get("name"),
                "along_m": round(cand.along_m),
                "eta_s": round(cand.eta_s),
                "rider_walk_s": round(riders.current_walk_s(w)),
            })
    return sorted(out, key=lambda o: o["along_m"])


async def ensure_indexes() -> None:
    ps, rw, it, rd = (db[c.PILOT_SESSIONS], db[c.RIDER_WAITS], db[c.INTERCEPTS], db[c.RIDES])
    await ps.create_index("id", unique=True)
    await ps.create_index("user_id", unique=True, partialFilterExpression={"state": "active"},
                          name="one_active_session_per_user")
    await ps.create_index([("state", 1), ("last_fix_at", 1)])
    await rw.create_index("id", unique=True)
    await rw.create_index("user_id", unique=True, partialFilterExpression={"state": {"$in": ["ready", "matched"]}},
                          name="one_open_wait_per_user")
    await rw.create_index([("state", 1), ("created_at", 1)])
    await it.create_index("id", unique=True)
    await it.create_index([("wait_id", 1), ("pilot_session_id", 1)], unique=True, name="one_open_offer_per_pair",
                          partialFilterExpression={"state": "offered"})
    await it.create_index([("state", 1), ("deadline_at", 1)])
    await it.create_index([("pilot_id", 1), ("state", 1)])
    await rd.create_index("id", unique=True)
    await rd.create_index([("pilot_session_id", 1), ("state", 1)])
    await rd.create_index([("pilot_id", 1), ("state", 1)])
    await rd.create_index([("rider_id", 1), ("state", 1)])
    await db.blocks.create_index([("blocker_id", 1), ("blocked_id", 1)], unique=True)
