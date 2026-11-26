"""Legacy campus slice still works after the split; /me/state; router gating; WebSocket auth."""
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.auth.tokens import issue_token
from app.main import create_app
from tests.conftest import auth, login, make_settings

WP = {"lat": 28.69, "lng": 77.21, "address": "North Campus", "name": "Main Gate"}
WP2 = {"lat": 28.61, "lng": 77.21, "address": "Connaught Place", "name": "CP Metro"}


async def test_smoke_endpoints(client):
    """Mirror of scripts/smoke_test.sh."""
    assert (await client.get("/api/health")).status_code == 200
    assert (await client.post("/api/seed-campus", json={})).status_code == 200
    for path in ("/api/routes", "/api/planned-trips", "/api/memories", "/api/communities"):
        r = await client.get(path)
        assert r.status_code == 200, path
    r = await client.post("/api/users", json={"name": "SmokeTest", "college": "DU"})
    assert r.status_code == 200
    uid = r.json()["id"]
    assert (await client.patch(f"/api/users/{uid}/role", params={"role": "pilot"})).status_code == 200


async def test_full_legacy_vertical_slice(client):
    pilot = (await client.post("/api/users", json={"name": "Pilot", "college": "DU"})).json()
    rider = (await client.post("/api/users", json={"name": "Rider", "college": "DU"})).json()
    route = (
        await client.post(
            "/api/routes",
            json={
                "pilot_id": pilot["id"], "pilot_name": "Pilot", "pilot_college": "DU",
                "from_point": WP, "to_point": WP2, "departure_time": "2026-12-01T10:00:00",
                "seats_available": 2, "distance_km": 10, "duration_mins": 25,
            },
        )
    ).json()
    jr = (
        await client.post(
            "/api/join-requests",
            json={"route_id": route["id"], "rider_id": rider["id"], "rider_name": "Rider",
                  "rider_college": "DU", "pickup": WP, "dropoff": WP2},
        )
    ).json()
    accepted = await client.patch(f"/api/join-requests/{jr['id']}/respond", params={"action": "accept"})
    assert accepted.status_code == 200
    ride_id = accepted.json()["ride_id"]

    assert (await client.patch(f"/api/rides/{ride_id}/start")).json()["status"] == "active"
    assert (await client.patch(f"/api/rides/{ride_id}/complete")).json()["status"] == "completed"
    paid = await client.post("/api/contributions", json={"ride_id": ride_id, "rider_id": rider["id"], "amount": 30})
    assert paid.json()["contribution_status"] == "paid"


async def test_legacy_user_lookup_is_not_a_regex(client):
    await client.post("/api/users", json={"name": "Abhishek", "college": "DU"})
    r = await client.post("/api/users", json={"name": "A.*", "college": "DU"})
    assert r.json()["name"] == "A.*"  # created new user, did not match "Abhishek"


async def test_me_state_reflects_live_session_and_intercepts(client):
    session = await login(client)
    uid, h = session["user"]["id"], auth(session["token"])

    state = (await client.get("/api/v1/me/state", headers=h)).json()
    assert state["pilot_session"] is None and state["ride"] is None and state["intercepts"] == []
    assert state["legacy"]["live_session"] is None

    await client.post("/api/live/start", json={"pilot_id": uid, "seats_available": 2})
    await client.post("/api/live/location-update", json={"pilot_id": uid, "lat": 28.63, "lng": 77.21})
    await client.post("/api/live/request", json={"rider_id": "rider-x", "pilot_id": uid})

    state = (await client.get("/api/v1/me/state", headers=h)).json()["legacy"]
    assert state["live_session"]["is_live"] is True
    assert "prev_location" not in state["live_session"]
    assert len(state["intercepts"]) == 1

    await client.post("/api/live/stop", json={"pilot_id": uid})
    state = (await client.get("/api/v1/me/state", headers=h)).json()["legacy"]
    assert state["live_session"] is None and state["intercepts"] == []


async def test_me_state_requires_auth(client):
    assert (await client.get("/api/v1/me/state")).status_code == 401


def _run_sync(settings, fn):
    app = create_app(settings)
    with TestClient(app) as c:
        try:
            return fn(c)
        finally:
            from app.db import db

            c.portal.call(db.client.drop_database, settings.db_name)


def test_dev_and_legacy_endpoints_can_be_disabled():
    settings = make_settings(enable_dev_endpoints=False, enable_legacy_api=False)

    def check(c):
        assert c.post("/api/seed-campus").status_code == 404
        assert c.post("/api/reset-database").status_code == 404
        assert c.get("/api/routes").status_code == 404
        assert c.post("/api/live/start", json={"pilot_id": "p", "seats_available": 1}).status_code == 404
        assert c.get("/api/health").status_code == 200
        assert c.post("/api/v1/auth/otp/request", json={"phone": "9876543210"}).status_code == 200

    _run_sync(settings, check)


def test_dev_otp_endpoints_absent_when_firebase_configured():
    settings = make_settings(otp_provider="firebase", firebase_project_id="hitchr-x")

    def check(c):
        assert c.post("/api/v1/auth/otp/request", json={"phone": "9876543210"}).status_code == 404
        assert c.post("/api/v1/auth/otp/verify", json={"phone": "9876543210", "code": "123456"}).status_code == 404

    _run_sync(settings, check)


def test_websocket_requires_token():
    settings = make_settings()

    def check(c):
        with pytest.raises(WebSocketDisconnect) as exc:
            with c.websocket_connect("/api/v1/ws") as ws:
                ws.receive_json()
        assert exc.value.code == 4401

        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect("/api/v1/ws?token=garbage") as ws:
                ws.receive_json()

        token = issue_token("user-123")
        with c.websocket_connect(f"/api/v1/ws?token={token}") as ws:
            assert ws.receive_json() == {"type": "hello", "user_id": "user-123"}

    _run_sync(settings, check)


def test_legacy_websocket_closed_when_legacy_disabled():
    settings = make_settings(enable_legacy_api=False)

    def check(c):
        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect("/ws/notifications?user_id=anyone") as ws:
                ws.receive_json()

    _run_sync(settings, check)
