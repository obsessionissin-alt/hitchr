# Hitchr Campus Backend

FastAPI + MongoDB. Architecture and roadmap: [`../docs/INTERCEPTION_ARCHITECTURE.md`](../docs/INTERCEPTION_ARCHITECTURE.md).

## Layout

```
server.py            entry point (uvicorn server:app) - just calls app.main.create_app()
app/
  main.py            app factory, router mounting, startup (indexes, sweeper loop)
  config.py          settings from env; prod refuses unsafe config
  clock.py           injectable clock - ALL time goes through app.clock.now()
  db.py              Mongo handle bound at startup (tests use throwaway DBs)
  events.py          append-only event log (every state transition)
  realtime.py        WebSocket hub (/api/v1/ws?token=) + best-effort push
  users.py           user shaping helpers
  auth/              phone OTP + JWT (/api/v1/auth/*), auth dependencies
  v1/me.py           /api/v1/me (profile, data consent), /me/data (delete my data), /me/state (resync)
  engine/            routing, pickups, matching, lane detours (pure logic)
  interception/      pilots, riders, matcher, intercepts, rides (/api/v1/...)
  places/            place search, saved places, suggestions, trip history (docs/PLACES_AND_DATA.md)
  field/             browser field-test client (/field)
  legacy/            FROZEN: campus RoutePost flow, live v0 (/api/live/*), dev endpoints
tests/               pytest suite (needs a MongoDB)
archive/             superseded files kept for reference
```

## Setup

Python 3.12 recommended.

```bash
python -m venv .venv            # or: uv venv --python 3.12 .venv
source .venv/bin/activate       # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env
```

## Run

```bash
uvicorn server:app --host 0.0.0.0 --port 8001 --reload
```

Bind to `0.0.0.0` so a phone on the same Wi-Fi can reach it (`http://<LAN_IP>:8001/api`).

## Tests

The suite runs against a real MongoDB (default `mongodb://127.0.0.1:27018`, override with
`MONGO_TEST_URL`). Each test creates and drops its own database and uses a fake clock.

```bash
mongod --dbpath ./.mongo-test --port 27018     # any MongoDB 6+ works (Docker is fine too)
pytest -q                                      # Windows: .venv\Scripts\python.exe -m pytest -q
```

No keys or road data are needed: Mappls is always faked, and the few live GraphHopper tests are
skipped unless the local router is running.

Also run the HTTP smoke test against a running server after backend changes:

```bash
./scripts/smoke_test.sh http://localhost:8001/api
```

## Auth (v1)

```
POST /api/v1/auth/firebase    {id_token}      -> {token, user, is_new}    Firebase Phone Auth (production);
                               404 when FIELD_ACCESS_KEY is set
POST /api/v1/auth/otp/request {phone, access_key?} -> {ok, phone, dev_code?}   only when OTP_PROVIDER=dev;
                               access_key required (403 code access_key) when FIELD_ACCESS_KEY is set
POST /api/v1/auth/otp/verify  {phone, code}   -> {token, user, is_new}    only when OTP_PROVIDER=dev
GET  /api/v1/me            (Bearer token)
PATCH /api/v1/me           {name?, college?, workplace?, avatar?, data_consent?}
DELETE /api/v1/me/data     delete my trips, GPS trails and saved places
GET  /api/v1/me/state      everything needed to resync after resume/reconnect
WS   /api/v1/ws?token=...
```

Indian mobiles only for now (`+91`). Both methods map the same number to the same user.

- **Firebase (production):** the app sends the SMS through Firebase Phone Auth and posts the resulting
  ID token. The server verifies it against Google's public certificates (RS256, audience = project id,
  issuer, expiry, `phone_number` claim). Only `FIREBASE_PROJECT_ID` is needed, no service account.
- **Dev OTP (local/tests):** 6 digits, 5 min validity, 5 attempts, 3 requests / 10 min; the code is logged.
  For phone testing without SMS cost, use Firebase *test phone numbers* (Firebase console > Authentication).

## Interception API (v1, authenticated)

How the engine behaves: `../docs/INTERCEPTION_ARCHITECTURE.md` sections 6, 7 and 13A.

