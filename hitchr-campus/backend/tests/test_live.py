"""Legacy live interception (/api/live/*) after the M0 hardening."""
from app.db import db
from app.legacy.live import sweep_once

CP = (28.6315, 77.2167)  # Connaught Place
NEAR_CP = (28.6330, 77.2180)


async def go_live(client, pilot="pilot-1", seats=2):
    r = await client.post("/api/live/start", json={"pilot_id": pilot, "seats_available": seats})
    assert r.status_code == 200, r.text


async def fix(client, pilot, lat, lng):
    return await client.post("/api/live/location-update", json={"pilot_id": pilot, "lat": lat, "lng": lng})


async def radar_ids(client, lat=CP[0], lng=CP[1]):
    r = await client.get("/api/live/radar", params={"lat": lat, "lng": lng, "radius_km": 2})
    assert r.status_code == 200, r.text
    return [p["pilot_id"] for p in r.json()]


async def test_pilot_invisible_until_first_fix(client):
    await go_live(client)
    assert await radar_ids(client) == []
    assert (await fix(client, "pilot-1", *NEAR_CP)).status_code == 200
    assert await radar_ids(client) == ["pilot-1"]


async def test_stop_then_late_fix_never_revives_session(client):
    """Regression for the privacy bug: a delayed fix after Stop used to make the pilot live again."""
    await go_live(client)
    await fix(client, "pilot-1", *NEAR_CP)
    assert (await client.post("/api/live/stop", json={"pilot_id": "pilot-1"})).status_code == 200

    r = await fix(client, "pilot-1", *NEAR_CP)
    assert r.status_code == 409
    assert await radar_ids(client) == []
    session = await db.live_sessions.find_one({"pilot_id": "pilot-1"})
    assert session["is_live"] is False
    assert session["end_reason"] == "pilot_stopped"


async def test_fix_without_session_is_rejected_and_creates_nothing(client):
    assert (await fix(client, "ghost", *NEAR_CP)).status_code == 409
    assert await db.live_sessions.count_documents({"pilot_id": "ghost"}) == 0


async def test_stale_pilot_hidden_then_visible_again(client, clock):
    await go_live(client)
    await fix(client, "pilot-1", *NEAR_CP)
    clock.advance(21)
    assert await radar_ids(client) == []  # stale, still live, but not shown
    assert (await fix(client, "pilot-1", *NEAR_CP)).status_code == 200
    assert await radar_ids(client) == ["pilot-1"]


async def test_sweeper_ends_silent_session(client, clock):
    await go_live(client)
    await fix(client, "pilot-1", *NEAR_CP)
    clock.advance(121)
    result = await sweep_once()
    assert result["sessions_ended"] == 1
    assert (await fix(client, "pilot-1", *NEAR_CP)).status_code == 409
    session = await db.live_sessions.find_one({"pilot_id": "pilot-1"})
    assert session["end_reason"] == "no_location_updates"
    # Idempotent: sweeping again changes nothing.
    assert (await sweep_once())["sessions_ended"] == 0


async def test_heading_and_speed_from_consecutive_fixes(client, clock):
    await go_live(client)
    await fix(client, "pilot-1", 28.6300, 77.2167)
    clock.advance(3)
    await fix(client, "pilot-1", 28.6310, 77.2167)  # ~111 m due north in 3 s
    s = await db.live_sessions.find_one({"pilot_id": "pilot-1"})
    assert s["heading"] is not None and (s["heading"] < 5 or s["heading"] > 355)
    assert 120 < s["speed_kmh"] < 145


async def test_gps_jitter_does_not_change_heading(client, clock):
    await go_live(client)
    await fix(client, "pilot-1", 28.6300, 77.2167)
    clock.advance(3)
    await fix(client, "pilot-1", 28.6310, 77.2167)
    clock.advance(3)
    await fix(client, "pilot-1", 28.63101, 77.21671)  # ~1.5 m wobble while stopped
    s = await db.live_sessions.find_one({"pilot_id": "pilot-1"})
    assert s["heading"] < 5 or s["heading"] > 355


