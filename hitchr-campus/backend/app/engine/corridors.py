"""Known corridors (curated road networks).

UPES Dehradun (first field site) is a T around Kandoli Chowk on Nanda Ki Chauki – Bhauwala Road:

    Pondha ──(2.1 km)── Kandoli Chowk ──(3.4 km)── UPES Bidholi
                             │
                        (0.43 km) UPES Kandoli ── towards Premnagar

Geometry comes from OpenStreetMap (data/upes_dehradun.json, built by
scripts/build_upes_network.py). Road data © OpenStreetMap contributors, ODbL 1.0.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Dict

from app.engine.geo import LatLng, Polyline
from app.engine.routing import CorridorRouter, NamedPoint, Road, corridor_from_points

DATA = Path(__file__).resolve().parent / "data"
UPES_FILE = DATA / "upes_dehradun.json"


@lru_cache(maxsize=None)
def load_network(path: str = str(UPES_FILE)) -> Dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _point(name: str) -> LatLng:
    for p in load_network()["points"]:
        if p["name"] == name:
            return p["lat"], p["lng"]
    raise KeyError(name)


def network_router(path: str = str(UPES_FILE)) -> CorridorRouter:
    net = load_network(path)
    roads = [corridor_from_points(r["id"], r["name"], r["coords"], net["speed_kmh"], start=r["start"], end=r["end"])
             for r in net["roads"]]
    points = [NamedPoint(name=p["name"], point=(p["lat"], p["lng"]), road_id=p["road"], ref=p.get("mappls_pin"))
              for p in net["points"]]
    return CorridorRouter(roads=roads, points=points)


PONDHA = _point("Pondha")
KANDOLI_CHOWK = _point("Kandoli Chowk")
KANDOLI = _point("UPES Kandoli campus")
BIDHOLI = _point("UPES Bidholi campus")


def default_corridor_router() -> CorridorRouter:
    return network_router()


def upes_through_road() -> Road:
    """Pondha → Kandoli Chowk → UPES Bidholi as one polyline (simulator and tests)."""
    router = network_router()
    route = router.drive(PONDHA, BIDHOLI)
    return Road(id="upes-through", name="Pondha – Kandoli Chowk – Bidholi", polyline=route.polyline,
                speed_mps=router.roads[0].speed_mps)


def upes_kandoli_road() -> Polyline:
    """UPES Kandoli campus → Kandoli Chowk → UPES Bidholi (the campus-to-campus trip)."""
    return network_router().drive(KANDOLI, BIDHOLI).polyline
