"""Build the road tiles (app/engine/tiles.py) from the cut service-area extract (cut_region.py).

Same conversion as the curated networks (build_area_network.py), at region scale:
  - drivable roads incl. residential lanes, living streets and public service roads (osm_rules.road_kind),
    split at junctions into directed segments keeping OSM direction rules (oneway, roundabouts, -1);
  - only strongly connected parts of at least MIN_COMPONENT_NODES junctions are kept (every kept segment
    can reach every other one in its region; islands behind private gates are dropped);
  - flyovers, underpasses, slip roads and highways are routable but never pickups (LAYERED_NAME, bridge/
    tunnel/layer tags, spread along their approach ramps by spread_no_pickup);
  - named places (osm_rules.place_kind) projected onto the nearest pickup-friendly road, one entry per
    place (norm_place), at most MAX_PLACES_PER_TILE per tile by rank.

Usage (from backend/):
    python -I scripts/build_tiles.py REGION.osm.pbf OUT/tiles.sqlite

Road data © OpenStreetMap contributors, ODbL 1.0.
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
import time
from array import array
from collections import defaultdict
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

from app.engine.geo import Polyline, haversine_m  # noqa: E402
from app.engine.regions import REGIONS, in_bbox  # noqa: E402
from app.engine.tiles import (FLAG_LAYERED, FLAG_ONEWAY, FLAG_PICKUP, FORMAT, MAJOR_TILE_DEG, SCALE,  # noqa: E402
                              TILE_DEG, TileStore, encode, tile_of, tiles_in_bbox)
from build_area_network import (LAYERED_NAME, NO_PICKUP_HIGHWAYS, SAME_PLACE_M, SAME_PLACE_NAME_M,  # noqa: E402
                                SIMPLIFY_M, norm_place, simplify, spread_no_pickup)
from osm_rules import MAJOR_HIGHWAYS, ROAD_SPEED_KMH, place_kind, place_name, road_kind  # noqa: E402

MIN_COMPONENT_NODES = 500  # smaller strongly connected islands are dropped
PLACE_SNAP_M = 80  # a place node is projected onto a pickup road at most this far away
AREA_SNAP_M = 250  # ...an area (society, campus) from its centre
MAX_PLACES_PER_TILE = 60
ROAD_TAGS = ("highway", "name", "name:en", "ref", "oneway", "junction", "bridge", "tunnel", "layer")


# ---------------------------------------------------------------- read

def read_osm(pbf: Path):
    """Road ways [(way_id, tags, node_ids, coords)] and places [(kind, rank, name, (lat, lng), is_area)]."""
    import osmium

    ways, places = [], []
    fp = osmium.FileProcessor(str(pbf)).with_locations().with_filter(osmium.filter.KeyFilter("highway", "name"))
    for obj in fp:
        if obj.is_node():
            pk = place_kind(obj.tags)
            if pk and obj.location.valid():
                places.append((pk[0], pk[1], place_name(obj.tags), (obj.location.lat, obj.location.lon), False))
        elif obj.is_way():
            kind = road_kind(obj.tags)
            if kind is not None:
                ids, coords = array("q"), []
                for n in obj.nodes:
                    if n.location.valid():
                        ids.append(n.ref)
                        coords.append((n.location.lat, n.location.lon))
                if len(ids) >= 2:
                    tags = {k: obj.tags.get(k) for k in ROAD_TAGS if k in obj.tags}
                    ways.append((obj.id, tags, ids, coords))
                continue
            pk = place_kind(obj.tags)
            if pk:
                pts = [(n.location.lat, n.location.lon) for n in obj.nodes if n.location.valid()]
                if pts:
                    centre = (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))
                    places.append((pk[0], pk[1], place_name(obj.tags), centre, True))
    return ways, places


# ---------------------------------------------------------------- roads

def strong_components(nodes, edges):
    """Kosaraju, iterative: {node: component root} and {root: size}."""
    fwd, rev = defaultdict(list), defaultdict(list)
    for u, v in edges:
        fwd[u].append(v)
        rev[v].append(u)
    seen, order = set(), []
    for root in nodes:
        if root in seen:
            continue
        seen.add(root)
        stack = [(root, iter(fwd[root]))]
        while stack:
            node, it = stack[-1]
            nxt = next((v for v in it if v not in seen), None)
            if nxt is None:
                order.append(node)
                stack.pop()
            else:
                seen.add(nxt)
                stack.append((nxt, iter(fwd[nxt])))
    del fwd, seen
    comp, size = {}, defaultdict(int)
    for root in reversed(order):
        if root in comp:
            continue
        comp[root] = root
        stack = [root]
        while stack:
            u = stack.pop()
            size[root] += 1
            for v in rev[u]:
                if v not in comp:
                    comp[v] = root
                    stack.append(v)
    return comp, size


def build_roads(ways, min_component: int = MIN_COMPONENT_NODES):
    """Directed road segments as dicts (build_area_network.build_roads format, plus kind)."""
    uses = defaultdict(int)
    for _, _, ids, _ in ways:
        for n in ids:
            uses[n] += 1
        uses[ids[0]] += 1
        uses[ids[-1]] += 1

    segments = []  # (u, v, coords, way index, piece)
    for wi, (_, tags, ids, coords) in enumerate(ways):
        start, piece = 0, 0
        for i in range(1, len(ids)):
            if uses[ids[i]] >= 2 or i == len(ids) - 1:
                if i > start:
                    segments.append((ids[start], ids[i], coords[start:i + 1], wi, piece))
                    piece += 1
                start = i
    del uses

    def oneway_of(tags):
        hw = tags["highway"]
        one = tags.get("oneway") in ("yes", "1", "true") or tags.get("junction") in ("roundabout", "circular") \
            or (hw == "motorway" and tags.get("oneway") != "no")
        return one, tags.get("oneway") == "-1"

    edges = []
    for u, v, _, wi, _ in segments:
        one, rev = oneway_of(ways[wi][1])
        if rev:
            edges.append((v, u))
        else:
            edges.append((u, v))
            if not one:
                edges.append((v, u))
    comp, size = strong_components({n for e in edges for n in e}, edges)
    del edges

    roads, dropped = [], 0
    for u, v, coords, wi, piece in segments:
        way_id, t, _, _ = ways[wi]
        if u == v or comp.get(u) != comp.get(v) or size[comp.get(u)] < min_component:
            dropped += 1
            continue
        one, rev = oneway_of(t)
        if rev:
            u, v, coords, one = v, u, coords[::-1], True
        coords = simplify(coords, SIMPLIFY_M)
        try:
            if Polyline(coords).length < 0.5:
                dropped += 1
                continue
        except ValueError:
            dropped += 1
            continue
        hw = t["highway"]
        name = place_name(t) or t.get("ref")
        layered = t.get("bridge") not in (None, "no") or t.get("tunnel") not in (None, "no") \
            or t.get("layer", "0") not in ("0", "") \
            or any(LAYERED_NAME.search(t.get(k) or "") for k in ("name", "name:en", "ref"))
        roads.append({
            "id": f"{way_id}.{piece}",
            "name": name or hw.replace("_", " "),
            "group": name or hw,
            "start": str(u),
            "end": str(v),
            "oneway": one,
            "pickup_ok": hw not in NO_PICKUP_HIGHWAYS and not layered,
            "speed_kmh": ROAD_SPEED_KMH[hw],
            "kind": hw,
            "coords": coords,
            "_layered": layered,
        })
    spread_no_pickup(roads)
    return roads, dropped


def road_record(r):
    flags = (FLAG_ONEWAY if r["oneway"] else 0) | (FLAG_PICKUP if r["pickup_ok"] else 0) \
        | (FLAG_LAYERED if r["_layered"] else 0)
    flat = []
    for lat, lng in r["coords"]:
        flat += [round(lat * SCALE), round(lng * SCALE)]
    return [r["id"], r["name"], None if r["group"] == r["name"] else r["group"], r["start"], r["end"], flags,
            r["speed_kmh"], r["kind"], flat]


def tiles_of_road(coords, deg):
    lats = [c[0] for c in coords]
    lngs = [c[1] for c in coords]
    return tiles_in_bbox((min(lats), min(lngs), max(lats), max(lngs)), deg)


# ---------------------------------------------------------------- places

def build_places(store: TileStore, places):
    """[(name, kind, rank, lat, lng, road_id)]: projected onto pickup roads, one per place."""
    places = sorted(places, key=lambda p: (p[1], tile_of(p[3]), p[2]))
    kept, grid, per_tile = [], defaultdict(list), defaultdict(int)
    cell = 0.005
    for kind, rank, name, pos, is_area in places:
        radius = AREA_SNAP_M if is_area else PLACE_SNAP_M
        cands = store.window(pos).snap_candidates(pos, radius, for_pickup=True)
        if not cands:
            continue
        snap = cands[0]
        lat, lng = snap.point
        tkey = tile_of(snap.point)
        if per_tile[tkey] >= MAX_PLACES_PER_TILE:
            continue
        gx, gy = math.floor(lat / cell), math.floor(lng / cell)
        same = None
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for i in grid[(gx + dx, gy + dy)]:
                    p = kept[i]
                    d = haversine_m((p[3], p[4]), snap.point)
                    if d < SAME_PLACE_M or (norm_place(p[0]) == norm_place(name) and d < SAME_PLACE_NAME_M):
                        same = i
                        break
        if same is not None:
            p = kept[same]
            if norm_place(p[0]) == norm_place(name) and "metro" in name.lower() and "metro" not in p[0].lower():
                kept[same] = (name,) + p[1:]  # 'Sector 42/43 Metro Station' says more than 'Sector 42-43'
            continue
        grid[(gx, gy)].append(len(kept))
        kept.append((name, kind, rank, round(lat, 6), round(lng, 6), snap.road.id))
        per_tile[tkey] += 1
    return kept


# ---------------------------------------------------------------- write

def write_tiles(db: sqlite3.Connection, roads) -> dict:
    db.executescript("""
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE tiles (tx INTEGER, ty INTEGER, data BLOB, PRIMARY KEY (tx, ty));
        CREATE TABLE major (tx INTEGER, ty INTEGER, data BLOB, PRIMARY KEY (tx, ty));
        CREATE TABLE places (name TEXT, kind TEXT, rank INTEGER, lat REAL, lng REAL, road TEXT,
                             tx INTEGER, ty INTEGER);
    """)
    fine, major = defaultdict(list), defaultdict(list)
    for r in roads:
        rec = road_record(r)
        for key in tiles_of_road(r["coords"], TILE_DEG):
            fine[key].append(rec)
        if r["kind"] in MAJOR_HIGHWAYS:
            for key in tiles_of_road(r["coords"], MAJOR_TILE_DEG):
                major[key].append(rec)
    db.executemany("INSERT INTO tiles VALUES (?, ?, ?)", ((k[0], k[1], encode(v)) for k, v in fine.items()))
    db.executemany("INSERT INTO major VALUES (?, ?, ?)", ((k[0], k[1], encode(v)) for k, v in major.items()))
    return {"tiles": len(fine), "major_tiles": len(major),
            "max_roads_per_tile": max((len(v) for v in fine.values()), default=0)}


def covered_regions(roads):
    found = set()
    for r in roads[::50]:
        for name, bbox in REGIONS.items():
            if in_bbox(r["coords"][0], bbox):
                found.add(name)
    return sorted(found)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("pbf")
    ap.add_argument("out")
    args = ap.parse_args()
    pbf, out = Path(args.pbf), Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    ways, places = read_osm(pbf)
    print(f"read {len(ways)} road ways, {len(places)} places in {time.time() - t0:.0f} s", flush=True)
    roads, dropped = build_roads(ways)
    del ways
    km = sum(Polyline(r["coords"]).length for r in roads[::10]) * 10 / 1000
    print(f"{len(roads)} road segments (~{km:.0f} km, {sum(r['oneway'] for r in roads)} one-way, "
          f"{sum(not r['pickup_ok'] for r in roads)} no-pickup, "
          f"{sum(r['kind'] in ('residential', 'living_street', 'service') for r in roads)} lanes); "
          f"dropped {dropped} outside the connected parts; {time.time() - t0:.0f} s", flush=True)

    tmp = out.with_name(out.name + ".tmp")
    if tmp.exists():
        tmp.unlink()
    db = sqlite3.connect(str(tmp))
    stats = write_tiles(db, roads)
    regions = covered_regions(roads)
    meta = {
        "format": FORMAT, "regions": json.dumps(regions), "built": date.today().isoformat(),
        "source": pbf.name, "attribution": "© OpenStreetMap contributors", "license": "ODbL-1.0",
        "roads": len(roads), **stats,
    }
    db.executemany("INSERT INTO meta VALUES (?, ?)", ((k, str(v)) for k, v in meta.items()))
    db.commit()
    del roads
    print(f"wrote {stats} for regions {regions}; {time.time() - t0:.0f} s", flush=True)

    store = TileStore(tmp)
    kept = build_places(store, places)
    store._db.close()
    db.executemany("INSERT INTO places VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   ((n, k, rk, la, ln, rd, *tile_of((la, ln))) for n, k, rk, la, ln, rd in kept))
    db.execute("CREATE INDEX places_tile ON places (tx, ty)")
    db.execute("INSERT OR REPLACE INTO meta VALUES ('places', ?)", (str(len(kept)),))
    db.commit()
    db.execute("VACUUM")
    db.close()
    tmp.replace(out)
    by_kind = defaultdict(int)
    for p in kept:
        by_kind[p[1]] += 1
    print(f"{len(kept)} places {dict(by_kind)}; wrote {out} ({out.stat().st_size / 1e6:.1f} MB) "
          f"in {time.time() - t0:.0f} s")


if __name__ == "__main__":
    main()
