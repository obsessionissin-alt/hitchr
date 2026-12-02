"""Rider planning and "Ready for pickup" waits (v1). State machine: section 7.2.

  ready ──(pilot accepts)──▶ matched ──(ride ends)──▶ closed
    ▲                           │
    └──(ride cancelled before meeting: pilot cancelled / missed / went offline)
  ready ──(rider cancels / 30 min expiry)──▶ closed

Pickup points: the default pickup is where the rider is, snapped to the road they are on, tagged
with the direction they want to travel. Residential lanes are first-class (docs/LANES_AND_DETOURS.md):
a rider inside a lane waits in that lane and pilots make a short detour to fetch them; the nearest
busier road is offered only as an extra option, with an honest note. On a divided road the pickup
moves to the carriageway going the rider's way. Known places (gates, chowks, hostels) label that
pickup and are offered as alternatives nearby.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple

from bson import ObjectId
from fastapi import HTTPException

from app.clock import now
from app.db import db
from app.engine import detours
from app.engine.geo import angle_diff_deg, haversine_m
from app.engine.matching import WaitView
from app.engine.routing import LANE_ROAD_TYPES, generic_road_type, get_routing_provider, is_generic_road_name
from app.events import record_event
from app.interception import common as c
from app.places import history as trip_log
from app.interception.rides import ACTIVE as ACTIVE_RIDE
from app.interception.rides import AT_POINT_M

WAIT_TTL_S = 30 * 60
AWAY_FROM_PICKUP_M = 300
DIRECTION_PROBE_M = 200
MAX_WALK_S = 15 * 60
NEAR_NAMED_POINT_M = 80  # "near Royal Stay hostel" label for the where-you-are pickup
NAMED_OPTION_RADIUS_M = 400  # known places offered as alternative pickups (~5 min walk)
MAX_NAMED_OPTIONS = 2
CARRIAGEWAY_RADIUS_M = 60  # roads this close count as "this spot" (both sides of a divided road)
MAX_SIDE_CANDIDATES = 8  # carriageways considered (one per street and direction)
OTHER_SIDE_M = 6  # chosen road this much further than the nearest one: tell the rider to cross
OPPOSITE_CARRIAGEWAY_DEG = 150  # ...but only if it's the opposite carriageway (one-way, anti-parallel)
WHERE_YOU_ARE_M = 30  # pickup further than this from the rider: say how far to walk
MAX_PICKUP_NAME = 120  # PickupPoint.name max_length in the API
DUPLICATE_OPTION_M = 80  # named options this close to an offered pickup are the same place
QUIET_ROAD_MPS = detours.LANE_MAX_SPEED_MPS  # residential lanes and slower (see detours.is_lane_road)
AT_MAIN_ROAD_M = 25  # a rider this close to a busier road is on it, not in the lane beside it
BUSIER_ROAD_RADIUS_M = 300  # in a lane: offer the nearest busier road within this as an extra option
UNNAMED_ROAD_POINT_M = 250  # unnamed road: label the pickup "Near <place>" up to this far away
PLAIN_ROAD_LABELS = ("This lane", "This road")  # ...else these (residential-class lanes / other roads)
LIVE_WALK_FRESH_S = 30  # the matcher uses the rider's live walk while their last good fix is this recent
MAX_RIDER_FIX_ACC_M = 50  # weaker rider fixes don't update the live walk (as pilots.MAX_FIX_ACCURACY_M)


def current_walk_s(wait: Dict[str, Any]) -> float:
    """Seconds the rider needs to reach the pickup: the live walk from their latest good fix while it
    is fresh, else the planned walk_s (fixed when they chose the pickup)."""
    live_at = wait.get("live_walk_at")
    if live_at is not None and wait.get("live_walk_s") is not None \
            and (now() - live_at).total_seconds() <= LIVE_WALK_FRESH_S:
        return wait["live_walk_s"]
    return wait.get("walk_s", 0.0)


def live_walk_s(provider, pos, pickup, planned_s: float) -> float:
    """Walk from a live fix: 0 once at the pickup (same radius as the ride's at-point check), and never
    more than planned (a rider drifting about while waiting can't make a pilot unreachable)."""
    if haversine_m(pos, pickup) <= AT_POINT_M:
        return 0
    return round(min(provider.walk_seconds(pos, pickup), planned_s))


def wait_view(wait: Dict[str, Any]) -> WaitView:
    p = wait["pickup"]
    return WaitView(
        wait_id=wait["id"],
        user_id=wait["user_id"],
        pickup=c.latlng(p),
        pickup_bearing=p["bearing"],
        destination=c.latlng(wait["destination"]),
        walk_s=current_walk_s(wait),
    )


def _road_direction(snap) -> float:
    return snap.road.polyline.bearing_at(snap.s)


def _side_candidates(cands):
    """One candidate per carriageway: bucket by street and travel direction, keep the nearest of each.

    A divided road is split at every junction, and lanes run alongside, so the nearest few roads are
    often consecutive pieces of the same carriageway. Cutting by distance alone would drop the
    opposite carriageway, which is the one this exists to find."""
    buckets: Dict[Any, Any] = {}
    for cand in cands:  # nearest first
        quadrant = int(((_road_direction(cand) + 45) % 360) // 90)
        key = (cand.road.group or cand.road.name, quadrant if cand.road.oneway else ("two-way", quadrant % 2))
        buckets.setdefault(key, cand)
    return list(buckets.values())[:MAX_SIDE_CANDIDATES]


def _is_other_side(nearest, chosen) -> bool:
    """The chosen road is the opposite carriageway of a divided road (not just the next piece of road
    or a side street), so the rider has to cross."""
    if chosen.road.id == nearest.road.id or chosen.lateral - nearest.lateral <= OTHER_SIDE_M:
        return False
    return (nearest.road.oneway and chosen.road.oneway
            and angle_diff_deg(_road_direction(nearest), _road_direction(chosen)) > OPPOSITE_CARRIAGEWAY_DEG)


def _heuristic_pickup(provider, cands, dest, walk_from) -> Tuple[Any, float]:
    """Destination off the network and unroutable: face whichever way along a road gets closer,
    driving one-way roads forwards only."""
    best = None
    for cand in cands:
        poly = cand.road.polyline
        walk_m = haversine_m(walk_from, cand.point)
        options = [(poly.point_at(cand.s + DIRECTION_PROBE_M), _road_direction(cand))]
        if not cand.road.oneway:
            options.append((poly.point_at(cand.s - DIRECTION_PROBE_M), (_road_direction(cand) + 180) % 360))
        for probe, bearing in options:
            score = haversine_m(probe, dest) + walk_m
            if best is None or score < best[0]:
                best = (score, cand, bearing)
    return best[1], best[2]


def _is_lane(snap) -> bool:
    return detours.is_lane_road(snap.road)


def _same_kind_of_road(cands):
    """The rider stays on the kind of road they are on: inside a lane, that lane (and the lanes
    meeting it); at a busier road, that road's carriageways. Nobody is moved between the two by
    default: pilots come into the lane (a short detour), and the busier road is an extra option."""
    if not cands:
        return cands
    roads = [x for x in cands if not _is_lane(x)]
    at_road = not _is_lane(cands[0]) or (bool(roads) and roads[0].lateral <= AT_MAIN_ROAD_M)
    return roads if at_road else [x for x in cands if _is_lane(x)]


def best_pickup(provider, near, dest, walk_from) -> Optional[Tuple[Any, float, bool]]:
    """Where around `near` to wait, and facing which way: (snap, bearing, other_side).

    Every pickup-friendly road of the same kind (lane / busier road) within CARRIAGEWAY_RADIUS_M
    counts as "this spot". On a divided road those are the two carriageways, and only one carries
    traffic towards the destination, so pick the fastest walk + drive. At a junction (Kandoli Chowk,
    or lanes meeting) the arms tie and the route decides the direction. Bearing = the route's
    initial direction. A destination off the network is routed to the network's nearest junction.
    """
    cands_fn = getattr(provider, "snap_candidates", None)
    if cands_fn is not None:
        cands = _side_candidates(_same_kind_of_road(cands_fn(near, CARRIAGEWAY_RADIUS_M, for_pickup=True))) \
            or cands_fn(near, None, for_pickup=True)[:1]
    else:
        one = provider.snap(near)
        cands = [one] if one is not None else []
    if not cands:
        return None
    route_from = getattr(provider, "route_from", None)

    def choose(target):
        best = None
        for cand in cands:
            route = route_from(cand, target) if route_from else provider.drive(cand.point, target)
            if route is None or route.distance_m < 20:
                continue
            cost = provider.walk_seconds(walk_from, cand.point) + route.duration_s
            if best is None or cost < best[0]:
                best = (cost, cand, route.polyline.bearing_at(min(5.0, route.distance_m / 2)))
        return best

    best = choose(dest)
    if best is None:
        nearest_junction = getattr(provider, "nearest_junction", None)
        proxy = nearest_junction(dest) if nearest_junction else None
        if proxy is not None and haversine_m(proxy, dest) > 1.0:
            best = choose(proxy)
    if best is None:
        chosen, bearing = _heuristic_pickup(provider, cands, dest, walk_from)
    else:
        _, chosen, bearing = best
    return chosen, bearing % 360, _is_other_side(cands[0], chosen)


def _plain_road_label(name: str) -> str:
    return PLAIN_ROAD_LABELS[0] if generic_road_type(name) in LANE_ROAD_TYPES else PLAIN_ROAD_LABELS[1]


def _fit_name(name: str) -> str:
    """Pickup names go back to the API as-is ("Wait here"), which caps them at MAX_PICKUP_NAME."""
    return name if len(name) <= MAX_PICKUP_NAME else name[:MAX_PICKUP_NAME - 1].rstrip() + "…"


def _busier_road_option(provider, here, dest) -> Optional[Dict[str, Any]]:
    """For a rider inside a lane: the nearest busier road, as an extra option with an honest note."""
    cands_fn = getattr(provider, "snap_candidates", None)
    if cands_fn is None:
        return None
    roads = [x for x in cands_fn(here, BUSIER_ROAD_RADIUS_M, for_pickup=True) if not _is_lane(x)]
    picked = best_pickup(provider, roads[0].point, dest, walk_from=here) if roads else None
    if picked is None:
        return None
    snap, bearing, _ = picked
    walk_s = provider.walk_seconds(here, snap.point)
    name = snap.road.name if not is_generic_road_name(snap.road.name) else "Main road"
    metres = round(haversine_m(here, snap.point), -1)
    return {
        "pickup": c.point_doc(snap.point, bearing=round(bearing, 1) % 360, road_id=snap.road.id,
                              name=_fit_name(f"{name} (walk about {metres:.0f} m)")),
        "walk_s": round(walk_s),
        "kind": "busier_road",
        "other_side": False,
        "in_lane": False,
        "note": f"More pilots pass here, {max(1, round(walk_s / 60))} min walk",
    }


def plan_pickups(location: Dict, destination: Dict) -> List[Dict[str, Any]]:
    """Pickup options: first where the rider is (snapped to the road they are on: inside a lane,
    the lane), then, for a rider in a lane, the nearest busier road, then known places nearby."""
    provider = get_routing_provider()
    here, dest = c.latlng(location), c.latlng(destination)
    picked = best_pickup(provider, here, dest, walk_from=here)
    if picked is None:
        raise HTTPException(status_code=422, detail="You're not near a supported road yet")
    snap, bearing, other_side = picked
    walk_s = provider.walk_seconds(here, snap.point)
    if walk_s > MAX_WALK_S:
        raise HTTPException(status_code=422, detail="The nearest pickup road is too far to walk")

    points_near = getattr(provider, "points_near", None)
    named = points_near(snap.point, NEAR_NAMED_POINT_M) if points_near else []
    if named:
        label = f"Near {named[0][0].name}"
    elif not is_generic_road_name(snap.road.name):
        label = snap.road.name
    else:  # an unnamed road ("residential"): name it after a place nearby, or just "this lane"
        nearby = points_near(snap.point, UNNAMED_ROAD_POINT_M) if points_near else []
        label = f"Near {nearby[0][0].name}" if nearby else _plain_road_label(snap.road.name)
    if other_side:
        where = "other side of the road: traffic there goes your way"
    elif haversine_m(here, snap.point) > WHERE_YOU_ARE_M:
        where = f"walk about {round(haversine_m(here, snap.point), -1):.0f} m"
    else:
        where = "where you are"
    options = [{
        "pickup": c.point_doc(snap.point, bearing=round(bearing, 1) % 360, road_id=snap.road.id, name=_fit_name(f"{label} ({where})")),
        "walk_s": round(walk_s),
        "kind": "on_road",
        "other_side": other_side,
        "in_lane": _is_lane(snap),  # pilots nearby come into the lane (a short detour for them)
    }]
    if _is_lane(snap):
        busier = _busier_road_option(provider, here, dest)
        if busier and all(haversine_m(c.latlng(busier["pickup"]), c.latlng(o["pickup"])) >= DUPLICATE_OPTION_M
                          for o in options):
            options.append(busier)
    first_named = len(options)
    for point, _ in (points_near(here, NAMED_OPTION_RADIUS_M) if points_near else []):
        if haversine_m(point.point, snap.point) < NEAR_NAMED_POINT_M or haversine_m(point.point, dest) < NEAR_NAMED_POINT_M:
            continue  # already where the rider is / it's the destination itself
        p = best_pickup(provider, point.point, dest, walk_from=here)
        if p is None:
            continue
        psnap, pbearing, _ = p
        if any(haversine_m(psnap.point, c.latlng(o["pickup"])) < DUPLICATE_OPTION_M for o in options):
            continue  # same place mapped twice (a station and its bus stop), or the same pickup again
        options.append({
            "pickup": c.point_doc(psnap.point, bearing=round(pbearing, 1) % 360, road_id=psnap.road.id, name=_fit_name(point.name)),
            "walk_s": round(provider.walk_seconds(here, psnap.point)),
            "kind": "named",
            "other_side": False,
            "in_lane": _is_lane(psnap),
        })
        if len(options) >= first_named + MAX_NAMED_OPTIONS:
            break
    return options


async def live_supply(option: Dict[str, Any], destination: Dict, user_id: str) -> Optional[Dict[str, Any]]:
    """Only real, current pilots count (including those who'd make a short detour into the rider's
    lane). Returns None when nobody is approaching."""
    from app.interception.pilots import pilot_view

    pickup, to = c.latlng(option["pickup"]), c.latlng(destination)
    probe = WaitView(wait_id=f"plan:{pickup[0]:.5f},{pickup[1]:.5f}>{to[0]:.4f},{to[1]:.4f}", user_id=user_id,
                     pickup=pickup, pickup_bearing=option["pickup"]["bearing"], destination=to,
                     walk_s=option["walk_s"])
    sessions = [s async for s in db[c.PILOT_SESSIONS].find({"state": "active"}, {"_id": 0})]
    users = await c.users_by_id(s["user_id"] for s in sessions)
    provider = get_routing_provider()
    budget = detours.Budget(detours.ROUTES_PER_REQUEST, detours.ROUTING_S_PER_REQUEST)
    busy = {r["pilot_session_id"] async for r in db[c.RIDES].find({"state": {"$in": list(ACTIVE_RIDE)}},
                                                                   {"_id": 0, "pilot_session_id": 1})}
    etas = []
    for s in sessions:
        cand = detours.plan_pair(provider, pilot_view(s, users.get(s["user_id"], {})), probe, budget,
                                 offer_now=False, detours_ok=s["id"] not in busy)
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
    await trip_log.wait_created(wait)  # trip history (app/places), never raises
    return wait


async def rider_fix(wait_id: str, user_id: str, fix: Dict[str, Any]) -> Dict[str, Any]:
    from app.interception import rides

    wait = await db[c.RIDER_WAITS].find_one({"id": wait_id, "user_id": user_id}, {"_id": 0})
    if not wait or wait["state"] not in ("ready", "matched"):
        raise c.Conflict("not_waiting", "You're not waiting for a ride")
    pos = (fix["lat"], fix["lng"])
    pickup = c.latlng(wait["pickup"])
    away = haversine_m(pos, pickup) > AWAY_FROM_PICKUP_M
    t = now()
    update = {"last_fix": c.point_doc(pos, acc=fix.get("acc")), "last_fix_at": t, "away_from_pickup": away}
    # walk_s stays the planned walk; the matcher uses live_walk_s while it's fresh (current_walk_s).
    if fix.get("acc") is None or fix["acc"] <= MAX_RIDER_FIX_ACC_M:
        planned = wait.get("walk_s")
        update["live_walk_s"] = live_walk_s(get_routing_provider(), pos, pickup,
                                            planned if planned is not None else MAX_WALK_S)
        update["live_walk_at"] = t
    await db[c.RIDER_WAITS].update_one({"id": wait_id}, {"$set": update})
    if wait["state"] == "matched" and wait.get("ride_id"):
        await rides.on_rider_fix(wait["ride_id"], pos)
    await trip_log.rider_fix(wait, fix)  # GPS trail (app/places), never raises
    return {"walk_s": round(current_walk_s({**wait, **update})), "away_from_pickup": away, "state": wait["state"]}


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
    await trip_log.wait_closed(wait["id"])  # trip outcome (app/places), never raises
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
