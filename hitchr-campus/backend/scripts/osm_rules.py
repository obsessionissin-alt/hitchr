"""OpenStreetMap rules shared by the region cut (cut_region.py) and the tile build (build_tiles.py).

Road rules extend the curated-network builder (build_area_network.py) with residential lanes:
riders wait inside lanes (flat, PG, hostel), so living streets and public service roads are kept too.
Private and no-access roads are skipped (gated societies: the pilot can't drive in).
"""
from __future__ import annotations

from typing import Dict, Optional, Tuple

from build_area_network import NO_ACCESS, NO_PICKUP_HIGHWAYS, SPEED_KMH  # noqa: F401  (re-exported)

# Typical city speeds incl. signals and traffic (build_area_network.SPEED_KMH plus lanes).
ROAD_SPEED_KMH: Dict[str, int] = {**SPEED_KMH, "service": 10, "living_street": 10, "road": 15}
# Service roads that are lanes people live on, not car parks or drive-throughs.
LANE_SERVICE_VALUES = (None, "alley")
# Main roads: the coarse layer the Python fallback routes on between the two ends of a trip.
MAJOR_HIGHWAYS = ("motorway", "trunk", "primary", "secondary", "tertiary", "unclassified",
                  "motorway_link", "trunk_link", "primary_link", "secondary_link", "tertiary_link")

# Named places: (kind, rank). Lower rank = more useful as a pickup/destination label.
PLACE_RANK = {
    "station": 0, "mall": 1, "hospital": 2, "college": 2, "university": 2, "market": 3, "residential": 3,
    "hostel": 3, "office": 3, "area": 3, "bus_stop": 4, "school": 4,
}
AREA_PLACES = ("neighbourhood", "quarter", "suburb")  # place=* that name a sector or colony
SHOP_KEYS = ("shop", "amenity", "craft", "healthcare", "tourism", "leisure")  # a business, not a society/office


def road_kind(tags) -> Optional[str]:
    """The highway class of a drivable road riders and pilots can use, else None."""
    hw = tags.get("highway")
    if hw not in ROAD_SPEED_KMH:
        return None
    if tags.get("access") in NO_ACCESS or tags.get("motor_vehicle") in NO_ACCESS \
            or tags.get("motorcar") in NO_ACCESS or tags.get("oneway") == "reversible" \
            or tags.get("area") == "yes":
        return None
    if hw == "service" and tags.get("service") not in LANE_SERVICE_VALUES:
        return None
    return hw


def place_name(tags) -> Optional[str]:
    """English name when the main one isn't in Latin script."""
    name, name_en = tags.get("name"), tags.get("name:en")
    if name and name.isascii():
        return name.strip()
    return (name_en or name or "").strip() or None


def _plain(tags) -> bool:
    """Not a shop, salon or clinic inside the building (those name the business, not the place)."""
    return not any(k in tags for k in SHOP_KEYS)


def place_kind(tags) -> Optional[Tuple[str, int]]:
    """(kind, rank) of a named place worth showing, else None."""
    if not place_name(tags):
        return None
    amenity, shop, building = tags.get("amenity"), tags.get("shop"), tags.get("building")
    if tags.get("railway") == "station" or tags.get("public_transport") == "station":
        kind = "station"
    elif shop == "mall":
        kind = "mall"
    elif amenity == "hospital":
        kind = "hospital"
    elif amenity in ("college", "university"):
        kind = amenity
    elif amenity == "marketplace":
        kind = "market"
    elif tags.get("tourism") in ("hostel", "guest_house") or amenity == "dormitory" or building == "dormitory":
        kind = "hostel"
    elif _plain(tags) and (tags.get("landuse") == "residential" or building in ("apartments", "residential")):
        kind = "residential"
    elif tags.get("place") in AREA_PLACES:
        kind = "area"
    elif _plain(tags) and (tags.get("landuse") == "commercial" or building == "office" or "office" in tags):
        kind = "office"
    elif tags.get("highway") == "bus_stop" or (tags.get("public_transport") == "platform" and tags.get("bus") == "yes"):
        kind = "bus_stop"
    elif amenity == "school":
        kind = "school"
    else:
        return None
    return kind, PLACE_RANK[kind]
