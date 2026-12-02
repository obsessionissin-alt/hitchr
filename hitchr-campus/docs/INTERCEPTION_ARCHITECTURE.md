# Hitchr: Live Corridor Interception Architecture (v1)

**Status:** APPROVED 2026-11-26 (all of section 0). M0 done. M1 (interception engine) done 2026-11-27, see section 13A.
**First field site:** UPES Dehradun (Pondha → Kandoli → Bidholi). **Launch region after that:** Delhi, Gurugram, Faridabad.
**Auth:** Firebase Phone Auth (app) → server verifies the Firebase ID token → our JWT. Dev OTP for local/tests only.
**Priority (founder):** prove the intelligent interception model works before pilot acquisition and legal strategy.
**Date:** 2026-11-26
**Supersedes (for the core experience):** `sundayMVP.md`, the RoutePost/JoinRequest flow in `curr_context.md` section 9–10, booking-centric parts of `HITCHR_COMPLETE_PLATFORM_SPEC.md` (now in `docs-archive/`)
**Keeps:** `curr_context.md` north star and non-negotiables (dual role, community vibe). The old "pay after ride, pilot can reduce/waive" rule was dropped on 2026-12-03: no payments between riders and pilots during the build phase; a monthly rider pass paid through Hitchr is being designed.

> Product principle: *Find people already heading your way. Meet along their route. Move together.*
> The milestone that proves Hitchr is Hitchr: two-device live interception, then three pilots with one pass and one cancel, without the rider ever restarting.

---

## 0. Decisions that need your approval

These materially shape the proposition or the risk profile. Everything else in this doc is an engineering call I'll make unless you object.

| # | Decision | Recommendation | Why |
|---|---|---|---|
| D1 | **How riders get matched** | **"Thumb out" model.** A rider marked *Ready for pickup* is offered to compatible approaching pilots automatically: at most 2 pilots at a time, best first, rolling. The rider can also manually ping a specific pilot from the list. | This is how hitchhiking works: you stand on the road and passing drivers see you. Manual request-per-pilot recreates booking and puts the rider back to searching. |
| D2 | **Rider confirmation** | When a pilot accepts, the ride is **auto-confirmed** if the pilot meets the rider's trust settings (default: Verified Pilot). The rider can cancel without penalty for 30 s. | Saves a round trip while the pilot is pulling over. The rider stays in control. |
| D3 | **Pilot detours** | **v1 matches only on-route pickup points.** A pilot is never asked to leave their route. Pickup effort = stop and wait at most 60 s. | Keeps matches worthwhile for pilots, removes detour routing from the hot path, and is the simplest reliable version. Detours become a P1 opt-in ("I'll go up to 300 m off route"). |
| D4 | **Pilot safety** | Audio announcement only while moving. **Accept is a tap that is enabled only when the vehicle is stopped** (speed < 8 km/h for 3 s). **No voice-accept in MVP**, and never auto-accept. | Indian law penalises handheld phone use while driving (MV Act s.184, 2019 amendment). Hands-free voice accept is a legal grey area and goes to P1 after legal review. |
| D5 | **Going Live requires a destination** | Yes, with a one-tap pick from recent or saved places ("Home", "Campus"). | Destination compatibility is impossible without it. Without one, we'd be showing direction only, which is weak and leads to bad matches. |
| D6 | **Maps** | **Mappls** for map display and India place search (as you asked). **Self-hosted OSRM on an OpenStreetMap extract** for routing, ETA and corridor computation. | Matching needs thousands of route computations per hour. Paying per call to a vendor for those is costly and rate-limited, and OSM data (ODbL) is ours to derive corridors from. The Mappls SDK and terms need verifying (section 14). |
| D7 | **Stack** | **Keep FastAPI + MongoDB + Flutter.** Split `server.py` into modules. Archive the old React Native/Node/Postgres stack (`backend/`, `hitch-app/`) and the Expo `hitchr-campus/frontend/`. | The vertical slice was validated on Feb 12. At campus scale (fewer than 500 live users), geometry runs in-process with shapely, so no PostGIS or Redis is needed yet. A rewrite buys nothing now. |
| D8 | **Auth before any field test** | Phone OTP → JWT. The server derives identity from the token, never from the request body. | Today any request can claim any `user_id`, so a road test with strangers is unsafe. |
| D9 | **Old ride-posting flow** | RoutePost/JoinRequest is **demoted to "Planned trips"**: frozen and kept, not deleted, and taken off the core path. | It's booking-centric. It's useful later for long trips and campus events. |
| D10 | **Hosting** | Staging backend on a public HTTPS host before milestone M5. | Phones on mobile data on a real road can't reach a laptop's LAN IP. |

Open product question (yours, not blocking v1): **gender-preference matching** (for example women pilots who only want women riders). It matters for safety in India, but it has fairness and verification implications. My recommendation is P1, gated on verified gender from ID.

---

## 1. Current state (verified by reading the code, 2026-11-26)

Active codebase: `hitchr-campus/` (FastAPI `backend/server.py` + Flutter `flutter_app/`).

**Works:** the 2-user RoutePost slice (post → request → accept → start → complete → contribute), validated on physical Android on 2026-02-12. Mapbox mini-maps with fallback. Backend URL setting. FCM legacy push stub. WebSocket `NotificationHub`.

**Live interception v0 (`/api/live/*`)** exists, but it's a prototype:

