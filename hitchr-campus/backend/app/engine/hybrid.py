"""HybridRouter: routing anywhere in the service area (Delhi NCR, Dehradun).

  long routes        GraphHopper on this machine (graphhopper.py): fast (CH), turn restrictions, U-turn costs
  local road logic   road tiles (tiles.py): snapping, both carriageways of a divided road, one-way rules,
                     pickup_ok, residential lanes, named places; loaded lazily round the request's points
  GraphHopper down   a clear warning, then Python routing on the tile network (main roads between the two
                     ends, every lane near them): slower, still correct
  curated networks   (UPES corridor, Gurugram Sector 43) serve points outside the tiles' regions, and their
                     hand-checked places are listed with the tiles' places

It offers everything the engine uses from CorridorRouter (drive, route_from, walk_seconds, snap,
snap_candidates, destination_snaps, nearest_junction, points_near, points) so riders.py and pilots.py
work unchanged. Selected with HITCHR_ROUTER=hybrid (routing.get_routing_provider).
"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Sequence, Tuple

from app.engine.geo import LatLng, Polyline, haversine_m
from app.engine.graphhopper import (PICKUP_SNAP_PREVENTIONS, SNAP_PREVENTIONS, GraphHopperClient)
from app.engine.routing import (MAX_TIED_SNAPS, ORIGIN_TIE_M, WALK_DETOUR_FACTOR, WALK_SPEED_MPS, CorridorRouter,
                                NamedPoint, RoadSnap, Route)
from app.engine.tiles import TileStore

logger = logging.getLogger(__name__)

MAX_SNAP_M = 400.0  # as CorridorRouter.max_snap_m
START_SNAP_M = 40.0  # a trip starts on the tile road the tiles chose if one is this close (else GraphHopper snaps)
JUNCTION_CLEAR_M = 3.0  # a GraphHopper start is moved this far off a junction into the chosen road
LAYERED_SNAP_PREVENTIONS = ("ferry",)  # starting on a flyover: GraphHopper may snap onto the deck
WALK_ROUTE_MIN_M = 300.0  # walks longer than this go round walls and drains: ask GraphHopper (foot)
SAME_PLACE_M = 250.0  # a curated place and a tile place with the same name this close: one place
SLOW_FALLBACK_S = 1.0  # log fallback routes slower than this
# A GraphHopper request costs ~6 ms of HTTP round trip on this laptop whatever the route, and a pickup
# plan routes every carriageway near the rider one after another. The first route_from to a destination
# asks for the nearest of the last pickup candidates at once; the others then come from the client's cache.
PREFETCH_MAX = 4
PREFETCH_WORKERS = 8
HIGHWAY_CLASSES = ("motorway", "trunk")  # PICKUP_SNAP_PREVENTIONS' extra road classes (and their _link roads)


class HybridRouter:
    def __init__(self, tiles: Optional[TileStore], gh: Optional[GraphHopperClient] = None,
                 curated: Optional[CorridorRouter] = None, profile: str = "car"):
        self.tiles = tiles
        self.gh = gh
        self.curated = curated
        self.profile = profile
        self.max_snap_m = MAX_SNAP_M
        self._lock = threading.Lock()
        self._recent: List[RoadSnap] = []  # the last pickup candidates (see route_from)
        self._last_dest: Tuple[Optional[LatLng], Tuple[str, ...]] = (None, PICKUP_SNAP_PREVENTIONS)
        self._pool = ThreadPoolExecutor(max_workers=PREFETCH_WORKERS, thread_name_prefix="graphhopper")

    # -- where the data comes from -----------------------------------------
    def _local(self, point: LatLng) -> Optional[CorridorRouter]:
        if self.tiles is not None and self.tiles.covers(point):
            return self.tiles.window(point)
        return self.curated

    def _tiled(self, *points: LatLng) -> bool:
        return self.tiles is not None and all(self.tiles.covers(p) for p in points)

    def _gh_up(self) -> bool:
        return self.gh is not None and self.gh.available()

    @property
    def points(self) -> List[NamedPoint]:
        """Places for a picker with no location: the curated ones (the tiles hold too many to list)."""
        return list(self.curated.points) if self.curated is not None else []

    # -- snapping ----------------------------------------------------------
    def snap_candidates(self, point: LatLng, radius_m: Optional[float] = None,
                        for_pickup: bool = False) -> List[RoadSnap]:
        local = self._local(point)
        if local is None:
            return []
        found = local.snap_candidates(point, self.max_snap_m if radius_m is None else radius_m, for_pickup=for_pickup)
        if for_pickup:  # riders.best_pickup routes each of these next: route_from asks for them together
            with self._lock:
                self._recent = found[:PREFETCH_MAX]
        return found

    def snap(self, point: LatLng, heading: Optional[float] = None, for_pickup: bool = False) -> Optional[RoadSnap]:
        local = self._local(point)
        return None if local is None else local.snap(point, heading=heading, for_pickup=for_pickup)

    def destination_snaps(self, destination: LatLng) -> List[RoadSnap]:
        local = self._local(destination)
        return [] if local is None else local.destination_snaps(destination)

    def nearest_junction(self, point: LatLng) -> Optional[LatLng]:
        local = self._local(point)
        return None if local is None else local.nearest_junction(point)

    def points_near(self, point: LatLng, radius_m: float) -> List[Tuple[NamedPoint, float]]:
        found: List[Tuple[NamedPoint, float]] = []
        if self.curated is not None:
            found += self.curated.points_near(point, radius_m)
        if self.tiles is not None and self.tiles.covers(point):
            kept: Dict[str, List[LatLng]] = {}  # name -> where places of that name are already listed
            for q, _ in found:
                kept.setdefault(q.name.strip().lower(), []).append(q.point)
            for p, d in self.tiles.places_near(point, radius_m):
                same = kept.setdefault(p.name.strip().lower(), [])
                if any(haversine_m(q, p.point) < SAME_PLACE_M for q in same):
                    continue  # the same place, already listed (a curated one wins)
                same.append(p.point)
                found.append((p, d))
        found.sort(key=lambda x: x[1])
        return found

    # -- walking -----------------------------------------------------------
    def walk_seconds(self, origin: LatLng, destination: LatLng) -> float:
        straight = haversine_m(origin, destination) * WALK_DETOUR_FACTOR / WALK_SPEED_MPS
        if haversine_m(origin, destination) <= WALK_ROUTE_MIN_M or not self._gh_up() \
                or not self._tiled(origin, destination):
            return straight
        route = self.gh.route([origin, destination], profile="foot")  # type: ignore[union-attr]
        return straight if route is None else route.duration_s

    # -- driving -----------------------------------------------------------
    def drive(self, origin: LatLng, destination: LatLng, heading: Optional[float] = None,
              profile: Optional[str] = None) -> Optional[Route]:
        if not self._tiled(origin, destination):
            return self.curated.drive(origin, destination, heading=heading) if self.curated else None
        if self._gh_up():
            # The tiles choose where the trip starts, as CorridorRouter.drive does: with a heading, the
            # carriageway it fits (GPS may sit nearer the other one); without, every road tied with the
            # nearest (a junction, a slip road beside the main road), keeping the fastest route.
            if heading is not None:
                snap = self.snap(origin, heading=heading)
                starts = [snap] if snap is not None and snap.lateral <= START_SNAP_M else []
            else:
                # Search a tie further than START_SNAP_M: a road tied with the nearest one may lie just past it.
                cands = self.snap_candidates(origin, START_SNAP_M + ORIGIN_TIE_M)
                starts = [c for c in cands if c.lateral <= cands[0].lateral + ORIGIN_TIE_M][:MAX_TIED_SNAPS] \
                    if cands and cands[0].lateral <= START_SNAP_M else []
            if starts:
                routes = self._together([(lambda s=s: self._gh_from_snap(s, destination, heading, profile))
                                         for s in starts])
                found = [r for r in routes if r is not None]
                if found:
                    return min(found, key=lambda r: r.duration_s)
            else:  # far from any tile road: let GraphHopper snap, but no further than a tile snap may reach
                route = self._gh_route([origin, destination], profile, [heading, None], SNAP_PREVENTIONS)
                if route is not None and haversine_m(origin, route.polyline.coords[0]) <= self.max_snap_m:
                    return route
            if self._gh_up():
                return None  # GraphHopper answered: there is no route
        return self._fallback(origin, destination, lambda r: r.drive(origin, destination, heading=heading))

    def _gh_from_snap(self, a: RoadSnap, destination: LatLng, heading: Optional[float], profile: Optional[str],
                      pickup_preventions: Optional[Tuple[str, ...]] = None) -> Optional[Route]:
        """GraphHopper from an exact road position. The point lies on the road's own OSM geometry, so
        GraphHopper snaps onto that road: a one-way carriageway is driven forwards only, a two-way road
        either way unless a heading is known (that request skips speed mode: GraphHopper allows headings
        only without CH, ~40-120 ms). A point on a junction would be shared by every road meeting there,
        so the start moves JUNCTION_CLEAR_M into this road. A pickup (pickup_preventions given, see
        _pickup_preventions) never snaps onto a flyover, tunnel or highway; a start on a flyover deck must
        be allowed to."""
        length = a.road.polyline.length
        s = min(max(a.s, JUNCTION_CLEAR_M), length - JUNCTION_CLEAR_M) if length > 2 * JUNCTION_CLEAR_M else length / 2
        start = a.road.polyline.point_at(s)
        start_heading = None if a.road.oneway else heading
        if pickup_preventions is not None and a.road.pickup_ok:
            preventions = pickup_preventions
        else:
            preventions = LAYERED_SNAP_PREVENTIONS if a.road.layered else SNAP_PREVENTIONS
        return self._gh_route([start, destination], profile, [start_heading, None], preventions)

    def _pickup_preventions(self, destination: LatLng) -> Tuple[str, ...]:
        """GraphHopper applies snap_prevention to every point of a request, the destination too. A pickup
        never snaps onto an expressway or highway, but a rider's destination may lie on one (Mathura Road
        and NH-48 are trunk roads): GraphHopper would move it to the nearest other road, possibly far away.
        So when the destination's road (destination_snaps, as CorridorRouter ends a trip) is a motorway or
        trunk road, the request keeps only the usual preventions; the pickup still starts exactly on its
        road's geometry, so GraphHopper snaps it there. Remembered for the last destination (a pickup plan
        routes every candidate to the same one)."""
        with self._lock:
            if self._last_dest[0] == destination:
                return self._last_dest[1]
        snaps = self.destination_snaps(destination)
        on_highway = bool(snaps) and (snaps[0].road.kind or "").split("_")[0] in HIGHWAY_CLASSES
        found = SNAP_PREVENTIONS if on_highway else PICKUP_SNAP_PREVENTIONS
        with self._lock:
            self._last_dest = (destination, found)
        return found

    def route_from(self, a: RoadSnap, destination: LatLng, heading: Optional[float] = None,
                   profile: Optional[str] = None) -> Optional[Route]:
        """Fastest route from an exact road position (a carriageway the rider stands by) to a destination."""
        if not self._tiled(a.point, destination):
            return self.curated.route_from(a, destination, heading=heading) if self.curated else None
        if self._gh_up():
            with self._lock:
                batch = self._recent if heading is None and any(c is a for c in self._recent) else []
                if batch:
                    self._recent = []
            preventions = self._pickup_preventions(destination)
            if batch:  # the other candidates in parallel, into the client's cache
                self._together([(lambda c=c: self._gh_from_snap(c, destination, None, profile, preventions))
                                for c in batch])
            route = self._gh_from_snap(a, destination, heading, profile, preventions)
            if route is not None or self._gh_up():
                return route
        return self._fallback(a.point, destination, lambda r: r.route_from(a, destination, heading=heading))

    def _together(self, calls) -> List[Optional[Route]]:
        """Run GraphHopper requests side by side (the server is multi-threaded; most of a request's time
        is HTTP round trip)."""
        if len(calls) <= 1:
            return [c() for c in calls]
        return [f.result() for f in [self._pool.submit(c) for c in calls]]

    def drive_via(self, points: Sequence[LatLng], heading: Optional[float] = None,
                  profile: Optional[str] = None) -> Optional[Route]:
        """One route through several points in order (a pilot's detour via a pickup in a lane)."""
        if len(points) < 2:
            return None
        if self._tiled(*points) and self._gh_up():
            route = self._gh_route(list(points), profile, [heading] + [None] * (len(points) - 1), SNAP_PREVENTIONS)
            if route is not None or self._gh_up():
                return route
        legs = []
        for i, (a, b) in enumerate(zip(points, points[1:])):
            leg = self.drive(a, b, heading=heading if i == 0 else None, profile=profile)
            if leg is None:
                return None
            legs.append(leg)
        return join_routes(legs)

    def _gh_route(self, points, profile, headings, preventions) -> Optional[Route]:
        use = headings if any(h is not None for h in headings) else None
        return self.gh.route(points, profile=profile or self.profile, headings=use,  # type: ignore[union-attr]
                             snap_preventions=preventions)

    def _fallback(self, a: LatLng, b: LatLng, run) -> Optional[Route]:
        t0 = time.perf_counter()
        route = run(self.tiles.corridor(a, b))  # type: ignore[union-attr]
        took = time.perf_counter() - t0
        if took > SLOW_FALLBACK_S:
            logger.info("Tile-network route %.1f km took %.1f s (GraphHopper down)", haversine_m(a, b) / 1000, took)
        return route

    def describe(self) -> Dict:
        return {
            "provider": "hybrid",
            "tiles": str(self.tiles.path) if self.tiles else None,
            "regions": self.tiles.regions if self.tiles else [],
            "graphhopper": self.gh.url if self.gh else None,
            "graphhopper_up": self._gh_up(),
        }


def join_routes(legs: Sequence[Route]) -> Optional[Route]:
    """Legs end to end (each leg starts where the previous one ended)."""
    coords: List[LatLng] = []
    durations: List[float] = []
    labels: List[str] = []
    offset = 0.0
    for leg in legs:
        for pt, t in zip(leg.polyline.coords, leg.durations):
            if coords and haversine_m(coords[-1], pt) <= 0.01:
                continue
            coords.append(pt)
            durations.append(offset + t)
        offset = durations[-1] if durations else 0.0
        labels += [x for x in (leg.road_id or "").split("+") if x and x not in labels]
    if len(coords) < 2:
        return None
    poly = Polyline(coords)
    if len(poly.coords) != len(durations):
        durations = [durations[-1] * s / poly.length for s in poly.cum]
    return Route(polyline=poly, durations=durations, road_id="+".join(labels) or None)


def build_hybrid_router(tiles_path, gh_url: Optional[str], profile: str = "car") -> Optional[HybridRouter]:
    """The hybrid router, or None (with a warning) when there are no road tiles."""
    from app.engine.corridors import all_networks_router

    tiles = TileStore.open(tiles_path)
    if tiles is None:
        return None
    gh = GraphHopperClient(gh_url) if gh_url else None
    if gh is not None and gh.healthy():
        logger.info("Routing: GraphHopper at %s, road tiles %s (%s)", gh.url, tiles.path, ", ".join(tiles.regions))
    else:
        logger.warning("Routing: GraphHopper not answering at %s; road tiles %s (%s) with Python routing "
                       "(slower). Start it: scripts/router.ps1 -Action start", gh_url, tiles.path,
                       ", ".join(tiles.regions))
    return HybridRouter(tiles=tiles, gh=gh, curated=all_networks_router(), profile=profile)
