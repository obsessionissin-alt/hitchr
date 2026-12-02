"""Interception matching: pure evaluation of one (pilot, waiting rider) pair.

See docs/INTERCEPTION_ARCHITECTURE.md section 6 and docs/LANES_AND_DETOURS.md. No I/O here; the
matcher service feeds in views of the current state (and, for pickups off the pilot's route, a
`Detour` planned by app.engine.detours) and acts on the results. Every threshold is a named
constant so it can be tuned from field data.

Two kinds of candidate:
  on_route       the pickup lies on the pilot's route, ahead, served in the rider's direction
  pickup_detour  the pickup is off the route (typically inside a residential lane) and the pilot
                 can reach it with a short detour: at most MAX_PICKUP_DETOUR_S extra
Either kind may also carry a drop-off detour into the rider's destination lane (at most
MAX_DROPOFF_DETOUR_S extra); otherwise the rider is dropped at the nearest point on the route.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.engine.geo import LatLng, Polyline, angle_diff_deg, haversine_m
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
MAX_PICKUP_DETOUR_S = 180  # founder-approved: a pilot may drive at most 3 min extra to fetch a rider
MAX_DROPOFF_DETOUR_S = 180  # ...and at most 3 min extra to drop them inside their lane
DETOUR_TRACK_M = ON_ROUTE_M  # pilot still on the planned detour path while this close to it
DETOUR_SCALE_S = 90  # detour penalty reaches ~76% of its weight at 90 s extra (smooth, tanh)

WEIGHTS = {"reach": 0.40, "progress": 0.30, "trust": 0.15, "reliability": 0.10, "eta": 0.05, "detour": 0.15}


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
    route_version: int = 1
    profile: Optional[str] = None  # routing profile of the pilot's vehicle (car, two_wheeler) for detours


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
    kind: str = "on_route"  # on_route | pickup_detour
    detour_s: float = 0.0  # extra driving the pilot takes on (pickup + drop-off detours)
    pickup_off_m: float = 0.0  # straight-line distance of the pickup from the pilot's route
    dropoff_off_m: float = 0.0  # ...and of the drop-off, when the pilot drops inside the rider's lane
    detour: Optional["Detour"] = None
    turn_eta_s: Optional[float] = None  # pickup detour: time until the pilot reaches the turn off their route

    @property
    def decide_eta_s(self) -> float:
        """Time the pilot has to pull over and accept: until the turn into the lane for a detour (they
        must accept before turning), else until the pickup."""
        return self.eta_s if self.turn_eta_s is None else min(self.eta_s, self.turn_eta_s)

    @property
    def in_offer_window(self) -> bool:
        return self.eligible and OFFER_MIN_ETA_S <= self.decide_eta_s and self.eta_s <= OFFER_MAX_ETA_S


# ---------------------------------------------------------------- detour geometry


@dataclass
class Detour:
    """A planned change to the pilot's path for one rider (see app.engine.detours).

    head: pilot's position when planned -> pickup (None: the pickup is on the pilot's current route)
    tail: pickup -> [the rider's drop-off inside their lane] -> pilot's destination
    """
    tail: Route
    head: Optional[Route] = None
    pickup_extra_s: float = 0.0
    pickup_off_m: float = 0.0
    pickup_in_lane: bool = False
    dropoff: Optional[LatLng] = None  # set when the tail drops the rider inside their lane
    s_dropoff: float = 0.0  # along the tail
    dropoff_extra_s: float = 0.0
    dropoff_off_m: float = 0.0
    turn_s: Optional[float] = None  # along the head: where it leaves the pilot's route (None: the pickup)

    @property
    def total_s(self) -> float:
        return self.pickup_extra_s + (self.dropoff_extra_s if self.dropoff is not None else 0.0)

    def to_doc(self) -> Dict[str, Any]:
        return {
            "head": self.head.to_doc() if self.head is not None else None,
            "tail": self.tail.to_doc(),
            "pickup_extra_s": round(self.pickup_extra_s, 1),
            "pickup_off_m": round(self.pickup_off_m, 1),
            "pickup_in_lane": self.pickup_in_lane,
            "dropoff": list(self.dropoff) if self.dropoff is not None else None,
            "s_dropoff": round(self.s_dropoff, 1),
            "dropoff_extra_s": round(self.dropoff_extra_s, 1),
            "dropoff_off_m": round(self.dropoff_off_m, 1),
            "turn_s": round(self.turn_s, 1) if self.turn_s is not None else None,
        }

    @classmethod
    def from_doc(cls, doc: Dict[str, Any]) -> "Detour":
        return cls(
            tail=Route.from_doc(doc["tail"]),
            head=Route.from_doc(doc["head"]) if doc.get("head") else None,
            pickup_extra_s=doc.get("pickup_extra_s", 0.0),
            pickup_off_m=doc.get("pickup_off_m", 0.0),
            pickup_in_lane=bool(doc.get("pickup_in_lane")),
            dropoff=tuple(doc["dropoff"]) if doc.get("dropoff") else None,  # type: ignore[arg-type]
            s_dropoff=doc.get("s_dropoff", 0.0),
            dropoff_extra_s=doc.get("dropoff_extra_s", 0.0),
            dropoff_off_m=doc.get("dropoff_off_m", 0.0),
            turn_s=doc.get("turn_s"),
        )


def slice_route(route: Route, s0: float, s1: float) -> Optional[Route]:
    """The part of a route between two along-distances (s0 < s1), with its own timings from 0."""
    s0, s1 = max(0.0, s0), min(route.polyline.length, s1)
    if s1 - s0 < 0.5:
        return None
    poly = route.polyline.slice(s0, s1)
    t0 = route.duration_at(s0)
    return Route(polyline=poly, durations=[route.duration_at(s0 + s) - t0 for s in poly.cum], road_id=route.road_id)


def join_routes(parts: Sequence[Optional[Route]]) -> Optional[Route]:
    """Routes driven one after another as one route (small gaps between legs are bridged)."""
    coords: List[LatLng] = []
    durations: List[float] = []
    labels: List[str] = []
    for part in parts:
        if part is None:
            continue
        offset = durations[-1] if durations else 0.0
        for pt, t in zip(part.polyline.coords, part.durations):
            if coords and haversine_m(coords[-1], pt) <= 0.01:  # same dedup rule as Polyline
                continue
            coords.append(pt)
            durations.append(max(offset + t, durations[-1] if durations else 0.0))
        labels += [x for x in (part.road_id or "").split("+") if x and x not in labels]
    if len(coords) < 2:
        return None
    poly = Polyline(coords)
    if len(poly.coords) != len(durations):  # defensive, as Route.from_doc
        total = durations[-1]
        durations = [total * (s / poly.length) for s in poly.cum]
    return Route(polyline=poly, durations=durations, road_id="+".join(labels) or None)


def position_of(route: Route, progress_m: float) -> LatLng:
    """The pilot's position snapped to their route."""
    return route.polyline.point_at(progress_m)


def detour_progress(detour: Detour, route: Route, progress_m: float) -> Optional[float]:
    """How far the pilot is along the detour's head (pilot -> pickup), or None once they've left it
    (drove past the turn). Works whether or not their session route has changed since planning."""
    if detour.head is None:
        return None
    pr = detour.head.polyline.project(position_of(route, progress_m))
    return pr.s if pr.lateral <= DETOUR_TRACK_M else None


def turn_off_route(head: Route, route: Route, progress_m: float) -> float:
    """Along the head (pilot -> pickup): where it leaves the pilot's route, i.e. the last point at
    which the pilot can still decide (the head's last vertex on the route: the junction). The pickup
    itself if the head never leaves the route."""
    poly = head.polyline
    s_min = max(0.0, progress_m - PASSED_BEYOND_M)
    for i, pt in enumerate(poly.coords):
        if route.polyline.project(pt, s_min=s_min).lateral > DETOUR_TRACK_M:
            return poly.cum[i - 1] if i > 0 else 0.0
    return poly.length


def pickup_ahead_any_direction(route: Route, progress_m: float, pickup: LatLng) -> Optional[float]:
    """The pickup on the pilot's route, ahead (or just passed), in either direction of travel.
    For a pilot who has already turned into the rider's lane and been rerouted from there."""
    poly = route.polyline
    start = max(0.0, progress_m - PASSED_BEYOND_M)
    if start >= poly.length:
        return None
    pr = poly.project(pickup, s_min=start)
    if start > 0 and pr.s - start < 0.5:
        return None
    return pr.s if pr.lateral <= ON_ROUTE_M else None


def via_route(detour: Detour, route: Route, progress_m: float) -> Optional[Tuple[Route, float]]:
    """The pilot's new route once they accept: from where they are now, through the pickup (and the
    rider's drop-off), to their destination. Returns (route, s_pickup on it), or None if the pilot is
    no longer where the detour starts from."""
    if detour.head is not None:
        s_head = detour_progress(detour, route, progress_m)
        if s_head is None:
            return None
        head = slice_route(detour.head, s_head, detour.head.polyline.length)
    else:
        s_pickup = pickup_ahead_any_direction(route, progress_m, detour.tail.polyline.coords[0])
        if s_pickup is None:
            return None
        head = slice_route(route, progress_m, s_pickup) if s_pickup > progress_m else None
    joined = join_routes([head, detour.tail])
    if joined is None:
        return None
    return joined, (head.polyline.length if head is not None else 0.0)


def detour_penalty(extra_s: float) -> float:
    """Smooth 0..1 cost of making the pilot drive extra_s more."""
    return math.tanh(max(0.0, extra_s) / DETOUR_SCALE_S)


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


def _blend_eta(route_eta: float, along: float, speed_mps: Optional[float]) -> float:
    if speed_mps is not None and speed_mps >= MIN_SPEED_FOR_OBS_MPS:
        return 0.5 * route_eta + 0.5 * (along / speed_mps)
    return route_eta


def estimate_eta(pilot: PilotView, s_pickup: float) -> float:
    along = max(0.0, s_pickup - pilot.progress_m)
    route_eta = max(0.0, pilot.route.duration_at(s_pickup) - pilot.route.duration_at(pilot.progress_m))
    return _blend_eta(route_eta, along, pilot.speed_mps)


def _detour_reach(pilot: PilotView, detour: Detour) -> Optional[Tuple[float, float, float]]:
    """(along_m, eta_s, turn_eta_s) to the pickup along the detour's head, or None if the pilot has
    left it. turn_eta_s: until the turn off their route (0 once they've turned)."""
    s_head = detour_progress(detour, pilot.route, pilot.progress_m)
    if s_head is None or detour.head is None:
        return None
    head = detour.head
    along = max(0.0, head.polyline.length - s_head)
    route_eta = max(0.0, head.duration_s - head.duration_at(s_head))
    turn_s = head.polyline.length if detour.turn_s is None else detour.turn_s
    to_turn = max(0.0, turn_s - s_head)
    turn_eta = _blend_eta(max(0.0, head.duration_at(turn_s) - head.duration_at(s_head)), to_turn, pilot.speed_mps)
    return along, _blend_eta(route_eta, along, pilot.speed_mps), turn_eta


def _dropoff(route_after: Route, s_from: float, wait: "WaitView",
             detour: Optional[Detour]) -> Tuple[float, LatLng, float]:
    """Where the rider gets off: inside their lane when the detour goes there, else the nearest
    point on the route after the pickup. Returns (s, point, remaining straight-line metres)."""
    if detour is not None and detour.dropoff is not None:
        return detour.s_dropoff, detour.dropoff, haversine_m(detour.dropoff, wait.destination)
    return best_dropoff(route_after, s_from, wait.destination)


def _score(slack: float, progress: float, pilot: PilotView, eta: float, detour_s: float) -> Tuple[float, float]:
    reach = p_reach(slack)
    score = (
        WEIGHTS["reach"] * reach
        + WEIGHTS["progress"] * min(progress, 1.0)
        + WEIGHTS["trust"] * pilot.trust
        + WEIGHTS["reliability"] * pilot.reliability
        - WEIGHTS["eta"] * (eta / HORIZON_S)
        - WEIGHTS["detour"] * detour_penalty(detour_s)
    )
    return round(score, 4), reach


def best_dropoff(route: Route, s_from: float, destination: LatLng) -> tuple[float, LatLng, float]:
    """Point on the route after s_from closest to the destination: (s, point, distance_m)."""
    best_s, best_pt, best_d = s_from, route.polyline.point_at(s_from), float("inf")
    for s, pt in route.polyline.sample(s_from, route.polyline.length, DROPOFF_SAMPLE_M):
        d = haversine_m(pt, destination)
        if d < best_d:
            best_s, best_pt, best_d = s, pt, d
    return best_s, best_pt, best_d


def _detour_fields(detour: Optional[Detour]) -> Dict[str, Any]:
    if detour is None:
        return {}
    return {
        "kind": "pickup_detour" if detour.head is not None else "on_route",
        "detour_s": detour.total_s,
        "pickup_off_m": detour.pickup_off_m,
        "dropoff_off_m": detour.dropoff_off_m if detour.dropoff is not None else 0.0,
        "detour": detour,
    }


def held_candidate(pilot: PilotView, wait: WaitView, fallback_s: float = 0.0,
                   detour: Optional[Detour] = None) -> Candidate:
    """A pilot holding an open offer for this wait, as the rider should see them: current along/ETA
    and progress, without the eligibility filters. Their offer was already revalidated; a fresh
    `evaluate` may still say "cannot_make_it" or "passed" as they close in and pull over, but they stay
    on the rider's list until the offer itself closes. `fallback_s`: the offer's s_pickup;
    `detour`: the offer's detour, if it was made for one."""
    d0 = haversine_m(wait.pickup, wait.destination)
    reach = _detour_reach(pilot, detour) if detour is not None and detour.head is not None else None
    if reach is not None:
        along, eta, _ = reach
        s_p = fallback_s
        drop_s, drop_pt, remaining = _dropoff(detour.tail, 0.0, wait, detour)  # type: ignore[union-attr]
    else:
        s_p = pickup_still_reachable(pilot.route, pilot.progress_m, wait.pickup, wait.pickup_bearing)
        if s_p is None:
            s_p = max(fallback_s, pilot.progress_m)
        along = max(0.0, s_p - pilot.progress_m)
        eta = estimate_eta(pilot, s_p)
        on_route_detour = detour if detour is not None and detour.head is None else None
        drop_s, drop_pt, remaining = _dropoff(pilot.route, s_p, wait, on_route_detour)
    progress = 0.0 if d0 <= 0 else max(0.0, (d0 - remaining) / d0)
    return Candidate(True, "offer_open", s_pickup=s_p, along_m=along, eta_s=eta,
                     slack_s=eta + pilot.wait_window_s - wait.walk_s, progress=progress, remaining_m=remaining,
                     dropoff=drop_pt, dropoff_s=drop_s, **_detour_fields(detour))


def _evaluate_detour(pilot: PilotView, wait: WaitView, detour: Detour) -> Candidate:
    """A pickup off the pilot's route, reached by the detour's head (pilot -> pickup)."""
    fields = _detour_fields(detour)
    if detour.pickup_extra_s > MAX_PICKUP_DETOUR_S:
        return Candidate(False, "detour_too_long", **fields)
    reach = _detour_reach(pilot, detour)
    if reach is None:
        return Candidate(False, "passed_turn", **fields)
    along, eta, turn_eta = reach
    fields["turn_eta_s"] = turn_eta
    s_p = detour.head.polyline.length if detour.head is not None else 0.0
    if along < AHEAD_MIN_M:
        return Candidate(False, "passed", s_pickup=s_p, along_m=along, eta_s=eta, **fields)
    if eta > HORIZON_S:
        return Candidate(False, "too_far", s_pickup=s_p, along_m=along, eta_s=eta, **fields)
    slack = eta + pilot.wait_window_s - wait.walk_s
    if slack < SLACK_MIN_S:
        return Candidate(False, "cannot_make_it", s_pickup=s_p, along_m=along, eta_s=eta, slack_s=slack, **fields)

    d0 = haversine_m(wait.pickup, wait.destination)
    drop_s, drop_pt, remaining = _dropoff(detour.tail, 0.0, wait, detour)
    progress = 0.0 if d0 <= 0 else max(0.0, (d0 - remaining) / d0)
    # No short-trip exemption here: the direction check doesn't apply inside a lane (the pilot may
    # come in from either end), so real progress towards the destination is what proves direction.
    if progress < MIN_PROGRESS:
        return Candidate(False, "not_useful", s_pickup=s_p, along_m=along, eta_s=eta, slack_s=slack,
                         progress=progress, remaining_m=remaining, **fields)
    score, p = _score(slack, progress, pilot, eta, detour.total_s)
    return Candidate(True, "ok", s_pickup=s_p, along_m=along, eta_s=eta, slack_s=slack, progress=progress,
                     remaining_m=remaining, dropoff=drop_pt, dropoff_s=drop_s, score=score,
                     features={"p_reach": round(p, 3), "trust": pilot.trust, "reliability": pilot.reliability,
                               "detour_s": round(detour.total_s)},
                     **fields)


def evaluate(pilot: PilotView, wait: WaitView, detour: Optional[Detour] = None) -> Candidate:
    """`detour` (optional): a planned pickup detour for a pickup off the pilot's route, or a drop-off
    detour for an on-route pickup (head None). Without one, only on-route pickups can be eligible."""
    if pilot.fix_age_s > FRESH_FIX_S:
        return Candidate(False, "stale")
    if pilot.seats_free <= 0:
        return Candidate(False, "full")
    if pilot.user_id == wait.user_id:
        return Candidate(False, "self")

    where, s_p = locate_pickup(pilot.route, pilot.progress_m, wait.pickup, wait.pickup_bearing)
    if detour is not None and detour.head is not None:
        if where != "ahead":
            return _evaluate_detour(pilot, wait, detour)
        detour = None  # the pickup is on the (new) route after all: judge it as usual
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

    fields: Dict[str, Any] = {}
    if detour is not None and detour.dropoff is not None:  # drop the rider inside their lane
        drop_s, drop_pt, remaining = _dropoff(pilot.route, s_p, wait, detour)
        progress = 0.0 if d0 <= 0 else max(0.0, (d0 - remaining) / d0)
        fields = _detour_fields(detour)
    score, reach = _score(slack, progress, pilot, eta, fields.get("detour_s", 0.0))
    features = {"p_reach": round(reach, 3), "trust": pilot.trust, "reliability": pilot.reliability}
    if fields:
        features["detour_s"] = round(fields["detour_s"])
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
        score=score,
        features=features,
        **fields,
    )
