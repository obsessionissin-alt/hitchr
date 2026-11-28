# Field site 1: UPES Dehradun (Kandoli ↔ Bidholi)

Two campuses of the same university on a single road, about 4 km apart. Students travel between
them all day and wait for lifts anywhere along the road, so riders use **snap-to-road** pickups
plus these **named points** (from the founder; Mappls pins).

Order is south → north (Kandoli → Bidholi), as the founder listed them.

| # | Point | Mappls pin | Lat, Lng (snapped to road) |
|---|---|---|---|
| 1 | UPES Kandoli campus | https://www.mappls.com/7t0fmh | 30.383963, 77.970524 |
| 2 | Kandoli Chowk bus stand | https://www.mappls.com/jt39ra | 30.387129, 77.970877 |
| 3 | Dehradun Public School, Upper Kandoli | https://www.mappls.com/3vjnjr | 30.394609, 77.968490 |
| 4 | Avalon boys hostel | https://www.mappls.com/swbdlj | 30.395696, 77.968728 |
| 5 | Royal Stay boys hostel | https://www.mappls.com/pzs1gf | 30.402579, 77.969045 |
| 6 | Shri Sai Narayan Sewadham Hindu Temple | https://www.mappls.com/g0sxb2 | 30.406796, 77.970148 |
| 7 | UPES Bidholi campus | https://www.mappls.com/gm27uy | 30.415790, 77.965903 |

The road is **Nanda Ki Chauki – Bhauwala Road**. The driving route through all 7 points, from Mappls,
is **3.9 km, about 7.5 min** (448 s).

Notes
- Traffic runs both ways: campus ↔ campus, and hostels ↔ either campus.
- Coordinates were resolved on 2026-11-28 by passing the pins as waypoints to the Mappls route API,
  which returns each one snapped to the road (every snap was within 0.5 m). Place Detail returns
  only names and addresses, not coordinates.
- Real road geometry is still to be wired in for M2. Mappls returns it, but we won't commit Mappls
  geometry to this public repo. The committed corridor will come from OpenStreetMap, with these
  points as its anchors.
- `backend/app/engine/corridors.py` remains a synthetic approximation until then.
