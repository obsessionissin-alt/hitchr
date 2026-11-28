# Field site 2: Gurugram, Sector 43 and around

A small city grid for a quick two-person test. Unlike UPES (one road), this is a real directed road
network: divided one-way carriageways, flyovers, underpasses and slip roads.

- **Area covered:** 28.438–28.472 N, 77.062–77.108 E (about 3.8 × 4.5 km), plus roads up to 800 m
  outside it. It includes Golf Course Road from Sector 53/54 to DLF Phase 1, Sushant Lok, Sector 43/44,
  Sector 42, Genpact Chowk, Khushboo Chowk, Millennium City Centre (HUDA) metro and Ardee City. Trips
  should start and end inside the box. A destination outside it (Cyber Hub, home) still works for
  the rider: the pickup faces towards it, and pilots heading that way are matched.
- **Road data:** OpenStreetMap, 5,879 road segments, 458 km (the margin roads included). 1,157
  segments are one-way, and 220 (flyovers, underpasses with their ramps, slip roads) are never used
  as pickups. File: `backend/app/engine/data/gurugram-sector43.json`, built by
  `backend/scripts/build_area_network.py`. © OpenStreetMap contributors, ODbL.
- **Checked against Mappls:** landmark-to-landmark routes agree within 1.5% on distance, including
  the U-turn detours that one-way carriageways force.
- **Pickup side:** on a divided road the app moves the rider to the carriageway whose traffic goes
  their way and says "other side of the road" when they need to cross. Traffic keeps left, so
  northbound pilots use the west carriageway of Golf Course Road. Riders are never placed on the
  signal-free underpass lanes in the middle; pickups use the surface lanes either side.

## Suggested test (2 people)

Golf Course Road around the Sector 42/43 Rapid Metro station. The two surface carriageways run about
40 m apart there, with the metro line and the underpass between them.

| Role | Start | Destination in the app |
|---|---|---|
| Rider | Sector 42/43 Metro Station, then stand where the app says (northbound side) | DLF Phase 1 Metro Station |
| Pilot | Near Sector 53/54 Metro Station (or Genpact Chowk) | DLF Phase 1 Metro Station |

The pilot's route is about 3.2 km (7–8 min), passing the rider about 1.3 km in (0.8 km after Genpact
Chowk). The offer should come about 1–4 minutes before the pilot reaches the rider.

**Pilot: drive the surface lanes, not the underpass**, or you physically can't stop for the rider.
GPS can't reliably tell the underpass from the surface lane 10 m beside it.

Variants, as in the runbook: the pilot drives past without stopping (the rider should see "passed"
and stay waiting); the pilot accepts and then cancels (the rider goes back to waiting).

Reverse direction: rider wants Sector 53/54 and stands on the southbound side; the pilot starts
near DLF Phase 1. The southbound route is longer (4.8 km) because it uses the inner roads.

Named pickup places come from OSM: metro stations, malls, hospitals, bus stops and chowks
(37 in total; a station mapped twice under two names counts once).
