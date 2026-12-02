"""Client for a self-hosted GraphHopper server (long routes anywhere in the service area).

GraphHopper 11 runs on this machine (scripts/setup_router.ps1 builds its graph from OpenStreetMap,
scripts/router.ps1 starts it). Profiles (scripts/router/*.json custom models, city speeds that match
the tile network's): car, two_wheeler (bikes and scooters: no expressways), foot.

The client never raises on a down server: route() returns None and available() turns False for
DOWN_RETRY_S, so callers fall back at once instead of waiting on a timeout for every request. Only a
connection error or a 5xx counts as down; one slow request (read timeout) is "no route" for that request.
The route cache key includes the profile (a scooter's route is never served from a car's).
"""
from __future__ import annotations

import logging
import math
import threading
import time
from collections import OrderedDict
from typing import Dict, List, Optional, Sequence, Tuple

import requests

from app.engine.geo import EARTH_RADIUS_M, LatLng, Polyline
from app.engine.routing import MAX_ROUTE_LABELS, UNNAMED_ROUTE_LABEL, Route, is_generic_road_name

logger = logging.getLogger(__name__)

DEFAULT_URL = "http://127.0.0.1:8989"  # 127.0.0.1, not localhost: Windows tries ::1 first (slow)
CONNECT_TIMEOUT_S = 0.5
READ_TIMEOUT_S = 5.0
HEALTH_TIMEOUT_S = 1.0
DOWN_RETRY_S = 30.0  # after a failure, don't call the server again for this long
CACHE_SIZE = 1024  # routes kept (same request within CACHE_TTL_S returns the cached route)
CACHE_TTL_S = 600.0
CACHE_ROUND = 6  # decimals of lat/lng in the cache key (~0.1 m)
# Points never snap onto these (GraphHopper's default: a pickup must not land on a flyover deck).
SNAP_PREVENTIONS = ("tunnel", "bridge", "ferry")
# A pickup on a road where riders may wait: never on an expressway or highway either.
PICKUP_SNAP_PREVENTIONS = SNAP_PREVENTIONS + ("motorway", "trunk")
HEADING_PENALTY_S = 120  # GraphHopper's cost for starting against the given heading
PROFILES = {  # app vehicle types -> GraphHopper profiles
    "car": "car", "bike": "two_wheeler", "scooter": "two_wheeler", "two_wheeler": "two_wheeler", "foot": "foot",
}
DEFAULT_PROFILE = "car"
DEDUP_M = 0.012  # consecutive points closer than this are merged (Polyline's rule is 1 cm, haversine)


class GraphHopperClient:
    def __init__(self, url: str = DEFAULT_URL, session: Optional[requests.Session] = None):
        self.url = url.rstrip("/")
        self._session = session  # tests inject one; else one keep-alive session per thread
        self._local = threading.local()
        self._down_until = 0.0
        self._warned = False
        self._lock = threading.Lock()
        self._cache: "OrderedDict[tuple, Tuple[float, Optional[Route]]]" = OrderedDict()
        self.calls = 0  # HTTP route requests made (tests and timing)

    @property
    def session(self) -> requests.Session:
        if self._session is not None:
            return self._session
        s = getattr(self._local, "session", None)
        if s is None:
            s = self._local.session = requests.Session()
        return s

    # -- health ------------------------------------------------------------
    def available(self) -> bool:
        """True unless a recent call failed (then: False until DOWN_RETRY_S has passed)."""
        return time.monotonic() >= self._down_until

    def healthy(self) -> bool:
        """Ask the server now (GET /health)."""
        try:
            r = self.session.get(f"{self.url}/health", timeout=(CONNECT_TIMEOUT_S, HEALTH_TIMEOUT_S))
            ok = r.status_code == 200
        except requests.RequestException:
            ok = False
        if ok:
            self._up()
        else:
            self._down("health check failed")
        return ok

    def _up(self) -> None:
        if self._warned:
            logger.warning("GraphHopper at %s is back", self.url)
        self._down_until, self._warned = 0.0, False

    def _down(self, why: str) -> None:
        self._down_until = time.monotonic() + DOWN_RETRY_S
        if not self._warned:
            logger.warning("GraphHopper at %s is not answering (%s): routing on the tile network instead "
                           "(slower). Start it with scripts/router.ps1 -Action start", self.url, why)
            self._warned = True

    # -- routing -----------------------------------------------------------
    def route(self, points: Sequence[LatLng], profile: str = DEFAULT_PROFILE,
              headings: Optional[Sequence[Optional[float]]] = None,
              snap_preventions: Sequence[str] = SNAP_PREVENTIONS) -> Optional[Route]:
        """Fastest route through `points`. headings[i]: travel direction wanted at point i (None: any).
        None when the server is down or there is no route."""
        if len(points) < 2 or not self.available():
            return None
        profile = PROFILES.get(profile, profile)
        key = (profile, tuple((round(p[0], CACHE_ROUND), round(p[1], CACHE_ROUND)) for p in points),
               tuple(None if h is None else round(h) for h in (headings or ())), tuple(snap_preventions))
        hit = self._cached(key)
        if hit is not None:
            return hit[1]
        params: List[Tuple[str, str]] = [("point", f"{lat:.7f},{lng:.7f}") for lat, lng in points]
        params += [("profile", profile), ("points_encoded", "false"), ("instructions", "false"),
                   ("calc_points", "true"), ("details", "time"), ("details", "street_name"),
                   ("details", "street_ref")]
        params += [("snap_prevention", s) for s in snap_preventions]
        if headings and any(h is not None for h in headings):
            # One heading per point; NaN = no preference. GraphHopper 11 refuses headings in speed mode
            # (CH), so these requests run without it (bidirectional A*: ~40-120 ms across NCR).
            params += [("heading", "NaN" if h is None else f"{h % 360:.0f}") for h in headings]
            params += [("heading_penalty", str(HEADING_PENALTY_S)), ("ch.disable", "true")]
        try:
            self.calls += 1
            r = self.session.get(f"{self.url}/route", params=params, timeout=(CONNECT_TIMEOUT_S, READ_TIMEOUT_S))
        except requests.ReadTimeout:
            # The server is up (it took the connection) but this one route was slow: no route for this
            # request only (not cached), not an outage. Connection errors and 5xx mark it down.
            logger.info("GraphHopper: no route (read timeout after %.0f s)", READ_TIMEOUT_S)
            return None
        except requests.RequestException as exc:
            self._down(type(exc).__name__)
            return None
        if r.status_code >= 500:
            self._down(f"HTTP {r.status_code}")
            return None
        self._up()
        if r.status_code != 200:  # 400: point not near a road, no connection, bad parameter
            logger.info("GraphHopper: no route (%s): %s", r.status_code, _message(r))
            self._store(key, None)
            return None
        route = route_from_response(r.json())
        self._store(key, route)
        return route

    def _cached(self, key) -> Optional[Tuple[float, Optional[Route]]]:
        with self._lock:
            hit = self._cache.get(key)
            if hit is None:
                return None
            if time.monotonic() - hit[0] > CACHE_TTL_S:
                del self._cache[key]
                return None
            self._cache.move_to_end(key)
            return hit

    def _store(self, key, route: Optional[Route]) -> None:
        with self._lock:
            self._cache[key] = (time.monotonic(), route)
            self._cache.move_to_end(key)
            while len(self._cache) > CACHE_SIZE:
                self._cache.popitem(last=False)


