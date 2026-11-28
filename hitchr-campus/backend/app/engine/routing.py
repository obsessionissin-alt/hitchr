"""Routing providers.

The matcher never calls a router on its hot path. Routes are computed when a pilot goes
live or reroutes, and when a rider plans. Providers:

  CorridorRouter   - routes on a small curated road network: two-way road polylines joined at
                     named junctions (e.g. the UPES "T" at Kandoli Chowk, built from OpenStreetMap).
                     Enough for a campus corridor field test.
  OSRM             - later: the full road network for Delhi NCR.
"""
from __future__ import annotations

import heapq
import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Protocol, Sequence, Tuple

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
    start: Optional[str] = None  # junction/end node ids; roads sharing a node connect there
    end: Optional[str] = None


@dataclass
class RoadSnap:
    road: Road
    s: float
    lateral: float
    point: LatLng


@dataclass
class NamedPoint:
    """A place people know (gate, chowk, hostel), already projected onto a road."""
    name: str
    point: LatLng
    road_id: Optional[str] = None
    ref: Optional[str] = None  # e.g. the Mappls pin it came from


Leg = Tuple[Road, float, float]  # drive along `road` from s0 to s1 (s1 < s0 = against its direction)


@dataclass
class CorridorRouter:
    roads: List[Road] = field(default_factory=list)
    points: List[NamedPoint] = field(default_factory=list)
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
        if a is None or b is None:
            return None
        if a.road.id == b.road.id:
            if abs(a.s - b.s) < 1.0:
                return None
            return _route_from_legs([(a.road, a.s, b.s)])
        legs = self._network_legs(a, b)
        return _route_from_legs(legs) if legs else None

    def walk_seconds(self, origin: LatLng, destination: LatLng) -> float:
        return haversine_m(origin, destination) * WALK_DETOUR_FACTOR / WALK_SPEED_MPS

    def points_near(self, point: LatLng, radius_m: float) -> List[Tuple[NamedPoint, float]]:
        found = [(p, haversine_m(point, p.point)) for p in self.points]
        return sorted([x for x in found if x[1] <= radius_m], key=lambda x: x[1])

    # -- network search ----------------------------------------------------
    def _network_legs(self, a: RoadSnap, b: RoadSnap) -> Optional[List[Leg]]:
        """Fastest path between snaps on different roads, through junction nodes."""
        graph: Dict[str, List[Tuple[str, Road]]] = {}
        for road in self.roads:
            if road.start and road.end:
                graph.setdefault(road.start, []).append((road.end, road))
                graph.setdefault(road.end, []).append((road.start, road))

        def exits(snap: RoadSnap, leaving: bool):
            """(node, seconds, leg) for reaching/leaving a snap via either end of its road."""
            r, length = snap.road, snap.road.polyline.length
            for node, s_node in ((r.start, 0.0), (r.end, length)):
                if node is None:
                    continue
                secs = abs(snap.s - s_node) / r.speed_mps
                yield node, secs, ((r, snap.s, s_node) if leaving else (r, s_node, snap.s))

        best: Optional[Tuple[float, List[Leg]]] = None
        for start_node, t0, first in exits(a, leaving=True):
            dist, prev = self._dijkstra(graph, start_node)
            for end_node, t1, last in exits(b, leaving=False):
                if end_node not in dist:
                    continue
                total = t0 + dist[end_node] + t1
                if best is None or total < best[0]:
                    middle: List[Leg] = []
                    node = end_node
                    while node != start_node:
                        from_node, road = prev[node]
                        length = road.polyline.length
                        middle.append((road, 0.0, length) if road.start == from_node else (road, length, 0.0))
                        node = from_node
                    best = (total, [first] + middle[::-1] + [last])
        return best[1] if best else None

    @staticmethod
    def _dijkstra(graph, source: str):
        dist: Dict[str, float] = {source: 0.0}
        prev: Dict[str, Tuple[str, Road]] = {}
        pq = [(0.0, source)]
        while pq:
            d, u = heapq.heappop(pq)
            if d > dist[u]:
                continue
            for v, road in graph.get(u, []):
                nd = d + road.polyline.length / road.speed_mps
                if nd < dist.get(v, math.inf):
                    dist[v], prev[v] = nd, (u, road)
                    heapq.heappush(pq, (nd, v))
        return dist, prev


def _route_from_legs(legs: List[Leg]) -> Optional[Route]:
    coords: List[LatLng] = []
    durations: List[float] = []
    for road, s0, s1 in legs:
        if abs(s1 - s0) < 0.5:
            continue  # starts/ends exactly at a junction
        for pt in road.polyline.slice(s0, s1).coords:
            if not coords:
                coords.append(pt)
                durations.append(0.0)
            elif haversine_m(coords[-1], pt) > 0.01:  # same dedup rule as Polyline
                durations.append(durations[-1] + haversine_m(coords[-1], pt) / road.speed_mps)
                coords.append(pt)
    if len(coords) < 2:
        return None
    poly = Polyline(coords)
    if len(durations) != len(poly.coords):  # defensive; Route.from_doc does the same
        total = durations[-1]
        durations = [total * (s / poly.length) for s in poly.cum]
    road_ids = [leg[0].id for leg in legs if abs(leg[2] - leg[1]) >= 0.5]
    return Route(polyline=poly, durations=durations, road_id="+".join(dict.fromkeys(road_ids)))


def corridor_from_points(road_id: str, name: str, coords: Sequence[LatLng], speed_kmh: float,
                         start: Optional[str] = None, end: Optional[str] = None) -> Road:
    return Road(id=road_id, name=name, polyline=Polyline(coords), speed_mps=speed_kmh / 3.6, start=start, end=end)


# ---------------------------------------------------------------- active provider

_provider: Optional[RoutingProvider] = None


def set_routing_provider(provider: Optional[RoutingProvider]) -> None:
    global _provider
    _provider = provider


def get_routing_provider() -> RoutingProvider:
    if _provider is None:
        # Default: the UPES Dehradun network (first field site).
        from app.engine.corridors import default_corridor_router

        set_routing_provider(default_corridor_router())
    return _provider  # type: ignore[return-value]
