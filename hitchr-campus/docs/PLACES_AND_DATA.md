# Places anywhere, learned destinations and the data we keep

Stream R3. Code: `backend/app/places/`. Tests: `backend/tests/test_places_suggest.py`.

Hitchr has to find any place in Delhi NCR and Dehradun, suggest where you are probably going (one tap),
and keep the trip data we need to make matching faster and, later, to price a monthly rider pass.
Riders never pay pilots. We store each ride's shared distance only for that future pass.

## Endpoints

All of them need `Authorization: Bearer <jwt>`. Location data is only ever returned to its owner.

### Search anywhere: `GET /api/v1/places/search?q=&lat=&lng=`

`q` (1–80 characters) is required. `lat` and `lng` are optional but must be given together; they bias
results to where the user is. The response is a JSON list of up to 10 places:

```json
[
  {"name": "Work: Cyber office", "address": null, "lat": 28.495, "lng": 77.089, "source": "saved",
   "distance_m": 4100, "ref": "<saved place id>", "kind": "work"},
  {"name": "Hauz Khas Metro Station", "address": "Hauz Khas, New Delhi, Delhi, 110016", "lat": 28.5438,
   "lng": 77.2059, "source": "mappls", "distance_m": 1500, "ref": "<eLoc>", "kind": "poi"},
  {"name": "Cyber City Metro", "address": null, "lat": 28.4946, "lng": 77.088, "source": "local",
   "distance_m": 4000, "ref": null, "kind": "station"}
]
```

* The required fields are `name`, `address`, `lat`, `lng` and `source`. `source` is `saved`, `mappls`
  or `local`. `distance_m` is present only when `lat`/`lng` were given. `ref` and `kind` are optional.
* Results come in this order: the user's matching saved places (up to 3), then Mappls Autosuggest
  results (up to 8), then local named points from the routing network (up to 5). Duplicates are
  dropped: the same name within 80 m counts once.
* Mappls is called server-side only, and the keys and token never reach the browser. Autosuggest
  returns names and eLocs but no coordinates, so one `route_adv` call with the eLocs as waypoints
  resolves all of them (about 100 ms, coordinates snapped to the road). A suggestion that can't be
  resolved is dropped, because we can't route there.
* Timings: the first search after the server starts takes about 1.1 s (OAuth token and TLS). After
  that a search takes 190–420 ms. The same query in the same ~1 km cell is answered from a 10-minute
  cache (<1 ms), and eLoc coordinates are cached for 24 h. Everything is kept in memory only; nothing
  from Mappls is stored.
* If Mappls is not configured, times out or fails, saved places and local points answer alone. Each
  call has its own timeout (2 s; 3 s for the token), and the whole Mappls part of one search (token,
  Autosuggest and coordinates together) has a 2.5 s budget (`search.REMOTE_BUDGET_S`). After a
  failure, or when the budget runs out, we don't call Mappls for 30 s, so the fallback answers
  immediately.
* The client should debounce keystrokes (about 300 ms).

### Where you are: `GET /api/v1/places/reverse?lat=&lng=`

```json
{"lat": 28.4595, "lng": 77.0266, "label": "Basai Road, Prem Nagar 1",
 "address": "Basai Road, Prem Nagar 1, Sector 7, Gurugram, Haryana. Pin-122001 (India)", "source": "mappls"}
```

The label comes from the first of these that applies:

1. Within 150 m of one of your saved places: its label (`"Home"`), with `source: "saved"`.
2. Mappls reverse geocode, cached per ~50 m cell for 6 h. The label is the POI if it is within 60 m,
   else the street if it is within 40 m, plus the area (`source: "mappls"`). When Mappls has no label
   for the cell, that is cached too, for 10 minutes. A failed call is not cached.
3. The nearest local named point within 300 m: `"Near <name>"` (`source: "local"`).
4. Otherwise `label: null, source: "none"`.

### Suggestions: `GET /api/v1/me/suggestions?lat=&lng=&role=rider|pilot&limit=5`

```json
{"suggestions": [
  {"name": "Work", "place_name": "Work", "label": "Work", "lat": 28.495, "lng": 77.089,
   "reason": "Your usual trip from here on weekday mornings", "score": 7.91, "source": "saved",
   "saved_place_id": "...", "trips": 20, "last_at": "2026-12-01T03:02:11", "distance_m": 24100}
]}
```

