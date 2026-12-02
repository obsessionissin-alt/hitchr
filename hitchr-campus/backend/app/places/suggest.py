"""Likely destinations, one tap from wherever the app sees you.

Candidates are the user's saved places plus their past destinations clustered within CLUSTER_M.
Each is scored on:
  saved       a saved place (Home/Work/College/PG count most)
  frequency   how many trips went there
  time        trips at a similar local time of day, on a similar day (weekday vs weekend)
  from here   trips that started near where you are now, at a similar time (strongest signal)
  recency     how recently you last went there
  routine     cold-start rules: at Home on a weekday morning -> Work/College; out in the evening -> Home
Anything within HERE_EXCLUDE_M of where you are is left out. New users get their saved places or nothing.
"""
from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from app.clock import now
from app.db import db
from app.engine.geo import haversine_m
from app.places.history import TRIPS, SAVED_PLACES, local_time

MAX_SUGGESTIONS = 5
MAX_TRIPS = 300  # most recent trips considered
CLUSTER_M = 150  # destinations this close are the same place
HERE_EXCLUDE_M = 300  # don't suggest where you already are
FROM_HERE_M = 1000  # a past trip "started here" if it began this close to you
HOUR_SIGMA = 1.5  # hours: time-of-day similarity falls off like a bell curve
SAME_DAY_SIM, SAME_KIND_SIM, OTHER_DAY_SIM = 1.0, 0.7, 0.2  # same weekday / weekday-vs-weekend / else
OTHER_ROLE_WEIGHT = 0.7  # trips made in the other role (pilot vs rider) count a bit less
RECENCY_DAYS = 21.0
SAVED_BONUS = {"home": 1.5, "work": 1.5, "college": 1.5, "pg": 1.2, "custom": 1.0}
W_FREQ, W_TIME, W_HERE, W_RECENT, W_ROUTINE = 1.0, 1.5, 2.0, 0.5, 1.2
MORNING = (5.0, 12.0)  # local hours
EVENING_FROM = 16.0
UNNAMED_PLACE = "Place you went before"

LatLng = Tuple[float, float]


@dataclass
class _Candidate:
    point: LatLng
    name: Optional[str] = None
    saved: Optional[Dict[str, Any]] = None
    names: Counter = field(default_factory=Counter)
    count: float = 0.0
    time_sim: float = 0.0
    here_sim: float = 0.0
    last_at: Optional[datetime] = None
    routine: float = 0.0
    routine_reason: Optional[str] = None
    trips: List[Dict[str, Any]] = field(default_factory=list)
    _sum_lat: float = 0.0
    _sum_lng: float = 0.0
    _n: int = 0

    def add_point(self, p: LatLng) -> None:
        self._n += 1
        self._sum_lat += p[0]
        self._sum_lng += p[1]
        self.point = (self._sum_lat / self._n, self._sum_lng / self._n)


def hour_sim(a: float, b: float) -> float:
    d = abs(a - b) % 24
    d = min(d, 24 - d)
    return math.exp(-0.5 * (d / HOUR_SIGMA) ** 2)


def day_sim(a: int, b: int) -> float:
    if a == b:
        return SAME_DAY_SIM
    return SAME_KIND_SIM if (a >= 5) == (b >= 5) else OTHER_DAY_SIM


def part_of_day(hour: float) -> str:
    if MORNING[0] <= hour < MORNING[1]:
        return "morning"
    if hour < 17:
        return "afternoon"
    if hour < 21:
        return "evening"
    return "night"


def _when(hour: float, weekday: int) -> str:
    return f"{'weekend' if weekday >= 5 else 'weekday'} {part_of_day(hour)}s"


def _cluster(trips: List[Dict[str, Any]]) -> List[_Candidate]:
    clusters: List[_Candidate] = []
    for t in trips:
        d = t.get("destination") or {}
        if d.get("lat") is None:
            continue
        p = (float(d["lat"]), float(d["lng"]))
        home = next((cl for cl in clusters if haversine_m(cl.point, p) <= CLUSTER_M), None)
        if home is None:
            home = _Candidate(point=p)
            clusters.append(home)
        home.add_point(p)
        home.names[(d.get("name") or "").strip()] += 1
        home.trips.append(t)
    return clusters


