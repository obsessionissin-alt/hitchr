"""Known corridors.

UPES_CORRIDOR is a SYNTHETIC approximation of the Pondha → UPES Kandoli → UPES Bidholi
stretch (Dehradun), good enough for simulation and engine tests. The coordinates are
hand-placed approximations, NOT surveyed road geometry. M2 replaces this with the real
road from OpenStreetMap via OSRM, and the field test must not rely on these points.
"""
from app.engine.routing import CorridorRouter, corridor_from_points

# Approximate waypoints, south (Pondha) → north (Bidholi), ~6 km.
UPES_WAYPOINTS = [
    (30.3640, 77.9520),  # Pondha (approx.)
    (30.3700, 77.9560),
    (30.3765, 77.9600),
    (30.3830, 77.9640),  # UPES Kandoli (approx.)
    (30.3900, 77.9655),
    (30.3975, 77.9660),
    (30.4050, 77.9665),
    (30.4125, 77.9668),
    (30.4160, 77.9670),  # UPES Bidholi (approx.)
]

PONDHA = UPES_WAYPOINTS[0]
KANDOLI = UPES_WAYPOINTS[3]
BIDHOLI = UPES_WAYPOINTS[-1]


def upes_road():
    return corridor_from_points("upes-corridor", "Pondha–Kandoli–Bidholi road", UPES_WAYPOINTS, speed_kmh=35)


def default_corridor_router() -> CorridorRouter:
    return CorridorRouter(roads=[upes_road()])