* You get up to 5 (`limit` is 1–5). `name` is the chip text. `source` is `saved` or `history`.
  `distance_m` is present only when `lat`/`lng` were given.
* The candidates are your saved places plus past trip destinations, grouped when they are within
  150 m of each other. A saved place takes over the group it sits in, and its own pin is used.
* Score = saved bonus + ln(1+trips) + 1.5·ln(1+time-similar trips) + 2·ln(1+time-similar trips that
  started within 1 km of here) + 0.5·recency (21-day decay) + 1.2·routine.
  - Time similarity compares local (IST) time of day (bell curve, σ 1.5 h) and day: the same weekday
    counts 1.0, weekday vs weekday 0.7, weekday vs weekend 0.2.
  - Trips made in the other role count 0.7.
  - Routine is the cold-start rule. At Home on a weekday morning, Work and College get a boost. Away
    from Home after 16:00, Home and PG get a boost.
* Anything within 300 m of where you are is left out. A new user gets only their saved places, or
  nothing.
* Speed: about 12 ms for a user with 300 trips (measured on the dev laptop). It uses the indexed query
  `trips(user_id, started_at desc)`, limited to the latest 300 trips. A test asserts it stays under
  50 ms.

### Saved places: `/api/v1/me/places`

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/me/places` | – | `{"places": [Place]}` (oldest first) |
| POST | `/me/places` | `{"label", "lat", "lng", "name"?, "address"?}` | `Place` |
| PATCH | `/me/places/{id}` | any of `label`, `lat`+`lng`, `name`, `address` | `Place` |
| DELETE | `/me/places/{id}` | – | `{"ok": true}` |

`Place = {"id", "label", "kind", "name", "address", "lat", "lng", "created_at", "updated_at"}`.

* `kind` is `home`, `work`, `pg`, `college` or `custom`. The labels Home, Work, PG and College are
  recognised in any case and normalised.
* POST with a label you already have replaces that place, so Home is always one place. Labels are
  matched case-insensitively. A unique index on `(user_id, label_lower)` keeps this true when two saves
  race (POST is one upsert on that key).
* PATCH changes only the fields you send. `"address": null` clears the address; `"name": null` (or
  empty) sets the name back to the label. `label`, `lat` and `lng` can't be cleared, and `lat`/`lng`
  must come together.
* You can save up to 20 places; one more returns 409 `too_many_places`. Renaming a place to a label you
  already use returns 409 `label_taken`. Another user's place id returns 404.

### Own trip history: `GET /api/v1/me/trips?limit=50`

Returns `{"trips": [Trip]}`, newest first (`limit` is 1–200). Before answering, it copies the latest
outcomes onto the caller's open trips.

### Consent and "Delete my data" (`backend/app/v1/me.py`)

* `PATCH /api/v1/me` with `{"data_consent": true}` sets `users.data_consent = true` and
  `users.data_consent_at = now`. `false` sets `data_consent = false` and `data_consent_at = null`.
  `GET`/`PATCH /api/v1/me` now also return `data_consent` and `data_consent_at`.
* The client shows one line at login: *"Hitchr keeps your trips and GPS trail (180 days) to find you
  rides faster. Delete anytime in Settings."* Accepting sends `data_consent: true`. The field client
  doesn't allow Go Live or Get a ride until the user has answered.
* Recording is opt-in, because India's DPDP Act expects consent before collection: only users with
  `data_consent == true` are recorded (trips and `location_trails`). Users who declined, and users who
  haven't answered yet (`null`), are not. Accepting later records from the next trip on; nothing is
  backfilled.
* `DELETE /api/v1/me/data` deletes the caller's `location_trails`, `trips` and `saved_places`. It
  returns `{"ok": true, "deleted": {"location_trails": n, "trips": n, "saved_places": n}}` and records
  a `user.data_deleted` event (counts only). The account, rides and the event log stay, because
  safety, abuse and ratings depend on them. A trip that is in progress keeps sending GPS fixes, so the
  trail restarts from that point.

## Data we keep

| Collection | One document per | Fields | Kept |
|---|---|---|---|
| `trips` | rider wait (`role: rider`) and pilot Live session (`role: pilot`) | `id, user_id, role, ref_id` (wait/session id), `origin {lat,lng}`, `destination {lat,lng,name}`, `started_at` (UTC), `local_hour` (IST, float), `weekday` (IST, 0=Mon), `outcome` (`open`, then the wait's `closed_reason`: `ride_completed`, `rider_cancelled`, `expired`, `no_show_rider`, …, or the session's `end_reason`: `pilot_ended`, `arrived`, `no_location_updates`, `max_duration`), `ended_at`, `rides [{id, state, shared_distance_m, vehicle_type}]`, `rides_completed`, `shared_distance_m`. Riders also get `pickup`, `walk_s`. Pilots also get `vehicle_type`, `seats`, `route_m`. | until the user deletes their data |
| `location_trails` | GPS fix (pilot and rider, weak fixes too, with `acc`) | `user_id, role, ref_id, lat, lng, acc?, speed_kmh?, at` | **180 days** (TTL index `trail_ttl` on `at`) |
| `saved_places` | saved place | see above, plus `user_id` | until deleted |

* Retention is `TRAIL_RETENTION_DAYS = 180` in `app/config.py`, approved by the founder on
  2026-12-03. The `TRAIL_RETENTION_DAYS` env var overrides it. At startup the TTL index is created, or
  updated in place with `collMod` if the value has changed.
* Recording happens through hooks at the end of `riders.create_wait`, `rider_fix` and `close_wait`,
  `pilots.start_session`, `apply_fixes` and `end_session`, and in `rides.py` wherever a ride closes
  the rider's wait (the ride ended, or a no-show / cancellation that stops the wait). Hooks never
  raise, so a recording failure is logged and the ride carries on.
* So the rider's trip outcome is final as soon as the ride ends. As a safety net, trips are also
  synced when the pilot's session ends (every rider trip of that session), when the owner lists their
  trips, and with `export_metrics.py --sync-trips`.
* Indexes (created at startup, like the other collections):
  - `trips`: `ref_id` (unique), `(user_id, started_at desc)`, `(outcome, started_at desc)`
  - `location_trails`: `at` (TTL), `(user_id, at desc)`, `(ref_id, at)`
  - `saved_places`: `id` (unique), `(user_id, kind)`, `(user_id, label_lower)` (unique, partial on
    `label_lower` existing). At startup, places saved before `label_lower` existed get it backfilled;
    a leftover duplicate is logged and kept out of the index.

## Speed metrics: `scripts/export_metrics.py`

```
cd backend
.venv\Scripts\python.exe scripts\export_metrics.py                 # last 30 days
.venv\Scripts\python.exe scripts\export_metrics.py --days 7 --out week.csv
.venv\Scripts\python.exe scripts\export_metrics.py --sync-trips    # also settle open trips (writes)
```

By default the CSV goes to `~/.hitchr-dev/exports/speed_metrics_<time>.csv`, outside the repo. The
script also prints the median of each column. It reads the database named by `MONGO_URL`/`DB_NAME`
from `.env`, or by `--mongo-url`/`--db`. There is one row per `rider.ready` event, built from the
event log:

| Column | From → to |
|---|---|
| `ready_to_first_offer_s` | `rider.ready` → first `intercept.offered` for the wait |
| `offer_to_accept_s` | first offer → first `intercept.confirmed` |
| `accept_to_at_point_s` | final ride's `intercept.confirmed` → `ride.at_point` |
| `at_point_to_met_s` | `ride.at_point` → `ride.met` (PIN) |
| `met_to_end_s` | `ride.met` → `ride.ended` |
| `ready_to_met_s` | `rider.ready` → `ride.met` (the headline number) |

Each row also has `wait_id, rider_id` (opaque ids), `ready_at_utc, local_hour, weekday, outcome,
offers, rides_attempted, shared_distance_km, vehicle_type`. There are no locations and no phone
numbers. The "final ride" is the last one confirmed for the wait; earlier rides were cancelled before
the meeting.

## Configuration

Settings are read from `backend/.env`, which is never committed:

* `MAPPLS_REST_KEY`, `MAPPLS_CLIENT_ID`, `MAPPLS_CLIENT_SECRET`. If any of them is empty, Mappls is off
  and search and reverse use only local points and saved places. They are never logged, and the
  `Settings` repr hides them.
* `TRAIL_RETENTION_DAYS` (default 180).

The Mappls endpoints we use are the OAuth token, Autosuggest, `route_adv` (eLoc → coordinates) and
`rev_geocode`. `place_detail` is not licensed for our keys (401). REST-key URLs contain the key, so
the `httpx` logger is kept at WARNING and errors log only the exception type.

Map data © OpenStreetMap contributors (ODbL) for local named points and roads. Search results and
labels © Mappls (MapmyIndia), shown live and never stored in the repo.
