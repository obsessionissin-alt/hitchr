"""Road tiles: local road geometry for anywhere in the service area.

scripts/build_tiles.py cuts the OpenStreetMap road network of the service area (regions.py) into
small square tiles and stores them in one SQLite file outside the repo (default
~/.hitchr-dev/router/tiles/tiles.sqlite). The same directed-network rules as the curated networks
apply (one-way carriageways, no pickups on flyovers/underpasses/slip roads/highways), and residential
lanes, living streets and public service roads are included: riders wait inside lanes.

At runtime a request only touches the tiles around its points. TileStore loads them lazily and keeps
the most recent ones in memory (LRU):
  window(point)     a CorridorRouter over the 3x3 tiles around a point (snapping, pickups, lane logic)
  corridor(a, b)    a CorridorRouter for routing a->b without GraphHopper: every road near both ends,
                    main roads only in between (the coarse "major" layer). Slower, but correct.
  places_near(...)  named places (stations, malls, societies, hostels, ...) already projected onto roads

Road data © OpenStreetMap contributors, ODbL 1.0.
"""
from __future__ import annotations

import json
import logging
import math
import sqlite3
import threading
import zlib
from collections import OrderedDict
from pathlib import Path
from typing import Callable, Dict, Hashable, Iterable, List, Optional, Tuple

from app.engine.geo import LatLng, Polyline, haversine_m
from app.engine.regions import BBox, expand_bbox, region_of
from app.engine.routing import CorridorRouter, NamedPoint, Road

logger = logging.getLogger(__name__)

FORMAT = 1  # tiles.sqlite layout version (meta "format"); build_tiles.py writes the same
TILE_DEG = 0.01  # fine tile: ~1.1 km north-south, ~1 km east-west at 28-30 N
MAJOR_TILE_DEG = 0.05  # coarse tile of the main-road layer (~5.5 km)
WINDOW_TILES = 1  # tiles on each side of the centre tile in a window (3x3: at least ~1 km round the point)
TILE_CACHE = 200  # decoded tiles kept in memory (a dense Delhi tile: ~1-2 MB of Python objects; 400 was ~230 MB)
WINDOW_CACHE = 48  # window routers kept (they share the cached tiles' Road objects)
CORRIDOR_CACHE = 4  # fallback corridor routers kept (each holds up to ~100k roads)
CORRIDOR_END_M = 1500  # fallback routing: every road this close to either end of the trip
CORRIDOR_MARGIN_M = 2500  # ...and main roads within this margin round the box of both ends
CORRIDOR_MARGIN_FRACTION = 0.2  # ...or this share of the trip, if more
PLACE_QUERY_LIMIT = 2000  # rows read for one places_near query
# Road record flags (build_tiles.py writes them).
FLAG_ONEWAY, FLAG_PICKUP, FLAG_LAYERED = 1, 2, 4
SCALE = 1_000_000  # coordinates are stored as integer micro-degrees


def tile_of(point: LatLng, deg: float = TILE_DEG) -> Tuple[int, int]:
    return math.floor(point[0] / deg), math.floor(point[1] / deg)


def tiles_in_bbox(bbox: BBox, deg: float = TILE_DEG) -> Iterable[Tuple[int, int]]:
    s, w, n, e = bbox
    for tx in range(math.floor(s / deg), math.floor(n / deg) + 1):
        for ty in range(math.floor(w / deg), math.floor(e / deg) + 1):
            yield tx, ty


