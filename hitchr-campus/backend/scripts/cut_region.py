"""Cut the Hitchr service area (app/engine/regions.py) out of Geofabrik extracts.

Keeps, inside the region boxes (plus regions.CUT_MARGIN_M):
  - every highway=* way (GraphHopper builds car, two-wheeler and foot graphs from them),
  - turn restrictions between kept ways,
  - named objects that may be places (PLACE_KEYS); build_tiles.py picks the stations, malls, societies,
    hostels, ... with osm_rules.place_kind, so changing those rules needs no new cut,
and adds the nodes those ways need, so the result is reference-complete. Several extracts (Delhi is in
Geofabrik's northern zone, Noida/Ghaziabad/Dehradun in the central zone) are cut one by one and merged.

Usage (from backend/):
    python -I scripts/cut_region.py OUT.osm.pbf IN1.osm.pbf [IN2.osm.pbf ...]

Road data © OpenStreetMap contributors, ODbL 1.0.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import osmium  # noqa: E402

from app.engine.regions import cut_boxes, in_bbox  # noqa: E402

LOCATION_STORE = "flex_mem"  # node location cache; a zone extract needs ~0.5 GB
# Named objects with one of these keys are kept for the tile build to classify (osm_rules.place_kind).
PLACE_KEYS = ("railway", "public_transport", "shop", "amenity", "tourism", "landuse", "building", "place",
              "office", "highway")


def _maybe_place(tags) -> bool:
    return "name" in tags and any(k in tags for k in PLACE_KEYS)


def _inside(boxes, lat: float, lng: float) -> bool:
    return any(in_bbox((lat, lng), b) for b in boxes)


def _way_inside(boxes, way) -> bool:
    for n in way.nodes:
        loc = n.location
        if loc.valid() and _inside(boxes, loc.lat, loc.lon):
            return True
    return False


def cut_one(src: Path, out: Path, boxes) -> dict:
    counts = {"roads": 0, "places": 0, "restrictions": 0}
    kept_ways = set()
    fp = osmium.FileProcessor(str(src)).with_locations(LOCATION_STORE) \
        .with_filter(osmium.filter.KeyFilter("highway", "name", "type"))
    with osmium.BackReferenceWriter(str(out), ref_src=str(src), overwrite=True, remove_tags=False) as writer:
        for obj in fp:
            if obj.is_node():
                if _maybe_place(obj.tags) and obj.location.valid() \
                        and _inside(boxes, obj.location.lat, obj.location.lon):
                    writer.add_node(obj)
                    counts["places"] += 1
            elif obj.is_way():
                if "highway" in obj.tags and _way_inside(boxes, obj):
                    writer.add_way(obj)
                    kept_ways.add(obj.id)
                    counts["roads"] += 1
                elif _maybe_place(obj.tags) and _way_inside(boxes, obj):
                    writer.add_way(obj)
                    counts["places"] += 1
            elif obj.is_relation():
                if obj.tags.get("type", "").startswith("restriction"):
                    ways = [m.ref for m in obj.members if m.type == "w"]
                    if ways and all(w in kept_ways for w in ways):
                        writer.add_relation(obj)
                        counts["restrictions"] += 1
    return counts


def merge(parts, out: Path) -> None:
    """One sorted file without duplicates (ways crossing a zone border are in both extracts)."""
    reader = osmium.MergeInputReader()
    for p in parts:
        reader.add_file(str(p))
    with osmium.SimpleWriter(str(out), overwrite=True) as writer:
        reader.apply(writer, simplify=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("inputs", nargs="+")
    args = ap.parse_args()
    out = Path(args.out)
    boxes = list(cut_boxes().values())
    parts = []
    for i, src in enumerate(args.inputs):
        t0 = time.time()
        part = out.with_name(f"{out.stem}.part{i}.osm.pbf")
        counts = cut_one(Path(src), part, boxes)
        print(f"{Path(src).name}: {counts} in {time.time() - t0:.0f} s -> {part.name} "
              f"({part.stat().st_size / 1e6:.1f} MB)", flush=True)
        parts.append(part)
    tmp = out.with_name(out.name + ".tmp.osm.pbf")
    merge(parts, tmp)
    tmp.replace(out)
    for p in parts:
        p.unlink()
    print(f"wrote {out} ({out.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