async def test_intercept_expires_via_sweeper(client, clock):
    await go_live(client)
    await fix(client, "pilot-1", *NEAR_CP)
    r = await client.post("/api/live/request", json={"rider_id": "rider-1", "pilot_id": "pilot-1"})
    assert r.status_code == 200
    request_id = r.json()["request_id"]

    clock.advance(16)
    assert (await sweep_once())["intercepts_expired"] == 1
    req = await db.intercept_requests.find_one({"id": request_id})
    assert req["status"] == "expired" and req["expired_reason"] == "timeout"
    r = await client.post("/api/live/accept", json={"pilot_id": "pilot-1", "rider_id": "rider-1"})
    assert r.status_code == 404


async def test_accept_after_deadline_rejected_even_before_sweep(client, clock):
    await go_live(client)
    await fix(client, "pilot-1", *NEAR_CP)
    await client.post("/api/live/request", json={"rider_id": "rider-1", "pilot_id": "pilot-1"})
    clock.advance(16)  # sweeper hasn't run yet
    r = await client.post("/api/live/accept", json={"pilot_id": "pilot-1", "rider_id": "rider-1"})
    assert r.status_code == 404


async def test_accept_claims_seat_and_last_seat_contention(client):
    await go_live(client, seats=1)
    await fix(client, "pilot-1", *NEAR_CP)
    for rider in ("rider-1", "rider-2"):
        assert (await client.post("/api/live/request", json={"rider_id": rider, "pilot_id": "pilot-1"})).status_code == 200

    assert (await client.post("/api/live/accept", json={"pilot_id": "pilot-1", "rider_id": "rider-1"})).status_code == 200
    r = await client.post("/api/live/accept", json={"pilot_id": "pilot-1", "rider_id": "rider-2"})
    assert r.status_code == 409
    s = await db.live_sessions.find_one({"pilot_id": "pilot-1"})
    assert s["seats_available"] == 0
    assert await radar_ids(client) == []  # full pilots are not shown


async def test_stop_expires_pending_intercepts_with_reason(client):
    await go_live(client)
    await fix(client, "pilot-1", *NEAR_CP)
    r = await client.post("/api/live/request", json={"rider_id": "rider-1", "pilot_id": "pilot-1"})
    await client.post("/api/live/stop", json={"pilot_id": "pilot-1"})
    req = await db.intercept_requests.find_one({"id": r.json()["request_id"]})
    assert req["status"] == "expired" and req["expired_reason"] == "pilot_offline"


async def test_cannot_request_stale_or_self(client, clock):
    await go_live(client)
    await fix(client, "pilot-1", *NEAR_CP)
    assert (await client.post("/api/live/request", json={"rider_id": "pilot-1", "pilot_id": "pilot-1"})).status_code == 400
    clock.advance(21)
    assert (await client.post("/api/live/request", json={"rider_id": "rider-1", "pilot_id": "pilot-1"})).status_code == 404


async def test_duplicate_request_is_deduped(client):
    await go_live(client)
    await fix(client, "pilot-1", *NEAR_CP)
    a = await client.post("/api/live/request", json={"rider_id": "rider-1", "pilot_id": "pilot-1"})
    b = await client.post("/api/live/request", json={"rider_id": "rider-1", "pilot_id": "pilot-1"})
    assert b.json()["deduped"] is True and a.json()["request_id"] == b.json()["request_id"]


async def test_live_transitions_are_logged(client):
    await go_live(client)
    await client.post("/api/live/stop", json={"pilot_id": "pilot-1"})
    types = [e["type"] async for e in db.events.find({"entity": "live_session", "entity_id": "pilot-1"}).sort("ts", 1)]
    assert types == ["live.started", "live.ended"]


async def test_coordinates_validated(client):
    await go_live(client)
    assert (await fix(client, "pilot-1", 123.0, 77.0)).status_code == 422
