"""Routing providers.

The matcher never calls a router on its hot path. Routes are computed when a pilot goes
live or reroutes, and when a rider plans. Providers:

  CorridorRouter   - routes on a small curated road network: two-way road polylines joined at
                     named junctions (e.g. the UPES "T" at Kandoli Chowk, built from OpenStreetMap).
                     Enough for a campus corridor field test.
  HybridRouter     - anywhere in Delhi NCR and Dehradun (app.engine.hybrid): GraphHopper for long routes,
                     road tiles (CorridorRouters over small squares of the OSM network) for local logic.
                     Selected with HITCHR_ROUTER=hybrid; see make_routing_provider.
"""
from __future__ import annotations

import heapq
import logging
import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Protocol, Sequence, Tuple

from app.engine.geo import LatLng, Polyline, angle_diff_deg, haversine_m

logger = logging.getLogger(__name__)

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
    def drive(self, origin: LatLng, destination: LatLng, heading: Optional[float] = None,
              profile: Optional[str] = None) -> Optional[Route]: ...

    def walk_seconds(self, origin: LatLng, destination: LatLng) -> float: ...

    def snap(self, point: LatLng) -> Optional["RoadSnap"]: ...


@dataclass
class Road:
    id: str
    name: str
    polyline: Polyline
    speed_mps: float  # typical travel speed
    start: Optional[str] = None  # junction/end node ids; roads sharing a node connect there
    end: Optional[str] = None
    oneway: bool = False  # True: drivable only from start to end (polyline order)
    pickup_ok: bool = True  # riders may wait here (False: flyovers, underpasses, slip roads, motorways)
    group: Optional[str] = None  # label used in Route.road_id (defaults to id), e.g. the street name
    kind: Optional[str] = None  # OSM highway class when known (tile network): "residential", "primary", ...
    layered: bool = False  # flyover deck, underpass or tunnel (tile network)


@dataclass
class RoadSnap:
    road: Road
    s: float
    lateral: float
    point: LatLng


@dataclass
class NamedPoint:
    """A place people know (gate, chowk, hostel, metro station), already projected onto a road."""
    name: str
    point: LatLng
    road_id: Optional[str] = None
    ref: Optional[str] = None  # e.g. the Mappls pin it came from
    kind: Optional[str] = None  # station, mall, bus_stop, ...


Leg = Tuple[Road, float, float]  # drive along `road` from s0 to s1 (s1 < s0 = against its direction)

GRID_DEG = 0.0025  # spatial index cell (~250-280 m)
HEADING_TIE_M = 25.0  # with a known heading, consider roads up to this much further than the nearest
HEADING_WEIGHT_M_PER_DEG = 0.5  # 60 deg off the heading costs as much as 30 m of extra distance
MAX_ROUTE_LABELS = 4
NODE_TOLERANCE_M = 2.0  # a snap this close to a road end may use that junction even against a one-way road
ORIGIN_TIE_M = 8.0  # no heading: try every road this close to the nearest one and keep the fastest route
DEST_TIE_M = 2.0  # destination on a junction: try every road meeting there
DEST_SURFACE_TIE_M = 30.0  # destination nearest a flyover/underpass: prefer a surface road this much further
MAX_TIED_SNAPS = 4
U_TURN_PENALTY_S = 45.0  # known heading on a two-way road: turning round costs this much
# OSM highway values: the network builder names an unnamed road after its type ("residential",
# "tertiary link"). Never show those to people.
GENERIC_ROAD_TYPES = ("motorway", "trunk", "primary", "secondary", "tertiary", "unclassified", "residential",
                      "living_street", "service", "road")
LANE_ROAD_TYPES = ("residential", "living_street", "service")  # unnamed ones of these are "this lane"
UNNAMED_ROUTE_LABEL = "local roads"  # route label when no road on it has a real name


def generic_road_type(name: Optional[str]) -> Optional[str]:
    """The OSM highway type a road name merely repeats ("Tertiary link" -> "tertiary"), else None."""
    key = "_".join((name or "").lower().split())
    if key.endswith("_link"):
        key = key[:-len("_link")]
    return key if key in GENERIC_ROAD_TYPES else None


def is_generic_road_name(name: Optional[str]) -> bool:
    """True for a missing name or a bare OSM highway type: not something to show a person."""
    return not (name or "").strip() or generic_road_type(name) is not None


