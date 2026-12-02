"""Planning short pilot detours into lanes (docs/LANES_AND_DETOURS.md).

The matcher's hot path never routes for on-route pickups. A pickup OFF the pilot's route (a rider
waiting inside a residential lane) needs two router calls:

    head = drive(pilot now -> pickup)        tail = drive(pickup -> pilot's destination)
    extra_s = head + tail - (rest of the pilot's current route)

and a drop-off inside the rider's lane two more (pickup -> rider's destination -> pilot's
destination). To keep the 2 s matcher tick fast:

  - a cheap straight-line prefilter (pickup within PREFILTER_M of the route ahead, pilot within
    PLAN_AHEAD_ETA_S of it) runs before any routing
  - router calls per tick are capped (Budget); pairs that miss out are planned on a later tick
  - plans are cached per (pilot session, route_version, wait). A plan stays valid while the pilot
    is still on its head (before the turn into the lane); after that, or for a detour that was too
    long, it is re-planned only once the pilot has driven REPLAN_AFTER_M further.

Works with any RoutingProvider (drive / snap); nothing here is specific to the curated networks. Every
drive uses the pilot's vehicle profile (PilotView.profile: a scooter's detour never takes an expressway).
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Dict, Iterable, Optional, Set, Tuple

from app.engine.geo import LatLng, haversine_m
from app.engine.matching import (
    MAX_DROPOFF_DETOUR_S,
    MAX_PICKUP_DETOUR_S,
    MIN_PROGRESS,
    OFFER_MAX_ETA_S,
    Candidate,
    Detour,
    PilotView,
    WaitView,
    best_dropoff,
    detour_progress,
    evaluate,
    join_routes,
    position_of,
    turn_off_route,
)
from app.engine.routing import LANE_ROAD_TYPES, Route, generic_road_type

PREFILTER_M = 800  # only pickups / drop-offs this close (straight line) to the pilot's route are routed
PLAN_AHEAD_ETA_S = OFFER_MAX_ETA_S + 60  # don't plan for pilots further away than this from the turn
REPLAN_AFTER_M = 500  # a detour driven past (or too long) is re-planned only after this much more progress
ROUTES_PER_TICK = 10  # router calls the matcher may spend per tick (a detour needs two)
ROUTES_PER_REQUEST = 4  # ...and an API request (plan, ping, pilot offer)
# Router calls are synchronous (they hold the event loop). With GraphHopper down the tile fallback can
# take ~1 s a call, so the call caps alone don't bound the time: stop starting new calls after these.
ROUTING_S_PER_TICK = 0.6
ROUTING_S_PER_REQUEST = 0.5
DROPOFF_MIN_WALK_M = 100  # drop inside the lane only if the on-route drop-off leaves a longer walk
DROPOFF_MIN_GAIN_M = 50  # ...and the lane drop-off is at least this much closer to the destination
PICKUP_MATCH_M = 30  # the head must really end at the pickup
LANE_MAX_SPEED_MPS = 18 / 3.6  # roads slower than this are lanes (residential, service, living streets)
LANE_PROBE_M = 50  # "in a lane": the last metres of the drive into the point are that slow
MAX_CACHE_ENTRIES = 5000


class Budget:
    """Router calls (and wall-clock seconds) left for this tick / request."""

    def __init__(self, calls: int, seconds: Optional[float] = None):
        self.calls = calls
        self.used = 0
        self.deadline = None if seconds is None else time.perf_counter() + seconds

    def take(self, n: int) -> bool:
        if self.calls < n or (self.deadline is not None and time.perf_counter() > self.deadline):
            return False
        self.calls -= n
        self.used += n
        return True


@dataclass
class _Plan:
    progress_m: float  # pilot's progress on their route when planned
    pickup: Optional[Detour] = None  # pickup detour (head set; may be too long), None if impossible
    reason: str = "ok"
    dropoff_done: bool = False
    full: Optional[Detour] = None  # with the drop-off inside the rider's lane added


_cache: Dict[Tuple[str, int, str], _Plan] = {}


def clear() -> None:
    _cache.clear()


def prune(alive: Set[Tuple[str, int]], wait_ids: Iterable[str]) -> None:
    """Forget plans for pilot routes that no longer exist and waits that are over."""
    waits = set(wait_ids)
    for key in [k for k in _cache if (k[0], k[1]) not in alive or k[2] not in waits]:
        del _cache[key]


def _key(pilot: PilotView, wait: WaitView) -> Tuple[str, int, str]:
    return pilot.session_id, pilot.route_version, wait.wait_id


def _remember(key: Tuple[str, int, str], plan: _Plan) -> _Plan:
    if len(_cache) >= MAX_CACHE_ENTRIES:
        _cache.pop(next(iter(_cache)))  # oldest first (dicts keep insertion order)
    _cache[key] = plan
    return plan


def is_lane_road(road) -> bool:
    """A residential lane / service road / living street: by OSM class when the network knows it
    (road tiles), else by its typical speed or an unnamed lane-type name (curated networks)."""
    kind = getattr(road, "kind", None)
    if kind:
        return generic_road_type(kind) in LANE_ROAD_TYPES
    speed = getattr(road, "speed_mps", None)
    return (speed is not None and speed < LANE_MAX_SPEED_MPS) \
        or generic_road_type(getattr(road, "name", "")) in LANE_ROAD_TYPES


def in_lane(provider, leg: Route, point: LatLng) -> bool:
    """Does the drive into `point` end inside a lane? Judged from the leg's own timings (slow last
    metres), else from the road the point snaps to (an unnamed residential/service road)."""
    length = leg.polyline.length
    probe = min(LANE_PROBE_M, length)
    if probe >= 5:
        secs = leg.duration_s - leg.duration_at(length - probe)
        if secs > 0 and probe / secs < LANE_MAX_SPEED_MPS:
            return True
    snap_fn = getattr(provider, "snap", None)
    if snap_fn is None:
        return False
    try:
        snap = snap_fn(point)
    except Exception:  # a provider without local road data: judge by timings only
        return False
    road = getattr(snap, "road", None)
    return road is not None and is_lane_road(road)


def _nearness(pilot: PilotView, wait: WaitView) -> Tuple[Optional[float], bool]:
    """Straight-line distance of the pickup from the pilot's route ahead, if worth routing for: close
    enough, soon enough, and the route onwards takes the rider usefully towards their destination
    (a pilot going the other way costs no routing). Else None, and whether that verdict holds for
    the rest of this route (too far off it / wrong direction) or may change as the pilot nears."""
    route = pilot.route
    poly = route.polyline
    start = min(max(pilot.progress_m, 0.0), poly.length)
    if poly.length - start < 1.0:
        return None, True
    pr = poly.project(wait.pickup, s_min=start)
    if pr.lateral > PREFILTER_M:
        return None, True
    if route.duration_at(pr.s) - route.duration_at(start) > PLAN_AHEAD_ETA_S:
        return None, False
    d0 = haversine_m(wait.pickup, wait.destination)
    _, _, remaining = best_dropoff(route, pr.s, wait.destination)
    if d0 <= 0 or (d0 - remaining) / d0 < MIN_PROGRESS:
        return None, True
    return pr.lateral, False


def _end_bearing(route: Route) -> float:
    return route.polyline.bearing_at(route.polyline.length)


def _plan_pickup(provider, pilot: PilotView, wait: WaitView, off_m: float) -> _Plan:
    route, progress = pilot.route, pilot.progress_m
    plan = _Plan(progress_m=progress)
    head = provider.drive(position_of(route, progress), wait.pickup, heading=route.polyline.bearing_at(progress),
                          profile=pilot.profile)
    if head is None or haversine_m(head.polyline.coords[-1], wait.pickup) > PICKUP_MATCH_M:
        plan.reason = "no_detour_route"
        return plan
    tail = provider.drive(wait.pickup, route.polyline.coords[-1], heading=_end_bearing(head), profile=pilot.profile)
    if tail is None:
        plan.reason = "no_detour_route"
        return plan
    rest = route.duration_s - route.duration_at(progress)
    extra = max(0.0, head.duration_s + tail.duration_s - rest)
    plan.pickup = Detour(tail=tail, head=head, pickup_extra_s=extra, pickup_off_m=off_m,
                         pickup_in_lane=in_lane(provider, head, wait.pickup),
                         turn_s=turn_off_route(head, route, progress))
    plan.reason = "ok" if extra <= MAX_PICKUP_DETOUR_S else "detour_too_long"
    return plan


def pickup_detour(provider, pilot: PilotView, wait: WaitView, budget: Budget) -> Tuple[Optional[Detour], str]:
    """The detour to a pickup that is off the pilot's route: (detour, reason). The detour may be too
    long (evaluate reports "detour_too_long"); None with "off_route" (too far to bother),
    "detour_pending" (no router budget left this tick), "passed_turn" or "no_detour_route"."""
    key = _key(pilot, wait)
    plan = _cache.get(key)
    if plan is not None and (plan.pickup is not None or plan.reason != "ok"):  # not a drop-off-only plan
        if plan.pickup is not None and detour_progress(plan.pickup, pilot.route, pilot.progress_m) is not None:
            return plan.full or plan.pickup, plan.reason
        if pilot.progress_m - plan.progress_m < REPLAN_AFTER_M:
            return None, plan.reason if plan.pickup is None else "passed_turn"
    off_m, settled = _nearness(pilot, wait)
    if off_m is None:
        if settled:  # not worth checking again until the pilot has moved on a good way
            _remember(key, _Plan(progress_m=pilot.progress_m, reason="off_route"))
        return None, "off_route"
    if not budget.take(2):
        return None, "detour_pending"
    plan = _remember(key, _plan_pickup(provider, pilot, wait, off_m))
    return plan.pickup, plan.reason


def dropoff_detour(provider, pilot: PilotView, wait: WaitView, cand: Candidate, budget: Budget,
                   plan_now: bool = True) -> Optional[Detour]:
    """For an eligible candidate: the same trip but dropping the rider inside their destination lane,
    if that adds at most MAX_DROPOFF_DETOUR_S. Cached; with plan_now=False only a cached answer."""
    if cand.detour is not None and cand.detour.dropoff is not None:
        return cand.detour
    key = _key(pilot, wait)
    plan = _cache.get(key)
    if plan is not None and plan.dropoff_done:
        return plan.full
    if not plan_now:
        return None
    pickup_detour = cand.detour if cand.detour is not None and cand.detour.head is not None else None
    after, s_from = (pickup_detour.tail, 0.0) if pickup_detour is not None else (pilot.route, cand.s_pickup)
    _, _, remaining = best_dropoff(after, s_from, wait.destination)
    if remaining <= DROPOFF_MIN_WALK_M or remaining > PREFILTER_M:
        _remember(key, plan or _Plan(progress_m=pilot.progress_m)).dropoff_done = True
        return None
    if not budget.take(2):
        return None
    plan = _remember(key, plan or _Plan(progress_m=pilot.progress_m))
    plan.dropoff_done = True
    plan.full = _plan_dropoff(provider, pilot, wait, pickup_detour, after, s_from, remaining)
    return plan.full


def _plan_dropoff(provider, pilot: PilotView, wait: WaitView, pickup_detour: Optional[Detour], after: Route,
                  s_from: float, remaining: float) -> Optional[Detour]:
    to_rider = provider.drive(wait.pickup, wait.destination, heading=after.polyline.bearing_at(s_from),
                              profile=pilot.profile)
    if to_rider is None:
        return None
    drop = to_rider.polyline.coords[-1]
    if haversine_m(drop, wait.destination) > remaining - DROPOFF_MIN_GAIN_M or not in_lane(provider, to_rider, drop):
        return None
    onwards = provider.drive(drop, pilot.route.polyline.coords[-1], heading=_end_bearing(to_rider),
                             profile=pilot.profile)
    if onwards is None:
        return None
    rest = after.duration_s - after.duration_at(s_from)
    extra = max(0.0, to_rider.duration_s + onwards.duration_s - rest)
    if extra > MAX_DROPOFF_DETOUR_S:
        return None
    tail = join_routes([to_rider, onwards])
    if tail is None:
        return None
    base = pickup_detour or Detour(tail=tail)
    return Detour(tail=tail, head=base.head, pickup_extra_s=base.pickup_extra_s, pickup_off_m=base.pickup_off_m,
                  pickup_in_lane=base.pickup_in_lane, turn_s=base.turn_s, dropoff=drop, s_dropoff=to_rider.polyline.length,
                  dropoff_extra_s=extra, dropoff_off_m=after.polyline.project(drop, s_min=s_from).lateral)


def plan_pair(provider, pilot: PilotView, wait: WaitView, budget: Budget, offer_now: bool = True,
              detours_ok: bool = True) -> Candidate:
    """evaluate() plus detours: a pickup detour when the pickup is off the route, and a drop-off
    inside the rider's lane for eligible candidates (planned only when `offer_now`).
    detours_ok=False (the pilot is on the way to another rider's pickup): on-route only."""
    cand = evaluate(pilot, wait)
    if not detours_ok:
        return cand
    if cand.reason == "off_route":
        det, why = pickup_detour(provider, pilot, wait, budget)
        cand = evaluate(pilot, wait, det) if det is not None else Candidate(False, why)
    if cand.eligible:
        full = dropoff_detour(provider, pilot, wait, cand, budget, plan_now=offer_now and cand.in_offer_window)
        if full is not None and full is not cand.detour:
            with_drop = evaluate(pilot, wait, full)
            if with_drop.eligible:
                cand = with_drop
    return cand