def encode(obj) -> bytes:
    return zlib.compress(json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8"), 6)


def decode(blob: bytes):
    return json.loads(zlib.decompress(blob).decode("utf-8"))


def road_from_record(rec: List) -> Road:
    """[id, name, group|null, start, end, flags, speed_kmh, kind, [lat6, lng6, lat6, lng6, ...]]"""
    rid, name, group, start, end, flags, speed_kmh, kind, flat = rec
    coords = [(flat[i] / SCALE, flat[i + 1] / SCALE) for i in range(0, len(flat), 2)]
    return Road(id=rid, name=name, polyline=Polyline(coords), speed_mps=speed_kmh / 3.6, start=start, end=end,
                oneway=bool(flags & FLAG_ONEWAY), pickup_ok=bool(flags & FLAG_PICKUP), group=group or name,
                kind=kind, layered=bool(flags & FLAG_LAYERED))


class _LRU:
    def __init__(self, size: int):
        self.size = size
        self.data: "OrderedDict[Hashable, object]" = OrderedDict()

    def get(self, key: Hashable, make: Callable[[], object]):
        if key in self.data:
            self.data.move_to_end(key)
            return self.data[key]
        value = make()
        self.data[key] = value
        while len(self.data) > self.size:
            self.data.popitem(last=False)
        return value


class TileStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._db = sqlite3.connect(f"file:{self.path.as_posix()}?mode=ro", uri=True, check_same_thread=False)
        self._lock = threading.RLock()
        meta = dict(self._db.execute("SELECT key, value FROM meta").fetchall())
        if int(meta.get("format", 0)) != FORMAT:
            raise ValueError(f"{self.path}: tile format {meta.get('format')}, expected {FORMAT}; rebuild the tiles")
        self.meta = meta
        self.regions: List[str] = json.loads(meta.get("regions", "[]"))
        self._tiles = _LRU(TILE_CACHE)
        self._major = _LRU(TILE_CACHE // 4)
        self._windows = _LRU(WINDOW_CACHE)
        self._corridors = _LRU(CORRIDOR_CACHE)

    @classmethod
    def open(cls, path: Path) -> Optional["TileStore"]:
        """The store at path, or None (with a warning) when it is missing or unreadable."""
        if not Path(path).is_file():
            logger.warning("No road tiles at %s: run scripts/setup_router.ps1", path)
            return None
        try:
            return cls(path)
        except (sqlite3.Error, ValueError) as exc:
            logger.warning("Road tiles at %s unusable (%s): run scripts/setup_router.ps1", path, exc)
            return None

    def covers(self, point: LatLng) -> bool:
        return region_of(point) in self.regions

    # -- tiles -------------------------------------------------------------
    def _load(self, table: str, key: Tuple[int, int]) -> List[Road]:
        row = self._db.execute(f"SELECT data FROM {table} WHERE tx=? AND ty=?", key).fetchone()
        return [road_from_record(r) for r in decode(row[0])] if row else []

    def tile_roads(self, key: Tuple[int, int]) -> List[Road]:
        with self._lock:
            return self._tiles.get(key, lambda: self._load("tiles", key))  # type: ignore[return-value]

    def major_roads(self, key: Tuple[int, int]) -> List[Road]:
        with self._lock:
            return self._major.get(key, lambda: self._load("major", key))  # type: ignore[return-value]

    @staticmethod
    def _unique(groups: Iterable[List[Road]]) -> List[Road]:
        """Roads crossing a tile edge are stored in every tile they touch: keep one of each."""
        seen: Dict[str, Road] = {}
        for roads in groups:
            for r in roads:
                seen.setdefault(r.id, r)
        return list(seen.values())

    # -- routers -----------------------------------------------------------
    def window(self, point: LatLng) -> CorridorRouter:
        """Every road in the 3x3 tiles around point."""
        cx, cy = tile_of(point)
        with self._lock:
            def make() -> CorridorRouter:
                keys = [(cx + dx, cy + dy) for dx in range(-WINDOW_TILES, WINDOW_TILES + 1)
                        for dy in range(-WINDOW_TILES, WINDOW_TILES + 1)]
                return CorridorRouter(roads=self._unique(self.tile_roads(k) for k in keys))
            return self._windows.get((cx, cy), make)  # type: ignore[return-value]

    def corridor(self, a: LatLng, b: LatLng) -> CorridorRouter:
        """Fallback router for a trip a->b: every road near both ends, main roads in between."""
        ta, tb = tile_of(a), tile_of(b)
        with self._lock:
            def make() -> CorridorRouter:
                trip = haversine_m(a, b)
                margin = max(CORRIDOR_MARGIN_M, CORRIDOR_MARGIN_FRACTION * trip)
                box = expand_bbox((min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1])), margin)
                groups = [self.major_roads(k) for k in tiles_in_bbox(box, MAJOR_TILE_DEG)]
                for end in (a, b):
                    groups += [self.tile_roads(k) for k in tiles_in_bbox(expand_bbox((*end, *end), CORRIDOR_END_M))]
                return CorridorRouter(roads=self._unique(groups))
            return self._corridors.get((ta, tb), make)  # type: ignore[return-value]

    # -- places ------------------------------------------------------------
    def places_near(self, point: LatLng, radius_m: float) -> List[Tuple[NamedPoint, float]]:
        s, w, n, e = expand_bbox((*point, *point), radius_m)
        (tx0, ty0), (tx1, ty1) = tile_of((s, w)), tile_of((n, e))
        with self._lock:
            rows = self._db.execute(
                "SELECT name, kind, lat, lng, road FROM places WHERE tx BETWEEN ? AND ? AND ty BETWEEN ? AND ? "
                "AND lat BETWEEN ? AND ? AND lng BETWEEN ? AND ? ORDER BY rank LIMIT ?",
                (tx0, tx1, ty0, ty1, s, n, w, e, PLACE_QUERY_LIMIT)).fetchall()
        found = []
        for name, kind, lat, lng, road in rows:
            d = haversine_m(point, (lat, lng))
            if d <= radius_m:
                found.append((NamedPoint(name=name, point=(lat, lng), road_id=road, kind=kind), d))
        found.sort(key=lambda x: x[1])
        return found

    def stats(self) -> Dict[str, int]:
        with self._lock:
            return {"tiles_cached": len(self._tiles.data), "windows_cached": len(self._windows.data),
                    "corridors_cached": len(self._corridors.data)}
