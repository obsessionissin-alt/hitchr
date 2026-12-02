"""Speed metrics per rider trip, from the event log: how fast does Hitchr get someone a ride?

  ready_to_first_offer_s   rider.ready            -> first intercept.offered for the wait
  offer_to_accept_s        first intercept.offered -> first intercept.confirmed (a pilot accepted)
  accept_to_at_point_s     the final ride's intercept.confirmed -> ride.at_point (pilot at the pickup)
  at_point_to_met_s        ride.at_point -> ride.met (PIN entered)
  met_to_end_s             ride.met -> ride.ended
  ready_to_met_s           rider.ready -> ride.met (the headline number)

"Final ride" = the last ride confirmed for the wait (earlier ones were cancelled before the meeting).
A missing step leaves its column empty. Rows hold opaque ids and timings only, no locations.
"""
from __future__ import annotations

import csv
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional

from app.db import db
from app.interception import common as c
from app.places.history import local_time, ride_distance_m

RIDE_STEPS = ("ride.at_point", "ride.met", "ride.ended")
EVENT_TYPES = ("rider.ready", "intercept.offered", "intercept.confirmed") + RIDE_STEPS
COLUMNS = (
    "wait_id", "rider_id", "ready_at_utc", "local_hour", "weekday", "outcome", "offers", "rides_attempted",
    "ready_to_first_offer_s", "offer_to_accept_s", "accept_to_at_point_s", "at_point_to_met_s", "met_to_end_s",
    "ready_to_met_s", "shared_distance_km", "vehicle_type",
)


def _secs(a: Optional[datetime], b: Optional[datetime]) -> Optional[float]:
    return round((b - a).total_seconds(), 1) if a is not None and b is not None else None


def speed_rows(events: Iterable[Dict[str, Any]], waits: Dict[str, Dict[str, Any]],
               rides: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Pure: events (any order) + wait and ride docs by id -> one row per rider.ready."""
    ready: Dict[str, Dict[str, Any]] = {}
    offers: Dict[str, List[datetime]] = {}
    confirms: Dict[str, List[tuple]] = {}
    ride_steps: Dict[str, Dict[str, datetime]] = {}
    for e in sorted(events, key=lambda e: e["ts"]):
        data = e.get("data") or {}
        if e["type"] == "rider.ready":
            ready[e["entity_id"]] = e
        elif e["type"] == "intercept.offered" and data.get("wait_id"):
            offers.setdefault(data["wait_id"], []).append(e["ts"])
        elif e["type"] == "intercept.confirmed" and data.get("wait_id"):
            confirms.setdefault(data["wait_id"], []).append((e["ts"], data.get("ride_id")))
        elif e["type"] in RIDE_STEPS:
            ride_steps.setdefault(e["entity_id"], {}).setdefault(e["type"], e["ts"])

    rows = []
    for wait_id, ev in ready.items():
        ready_at = ev["ts"]
        first_offer = (offers.get(wait_id) or [None])[0]
        accepted = confirms.get(wait_id) or []
        first_accept = accepted[0][0] if accepted else None
        final_accept, final_ride_id = accepted[-1] if accepted else (None, None)
        steps = ride_steps.get(final_ride_id or "", {})
        ride = rides.get(final_ride_id or "") or {}
        wait = waits.get(wait_id) or {}
        hour, weekday = local_time(ready_at)
        met = steps.get("ride.met")
        rows.append({
            "wait_id": wait_id,
            "rider_id": ev.get("actor_id"),
            "ready_at_utc": ready_at.isoformat(timespec="seconds"),
            "local_hour": hour,
            "weekday": weekday,
            "outcome": wait.get("closed_reason") or wait.get("state") or "",
            "offers": len(offers.get(wait_id) or []),
            "rides_attempted": len(accepted),
            "ready_to_first_offer_s": _secs(ready_at, first_offer),
            "offer_to_accept_s": _secs(first_offer, first_accept),
            "accept_to_at_point_s": _secs(final_accept, steps.get("ride.at_point")),
            "at_point_to_met_s": _secs(steps.get("ride.at_point"), met),
            "met_to_end_s": _secs(met, steps.get("ride.ended")),
            "ready_to_met_s": _secs(ready_at, met),
            "shared_distance_km": round(ride_distance_m(ride) / 1000.0, 2) if ride.get("state") in ("ended", "settled")
            else None,
            "vehicle_type": ride.get("vehicle_type"),
        })
    rows.sort(key=lambda r: r["ready_at_utc"])
    return rows


async def load_speed_rows(since: datetime) -> List[Dict[str, Any]]:
    events = [e async for e in db.events.find({"type": {"$in": list(EVENT_TYPES)}, "ts": {"$gte": since}},
                                              {"_id": 0})]
    wait_ids = list({e["entity_id"] for e in events if e["type"] == "rider.ready"})
    ride_ids = list({(e.get("data") or {}).get("ride_id") for e in events if e["type"] == "intercept.confirmed"} - {None})
    waits = {w["id"]: w async for w in db[c.RIDER_WAITS].find(
        {"id": {"$in": wait_ids}}, {"_id": 0, "id": 1, "state": 1, "closed_reason": 1})}
    rides = {r["id"]: r async for r in db[c.RIDES].find(
        {"id": {"$in": ride_ids}}, {"_id": 0, "id": 1, "state": 1, "distance_m": 1, "shared_distance_km": 1,
                                    "vehicle_type": 1})}
    return speed_rows(events, waits, rides)


def write_csv(rows: List[Dict[str, Any]], path: str) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        for r in rows:
            w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in COLUMNS})
