"""Route geometry for interception (pure, no I/O).

Coordinates are (lat, lng) tuples in degrees. Internally each polyline is projected to a
local equirectangular plane in metres, which is accurate to well under 1% over the
tens-of-kilometres distances a corridor spans.
"""
from __future__ import annotations

import math
from bisect import bisect_right
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

EARTH_RADIUS_M = 6_371_000.0
LatLng = Tuple[float, float]


def haversine_m(a: LatLng, b: LatLng) -> float:
    lat1, lon1 = map(math.radians, a)
    lat2, lon2 = map(math.radians, b)
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(h)))


def bearing_deg(a: LatLng, b: LatLng) -> float:
    lat1, lat2 = math.radians(a[0]), math.radians(b[0])
    dlon = math.radians(b[1] - a[1])
    y = math.sin(dlon) * math.cos(lat2)
    x = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(dlon)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def angle_diff_deg(a: float, b: float) -> float:
    d = abs(a - b) % 360
    return min(d, 360 - d)


@dataclass(frozen=True)
class Projection:
    s: float  # distance along the polyline from its start (m)
    lateral: float  # perpendicular distance from the polyline (m)
    segment: int  # index of the segment the point projects onto
    bearing: float  # travel bearing of that segment (deg)
    point: LatLng  # the projected point on the polyline


class Polyline:
    """An ordered path with cumulative distances. Direction of travel = order of points."""

    def __init__(self, coords: Sequence[LatLng]):
        pts = [tuple(map(float, c)) for c in coords]
        # Drop consecutive duplicates (zero-length segments break projection maths).
        cleaned: List[LatLng] = []
        for p in pts:
            if not cleaned or haversine_m(cleaned[-1], p) > 0.01:
                cleaned.append(p)  # type: ignore[arg-type]
        if len(cleaned) < 2:
            raise ValueError("A polyline needs at least two distinct points")
        self.coords: List[LatLng] = cleaned
        self._lat0 = math.radians(sum(p[0] for p in cleaned) / len(cleaned))
        self._xy = [self._to_xy(p) for p in cleaned]
        self.cum: List[float] = [0.0]
        for a, b in zip(self._xy, self._xy[1:]):
            self.cum.append(self.cum[-1] + math.hypot(b[0] - a[0], b[1] - a[1]))
        self.length = self.cum[-1]
        self._bearings = [bearing_deg(a, b) for a, b in zip(cleaned, cleaned[1:])]

    # -- local projection --------------------------------------------------
    def _to_xy(self, p: LatLng) -> Tuple[float, float]:
        x = math.radians(p[1]) * math.cos(self._lat0) * EARTH_RADIUS_M
        y = math.radians(p[0]) * EARTH_RADIUS_M
        return x, y

    def _to_latlng(self, x: float, y: float) -> LatLng:
        lat = math.degrees(y / EARTH_RADIUS_M)
        lng = math.degrees(x / (EARTH_RADIUS_M * math.cos(self._lat0)))
        return lat, lng

    # -- queries -----------------------------------------------------------
    def project(self, p: LatLng, s_min: float = 0.0, s_max: Optional[float] = None) -> Projection:
        """Nearest point on the polyline, optionally restricted to s in [s_min, s_max].

        The window matters on routes that loop back near themselves: restricting to
        "ahead of the pilot" stops a point from snapping to an earlier pass.
        """
        s_max = self.length if s_max is None else s_max
        px, py = self._to_xy(p)
        best: Optional[Tuple[float, float, int, float, float]] = None  # (dist, s, seg, x, y)
        for i in range(len(self._xy) - 1):
            seg_start, seg_end = self.cum[i], self.cum[i + 1]
            if seg_end < s_min or seg_start > s_max:
                continue
            (ax, ay), (bx, by) = self._xy[i], self._xy[i + 1]
            dx, dy = bx - ax, by - ay
            seg_len2 = dx * dx + dy * dy
            t = 0.0 if seg_len2 == 0 else ((px - ax) * dx + (py - ay) * dy) / seg_len2
            # Clamp to the segment and to the requested window.
            seg_len = seg_end - seg_start
            t_lo = max(0.0, (s_min - seg_start) / seg_len) if seg_len else 0.0
            t_hi = min(1.0, (s_max - seg_start) / seg_len) if seg_len else 1.0
            t = min(max(t, t_lo), t_hi)
            qx, qy = ax + t * dx, ay + t * dy
            d = math.hypot(px - qx, py - qy)
            if best is None or d < best[0]:
                best = (d, seg_start + t * seg_len, i, qx, qy)
        if best is None:
            raise ValueError("Projection window is outside the polyline")
        d, s, i, qx, qy = best
        return Projection(s=s, lateral=d, segment=i, bearing=self._bearings[i], point=self._to_latlng(qx, qy))

    def point_at(self, s: float) -> LatLng:
        s = min(max(s, 0.0), self.length)
        i = max(0, min(bisect_right(self.cum, s) - 1, len(self._xy) - 2))
        seg_len = self.cum[i + 1] - self.cum[i]
        t = 0.0 if seg_len == 0 else (s - self.cum[i]) / seg_len
        (ax, ay), (bx, by) = self._xy[i], self._xy[i + 1]
        return self._to_latlng(ax + t * (bx - ax), ay + t * (by - ay))

    def bearing_at(self, s: float) -> float:
        s = min(max(s, 0.0), self.length)
        i = max(0, min(bisect_right(self.cum, s) - 1, len(self._bearings) - 1))
        return self._bearings[i]

    def slice(self, s_from: float, s_to: float) -> "Polyline":
        """Sub-path between two along-distances. s_from > s_to returns it reversed."""
        lo, hi = sorted((min(max(s_from, 0.0), self.length), min(max(s_to, 0.0), self.length)))
        pts = [self.point_at(lo)]
        pts += [c for c, s in zip(self.coords, self.cum) if lo < s < hi]
        pts.append(self.point_at(hi))
        if s_from > s_to:
            pts.reverse()
        return Polyline(pts)

    def sample(self, s_from: float, s_to: float, step_m: float) -> List[Tuple[float, LatLng]]:
        out = []
        s = max(0.0, s_from)
        end = min(self.length, s_to)
        while s < end:
            out.append((s, self.point_at(s)))
            s += step_m
        out.append((end, self.point_at(end)))
        return out
