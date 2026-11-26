# Field site 1: UPES Dehradun (Kandoli ↔ Bidholi)

Two campuses of the same university on a single road, about 4 km apart. Students travel between
them all day and wait for lifts anywhere along the road, so riders use **snap-to-road** pickups
plus these **named points** (from the founder; Mappls pins).

Order is south → north (Kandoli → Bidholi), as the founder listed them.

| # | Point | Mappls pin | Coordinates |
|---|---|---|---|
| 1 | UPES Kandoli campus | https://www.mappls.com/7t0fmh | to resolve (Mappls Place Detail) |
| 2 | Kandoli Chowk bus stand | https://www.mappls.com/jt39ra | to resolve |
| 3 | Dehradun Public School, Upper Kandoli | https://www.mappls.com/3vjnjr | to resolve |
| 4 | Avalon boys hostel | https://www.mappls.com/swbdlj | to resolve |
| 5 | Royal Stay boys hostel | https://www.mappls.com/pzs1gf | to resolve |
| 6 | Shri Sai Narayan Sewadham Hindu Temple | https://www.mappls.com/g0sxb2 | to resolve |
| 7 | UPES Bidholi campus | https://www.mappls.com/gm27uy | to resolve; OSM has the campus at ≈ 30.4176, 77.9683 |

Notes
- Traffic runs both ways: campus ↔ campus, and hostels ↔ either campus.
- The pins don't expose coordinates without an API call. They'll be resolved with the Mappls Place
  Detail API once REST credentials are in `backend/.env`.
- Real road geometry comes from OpenStreetMap in M2 (regional extract, not the public Overpass
  servers, which were overloaded on 2026-11-27).
- `backend/app/engine/corridors.py` is still a synthetic approximation until then.