def _message(r: requests.Response) -> str:
    try:
        return str(r.json().get("message", ""))[:200]
    except ValueError:
        return r.text[:200]


def route_from_response(doc: Dict) -> Optional[Route]:
    """A Route from GraphHopper's JSON (points_encoded=false, details time + street_name)."""
    paths = doc.get("paths") or []
    if not paths:
        return None
    path = paths[0]
    raw = [(float(c[1]), float(c[0])) for c in path["points"]["coordinates"]]
    if len(raw) < 2:
        return None
    lengths = _segment_lengths(raw)
    seg_s = _segment_seconds(lengths, path.get("details", {}).get("time"), path.get("time", 0) / 1000.0)
    coords: List[LatLng] = [raw[0]]
    durations = [0.0]
    elapsed = gap = 0.0
    for i, pt in enumerate(raw[1:]):
        elapsed += seg_s[i]
        gap += lengths[i]
        if gap > DEDUP_M:  # Polyline drops points closer than 1 cm
            coords.append(pt)
            durations.append(elapsed)
            gap = 0.0
        else:
            durations[-1] = elapsed
    if len(coords) < 2:
        return None
    poly = Polyline(coords)
    if len(poly.coords) != len(durations):  # defensive, as Route.from_doc
        total = durations[-1]
        durations = [total * (s / poly.length) for s in poly.cum]
    details = path.get("details", {})
    return Route(polyline=poly, durations=durations,
                 road_id=_label(details.get("street_name"), details.get("street_ref")))


def _segment_lengths(coords: List[LatLng]) -> List[float]:
    """Metres per segment, equirectangular (within 0.1% of haversine over a city; ~5x faster)."""
    ky = math.pi * EARTH_RADIUS_M / 180.0
    kx = ky * math.cos(math.radians(coords[0][0]))
    return [math.hypot((b[0] - a[0]) * ky, (b[1] - a[1]) * kx) for a, b in zip(coords, coords[1:])]


def _segment_seconds(lengths: List[float], time_detail, total_s: float) -> List[float]:
    """Seconds per segment: each 'time' detail interval spread over its segments by length."""
    n = len(lengths)
    out = [0.0] * n
    if time_detail:
        for start, end, ms in time_detail:
            span = sum(lengths[start:end])
            for i in range(start, min(end, n)):
                out[i] = (ms / 1000.0) * (lengths[i] / span if span > 0 else 1.0 / max(1, end - start))
        return out
    total_m = sum(lengths) or 1.0
    return [total_s * m / total_m for m in lengths]


def _label(names, refs) -> str:
    """'Mathura Road+Ring Road' (as CorridorRouter routes): real street names in travel order."""
    seen: List[str] = []
    ref_at = {}
    for start, end, ref in refs or []:
        for i in range(start, end):
            ref_at.setdefault(i, ref)
    for start, _, name in names or []:
        label = name if not is_generic_road_name(name) else ref_at.get(start)
        if label and not is_generic_road_name(label) and label not in seen:
            seen.append(label)
    if not seen:
        return UNNAMED_ROUTE_LABEL
    if len(seen) > MAX_ROUTE_LABELS:
        seen = seen[:MAX_ROUTE_LABELS - 1] + ["…"]
    return "+".join(seen)
