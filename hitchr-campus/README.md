# Hitchr Campus

Rolling interception for everyday rides in Delhi NCR and Dehradun: a rider waits by the road (or in
their lane), a pilot already driving that way is told in time to stop, and they meet with a 4-digit
PIN. Riders never pay pilots; a future monthly rider pass would be paid to Hitchr.

## What's here

| Folder | What it is |
|---|---|
| `backend/` | FastAPI + MongoDB API: auth, interception engine (`/api/v1`), places, trip history. See [`backend/README.md`](backend/README.md). |
| `backend/app/field/` | Browser field-test client, served by the API at `/field` (Android Chrome, no app install). |
| `flutter_app/` | The Flutter app. It still uses the frozen legacy API; it moves to `/api/v1` later. |
| `frontend/` | Old Expo (React Native) prototype, no longer developed. |
| `docs/` | Design docs, field-site notes and the field-test runbook. |

## Run the tests

The suite needs a MongoDB on `127.0.0.1:27018` (override with `MONGO_TEST_URL`). Each test uses its
own throwaway database. No Mappls keys or road data are needed.

```powershell
cd hitchr-campus\backend
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.venv\Scripts\python.exe -m pytest -q
```

## Run a field test (two phones)

```powershell
cd hitchr-campus\backend
powershell -ExecutionPolicy Bypass -File scripts\field_test.ps1
```

It starts MongoDB (port 27018), the local router if its data exists, the API on port 8001 and a
Cloudflare quick tunnel (MongoDB and `cloudflared.exe` are expected in `%USERPROFILE%\.hitchr-dev`),
then prints the public `/field` URL, plus a generated access key if you didn't pass one.
Options: `-AccessKey <key>` (at least 12 characters), `-RotateSecret` (signs everyone out),
`-Port`, `-DbName` (default `hitchr_field`), `-NoTunnel` (local only), `-NoRouter` (curated networks
only). Ctrl+C stops what it started. Step by step for testers: [`docs/field_tests/RUNBOOK.md`](docs/field_tests/RUNBOOK.md).

## Routing anywhere (one-time setup)

Without it, the engine routes only on the curated UPES (Dehradun) and Gurugram Sector 43 networks.
To route anywhere in Delhi NCR and Dehradun, put the OpenStreetMap extracts and the GraphHopper jar in
`%USERPROFILE%\.hitchr-dev\router` (by hand; see the doc), then:

```powershell
cd hitchr-campus\backend
powershell -ExecutionPolicy Bypass -File scripts\setup_router.ps1          # builds the graph and road tiles
powershell -ExecutionPolicy Bypass -File scripts\router.ps1 -Action start  # or let field_test.ps1 start it
```

## Docs

- [`docs/INTERCEPTION_ARCHITECTURE.md`](docs/INTERCEPTION_ARCHITECTURE.md): how interception works, roadmap
- [`docs/ROUTING_ANYWHERE.md`](docs/ROUTING_ANYWHERE.md): hybrid router (GraphHopper + road tiles)
- [`docs/LANES_AND_DETOURS.md`](docs/LANES_AND_DETOURS.md): pickups in residential lanes, pilot detours
- [`docs/PLACES_AND_DATA.md`](docs/PLACES_AND_DATA.md): place search, saved places, suggestions, the data we keep and consent
- [`docs/field_tests/RUNBOOK.md`](docs/field_tests/RUNBOOK.md) and [`docs/field_sites/`](docs/field_sites/): field tests

Road data © OpenStreetMap contributors (ODbL 1.0).

## License

MIT