def rank(saved: List[Dict[str, Any]], trips: List[Dict[str, Any]], here: Optional[LatLng], at: datetime,
         role: Optional[str] = None, limit: int = MAX_SUGGESTIONS) -> List[Dict[str, Any]]:
    """Pure ranking (no I/O). `trips` newest first; `at` naive UTC."""
    hour, weekday = local_time(at)
    cands = _cluster(trips)

    for s in saved:
        sp = (float(s["lat"]), float(s["lng"]))
        match = min((cl for cl in cands if cl.saved is None and haversine_m(cl.point, sp) <= CLUSTER_M),
                    key=lambda cl: haversine_m(cl.point, sp), default=None)
        if match is None:
            match = _Candidate(point=sp)
            cands.append(match)
        match.saved = s
        match.point = sp  # the user's own pin wins

    for cl in cands:
        for t in cl.trips:
            w = OTHER_ROLE_WEIGHT if role and t.get("role") and t["role"] != role else 1.0
            sim = hour_sim(hour, float(t.get("local_hour", 0.0))) * day_sim(weekday, int(t.get("weekday", 0)))
            cl.count += w
            cl.time_sim += w * sim
            o = t.get("origin") or {}
            if here is not None and o.get("lat") is not None \
                    and haversine_m(here, (float(o["lat"]), float(o["lng"]))) <= FROM_HERE_M:
                cl.here_sim += w * sim
            if t.get("started_at") and (cl.last_at is None or t["started_at"] > cl.last_at):
                cl.last_at = t["started_at"]

    _apply_routine(cands, saved, here, hour, weekday)

    out = []
    for cl in cands:
        if here is not None and haversine_m(here, cl.point) <= HERE_EXCLUDE_M:
            continue
        parts = {
            "saved": SAVED_BONUS.get((cl.saved or {}).get("kind"), 0.0) if cl.saved else 0.0,
            "frequency": W_FREQ * math.log1p(cl.count),
            "time": W_TIME * math.log1p(cl.time_sim),
            "here": W_HERE * math.log1p(cl.here_sim),
            "recency": W_RECENT * math.exp(-(at - cl.last_at).total_seconds() / 86400 / RECENCY_DAYS)
            if cl.last_at else 0.0,
            "routine": W_ROUTINE * cl.routine,
        }
        score = sum(parts.values())
        if score <= 0:
            continue
        out.append(_view(cl, parts, score, hour, weekday, here))
    out.sort(key=lambda x: (-x["score"], x.get("distance_m") or 0))
    return out[:limit]


def _apply_routine(cands: List[_Candidate], saved: List[Dict[str, Any]], here: Optional[LatLng],
                   hour: float, weekday: int) -> None:
    """Cold-start common sense, so a new user at Home on a Monday morning sees Work first."""
    if here is None:
        return
    at_home = any(s["kind"] == "home" and haversine_m(here, (s["lat"], s["lng"])) <= HERE_EXCLUDE_M for s in saved)
    for cl in cands:
        kind = (cl.saved or {}).get("kind")
        if at_home and weekday < 5 and MORNING[0] <= hour < MORNING[1] and kind in ("work", "college"):
            cl.routine, cl.routine_reason = 1.0, "Weekday morning from Home"
        elif not at_home and (hour >= EVENING_FROM or hour < 3) and kind in ("home", "pg"):
            cl.routine, cl.routine_reason = 1.0, f"Heading back this {part_of_day(hour)}?"


def _view(cl: _Candidate, parts: Dict[str, float], score: float, hour: float, weekday: int,
          here: Optional[LatLng]) -> Dict[str, Any]:
    name = (cl.saved or {}).get("name") or next((n for n, _ in cl.names.most_common() if n), None) or UNNAMED_PLACE
    label = (cl.saved or {}).get("label")
    trips = len(cl.trips)
    top = max((k for k in parts if k != "saved"), key=lambda k: parts[k])
    if parts[top] <= 0 or (top in ("frequency", "recency") and parts["saved"] >= parts[top] and not trips):
        top = "saved"
    if top == "here" and cl.here_sim >= 0.5:
        reason = f"Your usual trip from here on {_when(hour, weekday)}"
    elif top in ("here", "time") and cl.time_sim >= 0.5:
        reason = f"You often go here on {_when(hour, weekday)}"
    elif top == "routine" and cl.routine_reason:
        reason = cl.routine_reason
    elif top == "recency" and cl.last_at is not None and trips <= 2:
        reason = "Your last trip went here"
    elif trips >= 2:
        reason = f"You've been here {trips} times"
    elif cl.saved:
        reason = f"Saved as {label}"
    else:
        reason = "You went here before"
    out: Dict[str, Any] = {
        "name": label or name,  # chip text: "Work"
        "place_name": name,
        "label": label,
        "lat": round(cl.point[0], 7),
        "lng": round(cl.point[1], 7),
        "reason": reason,
        "score": round(score, 3),
        "source": "saved" if cl.saved else "history",
        "saved_place_id": (cl.saved or {}).get("id"),
        "trips": trips,
        "last_at": cl.last_at,
    }
    if here is not None:
        out["distance_m"] = round(haversine_m(here, cl.point))
    return out


async def suggestions(user_id: str, here: Optional[LatLng], role: Optional[str] = None,
                      limit: int = MAX_SUGGESTIONS) -> List[Dict[str, Any]]:
    saved = [s async for s in db[SAVED_PLACES].find({"user_id": user_id}, {"_id": 0, "user_id": 0})]
    trips = [t async for t in db[TRIPS].find(
        {"user_id": user_id},
        {"_id": 0, "role": 1, "origin": 1, "destination": 1, "started_at": 1, "local_hour": 1, "weekday": 1},
    ).sort("started_at", -1).limit(MAX_TRIPS)]
    return rank(saved, trips, here, now(), role=role, limit=limit)