| Issue | Where | Impact |
|---|---|---|
| A late location update after Stop **re-activates the pilot** (auto-recover upsert sets `is_live: true`) | `server.py:1060-1083` | **Privacy bug.** A pilot who went offline becomes visible again. |
| Radar has no freshness filter; the TTL deletes sessions after 60 s | `server.py:1005`, `1115` | Stale pilots are shown for up to 60 s. |
| `/live/start` places the pilot at `[0,0]` until the first fix | `server.py:1031` | Junk geometry. |
| Straight-line radius (default 5 km) plus an optional ±45° heading filter | `server.py:1115-1153` | Pilots who have already passed, or who are heading elsewhere, rank as nearby. |
| No destination, ETA, route or trust info in the radar | same | The rider can't judge the opportunity. |
| Intercept expiry is an `asyncio.sleep` task | `server.py:1193` | Lost on restart, and the TTL then deletes the doc silently. The rider is stuck in pending. |
| Accept doesn't create a ride; no lifecycle after accept | `server.py:1206-1239` | The flow dead-ends. |
| No auth on REST or WebSocket (`?user_id=`) | throughout | Impersonation. |
| Heading/speed kept in a per-process dict | `server.py:222` | Breaks with more than 1 worker or after a restart. |
| Pilot location timer only runs while the app is in the foreground | `app_provider.dart:286-364` | A pilot with the phone in their pocket disappears. |

Unbuilt: corridor intelligence (`corridor_layer.dart` is a hardcoded 5-point line), pickup points, destination search on the backend, rolling matching, the post-accept lifecycle, audio, verification.

---

## 2. Reconciling the historical specs

