"""Mappls client (server-side only: keys and tokens never reach the browser, logs or responses).

What works with Hitchr's keys (probed 2026-12-03):
  - OAuth client-credentials token (outpost.mappls.com), valid ~24 h
  - Autosuggest (atlas.mappls.com/api/places/search/json, bearer token): names, addresses and eLocs,
    biased by `location`, but no coordinates
  - route_adv with eLocs as waypoints (REST key): one call returns every eLoc's road-snapped
    coordinates (waypoints[i].location), ~100 ms for 10 places. place_detail is not licensed (401).
  - rev_geocode (REST key)
Nothing from Mappls is persisted by this module; results live in memory for a short while.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)
# httpx logs full request URLs at INFO, and REST-key URLs carry the key: keep it quiet.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

TOKEN_URL = "https://outpost.mappls.com/api/security/oauth/token"
AUTOSUGGEST_URL = "https://atlas.mappls.com/api/places/search/json"
REST_BASE = "https://apis.mappls.com/advancedmaps/v1"
TOKEN_TIMEOUT_S = 3.0
SEARCH_TIMEOUT_S = 2.0  # autosuggest; then coordinates, also bounded by this
# A whole search (token + autosuggest + coordinates) is also capped by search.REMOTE_BUDGET_S (2.5 s).
REVERSE_TIMEOUT_S = 1.5
TOKEN_EARLY_REFRESH_S = 300  # renew the token this long before it expires
BREAKER_S = 30.0  # after a failure or a blown search budget, don't call Mappls for this long (fallbacks answer instantly)
MAX_RESOLVE = 12  # eLocs resolved per route_adv call

LatLng = Tuple[float, float]


class MapplsUnavailable(Exception):
    """Mappls is off (no keys), cooling down after a failure, or the call failed."""


class MapplsClient:
    def __init__(self, rest_key: str, client_id: str, client_secret: str):
        self._rest_key = rest_key
        self._client_id = client_id
        self._client_secret = client_secret
        self._token: Optional[str] = None
        self._token_expires = 0.0
        self._down_until = 0.0
        self._http: Optional[httpx.AsyncClient] = None
        self._http_loop = None

    def __repr__(self) -> str:
        return f"MapplsClient(enabled={self.enabled})"

    @property
    def enabled(self) -> bool:
        return bool(self._rest_key and self._client_id and self._client_secret)

    def _check(self) -> None:
        if not self.enabled:
            raise MapplsUnavailable("not configured")
        if time.monotonic() < self._down_until:
            raise MapplsUnavailable("cooling down")

    def trip_breaker(self, what: str, e: BaseException) -> None:
        """Stop calling Mappls for BREAKER_S (also used by search when its overall budget runs out)."""
        self._down_until = time.monotonic() + BREAKER_S
        # Exception text can contain the request URL (REST key): log the type only.
        logger.warning("Mappls %s failed (%s); using fallbacks for %.0f s", what, type(e).__name__, BREAKER_S)

    def _client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if self._http is None or self._http_loop is not loop:
            self._http = httpx.AsyncClient(headers={"User-Agent": "hitchr-api"})
            self._http_loop = loop
        return self._http

    async def _bearer(self) -> str:
        if self._token and time.monotonic() < self._token_expires:
            return self._token
        r = await self._client().post(TOKEN_URL, timeout=TOKEN_TIMEOUT_S, data={
            "grant_type": "client_credentials", "client_id": self._client_id, "client_secret": self._client_secret})
        r.raise_for_status()
        body = r.json()
        self._token = body["access_token"]
        self._token_expires = time.monotonic() + max(60.0, float(body.get("expires_in", 3600)) - TOKEN_EARLY_REFRESH_S)
        return self._token

    async def autosuggest(self, query: str, near: Optional[LatLng]) -> List[Dict[str, Any]]:
        """[{name, address, eloc, kind, distance_m, lat?, lng?}] in Mappls' order."""
        self._check()
        params: Dict[str, Any] = {"query": query, "region": "IND"}
        if near is not None:
            params["location"] = f"{near[0]:.6f},{near[1]:.6f}"
        try:
            for attempt in (1, 2):
                headers = {"Authorization": f"bearer {await self._bearer()}"}
                r = await self._client().get(AUTOSUGGEST_URL, params=params, headers=headers, timeout=SEARCH_TIMEOUT_S)
                if r.status_code == 401 and attempt == 1:
                    self._token = None  # revoked or expired early: fetch a new one once
                    continue
                if r.status_code == 204:
                    return []
                r.raise_for_status()
                return [_suggestion(s) for s in (r.json().get("suggestedLocations") or []) if s.get("eLoc")]
        except Exception as e:  # any surprise (odd JSON shape too) -> fallbacks, never a 500
            self.trip_breaker("autosuggest", e)
            raise MapplsUnavailable("autosuggest failed") from None
        return []

    async def resolve(self, elocs: Sequence[str]) -> Dict[str, LatLng]:
        """eLoc -> road-snapped (lat, lng), via route_adv waypoints. Unknown eLocs are left out."""
        self._check()
        todo = list(dict.fromkeys(e for e in elocs if e))[:MAX_RESOLVE]
        if not todo:
            return {}
        try:
            for _ in (1, 2):
                path = ";".join(todo if len(todo) > 1 else todo * 2)  # route_adv needs two waypoints
                r = await self._client().get(f"{REST_BASE}/{self._rest_key}/route_adv/driving/{path}",
                                             params={"overview": "false", "steps": "false"}, timeout=SEARCH_TIMEOUT_S)
                if r.status_code == 412 and len(todo) > 1:
                    bad = set(str((r.json() or {}).get("error", "")).replace(";", ",").split(","))
                    kept = [e for e in todo if e not in bad]
                    if len(kept) == len(todo) or not kept:
                        return {}
                    todo = kept
                    continue
                if r.status_code >= 400:
                    return {}
                waypoints = r.json().get("waypoints") or []
                out: Dict[str, LatLng] = {}
                for eloc, wp in zip(todo, waypoints):
                    loc = wp.get("location")
                    if isinstance(loc, list) and len(loc) == 2:
                        out[eloc] = (round(float(loc[1]), 7), round(float(loc[0]), 7))
                return out
        except Exception as e:
            self.trip_breaker("resolve", e)
            raise MapplsUnavailable("resolve failed") from None
        return {}

    async def reverse(self, point: LatLng) -> Optional[Dict[str, Any]]:
        """The first rev_geocode result (street, poi, locality, formatted_address, ...), or None."""
        self._check()
        try:
            r = await self._client().get(f"{REST_BASE}/{self._rest_key}/rev_geocode",
                                         params={"lat": f"{point[0]:.6f}", "lng": f"{point[1]:.6f}"},
                                         timeout=REVERSE_TIMEOUT_S)
            r.raise_for_status()
            results = r.json().get("results") or []
            return results[0] if results else None
        except Exception as e:
            self.trip_breaker("reverse", e)
            raise MapplsUnavailable("reverse failed") from None


def _suggestion(s: Dict[str, Any]) -> Dict[str, Any]:
    out = {
        "name": (s.get("placeName") or "").strip(),
        "address": (s.get("placeAddress") or "").strip(),
        "eloc": s.get("eLoc"),
        "kind": (s.get("type") or "").lower() or None,
        "distance_m": s.get("distance"),
    }
    try:  # some Mappls plans include coordinates; use them when present
        lat, lng = float(s["latitude"]), float(s["longitude"])
        out["lat"], out["lng"] = lat, lng
    except (KeyError, TypeError, ValueError):
        pass
    return out


_override = None
_built: Optional[Tuple[Any, MapplsClient]] = None


def set_mappls_client(client) -> None:
    """Tests inject a fake (anything with enabled/autosuggest/resolve/reverse, optionally trip_breaker);
    None restores the real one."""
    global _override
    _override = client


def get_mappls_client():
    global _built
    if _override is not None:
        return _override
    settings = get_settings()
    if _built is None or _built[0] is not settings:
        _built = (settings, MapplsClient(settings.mappls_rest_key, settings.mappls_client_id,
                                         settings.mappls_client_secret))
    return _built[1]
