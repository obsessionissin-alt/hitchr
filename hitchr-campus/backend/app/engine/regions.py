"""The service area: where Hitchr has road data (scripts/setup_router.ps1 builds it).

Bounding boxes are (south, west, north, east) in degrees. The road data is cut with CUT_MARGIN_M
around each box: one-way carriageways that leave the box turn round outside it, and a trip near
the edge may run outside it.
"""
from __future__ import annotations

import math
from typing import Dict, Optional, Tuple

from app.engine.geo import LatLng

BBox = Tuple[float, float, float, float]

REGIONS: Dict[str, BBox] = {
    "ncr": (28.20, 76.80, 28.95, 77.65),  # Delhi, Gurugram, Faridabad, Noida, Ghaziabad
    "dehradun": (30.20, 77.85, 30.50, 78.20),  # Dehradun city, Premnagar, UPES Bidholi/Kandoli
}
CUT_MARGIN_M = 3000  # road data kept this far outside each box


def expand_bbox(bbox: BBox, metres: float) -> BBox:
    s, w, n, e = bbox
    dlat = metres / 111_320.0
    dlng = metres / (111_320.0 * math.cos(math.radians((s + n) / 2)))
    return (s - dlat, w - dlng, n + dlat, e + dlng)


def in_bbox(point: LatLng, bbox: BBox) -> bool:
    s, w, n, e = bbox
    return s <= point[0] <= n and w <= point[1] <= e


def region_of(point: LatLng, margin_m: float = 0.0) -> Optional[str]:
    """The region a point lies in (its box grown by margin_m), else None."""
    for name, bbox in REGIONS.items():
        if in_bbox(point, expand_bbox(bbox, margin_m) if margin_m else bbox):
            return name
    return None


def cut_boxes() -> Dict[str, BBox]:
    """The boxes the road data is cut to."""
    return {name: expand_bbox(b, CUT_MARGIN_M) for name, b in REGIONS.items()}
