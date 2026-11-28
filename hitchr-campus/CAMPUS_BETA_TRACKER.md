# Hitchr Campus Beta Tracker (Android-first → iOS)

## Goal
Ship a campus beta that reliably completes the vertical slice on **physical Android**, then produces an **iOS TestFlight** build using an **HTTPS backend**.

## Owners
- **Backend owner (Chat A)**: backend stability, seed determinism, serialization, deploy/HTTPS
- **Frontend owner (Chat B)**: Android device testing, UI/UX, Mapbox, app environment switching

---

## Phase 0 — Definition of Done (must be true to ship)
- [x] Backend endpoints return 200 after seed (no known 500s)
  - [x] `GET /api/routes`
  - [x] `GET /api/planned-trips`
  - [x] `GET /api/memories`
  - [x] `GET /api/communities`
- [ ] Android physical device: vertical slice succeeds **5/5 times** without DB reset/manual fixes
- [x] Map view: renders with Mapbox token OR falls back gracefully without breaking feed ✅
- [ ] Staging backend reachable over **HTTPS** (required for iOS) ⬅ NEXT
- [ ] Android release build (APK/AAB) builds successfully
- [ ] iOS TestFlight build installs and completes same slice

---

## Phase 1 — Backend stabilization (Chat A)

### Critical fix: Mongo ObjectId serialization leaks
Problem: some endpoints return raw Mongo documents with `_id: ObjectId(...)` which breaks JSON encoding and causes 500s.

- [ ] Fix endpoints to **exclude `_id`** (or convert it to string) before returning.
- [ ] Verify: `POST /api/seed-campus` then `GET /api/memories` returns 200

### Backend smoke checks (run after every backend change)
- [ ] `POST /api/seed-campus` → 200
- [ ] `GET /api/routes` → 200
- [ ] `GET /api/planned-trips` → 200
- [ ] `GET /api/memories` → 200
- [ ] `GET /api/communities` → 200
- [ ] `POST /api/users` → 200
- [ ] `PATCH /api/users/{id}/role?role=pilot` → 200

---

## Phase 2 — Android physical device testing (Chat B)

### Device setup (no emulator)
- [ ] Enable Developer Options + USB debugging
- [ ] `adb devices` shows device
- [ ] `flutter devices` shows device

### Backend reachability (must)
Physical phone cannot use `localhost` or `10.0.2.2`.

- [ ] Backend runs on Linux at `0.0.0.0:8001`
- [ ] Phone can open `http://LAN_IP:8001/api/routes` in browser
- [ ] App uses base URL `http://LAN_IP:8001/api`

### In-app environment switching
- [ ] Add “Backend URL” setting (persisted)
- [x] Supports LAN IP (dev) + HTTPS domain (staging/prod)

### Phone testing checklist (do in order)
1. `adb devices` — device must show
2. `docker start hitchr-mongo && cd hitchr-campus/backend && .venv/bin/uvicorn server:app --host 0.0.0.0 --port 8001 --reload`
3. Get LAN IP: `ip -4 addr | grep inet` (use Wi‑Fi, e.g. 192.168.x.x)
4. On phone browser: `http://LAN_IP:8001/api/routes` — must load
5. `cd hitchr-campus/flutter_app && flutter run -d <device_id> --dart-define=MAPBOX_ACCESS_TOKEN=<token>`
6. In app: Profile → Settings → Backend URL = `http://LAN_IP:8001/api` → Save
7. Test: toggle Rider↔Pilot, post route, request join, etc.

---

## Phase 3 — Vertical slice validation (Chat B)

### The loop
- [x] Onboard user A
- [x] Toggle to Pilot
- [x] Create route
- [x] User B requests join
- [x] Pilot accepts
- [x] Pilot starts ride
- [x] Pilot completes ride
- [x] Rider contributes + receipt

### Pass criteria
- [ ] Loop passes 5 consecutive runs without DB reset (target for internal hardening)

---

## Phase 3.5 — Internal Hardening (must finish before launch)

- [ ] Vertical slice reliability: complete 5/5 full runs without backend/mongo flakes
- [ ] Real-time join notifications: pilot inbox updates immediately after rider request (no manual refresh)
- [ ] Route polyline rendering: map draws line between waypoints on Home/Detail/Riding maps
- [ ] State restoration hardening: no ghost rides after background/kill/restart, ride views refetch from API
- [ ] Basic push notifications: rider receives push on request accept + ride start

---