@dataclass
class CorridorRouter:
    """Routes on a curated road network: road polylines joined at named nodes.

    Works for a three-arm campus corridor and for a small city grid alike. Roads may be one-way
    (divided carriageways, roundabouts); routing is fastest-path (Dijkstra) over the directed graph.
    """
    roads: List[Road] = field(default_factory=list)
    points: List[NamedPoint] = field(default_factory=list)
    max_snap_m: float = 400.0
    _grid: Optional[Dict[Tuple[int, int], List[int]]] = field(default=None, init=False, repr=False)
    _graph: Optional[Dict[str, List[Tuple[str, Road, bool]]]] = field(default=None, init=False, repr=False)

    # -- snapping ----------------------------------------------------------
    def _index(self) -> Dict[Tuple[int, int], List[int]]:
        if self._grid is None:
            grid: Dict[Tuple[int, int], List[int]] = {}
            for i, road in enumerate(self.roads):
                lats = [c[0] for c in road.polyline.coords]
                lngs = [c[1] for c in road.polyline.coords]
                for gx in range(math.floor(min(lats) / GRID_DEG), math.floor(max(lats) / GRID_DEG) + 1):
                    for gy in range(math.floor(min(lngs) / GRID_DEG), math.floor(max(lngs) / GRID_DEG) + 1):
                        grid.setdefault((gx, gy), []).append(i)
            self._grid = grid
        return self._grid

    def snap_candidates(self, point: LatLng, radius_m: Optional[float] = None,
                        for_pickup: bool = False) -> List[RoadSnap]:
        """All roads within radius_m of point, nearest first (one snap per road)."""
        radius = self.max_snap_m if radius_m is None else radius_m
        dlat = radius / 111_320.0
        dlng = radius / (111_320.0 * max(0.1, math.cos(math.radians(point[0]))))
        grid = self._index()
        seen: set = set()
        found: List[RoadSnap] = []
        for gx in range(math.floor((point[0] - dlat) / GRID_DEG), math.floor((point[0] + dlat) / GRID_DEG) + 1):
            for gy in range(math.floor((point[1] - dlng) / GRID_DEG), math.floor((point[1] + dlng) / GRID_DEG) + 1):
                for i in grid.get((gx, gy), ()):
                    if i in seen:
                        continue
                    seen.add(i)
                    road = self.roads[i]
                    if for_pickup and not road.pickup_ok:
                        continue
                    pr = road.polyline.project(point)
                    if pr.lateral <= radius:
                        found.append(RoadSnap(road=road, s=pr.s, lateral=pr.lateral, point=pr.point))
        found.sort(key=lambda x: x.lateral)
        return found

    def snap(self, point: LatLng, heading: Optional[float] = None, for_pickup: bool = False) -> Optional[RoadSnap]:
        """Nearest road. With a travel heading, prefer a nearby road that can be driven that way
        (on a divided road the GPS fix may be nearer the opposite carriageway)."""
        cands = self.snap_candidates(point, for_pickup=for_pickup)
        if not cands:
            return None
        if heading is None:
            return cands[0]

        def cost(c: RoadSnap) -> float:
            b = c.road.polyline.bearing_at(c.s)
            off = angle_diff_deg(b, heading)
            if not c.road.oneway:
                off = min(off, angle_diff_deg((b + 180) % 360, heading))
            return c.lateral + HEADING_WEIGHT_M_PER_DEG * off

        near = [c for c in cands if c.lateral <= cands[0].lateral + HEADING_TIE_M]
        return min(near, key=cost)

    # -- routing -----------------------------------------------------------
    def drive(self, origin: LatLng, destination: LatLng, heading: Optional[float] = None,
              profile: Optional[str] = None) -> Optional[Route]:
        """profile (vehicle: car, bike, scooter) is for providers that tell them apart; ignored here."""
        if heading is not None:
            a = self.snap(origin, heading=heading)
            return None if a is None else self.route_from(a, destination, heading=heading)
        # No heading (going live): at a junction or between close roads the nearest one is a coin toss,
        # and a one-way slip road would send the route round the block. Keep the fastest of the close ones.
        cands = self.snap_candidates(origin)
        if not cands:
            return None
        tied = [c for c in cands if c.lateral <= cands[0].lateral + ORIGIN_TIE_M][:MAX_TIED_SNAPS]
        found = self._best_route(tied, destination)
        return found[1] if found else None

    def route_from(self, a: RoadSnap, destination: LatLng, heading: Optional[float] = None,
                   profile: Optional[str] = None) -> Optional[Route]:
        """Fastest route from an exact road position (e.g. a chosen carriageway) to a destination.
        With a travel heading on a two-way road, turning round costs U_TURN_PENALTY_S."""
        found = self._best_route([a], destination, heading)
        return found[1] if found else None

    def destination_snaps(self, destination: LatLng) -> List[RoadSnap]:
        """Where a trip to `destination` ends: the nearest road, preferring a surface road over a nearby
        flyover/underpass, plus any road tied with it (a destination exactly on a junction)."""
        cands = self.snap_candidates(destination)
        if not cands:
            return []
        b = cands[0]
        if not b.road.pickup_ok:
            surface = [c for c in cands if c.road.pickup_ok and c.lateral <= b.lateral + DEST_SURFACE_TIE_M]
            if surface:
                b = surface[0]
                cands = [c for c in cands if c.road.pickup_ok]
        return [b] + [c for c in cands if c is not b and c.lateral <= b.lateral + DEST_TIE_M][:MAX_TIED_SNAPS - 1]

    def _best_route(self, origins: List[RoadSnap], destination: LatLng,
                    heading: Optional[float] = None) -> Optional[Tuple[float, Route]]:
        dests = self.destination_snaps(destination)
        search = _Search(targets={n for b in dests for n in (b.road.start, b.road.end) if n is not None})
        best: Optional[Tuple[float, List[Leg]]] = None
        for a in origins:
            penalty = self._uturn_penalties(a, heading)
            for b in dests:
                found = self._legs_between(a, b, penalty, search)
                if found and (best is None or found[0] < best[0]):
                    best = found
        if best is None:
            return None
        route = _route_from_legs(best[1])
        return None if route is None else (best[0], route)

    @staticmethod
    def _uturn_penalties(a: RoadSnap, heading: Optional[float]) -> Dict[float, float]:
        """Extra seconds for leaving towards each end of a two-way road (key: s of that end)."""
        if heading is None or a.road.oneway:
            return {}
        forward = angle_diff_deg(a.road.polyline.bearing_at(a.s), heading) < 90
        return {0.0: U_TURN_PENALTY_S} if forward else {a.road.polyline.length: U_TURN_PENALTY_S}

    def _legs_between(self, a: RoadSnap, b: RoadSnap, penalty: Dict[float, float],
                      search: Optional["_Search"] = None) -> Optional[Tuple[float, List[Leg]]]:
        best: Optional[Tuple[float, List[Leg]]] = None
        if a.road.id == b.road.id:
            if abs(a.s - b.s) < 1.0:
                return None
            if not a.road.oneway or b.s > a.s:
                secs = abs(b.s - a.s) / a.road.speed_mps
                secs += penalty.get(0.0 if b.s < a.s else a.road.polyline.length, 0.0)
                best = (secs, [(a.road, a.s, b.s)])
            # Behind us on a one-way road: go round the block.
        found = self._network_search(a, b, penalty, search)
        if found and (best is None or found[0] < best[0]):
            best = found
        return best

    def walk_seconds(self, origin: LatLng, destination: LatLng) -> float:
        return haversine_m(origin, destination) * WALK_DETOUR_FACTOR / WALK_SPEED_MPS

    def points_near(self, point: LatLng, radius_m: float) -> List[Tuple[NamedPoint, float]]:
        found = [(p, haversine_m(point, p.point)) for p in self.points]
        return sorted([x for x in found if x[1] <= radius_m], key=lambda x: x[1])

    def nearest_junction(self, point: LatLng) -> Optional[LatLng]:
        """The network's road end nearest to a point (stand-in for a destination off the network)."""
        best: Optional[Tuple[float, LatLng]] = None
        for road in self.roads:
            for end in (road.polyline.coords[0], road.polyline.coords[-1]):
                d = haversine_m(point, end)
                if best is None or d < best[0]:
                    best = (d, end)
        return best[1] if best else None

    # -- network search ----------------------------------------------------
    def _adjacency(self) -> Dict[str, List[Tuple[str, Road, bool]]]:
        if self._graph is None:
            graph: Dict[str, List[Tuple[str, Road, bool]]] = {}
            for road in self.roads:
                if road.start and road.end and road.start != road.end:
                    graph.setdefault(road.start, []).append((road.end, road, True))
                    if not road.oneway:
                        graph.setdefault(road.end, []).append((road.start, road, False))
            self._graph = graph
        return self._graph

    def _network_legs(self, a: RoadSnap, b: RoadSnap) -> Optional[List[Leg]]:
        found = self._network_search(a, b, {})
        return found[1] if found else None

    def _network_search(self, a: RoadSnap, b: RoadSnap, penalty: Dict[float, float],
                        search: Optional["_Search"] = None) -> Optional[Tuple[float, List[Leg]]]:
        """Fastest path from snap a to snap b through junction nodes, respecting one-way roads."""
        graph = self._adjacency()

        def ends(snap: RoadSnap, leaving: bool):
            """(node, seconds, leg) for leaving a snap towards / arriving at a snap from a road end."""
            r, length = snap.road, snap.road.polyline.length
            for node, s_node in ((r.start, 0.0), (r.end, length)):
                if node is None:
                    continue
                against = (leaving and s_node == 0.0) or (not leaving and s_node == length)
                if r.oneway and against and abs(snap.s - s_node) > NODE_TOLERANCE_M:
                    continue  # one-way: leave only via its end, arrive only from its start
                secs = abs(snap.s - s_node) / r.speed_mps + (penalty.get(s_node, 0.0) if leaving else 0.0)
                yield node, secs, ((r, snap.s, s_node) if leaving else (r, s_node, snap.s))

        arrivals = list(ends(b, leaving=False))
        targets = {node for node, _, _ in arrivals}
        if search is None:
            search = _Search(targets=targets)
        best: Optional[Tuple[float, List[Leg]]] = None
        for start_node, t0, first in ends(a, leaving=True):
            if start_node not in search.trees:  # roads tied at a junction share their start nodes
                search.trees[start_node] = self._dijkstra(graph, start_node, search.targets | targets)
            dist, prev = search.trees[start_node]
            for end_node, t1, last in arrivals:
                if end_node not in dist:
                    continue
                total = t0 + dist[end_node] + t1
                if best is None or total < best[0]:
                    middle: List[Leg] = []
                    node = end_node
                    while node != start_node:
                        from_node, road, forward = prev[node]
                        length = road.polyline.length
                        middle.append((road, 0.0, length) if forward else (road, length, 0.0))
                        node = from_node
                    best = (total, [first] + middle[::-1] + [last])
        return best

    @staticmethod
    def _dijkstra(graph, source: str, targets: set):
        dist: Dict[str, float] = {source: 0.0}
        prev: Dict[str, Tuple[str, Road, bool]] = {}
        pq = [(0.0, source)]
        remaining = set(targets)
        while pq and remaining:
            d, u = heapq.heappop(pq)
            if d > dist[u]:
                continue
            remaining.discard(u)
            for v, road, forward in graph.get(u, []):
                nd = d + road.polyline.length / road.speed_mps
                if nd < dist.get(v, math.inf):
                    dist[v], prev[v] = nd, (u, road, forward)
                    heapq.heappush(pq, (nd, v))
        return dist, prev


