"""Routing providers.

The matcher never calls a router on its hot path. Routes are computed when a pilot goes
live or reroutes, and when a rider plans. Providers:

  CorridorRouter   - routes along a small set of known road polylines (two-way). Used by the
                     simulator and tests now, and good enough for a single-corridor field test.
  OSRM             - M2: real road network from OpenStreetMap (Dehradun / Delhi NCR extracts).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Protocol, Sequence

from app.engine.geo import LatLng, Polyline, haversine_m

WALK_SPEED_MPS = 1.25
WALK_DETOUR_FACTOR = 1.3


@dataclass
class Route:
    polyline: Polyline
    durations: List[float]  # cumulative seconds, aligned with polyline.cum
    road_id: Optional[str] = None

    @property
    def distance_m(self) -> float:
        return self.polyline.length

    @property
    def duration_s(self) -> float:
        return self.durations[-1]

    def duration_at(self, s: float) -> float:
        """Expected seconds from the start of the route to along-distance s (linear per segment)."""
        cum = self.polyline.cum
        if s <= 0:
            return 0.0
        if s >= cum[-1]:
            return self.durations[-1]
        lo, hi = 0, len(cum) - 1
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if cum[mid] <= s:
                lo = mid
            else:
                hi = mid
        span = cum[hi] - cum[lo]
        t = 0.0 if span == 0 else (s - cum[lo]) / span
        return self.durations[lo] + t * (self.durations[hi] - self.durations[lo])

    def to_doc(self) -> Dict:
        return {
            "coords": [[lat, lng] for lat, lng in self.polyline.coords],
            "durations": self.durations,
            "road_id": self.road_id,
        }

    @classmethod
    def from_doc(cls, doc: Dict) -> "Route":
        poly = Polyline([tuple(c) for c in doc["coords"]])
        durations = list(doc["durations"])
        if len(durations) != len(poly.coords):  # defensive: dedup in Polyline may drop points
            total = durations[-1] if durations else 0.0
            durations = [total * (s / poly.length) for s in poly.cum]
        return cls(polyline=poly, durations=durations, road_id=doc.get("road_id"))


class RoutingProvider(Protocol):
    def drive(self, origin: LatLng, destination: LatLng) -> Optional[Route]: ...

    def walk_seconds(self, origin: LatLng, destination: LatLng) -> float: ...

    def snap(self, point: LatLng) -> Optional["RoadSnap"]: ...


@dataclass
class Road:
    id: str
    name: str
    polyline: Polyline
    speed_mps: float  # typical travel speed (both directions)


@dataclass
class RoadSnap:
    road: Road
    s: float
    lateral: float
    point: LatLng


@dataclass
class CorridorRouter:
    roads: List[Road] = field(default_factory=list)
    max_snap_m: float = 400.0

    def snap(self, point: LatLng) -> Optional[RoadSnap]:
        best: Optional[RoadSnap] = None
        for road in self.roads:
            pr = road.polyline.project(point)
            if pr.lateral <= self.max_snap_m and (best is None or pr.lateral < best.lateral):
                best = RoadSnap(road=road, s=pr.s, lateral=pr.lateral, point=pr.point)
        return best

    def drive(self, origin: LatLng, destination: LatLng) -> Optional[Route]:
        a, b = self.snap(origin), self.snap(destination)
        if a is None or b is None or a.road.id != b.road.id or abs(a.s - b.s) < 1.0:
            return None  # M1 corridor router: single-road trips only
        poly = a.road.polyline.slice(a.s, b.s)
        durations = [s / a.road.speed_mps for s in poly.cum]
        return Route(polyline=poly, durations=durations, road_id=a.road.id)

    def walk_seconds(self, origin: LatLng, destination: LatLng) -> float:
        return haversine_m(origin, destination) * WALK_DETOUR_FACTOR / WALK_SPEED_MPS


def corridor_from_points(road_id: str, name: str, coords: Sequence[LatLng], speed_kmh: float) -> Road:
    return Road(id=road_id, name=name, polyline=Polyline(coords), speed_mps=speed_kmh / 3.6)


# ---------------------------------------------------------------- active provider

_provider: Optional[RoutingProvider] = None


def set_routing_provider(provider: Optional[RoutingProvider]) -> None:
    global _provider
    _provider = provider


def get_routing_provider() -> RoutingProvider:
    if _provider is None:
        # Default until M2 wires OSRM: the synthetic UPES corridor.
        from app.engine.corridors import default_corridor_router

        set_routing_provider(default_corridor_router())
    return _provider  # type: ignore[return-value]
