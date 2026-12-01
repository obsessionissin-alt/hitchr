"""Interception matching: pure evaluation of one (pilot, waiting rider) pair.

See docs/INTERCEPTION_ARCHITECTURE.md section 6. No I/O here; the matcher service feeds
in views of the current state and acts on the results. Every threshold is a named constant
so it can be tuned from field data.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from app.engine.geo import LatLng, angle_diff_deg, haversine_m
from app.engine.routing import Route

FRESH_FIX_S = 20  # pilot hidden after this long without a fix
ON_ROUTE_M = 30  # pickup must be this close to the pilot's route
DIRECTION_TOLERANCE_DEG = 60  # pickup's served direction vs route direction at that point
AHEAD_MIN_M = 80  # pickup must be at least this far ahead of the pilot
HORIZON_S = 600  # don't consider pilots more than 10 min away
SLACK_MIN_S = -10  # rider may arrive at most this late relative to the pilot
MIN_PROGRESS = 0.3  # ride must remove >= 30% of the rider's distance...
SHORT_REMAINDER_M = 2000  # ...or leave them within 2 km of their destination
OFFER_MIN_ETA_S = 45  # closer than this: not enough time to pull over safely
OFFER_MAX_ETA_S = 240  # further than this: too early to prompt the pilot
MIN_SPEED_FOR_OBS_MPS = 2.0
DROPOFF_SAMPLE_M = 50

WEIGHTS = {"reach": 0.40, "progress": 0.30, "trust": 0.15, "reliability": 0.10, "eta": 0.05}


@dataclass
class PilotView:
    session_id: str
    user_id: str
    route: Route
    progress_m: float
    speed_mps: Optional[float]
    fix_age_s: float
    seats_free: int
    wait_window_s: float = 0.0
    trust: float = 0.5
    reliability: float = 0.8


@dataclass
class WaitView:
    wait_id: str
    user_id: str
    pickup: LatLng
    pickup_bearing: float
    destination: LatLng
    walk_s: float


@dataclass
class Candidate:
    eligible: bool
    reason: str = "ok"
    s_pickup: float = 0.0
    along_m: float = 0.0
    eta_s: float = 0.0
    slack_s: float = 0.0
    progress: float = 0.0
    remaining_m: float = 0.0
    dropoff: Optional[LatLng] = None
    dropoff_s: float = 0.0
    score: float = 0.0
    features: Dict[str, Any] = field(default_factory=dict)

    @property
    def in_offer_window(self) -> bool:
        return self.eligible and OFFER_MIN_ETA_S <= self.eta_s <= OFFER_MAX_ETA_S


def p_reach(slack_s: float) -> float:
    return 1.0 / (1.0 + math.exp(-slack_s / 30.0))


def locate_pickup(route: Route, progress_m: float, pickup: LatLng, pickup_bearing: float) -> tuple[str, float]:
    """Where the pickup lies on the pilot's route: ("ahead"|"passed"|"off_route"|"wrong_direction", s)."""
    poly = route.polyline
    # Project onto the route from the pilot onwards (so a loop's earlier pass can't capture it), then
    # apply the AHEAD_MIN margin to the true position. Windowing at progress + AHEAD_MIN instead would
    # clamp a just-ahead pickup to the window edge and call it "ahead" when it is within ON_ROUTE_M.
    from_pilot = min(max(progress_m, 0.0), poly.length)
    if from_pilot < poly.length:
        ahead = poly.project(pickup, s_min=from_pilot)
        if ahead.lateral <= ON_ROUTE_M:
            if angle_diff_deg(ahead.bearing, pickup_bearing) > DIRECTION_TOLERANCE_DEG:
                return "wrong_direction", ahead.s
            if ahead.s - progress_m < AHEAD_MIN_M:
                return "passed", ahead.s
            return "ahead", ahead.s
    anywhere = poly.project(pickup)
    if anywhere.lateral <= ON_ROUTE_M:
        if angle_diff_deg(anywhere.bearing, pickup_bearing) > DIRECTION_TOLERANCE_DEG:
            return "wrong_direction", anywhere.s
        return "passed", anywhere.s
    return "off_route", anywhere.s


PASSED_BEYOND_M = 40  # an open offer is "passed" once the pilot is this far beyond the pickup


def pickup_still_reachable(route: Route, progress_m: float, pickup: LatLng, pickup_bearing: float) -> Optional[float]:
    """For an offer already made: is the pickup still at/ahead of the pilot? Returns s or None.

    Looser than `locate_pickup`: a pilot who has pulled over right at the rider (or rolled a few
    metres past) has not passed them. That is the natural hitchhiking stop.
    """
    poly = route.polyline
    start = max(0.0, progress_m - PASSED_BEYOND_M)
    if start >= poly.length:
        return None
    pr = poly.project(pickup, s_min=start)
    if start > 0 and pr.s - start < 0.5:
        return None  # clamped to the window edge: the pickup is further behind than PASSED_BEYOND_M
    if pr.lateral > ON_ROUTE_M or angle_diff_deg(pr.bearing, pickup_bearing) > DIRECTION_TOLERANCE_DEG:
        return None
    return pr.s