@dataclass
class _Search:
    """Shortest-path trees shared by the candidate snaps of one routing request."""
    targets: set
    trees: Dict[str, Tuple[Dict[str, float], Dict[str, Tuple[str, Road, bool]]]] = field(default_factory=dict)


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
    names = (leg[0].group or leg[0].id for leg in legs if abs(leg[2] - leg[1]) >= 0.5)
    labels = list(dict.fromkeys(n for n in names if not is_generic_road_name(n))) or [UNNAMED_ROUTE_LABEL]
    if len(labels) > MAX_ROUTE_LABELS:
        labels = labels[:MAX_ROUTE_LABELS - 1] + ["…"]
    return Route(polyline=poly, durations=durations, road_id="+".join(labels))


def corridor_from_points(road_id: str, name: str, coords: Sequence[LatLng], speed_kmh: float,
                         start: Optional[str] = None, end: Optional[str] = None, **extra) -> Road:
    return Road(id=road_id, name=name, polyline=Polyline(coords), speed_mps=speed_kmh / 3.6, start=start, end=end,
                **extra)


# ---------------------------------------------------------------- active provider

_provider: Optional[RoutingProvider] = None


def set_routing_provider(provider: Optional[RoutingProvider]) -> None:
    global _provider
    _provider = provider


def make_routing_provider() -> RoutingProvider:
    """The provider HITCHR_ROUTER selects (app.config.load_routing_settings):
    hybrid   - anywhere in Delhi NCR and Dehradun (app.engine.hybrid); needs the road tiles from
               scripts/setup_router.ps1 and, for speed, GraphHopper running (scripts/router.ps1)
    corridor - (default) the curated networks: UPES Dehradun and Gurugram Sector 43."""
    from app.config import load_routing_settings
    from app.engine.corridors import default_corridor_router

    rs = load_routing_settings()
    if rs.provider == "hybrid":
        from app.engine.hybrid import build_hybrid_router

        hybrid = build_hybrid_router(rs.tiles_path, rs.graphhopper_url, profile=rs.profile)
        if hybrid is not None:
            return hybrid
        logger.warning("HITCHR_ROUTER=hybrid but there are no road tiles: only the curated networks "
                       "(UPES, Gurugram Sector 43) are served. Run scripts/setup_router.ps1")
    return default_corridor_router()


def get_routing_provider() -> RoutingProvider:
    if _provider is None:
        set_routing_provider(make_routing_provider())
    return _provider  # type: ignore[return-value]
