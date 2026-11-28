"""Build the UPES Dehradun road network (app/engine/data/upes_dehradun.json) from OpenStreetMap.

The corridor is a T around Kandoli Chowk, all on Nanda Ki Chauki – Bhauwala Road (OSM tertiary):

    Pondha ──(≈2.1 km)── Kandoli Chowk ──(≈3.4 km)── UPES Bidholi
                              │
                         (≈0.44 km) UPES Kandoli ── continues towards Premnagar

Each arm runs outward from the junction and is the shortest main-road path to the arm's end
point. Named points (the founder's Mappls pins, plus the junction and Pondha) are projected
onto the arms; only the projected, OSM-derived positions are written.

Usage (from backend/):
    python scripts/build_upes_network.py                 # fetch from Overpass
    python scripts/build_upes_network.py --osm ways.json  # reuse a saved Overpass response

Road data © OpenStreetMap contributors, ODbL 1.0 (https://www.openstreetmap.org/copyright).
"""
from __future__ import annotations

import argparse
import heapq
import json
import math
import sys
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from app.engine.geo import Polyline, haversine_m  # noqa: E402

OUT = HERE.parent / "app" / "engine" / "data" / "upes_dehradun.json"
BBOX = (30.360, 77.950, 30.425, 77.990)  # south, west, north, east
MAIN_ROADS = {"trunk", "primary", "secondary", "tertiary", "trunk_link", "primary_link", "secondary_link",
              "tertiary_link"}
