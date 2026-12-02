# Residential lanes and short pilot detours

Status: built 2026-12-03 (requirement R2, founder-approved). Code: `backend/app/engine/detours.py`,
`backend/app/engine/matching.py`, `backend/app/interception/{riders,matcher,intercepts,pilots}.py`.
Tests: `backend/tests/test_lanes_detours.py`.

## Why

In Delhi NCR, the first and last few hundred metres of most trips are inside residential lanes:
the flat, the PG, the hostel. The first version of the matcher only matched a rider whose pickup lay
on the pilot's route. To make that work, it pushed riders out of lanes towards busy roads (a 90 s
"quiet road" penalty). That is the wrong trade: the rider walks 3 to 7 minutes so the pilot saves 1
or 2. Now the rider waits where they are, and a pilot driving past on the main road makes a short
detour into the lane.

## Pickup choice (`riders.best_pickup`, `riders.plan_pickups`)

- **Default pickup: where the rider is, on the kind of road they are on.** A rider inside a lane
  (nearest road is a lane, and no busier road within `AT_MAIN_ROAD_M` = 25 m) waits in that lane, or
  in a lane meeting it if that heads better towards the destination. A rider at a busier road keeps
  the existing carriageway logic: on a divided road, the pickup moves to the carriageway going their
  way ("other side of the road").
- **A lane** is a road whose OSM class is residential / living_street / service (road tiles), or,
  on the curated networks, one slower than 18 km/h (`detours.is_lane_road`).
- The `QUIET_ROAD_PENALTY_S` push is gone.
- **Extra option for a rider in a lane:** the nearest busier road within `BUSIER_ROAD_RADIUS_M` =
  300 m, as `kind: "busier_road"` with an honest note: *"More pilots pass here, 3 min walk"*. Known
  places nearby follow, as before.
- Every option carries `in_lane` (true means pilots come into the lane for you).

## Detour candidates (`engine/matching.py`, `engine/detours.py`)

A pilot is now a candidate for a waiting rider in one of two ways:

| kind | when | ETA to the pickup |
|---|---|---|
| `on_route` | the pickup lies on the pilot's route, ahead, in the rider's direction (unchanged) | along the route |
| `pickup_detour` | the pickup is off the route, and `extra_s <= MAX_PICKUP_DETOUR_S` (180 s) | along the detour's head |

```
head   = drive(pilot now -> pickup)                 (heading = the pilot's direction of travel)
tail   = drive(pickup -> pilot's destination)        (heading = arrival direction: a U-turn in a
                                                      dead-end lane costs U_TURN_PENALTY_S)
extra_s = head + tail - (rest of the pilot's current route)
```

