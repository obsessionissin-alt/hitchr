"""Place search anywhere and "where you are" labels.

search: the user's saved places that match, then Mappls Autosuggest (biased to the user's location,
coordinates resolved server-side), then local named points from the routing network. When Mappls is
off, failing or slower than REMOTE_BUDGET_S in all, saved and local points answer alone.
reverse: a saved place you're at ("Home"), else Mappls reverse geocode (cached per ~50 m cell), else
the nearest local named point.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional, Tuple

from app.db import db
from app.engine.geo import haversine_m
from app.engine.routing import get_routing_provider
from app.places.history import SAVED_PLACES
from app.places.mappls import MapplsUnavailable, get_mappls_client
from app.places.ttl_cache import TTLCache

logger = logging.getLogger(__name__)

MAX_RESULTS = 10
MAX_MAPPLS_RESULTS = 8
MAX_LOCAL_RESULTS = 5
MAX_SAVED_RESULTS = 3
MIN_QUERY_LEN = 2
SEARCH_CELL_DEG = 0.01  # search cache key: ~1 km cell around the user
SEARCH_CACHE_S = 10 * 60
REMOTE_BUDGET_S = 2.5  # the whole Mappls path of one search (token + autosuggest + coordinates)
ELOC_CACHE_S = 24 * 3600
LOCAL_SEARCH_RADIUS_M = 15_000  # local named points considered for a text search
LOCAL_POOL_CACHE_S = 30 * 60  # named points around a ~1 km search cell, reused for every keystroke there
DUPLICATE_M = 80  # same name this close = the same place
REVERSE_CELL_DEG = 0.0005  # ~55 m north-south, ~50 m east-west in NCR
REVERSE_CACHE_S = 6 * 3600
REVERSE_MISS_CACHE_S = 10 * 60  # Mappls had no label for the cell: ask again sooner
SAVED_HERE_M = 150  # at a saved place: "Home"
NEAR_POINT_M = 300  # reverse fallback: "Near <named point>"
POI_LABEL_M = 60  # reverse: name the POI when it's this close
STREET_LABEL_M = 40  # ...else the street when it's this close

LatLng = Tuple[float, float]

_search_cache = TTLCache(SEARCH_CACHE_S, 1000)
_eloc_cache = TTLCache(ELOC_CACHE_S, 10_000)
_reverse_cache = TTLCache(REVERSE_CACHE_S, 10_000)
_reverse_miss_cache = TTLCache(REVERSE_MISS_CACHE_S, 10_000)
_local_pool_cache = TTLCache(LOCAL_POOL_CACHE_S, 500)


def clear_caches() -> None:
    _search_cache.clear()
    _eloc_cache.clear()
    _reverse_cache.clear()
    _reverse_miss_cache.clear()
    _local_pool_cache.clear()


def _cell(near: LatLng) -> Tuple[int, int]:
    return round(near[0] / SEARCH_CELL_DEG), round(near[1] / SEARCH_CELL_DEG)


def _norm(q: str) -> str:
    return " ".join(q.lower().split())


def _result(name: str, address: Optional[str], point: LatLng, source: str, near: Optional[LatLng],
            **extra: Any) -> Dict[str, Any]:
    out = {"name": name, "address": address or None, "lat": round(point[0], 7), "lng": round(point[1], 7),
           "source": source}
    if near is not None:
        out["distance_m"] = round(haversine_m(near, point))
    out.update({k: v for k, v in extra.items() if v is not None})
    return out


def _matches(q: str, *texts: Optional[str]) -> bool:
    hay = " ".join(t.lower() for t in texts if t)
    return all(word in hay for word in q.split())


async def _saved_matches(user_id: str, q: str, near: Optional[LatLng]) -> List[Dict[str, Any]]:
    out = []
    async for p in db[SAVED_PLACES].find({"user_id": user_id}, {"_id": 0}):
        if _matches(q, p.get("label"), p.get("name"), p.get("address")):
            out.append(_result(p["label"] if p["label"] == p.get("name") else f"{p['label']}: {p['name']}",
                               p.get("address"), (p["lat"], p["lng"]), "saved", near, ref=p["id"], kind=p["kind"]))
    return out[:MAX_SAVED_RESULTS]


async def _mappls_matches(q: str, near: Optional[LatLng]) -> List[Dict[str, Any]]:
    """Raises MapplsUnavailable when Mappls is off or failing."""
    client = get_mappls_client()
    if not client.enabled:
        raise MapplsUnavailable("not configured")
    key = (q, None if near is None else _cell(near))
    cached = _search_cache.get(key)
    if cached is not None:
        return cached
    suggestions = (await client.autosuggest(q, near))[:MAX_MAPPLS_RESULTS]
    missing = [s["eloc"] for s in suggestions if "lat" not in s and _eloc_cache.get(s["eloc"]) is None]
    if missing:
        for eloc, point in (await client.resolve(missing)).items():
            _eloc_cache.put(eloc, point)
    found = []
    for s in suggestions:
        point = (s["lat"], s["lng"]) if "lat" in s else _eloc_cache.get(s["eloc"])
        if point is None or not s["name"]:
            continue  # no coordinates: can't route there
        found.append({"name": s["name"], "address": s["address"], "point": point, "ref": s["eloc"], "kind": s["kind"]})
    _search_cache.put(key, found)
    return found


async def _local_pool(near: Optional[LatLng]) -> List[Any]:
    """Named points around the user. On the region-wide provider this reads up to thousands of tile
    places (hundreds of ms of CPU), so it runs off the event loop once per ~1 km cell and is cached:
    later keystrokes in that cell filter the cached pool."""
    provider = get_routing_provider()
    points_near = getattr(provider, "points_near", None)
    if near is None or not callable(points_near):
        return list(getattr(provider, "points", None) or [])
    key = (id(provider), _cell(near))
    pool = _local_pool_cache.get(key)
    if pool is None:
        found = await asyncio.to_thread(points_near, near, LOCAL_SEARCH_RADIUS_M)
        pool = [p for p, _ in found]
        _local_pool_cache.put(key, pool)
    return pool


async def _local_matches(q: str, near: Optional[LatLng]) -> List[Dict[str, Any]]:
    try:
        pool = await _local_pool(near)
    except Exception as e:  # the fallback must never break search
        logger.warning("local place search failed (%s)", type(e).__name__)
        return []
    hits = [p for p in pool if _matches(q, p.name)]
    if near is not None:
        hits.sort(key=lambda p: haversine_m(near, p.point))
    return [{"name": p.name, "address": None, "point": tuple(p.point), "ref": p.ref, "kind": p.kind}
            for p in hits[:MAX_LOCAL_RESULTS]]


async def _remote_matches(q: str, near: Optional[LatLng]) -> List[Dict[str, Any]]:
    try:
        return await asyncio.wait_for(_mappls_matches(q, near), REMOTE_BUDGET_S)
    except MapplsUnavailable:
        return []
    except asyncio.TimeoutError as e:  # slow but not failing: saved + local answer, and Mappls cools down
        trip = getattr(get_mappls_client(), "trip_breaker", None)
        if callable(trip):
            trip("search", e)
        return []
    except Exception as e:  # never let Mappls break search; type only (messages may hold the key URL)
        logger.warning("Mappls search failed (%s)", type(e).__name__)
        return []


def _is_duplicate(item: Dict[str, Any], taken: List[Dict[str, Any]]) -> bool:
    return any(haversine_m((t["lat"], t["lng"]), (item["lat"], item["lng"])) < DUPLICATE_M
               and _norm(t["name"]).endswith(_norm(item["name"])) for t in taken)


async def search_places(user_id: str, query: str, near: Optional[LatLng]) -> List[Dict[str, Any]]:
    q = _norm(query)
    results = await _saved_matches(user_id, q, near)
    if len(q) < MIN_QUERY_LEN:
        return results
    remote, local = await asyncio.gather(_remote_matches(q, near), _local_matches(q, near))
    for m in remote:
        item = _result(m["name"], m["address"], m["point"], "mappls", near, ref=m["ref"], kind=m["kind"])
        if not _is_duplicate(item, results):
            results.append(item)
    for m in local:
        item = _result(m["name"], m["address"], m["point"], "local", near, ref=m["ref"], kind=m["kind"])
        if not _is_duplicate(item, results):
            results.append(item)
    return results[:MAX_RESULTS]


def _reverse_label(r: Dict[str, Any]) -> Optional[str]:
    def dist(key: str) -> float:
        try:
            return float(r.get(key) or 0)
        except (TypeError, ValueError):
            return 0.0

    area = next((r.get(k) for k in ("subSubLocality", "subLocality", "locality", "village", "city") if r.get(k)), None)
    if r.get("poi") and dist("poi_dist") <= POI_LABEL_M:
        head = r["poi"]
    elif r.get("street") and r["street"].lower() != "unnamed road" and dist("street_dist") <= STREET_LABEL_M:
        head = r["street"]
    else:
        head = None
    parts = [p for p in (head, area) if p]
    if head and area and area.lower() in head.lower():
        parts = [head]
    return ", ".join(parts) or r.get("formatted_address") or None


async def reverse_place(user_id: str, point: LatLng) -> Dict[str, Any]:
    base = {"lat": round(point[0], 7), "lng": round(point[1], 7)}
    best = None
    async for p in db[SAVED_PLACES].find({"user_id": user_id}, {"_id": 0}):
        d = haversine_m(point, (p["lat"], p["lng"]))
        if d <= SAVED_HERE_M and (best is None or d < best[0]):
            best = (d, p)
    if best is not None:
        return {**base, "label": best[1]["label"], "address": best[1].get("address") or best[1].get("name"),
                "source": "saved"}

    key = (round(point[0] / REVERSE_CELL_DEG), round(point[1] / REVERSE_CELL_DEG))
    hit = _reverse_cache.get(key) or _reverse_miss_cache.get(key)
    if hit is None:
        client = get_mappls_client()
        try:
            if not client.enabled:
                raise MapplsUnavailable("not configured")
            r = await client.reverse(point)
            hit = {"label": _reverse_label(r), "address": r.get("formatted_address") or None} if r else \
                {"label": None, "address": None}
            # No label for this cell (empty fields, nothing nearby) is cached too, for a shorter time.
            (_reverse_cache if hit["label"] else _reverse_miss_cache).put(key, hit)
        except MapplsUnavailable:  # off or failing: not cached (the breaker keeps calls away)
            hit = None
    if hit is not None and hit.get("label"):
        return {**base, **hit, "source": "mappls"}

    points_near = getattr(get_routing_provider(), "points_near", None)
    near = points_near(point, NEAR_POINT_M) if callable(points_near) else []
    if near:
        named, d = near[0]
        return {**base, "label": named.name if d < 40 else f"Near {named.name}", "address": None, "source": "local"}
    return {**base, "label": None, "address": None, "source": "none"}
