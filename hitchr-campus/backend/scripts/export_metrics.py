"""Export per-trip speed timings (ready -> first offer -> accept -> at pickup -> met -> end) to CSV.

Column meanings: app/places/metrics.py and docs/PLACES_AND_DATA.md. Rows hold opaque ids and
timings only (no locations, no phone numbers). Read-only unless --sync-trips is given.

Usage (from backend/, with the API's .env or MONGO_URL/DB_NAME set):
    .venv\\Scripts\\python.exe scripts/export_metrics.py                      # last 30 days
    .venv\\Scripts\\python.exe scripts/export_metrics.py --days 7 --out week.csv
    .venv\\Scripts\\python.exe scripts/export_metrics.py --sync-trips         # also settle open trips
"""
from __future__ import annotations

import argparse
import asyncio
import statistics
import sys
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from app.config import load_settings, set_settings  # noqa: E402
from app.db import db  # noqa: E402
from app.places import history, metrics  # noqa: E402

DEFAULT_DAYS = 30
DEFAULT_OUT_DIR = Path.home() / ".hitchr-dev" / "exports"  # outside the repo: exports never get committed
SUMMARY_COLUMNS = ("ready_to_first_offer_s", "offer_to_accept_s", "accept_to_at_point_s", "at_point_to_met_s",
                   "met_to_end_s", "ready_to_met_s")


async def main(args) -> int:
    settings = load_settings()
    set_settings(settings)
    db.bind(args.mongo_url or settings.mongo_url, args.db or settings.db_name)
    try:
        if args.sync_trips:
            n = await history.sync_open_trips()
            print(f"settled {n} open trips")
        since = datetime.utcnow() - timedelta(days=args.days)
        rows = await metrics.load_speed_rows(since)
        out = Path(args.out) if args.out else DEFAULT_OUT_DIR / f"speed_metrics_{datetime.now():%Y%m%d_%H%M}.csv"
        out.parent.mkdir(parents=True, exist_ok=True)
        metrics.write_csv(rows, str(out))
    finally:
        db.close()
    print(f"{len(rows)} rider trips since {since:%Y-%m-%d} -> {out}")
    for col in SUMMARY_COLUMNS:
        vals = [r[col] for r in rows if r[col] is not None]
        if vals:
            print(f"  {col:24s} n={len(vals):4d}  median={statistics.median(vals):7.1f} s")
    return 0


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--days", type=float, default=DEFAULT_DAYS, help="look back this many days (default 30)")
    p.add_argument("--out", default=None, help="CSV path (default ~/.hitchr-dev/exports/speed_metrics_<time>.csv)")
    p.add_argument("--mongo-url", default=None, help="default: MONGO_URL from .env")
    p.add_argument("--db", default=None, help="default: DB_NAME from .env")
    p.add_argument("--sync-trips", action="store_true", help="first copy outcomes onto open trips (writes)")
    sys.exit(asyncio.run(main(p.parse_args())))