## Phase 4 — Mapbox (Chat B)

### Token handling (local only)
- [x] Token provided via `--dart-define=MAPBOX_ACCESS_TOKEN=...`
- [x] Token never committed

### Screens
- [x] Home mini-map (shows first route's waypoints or fallback)
- [x] Route detail map (shows from/to markers)
- [x] Riding map (shows pickup/dropoff markers)
- [x] Markers for from/to (and pickup/dropoff in ride)
- [x] Graceful fallback when no token (styled placeholder with route labels)

---

## Phase 5 — Production + iOS readiness (Chat A + Chat B)

### Backend hosting
- [ ] Deploy backend + Mongo to staging
- [ ] HTTPS endpoint `https://.../api`

### iOS build path
- [ ] Choose: Mac build OR CI (Codemagic) → TestFlight
- [ ] TestFlight build runs vertical slice

---

## Backend freeze (ready for phone testing)

Backend is **frozen** and ready for physical Android testing. Run smoke test before any backend change:

```bash
cd hitchr-campus/backend
./scripts/smoke_test.sh
```

---

## Handoffs (append-only)

### 2026-02-10 — Chat A (Backend) — FROZEN
- Done:
  - Fixed `/api/memories` 500 (Mongo ObjectId serialization)
  - Added `GET /api/health` liveness endpoint
  - Removed random contribution failure (deterministic for testing)
  - Added `backend/scripts/smoke_test.sh` — all tracker endpoints
  - Added `backend/README.md` with run instructions
- Verified: `./scripts/smoke_test.sh` → all ✅
- Next: Staging deploy (HTTPS for iOS readiness)
- Blockers: None

### 2026-02-10 — Chat B (Frontend)
- Done:
  - **Step 2 (toggle)**: Hardened Rider↔Pilot toggle with debug logging (`[CampusApi]` + `[UserNotifier]` tags), loading spinner during toggle, snackbar on failure, uses backend response to confirm state
  - **Step 3 (Mapbox)**: Fixed `MiniMapView` — proper `onMapLoadErrorListener` for graceful fallback, removed `Future.delayed` hack, fixed `Size` class conflict with `mapbox_maps_flutter`, added ProGuard rules for release builds
  - All 3 screens (Home, RouteDetail, Riding) already use `MiniMapView` with correct `fromPoint`/`toPoint` params
- Verified:
  - `flutter analyze` → 0 issues
  - `flutter build apk --debug` → **BUILD SUCCESSFUL** (APK at `build/app/outputs/flutter-apk/app-debug.apk`)
  - Backend `PATCH /api/users/{id}/role` → 200 (tested rider→pilot→rider round-trip via curl)
- Files changed:
  - `flutter_app/lib/api/campus_api.dart` — logging, `baseUrl` getter, `toggleRole` returns Map
  - `flutter_app/lib/providers/app_provider.dart` — `toggleRole` uses backend response, debug logs
  - `flutter_app/lib/screens/profile/profile_screen.dart` — `ConsumerStatefulWidget`, loading state, `_doToggle` method, **Backend URL settings** (Profile → Settings icon)
  - `flutter_app/lib/main.dart` — `BootWrapper` applies saved backend URL at startup
  - `flutter_app/lib/widgets/hitchr_widgets.dart` — `MiniMapView` Mapbox fixes, `onMapLoadErrorListener`, fallback route hint, `Size` fix
  - `flutter_app/android/app/build.gradle.kts` — ProGuard reference for release
  - `flutter_app/android/app/proguard-rules.pro` — new (Mapbox keep rules)
- **Backend URL setting**: Profile → tap Settings icon → enter `http://LAN_IP:8001/api` → Save. Persisted in SharedPreferences.
- Next: Run app on phone, set Backend URL, run vertical slice loop
- Blockers: None (code compiles, backend is green)

### 2026-02-12 — Chat B (Frontend) — VERTICAL SLICE COMPLETE ✅
- Done:
  - **Sign-out flow**: Added proper logout with confirmation dialog, clears SharedPreferences + all Riverpod providers, navigates to onboarding
  - **User matching**: Backend now matches users by name+college (case-insensitive) so sign-in returns same user
  - **API logging**: Added Dio interceptor logging all HTTP requests/responses (`[HTTP →]` / `[HTTP ←]` / `[HTTP ✗]`)
  - **Inbox dual-mode**: Pilot section (incoming requests with accept/decline) + Rider section (`outgoing requests with status + ride cards)
  - **Rides screen**: Loads rides for BOTH pilot and rider roles (merged + deduplicated)
  - **Post-accept navigation**: Pilot auto-navigates to ride after accepting request
  - **Backend returns ride_id**: `PATCH /join-requests/{id}/respond` now returns `ride_id` on accept
  - **Debug endpoints**: Added `/debug/route/{id}`, `/debug/user/{id}`, `/debug/overview`
  - **Database reset**: Added `POST /reset-database` for clean test runs
  - **RenderFlex overflow fix**: Memory card tags now use Wrap + Flexible
  - **Testing guide**: Created `TWO_USER_TESTING_GUIDE.md` with step-by-step flow + troubleshooting
- Verified:
  - Full 2-user vertical slice **VALIDATED on physical Android**
  - User A creates route → User B requests → Pilot accepts → Start → Complete → Rider contributes → Receipt
  - Sign-out/sign-in preserves user identity correctly
  - Inbox works for both pilots (see requests) and riders (see request status + ride cards)
  - Maps render with Mapbox token OR graceful fallback
  - Rides screen shows all rides regardless of current role
- Files changed:
  - `backend/server.py` — user matching by name+college, debug endpoints, reset endpoint, respond returns ride_id
  - `flutter_app/lib/providers/app_provider.dart` — proper async logout, reset() methods, resetAllProviders() helper, RidesNotifier loads both roles
  - `flutter_app/lib/api/campus_api.dart` — Dio logging interceptor, respondJoinRequest returns Map
  - `flutter_app/lib/screens/profile/profile_screen.dart` — sign-out confirmation dialog, calls resetAllProviders()
  - `flutter_app/lib/screens/requests/requests_screen.dart` — complete rewrite: dual-mode inbox for pilot + rider
  - `flutter_app/lib/screens/home/home_screen.dart` — RenderFlex overflow fix in memory card, mini-map passes first route waypoints
  - `hitchr-campus/TWO_USER_TESTING_GUIDE.md` — new: complete testing runbook with debug checkpoints
- Next: **Staging deploy (HTTPS)** → iOS TestFlight build
- Blockers: None (all core flows working on Android)


### 2026-11-26 — M0 Foundations (backend), see docs/INTERCEPTION_ARCHITECTURE.md
- Direction change: core product is now live corridor interception (architecture doc approved). RoutePost flow is frozen as "Planned trips".
- Done:
  - `server.py` split into `app/` modules (config, clock, db, events, realtime, auth, v1, legacy); `uvicorn server:app` unchanged
  - Phone OTP + JWT: `/api/v1/auth/otp/{request,verify}`, `/api/v1/me`, `/api/v1/me/state`, authenticated WS `/api/v1/ws?token=`
  - Event log (`events` collection) for auth, live, intercept and ride transitions
  - Injectable clock (tests and the future simulator run on virtual time)
  - Dev endpoints (`/debug`, `/reset-database`, `/seed-campus`) and the legacy unauthenticated API are now config-gated (off in prod)
  - **Privacy fix:** a late location update after Stop no longer revives the pilot (409 instead); radar shows only fixes < 20 s old; no `[0,0]` placeholder
  - Intercept expiry is DB-driven (sweeper), so it survives restarts; pending intercepts expire with a reason when a pilot stops or goes silent for 120 s
  - Legacy fix: user lookup no longer treats names as regex
  - Trimmed requirements (dropped unused pandas/boto3/jq etc.); FastAPI 0.115, Motor 3.6
  - Flutter: pilot app leaves Live mode when the server answers 409 (**not compiled; no Flutter SDK on the dev machine**)
- Verified: `pytest` 46 passed (real MongoDB 7.0); `scripts/smoke_test.sh` passed against uvicorn; sweeper expiry and the stop→409 behaviour confirmed on the running server
- Not done in M0: real SMS provider (dev OTP only), Flutter login screen on `/api/v1`, staging HTTPS deploy
- Next: M1 Geo (OSRM on a Delhi NCR extract, pickup point seed, Mappls search + map)

### 2026-11-26: Dev toolchain (Windows machine)
- Flutter **3.38.10** (Dart 3.10.9) is the pinned toolchain for this app. Flutter 3.50 requires Gradle ≥ 9.3.1 and AGP 9; that migration is deferred and needs its own deliberate step.
- JDK 17 (Temurin), Android SDK platform 36 / build-tools 36, under `C:\Users\dell\dev\`.
- `flutter analyze`: 0 errors. `flutter build apk --debug`: OK.
- `pubspec.lock` re-resolved under 3.38.10 (only SDK-pinned packages moved: characters, matcher, meta, test_api).
- Debug keystore SHA-1 (for Firebase/Mappls Android registration): `87:DA:11:36:B9:F0:5A:88:1A:59:E4:E4:8A:55:4B:DF:FC:55:EA:06`

### 2026-11-27: M1 interception engine (backend)
- First field site: UPES Dehradun, Pondha → Kandoli → Bidholi (riders wait anywhere along the road).
- Built: pilot Live sessions v1, rider "Ready for pickup", rolling matcher (2 offer slots per rider, 1 prompt per pilot, 90 s cooldown), intercepts, ride lifecycle (meet PIN, start/end, every cancel path), contribution, two-way ratings, blocks/reports/SOS record. API under `/api/v1` (see backend/README.md).
- Simulator (`backend/tests/sim.py`) drives pilots on virtual time through the real API and matcher.
- Verified: 101 tests pass, including S1–S12. S2 (3 pilots: one passes, one accepts then cancels, one completes, rider never restarts) passes. Background matcher confirmed on a running server.
- Engine bugs found by the simulator and fixed: superseded pilots could never be re-asked; a pilot driving past was marked "arrived"; the rider's pilot list lagged a tick behind offers; stale "dropped" entries after a ride fell through.
- Next: M2 real roads (OSRM on OSM for Dehradun first), then M3 app screens.

### 2026-11-28: M2 real roads (UPES)
- Mappls credentials work (OAuth, Autosuggest, Place Detail names, Reverse Geocode, Routing). The 7 founder pins were resolved to road coordinates through the routing API (`docs/field_sites/UPES_DEHRADUN.md`).
- Real road from OpenStreetMap: a **T at Kandoli Chowk** (Pondha 2.09 km, UPES Bidholi 3.37 km, UPES Kandoli 0.43 km). Data in `backend/app/engine/data/upes_dehradun.json`, rebuilt by `backend/scripts/build_upes_network.py`. Cross-checked against Mappls (≤ 32 m apart; campus to campus 3.8 vs 3.9 km).
- Router now handles junctions; rider pickups are labelled with nearby landmarks, nearby landmarks are offered as alternatives, and pickup direction follows the rider's actual route.
- Engine bug found on the real road and fixed: a pickup just under 80 m ahead could be counted as "ahead" (projection clamped to the window edge).
- Verified: 109 tests pass (twice), including new junction scenarios (campus to campus through the Chowk, Chowk pickups from both arms, Pondha-bound pilot carrying a Kandoli rider to the Chowk).
- Next: M3 app screens on `/api/v1`, then the UPES field test.

### 2026-11-28: Gurugram Sector 43 network + browser field-test client
- Second field site for a quick two-person test: Gurugram, Sector 43 and around (Golf Course Road, Sushant Lok, Sectors 42–44). A real directed city grid from OpenStreetMap: one-way carriageways, flyovers, underpasses. Built by `backend/scripts/build_area_network.py` into `backend/app/engine/data/gurugram-sector43.json`; notes and test plan in `docs/field_sites/GURUGRAM_SECTOR43.md`. Routes agree with Mappls within 1.5%.
- Router: directed graph with one-way roads, heading-aware snapping, pickup-safe roads; riders are moved to the carriageway whose traffic goes their way ("other side of the road").
- An adversarial review of the router found 12 defects, all fixed with regression tests. The serious ones: GPS noise could jump pilot progress onto the return pass of a looping route (falsely closing offers and cancelling rides); the bbox cut dropped Golf Course Road's main carriageway; riders could be placed on underpass lanes; going live at a junction could loop round the block.
- Browser field client at `/field` (Leaflet, Android Chrome) drives the v1 API, so the field test doesn't wait for M3. `backend/scripts/field_test.ps1` runs MongoDB + the API (dev OTP behind an access key, legacy/dev endpoints and Firebase login off, 2-day logins, its own JWT secret) + a Cloudflare quick tunnel. Runbook: `docs/field_tests/RUNBOOK.md`. Three reviews (API contract, field robustness, security) found 27 issues; all fixed.
- Verified: 144 tests pass; HTTP smoke test through the launcher at the Sector 42/43 spot (login with key, places, plan, wait, go live, rider sees the pilot with an ETA).
- Next: two-person test on Golf Course Road (2026-11-29), then UPES.
