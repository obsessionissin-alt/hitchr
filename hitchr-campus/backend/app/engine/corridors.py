"""Known corridors (curated road networks).

UPES Dehradun (first field site) is a T around Kandoli Chowk on Nanda Ki Chauki – Bhauwala Road:

    Pondha ──(2.1 km)── Kandoli Chowk ──(3.4 km)── UPES Bidholi
                             │
                        (0.43 km) UPES Kandoli ── towards Premnagar

Geometry comes from OpenStreetMap (data/upes_dehradun.json, built by
scripts/build_upes_network.py). Road data © OpenStreetMap contributors, ODbL 1.0.

Other networks in data/ (format 2, built by scripts/build_area_network.py) are loaded too, e.g.
Gurugram Sector 43: a directed city grid with one-way carriageways. default_corridor_router() serves
all of them at once; they are disconnected, so a trip must start and end in the same network.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Tuple

from app.engine.geo import LatLng, Polyline
from app.engine.routing import CorridorRouter, NamedPoint, Road, corridor_from_points

DATA = Path(__file__).resolve().parent / "data"
UPES_FILE = DATA / "upes_dehradun.json"


GURUGRAM_FILE = DATA / "gurugram-sector43.json"


@lru_cache(maxsize=None)
def load_network(path: str = str(UPES_FILE)) -> Dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _point(name: str, path: str = str(UPES_FILE)) -> LatLng:
    for p in load_network(path)["points"]:
        if p["name"] == name:
            return p["lat"], p["lng"]
    raise KeyError(name)


def _parts(path: str) -> Tuple[List[Road], List[NamedPoint]]:
    """Roads and points of one network file. Node ids are namespaced by network so that
    several networks can share one router without accidental connections."""
    net = load_network(path)
    ns = net["id"]
    roads = []
    for r in net["roads"]:
        start, end = r.get("start"), r.get("end")
        if net.get("format", 1) < 2:  # UPES v1: plain node names, one speed for the network
            start, end = start and f"{ns}:{start}", end and f"{ns}:{end}"
        roads.append(corridor_from_points(
            r["id"], r["name"], r["coords"], r.get("speed_kmh", net.get("speed_kmh", 30)), start=start, end=end,
            oneway=r.get("oneway", False), pickup_ok=r.get("pickup_ok", True), group=r.get("group")))
    points = [NamedPoint(name=p["name"], point=(p["lat"], p["lng"]), road_id=p.get("road"),
                         ref=p.get("mappls_pin"), kind=p.get("kind")) for p in net["points"]]
    return roads, points


def network_router(path: str = str(UPES_FILE)) -> CorridorRouter:
    roads, points = _parts(path)
    return CorridorRouter(roads=roads, points=points)


def network_files() -> List[Path]:
    return sorted(DATA.glob("*.json"))


def all_networks_router() -> CorridorRouter:
    roads: List[Road] = []
    points: List[NamedPoint] = []
    for f in network_files():
        r, p = _parts(str(f))
        roads += r
        points += p
    return CorridorRouter(roads=roads, points=points)


PONDHA = _point("Pondha")
KANDOLI_CHOWK = _point("Kandoli Chowk")
KANDOLI = _point("UPES Kandoli campus")
BIDHOLI = _point("UPES Bidholi campus")


def default_corridor_router() -> CorridorRouter:
    """Every network in data/: UPES Dehradun and Gurugram Sector 43."""
    return all_networks_router()


def upes_router() -> CorridorRouter:
    return network_router(str(UPES_FILE))


def gurugram_router() -> CorridorRouter:
    return network_router(str(GURUGRAM_FILE))


def upes_through_road() -> Road:
    """Pondha → Kandoli Chowk → UPES Bidholi as one polyline (simulator and tests)."""
    router = network_router()
    route = router.drive(PONDHA, BIDHOLI)
    return Road(id="upes-through", name="Pondha – Kandoli Chowk – Bidholi", polyline=route.polyline,
                speed_mps=router.roads[0].speed_mps)


def upes_kandoli_road() -> Polyline:
    """UPES Kandoli campus → Kandoli Chowk → UPES Bidholi (the campus-to-campus trip)."""
    return network_router().drive(KANDOLI, BIDHOLI).polyline