```
Pilot
POST /api/v1/pilot/sessions                 {location, destination, seats, vehicle_type, wait_window_s}  go Live
POST /api/v1/pilot/sessions/{id}/fixes      {fixes:[{lat,lng,acc?,speed_kmh?}]}   every 3-5 s; 409 once not live
POST /api/v1/pilot/sessions/{id}/end        go offline (409 while carrying a rider)
GET  /api/v1/pilot/sessions/{id}/opportunities   riders waiting ahead (pickup points only)
POST /api/v1/pilot/sessions/{id}/offer      {wait_id}   stopped pilot offers a lift (= offer + accept)

Rider
POST /api/v1/rider/plans                    {location, destination} -> pickup options + live supply
POST /api/v1/rider/waits                    {location, destination, pickup?}   "Ready for pickup"
POST /api/v1/rider/waits/{id}/fixes         {fix}
GET  /api/v1/rider/waits/{id}/opportunities approaching pilots (ranked) + why others dropped off
POST /api/v1/rider/waits/{id}/ping          {pilot_session_id}   ask a specific pilot
POST /api/v1/rider/waits/{id}/cancel | /extend

Places (details: ../docs/PLACES_AND_DATA.md)
GET  /api/v1/places?lat=&lng=&radius_m=     known places for destination pickers (nearest first, max 80)
GET  /api/v1/places/search?q=&lat=&lng=     search anywhere: saved places, Mappls, local named points
GET  /api/v1/places/reverse?lat=&lng=       short "where you are" label
GET  /api/v1/me/suggestions?lat=&lng=&role= likely destinations, one tap
GET|POST /api/v1/me/places · PATCH|DELETE /api/v1/me/places/{id}   saved places (Home, Work, PG, ...)
GET  /api/v1/me/trips?limit=                own trip history

Intercepts and rides
GET  /api/v1/intercepts/{id} · POST /api/v1/intercepts/{id}/accept (pilot must be stopped) | /decline
GET  /api/v1/rides/{id}                     role-aware; PIN only to the rider; peer location before the ride
POST /api/v1/rides/{id}/events              {type: arrived|met(pin)|start|end|cancel|no_show}
POST /api/v1/rides/{id}/rating              {stars, tags}   optional, after the ride ends

Safety:  POST /api/v1/blocks · /api/v1/reports · /api/v1/safety/sos
```

Riders never pay pilots: a ride is complete when it ends. `POST /api/v1/rides/{id}/contribution` is
retired and returns 410 with code `payments_retired`. We keep each ride's shared distance only for a
future monthly rider pass paid to Hitchr.

WebSocket events (`/api/v1/ws?token=`): `intercept.offered` (with `announce` text for TTS),
`intercept.closed`, `intercept.updated`, `opportunities.updated`, `ride.updated`,
`ride.missed_pickup`, `pilot.live_ended`, `pilot.route_changed` (new route after a lane detour).
Always resync with `GET /api/v1/me/state` after reconnecting.

Routing: `app/engine/routing.py` (directed road graph: one-way roads, heading-aware snapping,
pickup-safe roads). `app/engine/corridors.py` loads every network in `app/engine/data/`:

- `upes_dehradun.json`: the UPES road (a T at Kandoli Chowk). Rebuild: `python scripts/build_upes_network.py`.
- `gurugram-sector43.json`: Sector 43 and around (city grid). Rebuild:
  `python scripts/build_area_network.py gurugram-sector43 --bbox 28.438,77.062,28.472,77.108 --name "Gurugram: Sector 43 and around"`.

Both fetch OpenStreetMap through Overpass. Road data © OpenStreetMap contributors, ODbL 1.0.
Anywhere else in Delhi NCR and Dehradun, `HITCHR_ROUTER=hybrid` routes with a local GraphHopper and
road tiles (`scripts/setup_router.ps1` once, then `scripts/router.ps1`): `../docs/ROUTING_ANYWHERE.md`.
Residential lanes and pilot detours: `../docs/LANES_AND_DETOURS.md`.

## Field-test web client

`GET /field` serves a single-page client (`app/field/static/index.html`) that drives the v1 API from
Android Chrome, so two people can test the real engine without the Flutter app. It's on by default outside
prod (`ENABLE_FIELD_CLIENT`), and prod refuses it. `scripts/field_test.ps1 [-AccessKey <key>]` starts
MongoDB (port 27018), the local GraphHopper router when its data exists (`HITCHR_ROUTER=hybrid`;
`-NoRouter` skips it), the API on port 8001 (database `hitchr_field`; dev OTP, legacy and dev
endpoints off, Firebase login off, `FIELD_ACCESS_KEY` set, 2-day sessions) and a Cloudflare quick
tunnel (`~/.hitchr-dev/cloudflared.exe`; `-NoTunnel` for a local dry run). Keys shorter than 12
characters are refused; without `-AccessKey` it generates and prints one. `-RotateSecret` signs everyone
out (new JWT secret). Tester instructions: `../docs/field_tests/RUNBOOK.md`.

The access key lets its holder sign in as any phone number; share it only with the testers.
While `FIELD_ACCESS_KEY` is set, `POST /api/v1/auth/firebase` returns 404, so the key is the only way in.

## Legacy API (frozen)

The current Flutter app still uses the unauthenticated legacy endpoints
(`/api/users`, `/api/routes`, `/api/join-requests`, `/api/rides`, `/api/live/*`, ...).
They're mounted only when `ENABLE_LEGACY_API` is on (default: everywhere except prod) and will be
removed once the app moves to `/api/v1`.

Live v0 behaviour after M0:
- A pilot is invisible until their first real location fix.
- The radar only shows pilots with a fix in the last 20 s.
- `POST /api/live/location-update` returns **409** if the pilot isn't live. It never creates or revives a session.
- Sessions with no fix for 120 s are ended by the sweeper (reason `no_location_updates`, pilot notified with `live_ended`).
- Pending intercepts expire after 15 s (sweeper, survives restarts) or when the pilot stops (`pilot_offline`).