def estimate_eta(pilot: PilotView, s_pickup: float) -> float:
    along = max(0.0, s_pickup - pilot.progress_m)
    route_eta = max(0.0, pilot.route.duration_at(s_pickup) - pilot.route.duration_at(pilot.progress_m))
    if pilot.speed_mps is not None and pilot.speed_mps >= MIN_SPEED_FOR_OBS_MPS:
        return 0.5 * route_eta + 0.5 * (along / pilot.speed_mps)
    return route_eta


def best_dropoff(route: Route, s_from: float, destination: LatLng) -> tuple[float, LatLng, float]:
    """Point on the route after s_from closest to the destination: (s, point, distance_m)."""
    best_s, best_pt, best_d = s_from, route.polyline.point_at(s_from), float("inf")
    for s, pt in route.polyline.sample(s_from, route.polyline.length, DROPOFF_SAMPLE_M):
        d = haversine_m(pt, destination)
        if d < best_d:
            best_s, best_pt, best_d = s, pt, d
    return best_s, best_pt, best_d


def held_candidate(pilot: PilotView, wait: WaitView, fallback_s: float = 0.0) -> Candidate:
    """A pilot holding an open offer for this wait, as the rider should see them: current along/ETA
    and progress, without the eligibility filters. Their offer was already revalidated; a fresh
    `evaluate` may still say "cannot_make_it" or "passed" as they close in and pull over, but they stay
    on the rider's list until the offer itself closes. `fallback_s`: the offer's s_pickup."""
    s_p = pickup_still_reachable(pilot.route, pilot.progress_m, wait.pickup, wait.pickup_bearing)
    if s_p is None:
        s_p = max(fallback_s, pilot.progress_m)
    along = max(0.0, s_p - pilot.progress_m)
    eta = estimate_eta(pilot, s_p)
    d0 = haversine_m(wait.pickup, wait.destination)
    drop_s, drop_pt, remaining = best_dropoff(pilot.route, s_p, wait.destination)
    progress = 0.0 if d0 <= 0 else max(0.0, (d0 - remaining) / d0)
    return Candidate(True, "offer_open", s_pickup=s_p, along_m=along, eta_s=eta,
                     slack_s=eta + pilot.wait_window_s - wait.walk_s, progress=progress, remaining_m=remaining,
                     dropoff=drop_pt, dropoff_s=drop_s)


def evaluate(pilot: PilotView, wait: WaitView) -> Candidate:
    if pilot.fix_age_s > FRESH_FIX_S:
        return Candidate(False, "stale")
    if pilot.seats_free <= 0:
        return Candidate(False, "full")
    if pilot.user_id == wait.user_id:
        return Candidate(False, "self")

    where, s_p = locate_pickup(pilot.route, pilot.progress_m, wait.pickup, wait.pickup_bearing)
    if where != "ahead":
        return Candidate(False, where, s_pickup=s_p)

    along = s_p - pilot.progress_m
    eta = estimate_eta(pilot, s_p)
    if eta > HORIZON_S:
        return Candidate(False, "too_far", s_pickup=s_p, along_m=along, eta_s=eta)

    slack = eta + pilot.wait_window_s - wait.walk_s
    if slack < SLACK_MIN_S:
        return Candidate(False, "cannot_make_it", s_pickup=s_p, along_m=along, eta_s=eta, slack_s=slack)

    d0 = haversine_m(wait.pickup, wait.destination)
    drop_s, drop_pt, remaining = best_dropoff(pilot.route, s_p, wait.destination)
    progress = 0.0 if d0 <= 0 else max(0.0, (d0 - remaining) / d0)
    if progress < MIN_PROGRESS and remaining > SHORT_REMAINDER_M:
        return Candidate(False, "not_useful", s_pickup=s_p, along_m=along, eta_s=eta, slack_s=slack,
                         progress=progress, remaining_m=remaining)

    reach = p_reach(slack)
    score = (
        WEIGHTS["reach"] * reach
        + WEIGHTS["progress"] * min(progress, 1.0)
        + WEIGHTS["trust"] * pilot.trust
        + WEIGHTS["reliability"] * pilot.reliability
        - WEIGHTS["eta"] * (eta / HORIZON_S)
    )
    return Candidate(
        True,
        "ok",
        s_pickup=s_p,
        along_m=along,
        eta_s=eta,
        slack_s=slack,
        progress=progress,
        remaining_m=remaining,
        dropoff=drop_pt,
        dropoff_s=drop_s,
        score=round(score, 4),
        features={"p_reach": round(reach, 3), "trust": pilot.trust, "reliability": pilot.reliability},
    )