All the usual rules still hold for detours: `OFFER_MIN_ETA_S` / `OFFER_MAX_ETA_S` (45 to 240 s, now
measured to the pickup via the detour), `SLACK_MIN_S`, `HORIZON_S`, fresh fix, free seat, blocks.
There are three differences. The pickup's direction tag is not checked, because a pilot may enter a
lane from either end. Because of that, a detour candidate must take the rider at least
`MIN_PROGRESS` (30%) of the way, with no short-trip exemption. And the pilot must accept *before
the turn* off their route (`Detour.turn_s`, the head's last point on the route), so a detour is
offered only while the turn is still at least `OFFER_MIN_ETA_S` (45 s) away
(`Candidate.decide_eta_s` / `in_offer_window`; a rider's ping checks the same). Closer than that
the pilot still shows on the rider's list, but isn't prompted.

**Drop-off detour.** When the drop-off nearest the rider's destination on the pilot's route (or on
the detour's tail) leaves more than `DROPOFF_MIN_WALK_M` (100 m) to walk, the pilot can be routed
into the destination lane instead: pickup -> rider's destination -> pilot's destination. This is
allowed only if the destination really is in a lane (the drive in ends on slow road), the drop-off
is at least 50 m closer, and the extra time is at most `MAX_DROPOFF_DETOUR_S` (180 s). It applies to
both kinds of candidate. A drop-off detour is planned only for candidates who could be prompted
now, because it costs two more router calls.

**Score.** Same as before, minus `WEIGHTS["detour"]` (0.15) x `tanh(total_extra_s / 90)`. The
penalty is smooth: 30 s costs about 0.05 and 180 s about 0.14. So between equal candidates the
smaller total detour wins, but a pilot one minute closer to the rider can still win.

## Keeping the 2 s tick fast

The matcher never routes on-route pairs. For off-route pairs:

1. **Prefilter, no routing.** The pickup must lie within `PREFILTER_M` (800 m, straight line) of the
   pilot's route ahead. The pilot must be within `PLAN_AHEAD_ETA_S` (300 s) of that point. The
   route onwards must take the rider at least 30% of the way (so pilots heading the other way are
   never routed). Failures that can't change on this route (too far off, wrong direction) are
   cached.
2. **Cap.** At most `ROUTES_PER_TICK` = 10 router calls per tick (each detour needs 2), and
   `ROUTES_PER_REQUEST` = 4 per API request (plan, ping, pilot offer, pilot's list). Pairs that miss
   out show `detour_pending` and are planned on a later tick. Router calls are synchronous, so
   there is also a time cap: no new call starts after `ROUTING_S_PER_TICK` (0.6 s) in a tick or
   `ROUTING_S_PER_REQUEST` (0.5 s) in a request (the tile fallback, used while GraphHopper is down,
   can take about 1 s per call).
3. **Cache.** Plans are cached per (pilot session, `route_version`, wait). A plan stays valid while
   the pilot is still on its head, i.e. before the turn into the lane. The ETA follows the pilot by
   projecting their position onto the head. A detour the pilot drove past (`passed_turn`) or one
   that was too long is planned again only after `REPLAN_AFTER_M` (500 m) more progress. The cache
   is pruned every tick.

Measured on the dev laptop (Gurugram network, 20 pilots and 20 waiting riders, most of them in
lanes): a tick takes 0.3 to 0.55 s. Of that, about 0.27 s is the existing on-route evaluation and
the database; the rest is routing. `test_matcher_tick_stays_fast_with_20_pilots_and_20_waits`
guards this.

## Offer, accept, ride

- **The offer** stores `kind`, `has_detour`, `detour_s` and `pickup_off_m`. The detour geometry (head
  and tail) is the pilot's own route, from where they are to their destination, so it is kept in a
  separate collection, `intercept_detours` (`_id` = intercept id), and never on the intercept doc
  that the rider can read (`GET /intercepts/{id}`, `/me/state`). It is deleted when the offer closes
  or is accepted; a TTL on `purge_at` is the safety net. The rider's list shows `kind`, `detour_s` and `drops_in_your_lane`; the pilot's list
  shows `kind`, `detour_s` and `off_route_m`. The pilot's prompt (`intercept.offered`) includes
  `kind` and `detour_s`.
- **Announcement:** brief and honest, and never names bare OSM road types:
  - *"Rider waiting in a lane 150 m off your route, near Paras Hospital, Gurgaon, adds about 2 minutes, going towards Genpact Chowk."*
  - *"Rider waiting 500 metres ahead, going towards Home. Drop-off in their lane, 150 m off your route, adds about 1 minute."*
  - Pickup and drop-off detours together: *"... Pickup and drop-off add about 3 minutes."*
- **Revalidation.** An open detour offer stays open while the pilot is still on the detour's head,
  or has already turned in and been rerouted past the rider. Once they drive past the turn it
  closes as `passed` (`pilot_passed_pickup`).
- **Accept** still requires the vehicle to be stopped. Then the session route switches to the route
  through the pickup (and the drop-off): `pilots.switch_route`, `route_version + 1`, progress 0
  where the pilot is. The pilot gets `pilot.route_changed` with the new route, and the field client
  (`index.html`, `onRouteChanged` / `drawRoute`, via the `/api/v1/ws` socket) redraws it on the map;
  it also shows `detour_s` and the `busier_road` note. The ride is created
  with the new `route_version` and `s_pickup`. From then on, progress, at-point (40 m and slow),
  PIN, missed-pickup (150 m past plus 90 s grace) and arrival all work exactly as for an on-route
  pickup.
- **Race:** `apply_fixes` writes progress only onto the route version it was measured on. If an
  accept switched the route in between, the fixes are redone on the new route.
- **No detours for a pilot who is fetching or carrying a rider** (any active ride: confirmed,
  at_point, met, in_ride). Fetching, a detour would keep that rider waiting longer. Carrying, the new
  route (pickup -> pilot's destination) could skip the first rider's lane drop-off. This applies to the
  matcher, rider pings, the pilot's own list and offers, and plan results. Accept re-checks it.

## Known limits / next steps

- A pilot who misses the turn into the lane is rerouted towards their destination, not via the
  pickup. They then get the usual missed-pickup warning and 90 s grace (unchanged safety logic).
- Detour durations come from the router's own timings. On the curated networks, lanes are timed at
  15 km/h and main roads at 25-30 km/h, with no live traffic.

Road data © OpenStreetMap contributors (ODbL 1.0).
