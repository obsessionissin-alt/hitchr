"""Build a directed road network for a small city area from OpenStreetMap.

Unlike the UPES corridor (three hand-picked arms), a city area is a grid of one-way carriageways,
flyovers and underpasses, so this builds a proper directed graph:

  - drivable ways (no service roads, no private/no-access roads) are split at junctions into
    road segments; each segment keeps its OSM direction rules (oneway, roundabouts, oneway=-1);
  - flyovers, underpasses, slip roads and motorways are routable but never offered as pickups;
  - roads are fetched for the bounding box plus FETCH_MARGIN_M and kept within CLIP_MARGIN_M of it,
    then only the largest strongly connected part is kept, so every segment can reach every other.
    The margin matters: one-way carriageways that leave the box (Golf Course Road at its north edge)
    turn round outside it, and cutting at the box edge would drop them as dead ends;
  - flyovers and underpasses are recognised by their OSM tags (bridge, tunnel, layer) and by name, and
    the no-pickup mark spreads along their unmarked approach ramps up to the first real junction;
  - named landmarks (metro stations, malls, hospitals, colleges, bus stops) become pickup points,
    projected onto the nearest pickup-friendly road.

Usage (from backend/):
    python scripts/build_area_network.py gurugram-sector43 \
        --bbox 28.438,77.062,28.472,77.108 --name "Gurugram: Sector 43 and around" [--osm ways.json --pois pois.json]

Writes app/engine/data/<id>.json. Road data © OpenStreetMap contributors, ODbL 1.0.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from app.engine.geo import haversine_m  # noqa: E402
from app.engine.routing import CorridorRouter, Road  # noqa: E402
from app.engine.geo import Polyline  # noqa: E402

DATA = HERE.parent / "app" / "engine" / "data"
MIRRORS = [
    "https://overpass-api.de/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
SPEED_KMH = {  # typical city speeds incl. signals and traffic; ETAs also blend observed speed
    "motorway": 60, "trunk": 45, "primary": 35, "secondary": 30, "tertiary": 25, "unclassified": 20,
    "residential": 15, "living_street": 10,
    "motorway_link": 35, "trunk_link": 30, "primary_link": 25, "secondary_link": 25, "tertiary_link": 20,
}
NO_PICKUP_HIGHWAYS = {"motorway", "trunk", "motorway_link", "trunk_link", "primary_link", "secondary_link",
                      "tertiary_link"}
NO_ACCESS = {"private", "no"}
POINT_RANK = {"station": 0, "mall": 1, "hospital": 2, "college": 2, "university": 2, "bus_stop": 3}
MAX_POINTS = 60
POINT_SNAP_M = 80
SIMPLIFY_M = 1.0
FETCH_MARGIN_M = 1500
CLIP_MARGIN_M = 800
LAYERED_NAME = re.compile(r"underpass|flyover|elevated|overpass", re.I)
RAMP_SPREAD_M = 250  # no-pickup spreads this far from a flyover/underpass along its unbranched ramps
SAME_PLACE_NAME_M = 250  # same (normalised) name within this distance: one place mapped twice
SAME_PLACE_M = 60


def overpass(query: str) -> dict:
    body = urllib.parse.urlencode({"data": query}).encode()
    for url in MIRRORS:
        try:
            req = urllib.request.Request(url, data=body, headers={"User-Agent": "hitchr-dev/0.1 (network build)"})
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.load(r)
        except Exception as exc:  # mirrors are often overloaded; try the next one
            print(f"{url}: {exc}", file=sys.stderr)
    raise SystemExit("All Overpass mirrors failed; retry later or pass --osm/--pois")


def fetch_ways(bbox) -> dict:
    s, w, n, e = bbox
    hw = "|".join(sorted(SPEED_KMH))
    return overpass(f'[out:json][timeout:90];way["highway"~"^({hw})$"]({s},{w},{n},{e});out body geom;')


def fetch_pois(bbox) -> dict:
    s, w, n, e = bbox
    b = f"({s},{w},{n},{e})"
    return overpass(f"""[out:json][timeout:90];(
node["highway"="bus_stop"]{b};node["public_transport"~"platform|station|stop_position"]{b};
nwr["railway"="station"]{b};nwr["shop"="mall"]{b};nwr["amenity"~"hospital|college|university"]{b};
);out center tags;""")


def expand_bbox(bbox, metres):
    s, w, n, e = bbox
    dlat = metres / 111_320.0
    dlng = metres / (111_320.0 * math.cos(math.radians((s + n) / 2)))
    return (s - dlat, w - dlng, n + dlat, e + dlng)


def in_bbox(pos, bbox) -> bool:
    s, w, n, e = bbox
    return s <= pos[0] <= n and w <= pos[1] <= e


def norm_place(name: str) -> str:
    """'Sector 42/43 Metro Station' and 'Sector 42-43 Rapid Metro' are the same place."""
    n = name.lower().replace("/", "-")
    n = re.sub(r"\b(rapid metro|metro station|metro|station)\b", " ", n)
    return re.sub(r"[\s\-]+", " ", n).strip()


# ---------------------------------------------------------------- geometry helpers

def simplify(coords, tol_m):
    """Douglas-Peucker in a local metric plane; keeps both ends."""
    if len(coords) <= 2:
        return coords
    lat0 = math.radians(sum(c[0] for c in coords) / len(coords))
    xy = [(math.radians(c[1]) * math.cos(lat0) * 6_371_000, math.radians(c[0]) * 6_371_000) for c in coords]
    keep = [False] * len(coords)
    keep[0] = keep[-1] = True
    stack = [(0, len(coords) - 1)]
    while stack:
        i, j = stack.pop()
        (ax, ay), (bx, by) = xy[i], xy[j]
        dx, dy = bx - ax, by - ay
        seg2 = dx * dx + dy * dy
        best, best_k = -1.0, -1
        for k in range(i + 1, j):
            px, py = xy[k]
            t = 0.0 if seg2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg2))
            d = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
            if d > best:
                best, best_k = d, k
        if best > tol_m:
            keep[best_k] = True
            stack += [(i, best_k), (best_k, j)]
    return [c for c, k in zip(coords, keep) if k]


def largest_scc(nodes, edges):
    """Kosaraju, iterative. edges: list of (u, v)."""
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
    comp, best = {}, set()
    for root in reversed(order):
        if root in comp:
            continue
        members, stack = {root}, [root]
        comp[root] = root
        while stack:
            u = stack.pop()
            for v in rev[u]:
                if v not in comp:
                    comp[v] = root
                    members.add(v)
                    stack.append(v)
        if len(members) > len(best):
            best = members
    return best


# ---------------------------------------------------------------- build

def build_roads(osm: dict, net_id: str, clip=None):
    ways = []
    for w in osm["elements"]:
        t = w.get("tags", {})
        hw = t.get("highway")
        if w.get("type") != "way" or hw not in SPEED_KMH or t.get("access") in NO_ACCESS \
                or t.get("motor_vehicle") in NO_ACCESS or t.get("oneway") == "reversible" or t.get("area") == "yes":
            continue
        nodes, geom = list(w["nodes"]), [(g["lat"], g["lon"]) for g in w["geometry"]]
        oneway = t.get("oneway") in ("yes", "1", "true") or t.get("junction") in ("roundabout", "circular") \
            or (hw == "motorway" and t.get("oneway") != "no")
        if t.get("oneway") == "-1":
            nodes, geom, oneway = nodes[::-1], geom[::-1], True
        ways.append((w["id"], t, hw, nodes, geom, oneway))

    uses = defaultdict(int)
    for _, _, _, nodes, _, _ in ways:
        for n in nodes:
            uses[n] += 1
        uses[nodes[0]] += 1
        uses[nodes[-1]] += 1

    segments = []  # (u, v, coords, way tags, hw, oneway)
    for wid, t, hw, nodes, geom, oneway in ways:
        start = 0
        for i in range(1, len(nodes)):
            if uses[nodes[i]] >= 2 or i == len(nodes) - 1:
                if i > start:
                    seg = geom[start:i + 1]
                    if clip is None or in_bbox(seg[0], clip) or in_bbox(seg[-1], clip):
                        segments.append((nodes[start], nodes[i], seg, t, hw, oneway))
                start = i

    edges = []
    for u, v, _, _, _, oneway in segments:
        edges.append((u, v))
        if not oneway:
            edges.append((v, u))
    core = largest_scc({n for e in edges for n in e}, edges)

    roads, dropped = [], 0
    for k, (u, v, coords, t, hw, oneway) in enumerate(segments):
        if u not in core or v not in core or u == v:
            dropped += 1
            continue
        coords = simplify(coords, SIMPLIFY_M)
        if Polyline(coords).length < 0.5:
            dropped += 1
            continue
        layered = t.get("bridge") not in (None, "no") or t.get("tunnel") not in (None, "no") \
            or t.get("layer", "0") not in ("0", "") \
            or any(LAYERED_NAME.search(t.get(k) or "") for k in ("name", "name:en", "ref"))
        roads.append({
            "id": f"{net_id}-{k}",
            "name": t.get("name") or t.get("ref") or hw.replace("_", " "),
            "group": t.get("name") or t.get("ref") or hw,
            "start": f"{net_id}:{u}",
            "end": f"{net_id}:{v}",
            "oneway": oneway,
            "pickup_ok": hw not in NO_PICKUP_HIGHWAYS and not layered,
            "speed_kmh": SPEED_KMH[hw],
            "coords": [[round(lat, 6), round(lng, 6)] for lat, lng in coords],
            "_layered": layered,
        })
    spread_no_pickup(roads)
    for r in roads:
        del r["_layered"]
    return roads, dropped


def spread_no_pickup(roads) -> int:
    """OSM tags only the deck of a flyover or the covered part of an underpass. Spread no-pickup from
    them along one-way pieces joined end to end where no other road meets (the approach ramps),
    up to RAMP_SPREAD_M, stopping at the first real junction."""
    at_node = defaultdict(list)
    for i, r in enumerate(roads):
        at_node[r["start"]].append(i)
        at_node[r["end"]].append(i)
    marked = 0
    for i, r in enumerate(roads):
        if not r["_layered"]:
            continue
        for forward in (True, False):  # downstream from its end, upstream from its start
            node, cur, spread = (r["end"] if forward else r["start"]), i, 0.0
            while spread < RAMP_SPREAD_M:
                others = [j for j in at_node[node] if j != cur]
                if len(others) != 1:
                    break  # a real junction (or a dead end)
                nxt = roads[others[0]]
                if not nxt["oneway"] or nxt["_layered"] or (nxt["start"] if forward else nxt["end"]) != node:
                    break
                if nxt["pickup_ok"]:
                    nxt["pickup_ok"] = False
                    marked += 1
                spread += Polyline(nxt["coords"]).length
                cur, node = others[0], (nxt["end"] if forward else nxt["start"])
    return marked


def build_points(pois: dict, roads):
    router = CorridorRouter(roads=[Road(id=r["id"], name=r["name"], polyline=Polyline(r["coords"]),
                                       speed_mps=r["speed_kmh"] / 3.6, start=r["start"], end=r["end"],
                                       oneway=r["oneway"], pickup_ok=r["pickup_ok"]) for r in roads])
    found = []
    for e in pois.get("elements", []):
        t = e.get("tags", {})
        name = t.get("name:en") or t.get("name")
        if not name:
            continue
        kind = ("station" if t.get("railway") == "station" or t.get("public_transport") == "station"
                else "bus_stop" if t.get("highway") == "bus_stop" or t.get("public_transport") in ("platform", "stop_position")
                else t.get("shop") or t.get("amenity"))
        if kind not in POINT_RANK:
            continue
        lat, lng = (e["lat"], e["lon"]) if "lat" in e else (e["center"]["lat"], e["center"]["lon"])
        found.append((POINT_RANK[kind], kind, name, (lat, lng)))
    found.sort(key=lambda x: (x[0], x[2]))
    points = []
    for _, kind, name, pos in found:
        cands = router.snap_candidates(pos, POINT_SNAP_M, for_pickup=True)
        if not cands:
            continue
        snap = cands[0]
        same = next((p for p in points if haversine_m((p["lat"], p["lng"]), snap.point) < SAME_PLACE_M
                     or (norm_place(p["name"]) == norm_place(name)
                         and haversine_m((p["lat"], p["lng"]), snap.point) < SAME_PLACE_NAME_M)), None)
        if same is not None:  # same place mapped several times (station + platforms + stop positions)
            if norm_place(same["name"]) == norm_place(name) and "metro" in name.lower()                     and "metro" not in same["name"].lower():
                same["name"] = name  # 'Sector 42/43 Metro Station' says more than the station's 'Sector 42-43'
            continue
        points.append({"name": name, "kind": kind, "road": snap.road.id, "s": round(snap.s, 1),
                       "lat": round(snap.point[0], 6), "lng": round(snap.point[1], 6)})
        if len(points) >= MAX_POINTS:
            break
    return points


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("id")
    ap.add_argument("--bbox", required=True, help="south,west,north,east")
    ap.add_argument("--name", required=True)
    ap.add_argument("--osm", help="saved Overpass ways JSON (out body geom) for the bbox plus FETCH_MARGIN_M")
    ap.add_argument("--pois", help="saved Overpass POI JSON (out center tags)")
    args = ap.parse_args()
    bbox = tuple(float(x) for x in args.bbox.split(","))
    osm = json.load(open(args.osm, encoding="utf-8")) if args.osm else fetch_ways(expand_bbox(bbox, FETCH_MARGIN_M))
    pois = json.load(open(args.pois, encoding="utf-8")) if args.pois else fetch_pois(bbox)
    net_id = args.id.split("-")[0][:3] if "-" in args.id else args.id[:3]

    roads, dropped = build_roads(osm, net_id, clip=expand_bbox(bbox, CLIP_MARGIN_M))
    points = build_points(pois, roads)
    km = sum(Polyline(r["coords"]).length for r in roads) / 1000
    print(f"{len(roads)} road segments ({km:.1f} km, {sum(r['oneway'] for r in roads)} one-way, "
          f"{sum(not r['pickup_ok'] for r in roads)} no-pickup); dropped {dropped} outside the connected core")
    print(f"{len(points)} named points:", ", ".join(p["name"] for p in points[:12]), "...")

    network = {
        "format": 2,
        "id": args.id,
        "name": args.name,
        "bbox": list(bbox),
        "source": "OpenStreetMap (Overpass): drivable highways, no service/private roads",
        "attribution": "© OpenStreetMap contributors",
        "license": "ODbL-1.0",
        "built": date.today().isoformat(),
        "roads": roads,
        "points": points,
    }
    out = DATA / f"{args.id}.json"
    out.write_text(json.dumps(network, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    print("wrote", out, f"({out.stat().st_size / 1024:.0f} KB)")


if __name__ == "__main__":
    main()
