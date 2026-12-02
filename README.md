# Hitchr

Live **rolling interception** ride matching. A rider waits wherever they are, including inside a
residential lane. A pilot already driving that way with a spare seat gets an offer 45 s to 4 min before
reaching the rider and accepts only while stopped. They meet using a 4-digit PIN. Pilots make at most a
short detour into a lane, adding no more than 3 minutes. Target region: Delhi NCR (Delhi, Gurugram,
Faridabad, Noida, Ghaziabad) and Dehradun, with the UPES campus pilot after that.
For now riders never pay pilots. A monthly rider pass may come later.

## Where things are

| Path | What |
| --- | --- |
| [`hitchr-campus/backend/`](hitchr-campus/backend/) | The product: FastAPI + MongoDB API, interception engine (`app/engine/`), browser field-test client (`app/field/`). See its [README](hitchr-campus/backend/README.md). |
| [`hitchr-campus/flutter_app/`](hitchr-campus/flutter_app/) | Flutter mobile app. |
| [`hitchr-campus/docs/`](hitchr-campus/docs/) | Architecture and runbooks (links below). |
| [`curr_context.md`](curr_context.md) | North star and non-negotiables. It is still referenced by the architecture doc. Payment rules there are on hold, since there are no rider-to-pilot payments for now. |
| [`prototype/`](prototype/) | Clickable HTML design prototypes. This is the Netlify site (`netlify.toml` publishes this folder). |
| [`docs-archive/`](docs-archive/INDEX.md) | Earlier product and strategy docs (platform spec, investor deck, economics, communities, safety, feed). Reference only. |

## Docs

- [Interception architecture](hitchr-campus/docs/INTERCEPTION_ARCHITECTURE.md): the approved design and milestones.
- [Routing anywhere](hitchr-campus/docs/ROUTING_ANYWHERE.md): region-wide road routing on OpenStreetMap data.
- [Lanes and detours](hitchr-campus/docs/LANES_AND_DETOURS.md): lane pickups and the 180 s detour limit.
- [Places and data](hitchr-campus/docs/PLACES_AND_DATA.md): destination suggestions, trip and GPS-trail storage (180-day retention).
- [Field test runbook](hitchr-campus/docs/field_tests/RUNBOOK.md): two-phone test through a cloudflared tunnel from the laptop.
- Field sites: [UPES Dehradun](hitchr-campus/docs/field_sites/UPES_DEHRADUN.md), [Gurugram Sector 43](hitchr-campus/docs/field_sites/GURUGRAM_SECTOR43.md).

## Run the tests

The tests need a MongoDB running on `127.0.0.1:27018`, or set `MONGO_TEST_URL`. Each test creates and
drops its own `hitchr_test_*` database.

```powershell
cd hitchr-campus\backend
.venv\Scripts\python.exe -m pytest -q
```

To set up the backend (venv, `.env`) and run the API, see the
[backend README](hitchr-campus/backend/README.md). For a field test, run
`powershell -ExecutionPolicy Bypass -File scripts\field_test.ps1` from `hitchr-campus\backend`, following the runbook.

## Local data stays out of git

Secrets (`.env`, Firebase and Mappls client configs), the dev database, router graphs and OSM
extracts live outside the repo in `%USERPROFILE%\.hitchr-dev`, or are ignored by `.gitignore`.
This repo is public: never commit keys, tokens or phone numbers.

Map data © OpenStreetMap contributors (ODbL).