| Concept (source) | Verdict | Notes |
|---|---|---|
| Dual role, everyone is both rider and pilot (all docs) | **Keep, core** | Roles are availability states, not account types. |
| Pay after ride, suggested ₹5/km of shared distance, reduce/waive (`curr_context`) | **Dropped 2026-12-03** | No payments between riders and pilots during the build phase; a monthly rider pass paid through Hitchr is being designed. Shared distance (pickup→drop-off along the pilot's route) is still recorded. |
| Directional matching A→B→C (platform spec 2.2) | **Keep, upgraded** | It becomes corridor + on-route pickup points + progress toward the rider's destination. |
| Multi-leg (platform spec 2.3) | **Keep as rolling** | After drop-off the rider is offered "Continue: Ready for pickup from here" with the same destination. No automation needed. |
| RoutePost / JoinRequest, "Live Now" posts (`curr_context` 9–10) | **Demote → Planned trips** | Not the core. Frozen code. |
| Fixed commission, subscription "Assurance" tiers (platform spec 3–4) | **Defer (P3)** | Unvalidated. Don't build until interception works and retention is proven. |
| Tokens, badges, leaderboards (rewards doc) | **P2** | Points only for completed rides and verified behaviour, never for time online. |
| Social feed, memories, communities (feed and communities specs) | **P2** | Communities stay as a trust signal (membership shown on profiles) in P1. |
| Socket.io/Postgres/Redis stack (`docs-archive/OLD_STACK_CONTEXT.md`, old `backend/`) | **Archive** (code removed; in git history) | See D7. |
| 15 s intercept expiry, 500 m radar (`sundayMVP.md`) | **Replace** | Expiry is geometric (the pilot passed) plus an accept window. The radius is driven by ETA, not distance. |

---

## 3. System architecture

```
 ┌──────────────── Flutter app (Android first) ────────────────┐
 │ Map (Mappls SDK, behind lib/map abstraction)                 │
 │ Pilot Live: foreground service → location fixes every 3-5 s │
 │ Rider Ready: plan → pickup point → opportunities             │
 │ TTS audio (flutter_tts), speed-gated accept                  │
 │ State sync: WebSocket push + GET /me/state on resume         │
 └───────────────┬──────────────────────────────────────────────┘
                 │ HTTPS + WSS (JWT)
 ┌───────────────▼──────────── FastAPI (single process, v1) ────┐
 │ auth/      phone OTP, JWT, WS auth                           │
 │ geo/       place search proxy (Mappls), OSRM client          │
 │ corridor/  road segments, pickup points, corridor ranking    │
 │ live/      pilot sessions, rider waits, heartbeats           │
 │ matching/  rolling matcher loop (every 2 s, dirty set)       │
 │ lifecycle/ intercepts + rides state machines (event log)     │
 │ trust/     profiles, verification flags, ratings, reports    │
 │ clock.py   injectable clock (tests run on virtual time)      │
 └──────┬───────────────────────────┬───────────────────────────┘
        │                           │
   MongoDB (state, events,      OSRM (car + foot profiles)
   TTL location fixes,          on OSM extract for the launch region
   corridor stats)              (city or state extract, not all-India)
```

Design rules:
1. **The server is the single source of truth for every state.** Clients render state; they never infer it. Every transition is a conditional update (`find_one_and_update` with a status precondition and version), so double-taps and races are rejected, never doubled.
2. **Every state has a timeout and an exit.** No state can be entered without a scheduled deadline, enforced by the matcher loop scanning deadlines from the DB (not `asyncio.sleep`), so it survives restarts.
3. **Live ≠ historical.** "Live" = session `ACTIVE` and last heartbeat under 20 s ago. Historical traces only feed aggregate corridor stats and are never rendered as pilots.
4. **Hot path does no network calls.** Matching uses the pilot route polylines and cumulative durations precomputed at go-live and reroute. OSRM is called only on go-live, reroute, rider planning, and the drop-off refinement for the top 3 candidates.
5. **Append-only event log** (`events` collection) for every transition. It feeds debugging, the simulator assertions, reliability scores and later corridor analytics.

---

## 4. Core entities (MongoDB collections)

| Collection | Key fields | Notes |
|---|---|---|
| `users` | id, phone (verified), name, photo, college/workplace, communities[], verifications{phone, id, campus}, rating, ride counts, reliability, badges[], settings{audio, auto_confirm_trust} | Replaces name+college identity. |
| `vehicles` | owner_id, type (bike/car), plate, seats, verified, dl_verified | Pilot needs ≥1 vehicle. |
| `pilot_sessions` | user_id, vehicle_id, destination, seats_free, route{polyline, cum_dist[], cum_dur[]}, progress_m, last_fix{lat,lng,acc,speed,heading,ts}, state, wait_window_s, expires_at | One active per user. |
| `rider_waits` | user_id, destination, pickup_point_id, served_direction, last_fix, state, expires_at, trust_prefs, offer_slots | One active per user. |
| `intercepts` | wait_id, pilot_session_id, initiator(system/rider/pilot), state, pickup_point, eta_s, walk_s, score, deadline_at, reason | Match candidates that were surfaced. |
| `rides` | intercept_id, pilot_id, rider_id, pickup, dropoff_planned, meet_pin, state, shared_distance_km, ended_by, timestamps, ratings (no contribution since 2026-12-03) | Created only on confirmed acceptance. |
| `pickup_points` | id, name, geo, road_segment_ids[], serves_bearing, source (curated/osm_bus_stop/auto), safety_flags | Where riders stand. |
| `road_segments` | id, geometry (~250 m directional), road_class, osm_way_ids, bearing | Built offline from the OSM extract. |
| `segment_stats` | segment_id, dow, hour_bucket, pilot_passes, intercepts_ok | Aggregates only; published only when count ≥ 5. |
| `location_fixes` | user_id, session_id, geo, ts | **TTL 7 days**, used for disputes and safety only. |
| `events`, `reports`, `blocks`, `ratings` | | Blocks are enforced in candidate generation. |

---

## 5. Corridor and pickup point engine

The five layers you described, made concrete:

| Layer | Implementation in v1 | Later |
|---|---|---|
| 1. Physical road geometry | OSM extract → OSRM graph + `road_segments` (~250 m, per direction, tagged motorway…residential, plus campus service roads) | Mappls road attributes if licensing allows. |
| 2. Corridor as a connected path | The OSRM route between points, expressed as an ordered list of `road_segments` | Named corridors ("Ring Road eastbound") by clustering segment chains. |
| 3. Busy corridor | Cold start: a prior from road class. From day 1, every live pilot heartbeat increments `segment_stats` (aggregate only). | Time-of-day flow model. |
| 4. Recommended corridor for a rider | **Rider planning** (below) | Learns from interception success per pickup point. |
| 5. Live opportunity | **Rolling matcher** (section 6) | |

**Pickup points (P0):** a hybrid source set.
- **Curated** campus points (around 20–50 per campus: gates, hostel exits, metro exits), entered by us via an admin seed file. These are trusted names riders recognise.
- **OSM bus stops** (`highway=bus_stop`) on primary/secondary/tertiary roads, which are legally and socially accepted places to stop.
- **Auto points** at intersections of a major road with smaller roads, only where nothing else exists within 400 m.

Each point records **which travel direction it serves**. On divided roads (common in India) a point on the left carriageway only serves traffic going that way. This is the most common cause of "the pilot drove past on the other side".

**Rider planning** (`POST /rider/plans`):
1. Candidate points within a 600 m walk of the rider (OSRM foot profile).
2. For each point and served direction: OSRM car route point → destination. Progress = how far a ride along each nearby pilot route would get you.
3. Score = expected supply (live pilots whose routes pass the point in the next 10 min heading compatibly, plus the historical prior) × destination fit − walk-time penalty.
4. Return the top 3: *"Best: Gate 2, Ring Road towards city. 4 min walk. 3 pilots approaching, next about 2 min."* **Counts and ETAs are shown only when backed by live sessions.** Otherwise say "Usually busy at this hour" (from stats) or say nothing.

---

## 6. Rolling matching engine

Runs every 2 s over a *dirty set* (riders whose state changed, or near whom a pilot moved).

**Candidate generation** for rider wait W at point P (serving bearing β), destination D, walk time T_w:
- Pilot sessions in state `ACTIVE`, heartbeat under 20 s old, `seats_free > 0`, not blocked either way, satisfying both sides' trust prefs.
- The pilot's route passes within 30 m of P in direction β (point projected onto the route polyline gives s_P).
- **P is ahead of the pilot:** s_P − progress_m > 80 m. Anything else has *passed* and is excluded.
- Horizon: ETA_p ≤ 10 min.

**Per-candidate features** (pure geometry, no network):
- `ETA_p` = (cum_dur(s_P) − cum_dur(progress)) × observed-speed ratio (EWMA, clamped to 0.5–2.0).
- `slack` = ETA_p + pilot_wait_window − T_w. Negative means the rider can't make it.
- `progress` = fraction of the rider's straight-line distance to D removed by the best drop-off on the pilot's route after P. Exact drop-off via OSRM for the top 3 only.
- Trust features: verified flags, reliability (accept→meet completion rate), rating, shared community.

**Eligibility:** slack ≥ −10 s **and** (progress ≥ 0.3 **or** remaining distance after drop-off < 2 km).

**Score** (weights are tunable config; every evaluation is logged so we can learn weights later):
```
score = 0.40·P_reach(slack) + 0.30·progress + 0.15·trust + 0.10·reliability − 0.05·(ETA_p / horizon)
P_reach = logistic(slack / 30 s)
```

**Rolling window and concurrency:**
- Rider list: top 3 eligible pilots, re-ranked every tick. Entries leave **with a visible reason**: passed, went offline, seats full, changed route.
- **Offer slots:** at most **2** outstanding pilot offers per rider. When an offer ends (passed, declined, timed out, invalidated), the next-best pilot is offered **immediately**. The rider never restarts.
- Per pilot: at most **1** pending prompt at a time, and at most 1 audio announcement per 90 s. The same rider is never re-announced to the same pilot within one session (dedupe key `(pilot_session_id, wait_id)`).
- **Offer timing:** offered when ETA_p ∈ [45 s, 4 min]. Deadline = the earlier of the pilot passing P, or 90 s. 15 s (the old value) is too short for a pilot who must pull over.
- **First accept wins.** The other outstanding offer for that rider becomes `SUPERSEDED`, and that pilot hears nothing more about it.

**Pilot-side discovery:** pilots see riders waiting ahead *on their route* as pickup-point markers ("1 rider at Gate 2, 650 m, going towards CP"). They never see raw rider GPS before a match. A stopped pilot can tap "Offer pickup", which creates an intercept initiated by the pilot. The rider's auto-confirm settings apply.

---

## 7. State machines

### 7.1 Pilot session
```
OFF ──go_live(dest, seats, vehicle)──▶ ACTIVE ──heartbeat gap >20s──▶ STALE (hidden)
                                        ▲  │                              │ fix arrives
                                        │  │◀─────────────────────────────┘
                                        │  ├─gap >120s──▶ SUSPENDED (offers invalidated, notify pilot)
                                        │  ├─arrived <200m of dest / go_offline / 3h max──▶ ENDED
                                        │  └─seats_free = 0──▶ FULL (hidden from riders; resumes when a seat frees)
                                        └─reroute (off route >60m for 3 fixes): new polyline; invalidate offers whose P is no longer on route
```
**After `go_offline` or `ENDED`, location fixes are rejected (HTTP 409) and never revive the session.** This fixes the current bug.

### 7.2 Rider wait
```
PLANNING ──ready(point)──▶ READY ──intercept confirmed──▶ MATCHED ──ride completed──▶ CLOSED
   ▲                        │  ▲                              │
   │ change destination     │  └──ride cancelled before MET───┘ (back to READY, same point, offers resume)
   └────────────────────────┤
                            ├─rider cancels / 30 min expiry (extendable)──▶ CLOSED
                            └─rider moves >300m from point──▶ prompt "Still at Gate 2?" (re-plan or stay)
```

### 7.3 Intercept (one per rider–pilot pair per wait)
```
OFFERED ──pilot accepts (stopped)──▶ ACCEPTED ──auto/rider confirm──▶ CONFIRMED → creates Ride
   │                                     └─rider cancels within 30 s──▶ WITHDRAWN (no penalty)
   ├─pilot declines──▶ DECLINED
   ├─deadline──▶ TIMED_OUT
   ├─pilot passes P──▶ PASSED
   ├─other pilot confirmed──▶ SUPERSEDED
   └─pilot offline / reroute / seats 0 / rider not READY──▶ INVALIDATED
```
Every terminal state promotes the next candidate into the freed offer slot within the next tick (≤ 2 s).

### 7.4 Ride
```
CONFIRMED ──both moving──▶ APPROACHING ──either within 40 m of P──▶ AT_POINT ──PIN verified──▶ MET
   ──pilot "Start"──▶ IN_RIDE ──pilot or rider "End"──▶ ENDED  (final)
```
- **No payments (2026-12-03):** no payments between riders and pilots during the build phase; a monthly rider pass paid through Hitchr is being designed. `ENDED` is final: there is no settle step and nothing the rider must do before the pilot drives on. `shared_distance_km`, `ended_by` and the state timestamps are kept for analysis and for the future pass. Ratings are optional at any time after the end and never block anything. `SETTLED` exists only on rides recorded before this change.
- **Meet PIN:** a 4-digit code shown to the rider, entered by the pilot at pickup. It proves the right person boarded and starts the safety tracking.
- `MET` and `IN_RIDE` are separate so that "met but not leaving" is visible to safety.

### 7.5 Failure and recovery (deterministic)

| Failure | Detection | Recovery | Reliability impact |
|---|---|---|---|
| Pilot passes without responding | progress > s_P + 80 m | Intercept `PASSED` → next pilot offered; rider sees "Pilot passed, next in ~2 min" | none |
| Pilot accepts, then misses the point | `APPROACHING`, pilot more than 150 m beyond P | Pilot prompt: "Missed pickup? Turn back / Cancel". Auto-cancel after 90 s → rider back to `READY`. | minor, pilot |
| Pilot cancels after accept | explicit | Rider → `READY` instantly, offers resume, reason shown | pilot (after 30 s grace) |
| Rider doesn't reach the point | pilot `AT_POINT` + wait window elapsed, rider beyond 100 m | Pilot may leave with no penalty; ride `NO_SHOW_RIDER` | rider |
| GPS inaccurate | fix accuracy > 50 m | Fix ignored for matching and passing checks; "GPS weak" banner; **no no-show judgement on weak GPS** | none |
| Network drop (either side) | heartbeat gap | Server keeps state. On reconnect the client calls `GET /me/state`. Pilot gap over 20 s → hidden; during an accepted ride the rider sees "Pilot connection lost, last seen 1 min ago" with **Wait / Cancel (free)**. | none |
| Pilot changes direction | reroute; P not on new route | Affected intercepts `INVALIDATED` (reason "changed route"); an accepted ride asks the pilot to confirm or cancel | none if before accept |
| Rider changes destination | explicit | Outstanding offers `WITHDRAWN`, re-plan; not allowed after `MET` | none |
| Better pilot appears | — | Before confirm: shown in the list, offer slots handle it. **After confirm: no switching** (protects pilots). | — |
| Safety concern | SOS / report at any state | SOS: alert trusted contacts + share live link + helpline; the ride is flagged for review; **blocks prevent future matching** | review |
| Server restart | — | All deadlines live in the DB; the matcher re-scans on boot | — |

---

## 8. Pilot safety and audio

- **Android foreground service** while Live, with a persistent notification ("Hitchr Live: visible to riders on your route. Tap to go offline."). This *is* the transparency indicator, and it keeps location flowing with the screen off. It needs `FOREGROUND_SERVICE_LOCATION` (Android 14+) and a Play Console declaration. Started from the foreground, it works with "while in use" location permission. No "background location" permission is needed in v1.
- **Audio** via TTS (works over Bluetooth helmet sets): *"Rider waiting 600 metres ahead at Gate 2, going towards Connaught Place."* Only for eligible offers, at most 1 per 90 s, never repeated for the same rider. Settings: audio on/off, voice language (English/Hindi), and quiet mode (counts only).
- **Accept gating:** big Accept/Ignore buttons. While moving, Accept reads "Pull over to accept". It's enabled at speed < 8 km/h for 3 s. Ignore and doing nothing are always safe: nothing happens.
- **Wait window:** after accepting while stopped, the pilot can choose "I'll wait 60 s". This feeds `slack` for that rider.
- Never auto-accept. A pilot driving past a rider is never interpreted as acceptance.

---

## 9. Privacy and consent

| Data | Who sees it, when |
|---|---|
| Pilot location | Only while the pilot is Live. **Riders see only pilots whose route passes their pickup point in the next 10 min.** You can't browse or track pilots around town, and you can't see any pilot unless you're `READY`. Shown snapped to the road. Removed from view the moment the pilot passes, goes offline or is stale. |
| Pilot profile card | First name, photo, verification badges, rating, rides, community, vehicle type. Plate number only after `CONFIRMED`. |
| Rider location | **Before a match: only the pickup point** (a public place), never raw GPS. After `CONFIRMED`: precise live location to that one pilot until `MET`. |
| During a ride | Live trip shared with both parties and any trusted contacts the rider/pilot chooses. |
| Raw traces | `location_fixes` TTL 7 days. Aggregates only in `segment_stats`, minimum count 5 before any use. |
| Not Live / not Ready | **No location is collected.** Enforced server-side (fixes rejected outside an active session) and by the client (the foreground service is stopped). |

---

## 10. Trust (P0 subset only)

- P0: phone OTP verified, profile photo required to go Live or be Ready, college/workplace, vehicle type + plate, **ratings after every ride (both directions)**, report, block.
- P1: ID verification (DigiLocker or Aadhaar-based via a KYC vendor, to verify), DL and RC verification for pilots, campus email verification. Badges: Verified Member, Verified Pilot, Reliable Pilot (≥ 10 rides, ≥ 90% accept→meet), Corridor Regular, Community Hero, Trusted Community Member. Badges are computed from the `events` log and never self-declared.
- Badges never substitute for verification. The UI shows verification status separately from badges.

---

## 11. API changes

New versioned namespace `/api/v1`. All endpoints require `Authorization: Bearer <JWT>`; identity always comes from the token.

**Auth / me**
- `POST /auth/otp/request {phone}` · `POST /auth/otp/verify {phone, code}` → `{token, user}`
- `GET /me` · `PATCH /me` (profile, settings) · `POST /me/vehicles`
- **`GET /me/state`** → `{pilot_session?, rider_wait?, intercepts[], ride?, server_time}`, the single resync call after resume or reconnect

**Geo**
- `GET /geo/search?q=&near=` (server-side proxy to Mappls autosuggest, cached) · `GET /geo/reverse?lat=&lng=`

**Pilot**
- `POST /pilot/sessions {destination, vehicle_id, seats, wait_window_s}` → session + route
- `POST /pilot/sessions/{id}/fixes {fixes:[{lat,lng,acc,speed,heading,ts}]}` (batched) → `{state, opportunities_delta}`, 409 if the session isn't active
- `PATCH /pilot/sessions/{id}` (seats, destination → reroute, wait window) · `POST /pilot/sessions/{id}/end`
- `GET /pilot/sessions/{id}/opportunities` (riders ahead, as pickup points, poll fallback)

**Rider**
- `POST /rider/plans {destination, location}` → top 3 `{pickup_point, walk_s, corridor_summary, live_supply?}`
- `POST /rider/waits {plan_id, pickup_point_id, trust_prefs}` → `READY`
- `POST /rider/waits/{id}/fixes` · `GET /rider/waits/{id}/opportunities` (ranked pilots with reasons) · `POST /rider/waits/{id}/cancel`

**Intercepts**
- `POST /intercepts {wait_id | pilot_session_id}` (manual ping by the rider, or "Offer pickup" by the pilot)
- `POST /intercepts/{id}/accept` (pilot; server re-checks the stopped-speed flag from recent fixes) · `/decline` · `/withdraw`

**Rides**
- `GET /rides/{id}` · `POST /rides/{id}/events {type: arrived|met{pin}|start|end|cancel|no_show|missed_pickup, reason?, expected_version}`
- `POST /rides/{id}/rating` (optional, after the end) · `POST /rides/{id}/contribution` is retired: it answers **410** `{code: "payments_retired"}`

**Safety**
- `POST /safety/sos {ride_id?}` · `POST /reports` · `POST /blocks` · `GET /rides/{id}/share-link`

**WebSocket** `wss://…/api/v1/ws?token=`, server → client events:
`state.changed`, `opportunities.updated`, `intercept.offered`, `intercept.updated`, `ride.updated`, `peer.location` (after confirm only), `announce` (text for TTS).
Every event carries a `version`. Clients drop stale versions and call `GET /me/state` on any gap.

**Deprecated:** `/api/live/*` (removed once Flutter is migrated); `/api/users` name+college matching. **Frozen:** `/api/routes`, `/api/join-requests` ("Planned trips"). **Dev-only behind a flag:** `/debug/*`, `/reset-database`, `/seed-campus`.

---

## 12. Test plan

### 12.1 Unit (pytest, no network)
- Geometry: project onto polyline, along-route distance, passed detection near loops and U-turns, divided-road direction matching.
- ETA from cum_dur + speed ratio; slack; eligibility; score ordering.
- **State machines as tables:** every (state × event) pair gives the expected next state or a rejection. 100% coverage of the transition tables.
- Concurrency: two pilots accept the same rider at once → exactly one `CONFIRMED`. Last seat claimed by two riders → one wins.

### 12.2 Simulation harness (the main safety net)
`tools/sim/`: scripted pilots drive real OSRM routes on the launch-region extract, with speed profiles, GPS noise and dropouts, against the real API, using the **injectable clock** (virtual time, so a 15-minute scenario runs in seconds). Each scenario asserts on the `events` log.

| # | Scenario | Must hold |
|---|---|---|
| S1 | 1 pilot, 1 rider, happy path | Offered at ETA ≤ 4 min → accept (stopped) → PIN → ride → end (final, no payment) → optional ratings → profiles updated |
| **S2** | **3 pilots (700 m / 1.2 km / 2 km): A passes without responding, B accepts then cancels, C completes** | **Rider never leaves READY except to MATCHED; each handover ≤ 2 s; rider sees a reason for each drop** |
| S3 | Pilot network drop 45 s mid-approach, then returns | Hidden at 20 s, ride shows "connection lost", resumes cleanly, no duplicate state |
| S4 | GPS jitter (accuracy 80 m) near the point | No false PASSED, no no-show |
| S5 | Pilot reroutes away from P | Intercept INVALIDATED("changed route"), next pilot offered |
| S6 | Rider changes destination while 2 offers are outstanding | Both WITHDRAWN, re-plan, no notifications to those pilots |
| S7 | Rider no-show | Pilot released after the wait window, rider penalty applied |
| S8 | 2 riders, 1 seat | One confirmed, the other keeps rolling |
| S9 | Blocked pair | Never matched in either direction |
| S10 | Privacy | Not-Live pilot never in any response; stop then late fix → 409; non-READY rider can't call opportunities; pre-match responses contain no rider GPS |
| S11 | Server restart mid-offer | Deadlines honoured after boot, no stuck pending |
| S12 | Audio spam | ≤ 1 announcement per pilot per 90 s, never the same rider twice |

### 12.3 Field tests (your acceptance milestone)
- **F1, two devices:** the exact script from your brief. Recorded metrics: time Ready → first opportunity, notification lead time (target ≥ 60 s before the point), predicted vs actual walk time, predicted vs actual pilot ETA (target median error ≤ 30 s), wrong-side-of-road incidents (target 0), crashes or stuck states (target 0).
- **F2, three pilots:** one deliberately passes, one accepts then cancels, one completes. Pass = the rider didn't touch "restart" and got a ride.
- **Device matrix:** a mid-range Android (Redmi/Realme class) plus one recent phone. Phone in pocket, screen off. Bluetooth helmet audio. 1 hour Live battery drain (target < 10%/h).
- Each field run produces an `events` export, attached to `CAMPUS_BETA_TRACKER.md`.

---

## 13. Build sequence

**Revised 2026-11-26** (supersedes the original table below): the interception engine comes first, because proving it is the stated priority. It needs only route polylines, which can come from the simulator before real road data is wired in, so it doesn't wait on map infrastructure.

| Milestone | Scope | Exit criteria |
|---|---|---|
| **M0 Foundations** ✅ | As below, plus Firebase Phone Auth verification (`/api/v1/auth/firebase`) | 60 tests green; legacy smoke test passes |
| **M1 Interception engine** (backend) ✅ | Routing-provider interface; route geometry (projection, along-route ETA, passed detection); v1 pilot sessions; rider waits; rolling matcher with offer slots; intercept + ride state machines with every failure path from 7.5; simulator on virtual time | Sims S1–S12 green on synthetic road geometry |
| **M2 Real roads, UPES** ✅ | Real UPES road network from OpenStreetMap (a T at Kandoli Chowk), network routing across junctions, named pickup places, route-based pickup direction; re-run the simulator on the real road | All sims green on the real road, plus junction scenarios (section 13B) |
| **M2b Real roads, NCR** (after the UPES field test) | OSRM (car + foot) on a Delhi + Gurugram + Faridabad extract; pickup points (curated + OSM bus stops); Mappls place search | Sims green on real Delhi/Gurugram/Faridabad routes; rider sees the top 3 pickup points for a real destination |
| **M3 App** | Flutter on `/api/v1`: Firebase login, Go Live (foreground service, TTS, speed-gated accept), Ready for pickup, opportunities, meet PIN and ride screens, Mappls map | Two physical Android phones complete S1 on a real road |
| **M4 Field** | Staging HTTPS deploy; F1 then F2 | Your acceptance test passes; metrics recorded |

Original sequence (kept for reference):

| Milestone | Scope | Exit criteria |
|---|---|---|
| **M0 Foundations** | Split `server.py` into modules; clock injection; `events` log; phone OTP + JWT (REST + WS); `GET /me/state`; dev-only flags on debug/reset; test infra (pytest + test Mongo); **fix the stop→revive privacy bug now** | Unit tests green; old RoutePost slice still passes smoke test |
| **M1 Geo** | OSRM (car + foot) on the launch-region extract (needs your city/campus); `road_segments` build script; pickup point seed (curated + OSM bus stops); `/geo/search` via Mappls; Mappls map in Flutter behind `lib/map` abstraction (Mapbox kept as fallback until parity) | Rider can search a destination and see the top 3 pickup points with walk times |
| **M2 Pilot Live v1** | Go Live with destination + route; foreground service; batched fixes; STALE/SUSPENDED/ENDED; reroute; TTS; speed-gated accept UI | Pilot visible within 5 s, hidden within 20 s of going quiet, never revived after Stop |
| **M3 Rider Ready + rolling matcher** | Plans, waits, matcher loop, offer slots, opportunities list with reasons, pilot-side riders-ahead | Sims S1, S2, S5, S6, S8–S12 green |
| **M4 Lifecycle** | Intercept → ride, PIN meet, start/end, failure paths, ~~contribution reuse~~ (payments removed 2026-12-03), two-way rating, report/block/SOS (basic) | All sims S1–S12 green |
| **M5 Field** | Staging HTTPS deploy; F1 then F2 on real roads | Your acceptance test passes; metrics recorded |

P1 starts after M5: ID/DL/RC verification, push via FCM HTTP v1 (the legacy API used today is shut down by Google, to verify), voice-accept legal review, detour opt-in, admin/moderation console, iOS.

---

## 13A. M1 as built (2026-11-27)

**First field site:** UPES Dehradun, the Pondha → UPES Kandoli → UPES Bidholi stretch. Students wait anywhere along it, so on this corridor the **pickup point is the rider's own position snapped to the road**, tagged with the direction they want to go. Curated points (gates, chowks) come in M2 when we have real road data. The corridor in `app/engine/corridors.py` is a **synthetic approximation** for simulation only.

**Code:** `backend/app/engine/` (pure: geometry, routing interface, pair evaluation) and `backend/app/interception/` (pilots, riders, intercepts, rides, matcher, API). The simulator is `backend/tests/sim.py`; scenarios S1–S12 are in `tests/test_scenarios*.py`.

**Decisions made while building (engineering calls, all within the approved design):**

| Topic | As built | Why |
|---|---|---|
| Rider confirmation (D2) | No separate "accepted, awaiting rider" state. Rider trust preferences filter pilots *before* an offer, so every pilot acceptance confirms the ride; the rider has a free 30 s cancel. | One fewer round trip while the pilot is pulling over. |
| Re-asking a pilot | Never re-asked if they declined, ignored until timeout, drove past, or already took this rider. Re-asked if their offer was withdrawn for reasons that weren't theirs (another pilot accepted then cancelled). | Without this, S2 fails: C's offer is superseded when B accepts, and C could never be asked again after B cancels. |
| Offer lifetime | Open until the pilot should have reached the rider: max(90 s, ETA + 60 s), capped at 5 min, or earlier if the pilot passes. | A 90 s timeout on a prompt made 4 min ahead would drop pilots who simply stop when they arrive, which is how hitchhiking works. |
| "Passed" | New offers need the pickup ≥ 80 m ahead (time to stop). An existing offer is "passed" only once the pilot is > 40 m beyond the pickup. | A pilot pulled over right at the rider, or rolled a few metres past, hasn't passed them. |
| Arrival at pickup | Auto-detected only when the pilot is within 40 m **and** below 8 km/h. | Found by the simulator: a pilot driving past at speed was being marked "arrived", which also hid missed-pickup detection. |
| Prompt rate | At most 1 open prompt per pilot and 1 system prompt per 90 s. A rider's explicit ping or a stopped pilot's own "offer pickup" skip the cooldown. | Driving safety (section 8). |
| Network loss | Pilot hidden after 20 s without a fix; session ended after 120 s; rides before the meeting are cancelled as `pilot_offline` with **no** penalty, and the rider goes back to waiting. | Don't punish dead zones. Don't strand riders. |
| Rerouting | 3 consecutive fixes > 60 m off route → reroute; offers whose pickup is no longer ahead are closed (`changed_route` or `passed`). | Real bypass geometry needs OSRM (M2). |
| Penalties | Pilot cancel after the 30 s grace, missed pickup, rider late cancel and rider no-show each increment a counter on the user's `stats`. Reliability = (met + 4) / (accepts + 5). | Feeds ranking now and badges later. |
| Contribution | ~~Suggested = ₹5 × shared km, paid / waived after the ride.~~ **Removed 2026-12-03:** no payments between riders and pilots during the build phase; a monthly rider pass paid through Hitchr is being designed. Shared km (from the pilot's fixes during the ride) is still recorded. | Riders must never stop a pilot to pay (founder decision). |

**Not in M1** (by design): real road network and curated pickup points (M2), app screens (M3), detour opt-in, voice accept, ID / vehicle verification, push via FCM HTTP v1, SOS escalation beyond recording.

## 13B. M2 as built: the real UPES road (2026-11-28)

**The road is a T, not a line.** Everything is on Nanda Ki Chauki – Bhauwala Road (OSM `tertiary`):

```
Pondha ──(2.09 km)── Kandoli Chowk ──(3.37 km)── UPES Bidholi
                          │
                     (0.43 km) UPES Kandoli campus ──(0.8 km more)── towards Premnagar
```

Campus to campus is 3.80 km on OSM. Mappls measures 3.90 km and about 7.5 min, which includes the drive into the campus.

| Topic | As built | Why |
|---|---|---|
| Road data | `backend/app/engine/data/upes_dehradun.json`, built by `backend/scripts/build_upes_network.py` from OpenStreetMap (ODbL, attribution in the file). The arms are the shortest main-road paths out of Kandoli Chowk. | OSM can be committed to a public repo; Mappls geometry can't. The two cross-check to within 32 m. |
| Routing | `CorridorRouter` now routes across junctions (Dijkstra over the arms' end nodes); same-arm trips still slice directly. Speed is 30 km/h, from Mappls drive times. | The campus-to-campus trip turns at the Chowk; a single-road router can't route it. |
| Named places | 9 points (Pondha, Kandoli Chowk, bus stand, both campuses, DPS, Avalon, Royal Stay, Sai temple), projected onto the road. The where-you-are pickup is labelled "Near X" within 80 m, and known places within 400 m are offered as alternative pickups. | Pilots and riders talk in landmarks. |
| Pickup direction | Taken from the rider's network route to their destination (falls back to the old "which way gets closer" test off-network). | At the Chowk, Bidholi, Pondha and Kandoli are three different directions. |
| Junction pickups | A rider at Kandoli Chowk heading to Bidholi is served by pilots from both the Pondha and the Kandoli arms; a Pondha-bound pilot is offered to a Kandoli-bound rider (drops them at the Chowk, about 0.4 km short). | Matches how students actually use the Chowk. |
| Bug fixed | `locate_pickup` windowed its projection at pilot + 80 m, so a pickup 50 m ahead was clamped to the window edge and counted as "ahead" (within 30 m). It now projects from the pilot and applies the 80 m margin to the true position. `pickup_still_reachable` had the same edge effect. | Hidden by the synthetic road's curvature; the real road exposed it. |

**Simulator:** pilots can drive any route (`road=`), and riders can stand at any place (`at=`). New scenarios are in `tests/test_scenarios_network.py`. 109 tests pass.

**Not in M2:** OSRM and the NCR extract (M2b), off-network destinations beyond "closest point on the route", walking paths (walk time is still straight line × 1.3).

### 13B.1 Gurugram Sector 43 (2026-11-28): first city grid

A small area (about 3.8 × 4.5 km) for a quick two-person test. An adversarial review of the router (12 confirmed defects) was fixed before the first field test; the regression tests are in `tests/test_gurugram_network.py`. Field-site notes are in `docs/field_sites/GURUGRAM_SECTOR43.md`.

| Topic | As built | Why |
|---|---|---|
| Network | `scripts/build_area_network.py` turns OSM drivable ways (no service/private roads) into road segments split at junctions. It fetches 1.5 km beyond the box, keeps roads within 800 m of it, then keeps only the largest strongly connected part. Result: 5,879 segments covering 458 km. | City grids need a real graph. Cutting at the box edge dropped Golf Course Road's main carriageway, which turns round just north of the box. |
| One-way roads | `Road.oneway`; Dijkstra runs on the directed graph. If the destination is behind you on a one-way road, the route goes round the block. A position within 2 m of a junction may use that junction whatever the road's direction. | Golf Course Road, Sector Road and the other main roads are divided one-way carriageways. Landmark routes agree with Mappls within 1.5%. |
| Ties | With no heading (going live), every road within 8 m of the nearest is tried and the fastest route kept; a destination on a junction tries every road meeting there. Shortest-path trees are shared within one request. | At a junction the nearest road is a coin toss, and a one-way slip road would send the route round the block. |
| Pickup safety | `Road.pickup_ok` is false on flyovers, underpasses, slip roads and motorways, recognised by OSM tags and by name, and spread along their unmarked approach ramps up to the first junction. Rider snapping skips them; destinations prefer a surface road within 30 m. | Nobody can stand on a flyover, and OSM tags only the deck or the covered part. |
| Carriageway choice | Candidates within 60 m are bucketed by street and travel direction (nearest of each, up to 8), then the rider's pickup is the one with the lowest walk + drive time to their destination, with quiet lanes penalised. "Other side of the road" only when the chosen road is the opposite one-way carriageway. A destination off the network is routed to the network's nearest junction. | On a divided road only one side carries traffic towards their destination; consecutive pieces of the same carriageway must not crowd out the other side. |
| Pilot heading and progress | The reroute snap uses the travel heading from the last two fixes, and on a two-way road turning round costs 45 s. Progress is bounded forwards by how far the pilot could have driven since the last good fix (at least 150 m), and a new route's progress starts within its first 50 m. | GPS can sit nearer the opposite carriageway, and directed routes loop back within metres of themselves: noise must not jump progress onto the return pass (that falsely closed offers and cancelled rides). |
| Performance | Spatial grid index for snapping, cached adjacency; a route takes 10–140 ms, a rider plan 30–150 ms. | Plans try several candidates per request. |
| One router | `default_corridor_router()` serves UPES and Gurugram together; node ids are namespaced per network. | One server for both field sites. |

## 14. Risks and things to verify before M1

1. **Mappls Flutter SDK:** maturity on current Flutter/Android, auth/key model, free-tier quotas, whether its terms allow drawing OSRM/OSM-derived routes over its tiles and caching autosuggest results. If blocked, fall back to MapLibre + OSM tiles (the map abstraction already exists in `lib/map/`).
2. **OSRM resource needs:** a city or state extract fits in a few GB of RAM; all-India needs much more. Plan for region extracts.
3. **Launch geography:** decided: Delhi, Gurugram, Faridabad. Still needed: the specific first corridor(s) for field tests (for example a campus ↔ metro stretch).
4. **OTP provider:** decided: Firebase Phone Auth. To check: Firebase phone-auth SMS pricing for India on the current plan; register the app's SHA-1/SHA-256 in Firebase for Android verification; use Firebase test phone numbers during development.
5. **Pilot density cold start:** matching quality is meaningless with 1 pilot. The field tests use recruited pilots; real launch needs a pilot recruitment plan for 1–2 corridors (for example a campus ↔ metro corridor at peak hours) rather than city-wide.
6. **Legal:** ride-sharing by private vehicles, with a future monthly rider pass paid to Hitchr (no rider-to-pilot payments), against the aggregator rules (MV Act 2019 and state aggregator guidelines); and voice interaction while driving. Needs advice before public launch, not before field tests.