MIRRORS = [
    "https://overpass-api.de/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
SPEED_KMH = 30  # Mappls drive times on this road: Kandoli → Bidholi 3.9 km / 448 s, Pondha leg ≈ 30 km/h

JUNCTION = ("kandoli_chowk", "Kandoli Chowk", (30.387426, 77.970696))
ARMS = [
    # id, name, end node id, end point, extra metres to follow the road beyond the end point
    ("pondha-arm", "Bhauwala Road: Kandoli Chowk ↔ Pondha", "pondha", (30.3724827, 77.9756721), 0),
    ("bidholi-arm", "Bhauwala Road: Kandoli Chowk ↔ UPES Bidholi", "bidholi", (30.415790, 77.965903), 0),
    ("kandoli-arm", "Kandoli Chowk ↔ UPES Kandoli (towards Premnagar)", "kandoli_west", (30.383963, 77.970524), 800),
]
POINTS = [
    # name, Mappls pin (reference only), approximate position (projected onto the network)
    ("Pondha", None, (30.3724827, 77.9756721)),
    ("Kandoli Chowk bus stand", "jt39ra", (30.387129, 77.970877)),
    ("Kandoli Chowk", None, JUNCTION[2]),
    ("UPES Kandoli campus", "7t0fmh", (30.383963, 77.970524)),
    ("Dehradun Public School, Upper Kandoli", "3vjnjr", (30.394609, 77.968490)),
    ("Avalon boys hostel", "swbdlj", (30.395696, 77.968728)),
    ("Royal Stay boys hostel", "pzs1gf", (30.402579, 77.969045)),
    ("Shri Sai Narayan Sewadham temple", "g0sxb2", (30.406796, 77.970148)),
    ("UPES Bidholi campus", "gm27uy", (30.415790, 77.965903)),
]


def fetch_osm() -> dict:
    s, w, n, e = BBOX
    hw = "|".join(sorted(MAIN_ROADS))
    query = f'[out:json][timeout:60];way["highway"~"^({hw})$"]({s},{w},{n},{e});out body geom;'
    body = urllib.parse.urlencode({"data": query}).encode()
    for url in MIRRORS:
        try:
            req = urllib.request.Request(url, data=body, headers={"User-Agent": "hitchr-dev/0.1 (corridor build)"})
            with urllib.request.urlopen(req, timeout=90) as r:
                return json.load(r)
        except Exception as exc:  # mirrors are often overloaded; try the next one
            print(f"{url}: {exc}", file=sys.stderr)
    raise SystemExit("All Overpass mirrors failed; retry later or pass --osm")


def build_graph(osm: dict):
    pos, adj = {}, defaultdict(dict)
    for w in osm["elements"]:
        if w.get("type") != "way" or w.get("tags", {}).get("highway") not in MAIN_ROADS:
            continue
        for nid, g in zip(w["nodes"], w["geometry"]):
            pos[nid] = (g["lat"], g["lon"])
        for a, b in zip(w["nodes"], w["nodes"][1:]):
            d = haversine_m(pos[a], pos[b])
            adj[a][b] = adj[b][a] = d
    return pos, adj


def nearest(pos, p):
    return min(pos, key=lambda n: haversine_m(pos[n], p))


def shortest_path(adj, s, t):
    dist, prev, pq = {s: 0.0}, {}, [(0.0, s)]
    while pq:
        du, u = heapq.heappop(pq)
        if u == t:
            break
        if du > dist[u]:
            continue
        for v, w in adj[u].items():
            if du + w < dist.get(v, math.inf):
                dist[v], prev[v] = du + w, u
                heapq.heappush(pq, (du + w, v))
    if t not in dist:
        raise SystemExit(f"No main-road path from {s} to {t}")
    path = [t]
    while path[-1] != s:
        path.append(prev[path[-1]])
    return path[::-1]


def extend(pos, adj, path, metres):
    """Follow the road beyond the path's last node (no branching) for about `metres`."""
    done = 0.0
    while done < metres:
        cur, prev = path[-1], path[-2]
        onward = [n for n in adj[cur] if n != prev]
        if len(onward) != 1:
            break
        done += adj[cur][onward[0]]
        path.append(onward[0])
    return path


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--osm", help="saved Overpass JSON (out body geom)")
    args = ap.parse_args()
    osm = json.load(open(args.osm, encoding="utf-8")) if args.osm else fetch_osm()
    pos, adj = build_graph(osm)

    jid, jname, jpt = JUNCTION
    jnode = nearest(pos, jpt)
    nodes = {jid: list(pos[jnode])}
    roads = []
    for rid, name, end_id, end_pt, extra in ARMS:
        path = extend(pos, adj, shortest_path(adj, jnode, nearest(pos, end_pt)), extra)
        if len(set(path)) != len(path):
            raise SystemExit(f"{rid} doubles back on itself")
        coords = [[round(pos[n][0], 7), round(pos[n][1], 7)] for n in path]
        nodes[end_id] = coords[-1]
        roads.append({"id": rid, "name": name, "start": jid, "end": end_id, "coords": coords})
        print(f"{rid}: {Polyline(coords).length:.0f} m, {len(coords)} points")

    polys = {r["id"]: Polyline(r["coords"]) for r in roads}
    points = []
    for name, pin, approx in POINTS:
        rid, pr = min(((rid, p.project(approx)) for rid, p in polys.items()), key=lambda x: x[1].lateral)
        points.append({"name": name, "mappls_pin": pin, "road": rid, "s": round(pr.s, 1),
                       "lat": round(pr.point[0], 7), "lng": round(pr.point[1], 7)})
        print(f"  {name:40s} {rid:12s} s={pr.s:7.1f}  moved {pr.lateral:5.1f} m")

    network = {
        "id": "upes-dehradun",
        "name": "UPES Dehradun: Pondha – Kandoli – Bidholi",
        "source": "OpenStreetMap (Overpass), highway=tertiary and above",
        "attribution": "© OpenStreetMap contributors",
        "license": "ODbL-1.0",
        "built": date.today().isoformat(),
        "speed_kmh": SPEED_KMH,
        "nodes": nodes,
        "roads": roads,
        "points": points,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(network, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print("wrote", OUT)


if __name__ == "__main__":
    main()
