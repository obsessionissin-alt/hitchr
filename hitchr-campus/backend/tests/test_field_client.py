"""Field-test web client: GET /field, the FIELD_ACCESS_KEY gate on dev OTP, and GET /api/v1/places."""
from contextlib import asynccontextmanager

import httpx
import pytest

from app.auth.firebase import FirebaseIdentity, set_firebase_verifier
from app.config import Settings, load_settings
from app.engine import routing
from app.engine.routing import NamedPoint
from app.main import create_app
from tests.conftest import auth, login, make_settings

PHONE = "9876500001"


@asynccontextmanager
async def app_client(clock, **overrides):
    settings = make_settings(**overrides)
    app = create_app(settings, clock=clock)
    async with app.router.lifespan_context(app):
        from app.db import db

        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
                yield c
        finally:
            await db.client.drop_database(settings.db_name)


@pytest.fixture
def provider_swap():
    """Install a fake routing provider for one test, then restore whatever was there."""
    saved = routing._provider

    def install(p):
        routing.set_routing_provider(p)

    yield install
    routing.set_routing_provider(saved)


# ---------------------------------------------------------------- /field


async def test_field_page_served_when_enabled(client):
    r = await client.get("/field")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert r.headers["cache-control"] == "no-store"
    csp = {d.split()[0]: d.split()[1:] for d in r.headers["content-security-policy"].split("; ")}
    assert csp["frame-ancestors"] == ["'none'"]
    assert "https://unpkg.com" in csp["script-src"] and "'unsafe-inline'" in csp["script-src"]
    assert "https://*.tile.openstreetmap.org" in csp["img-src"]
    assert csp["connect-src"] == ["'self'"]
    body = r.text
    assert "<title>Hitchr Field Test</title>" in body
    assert "https://unpkg.com/leaflet@1.9.4/dist/leaflet.js" in body
    assert "OpenStreetMap</a> contributors" in body
    assert "innerHTML" not in body  # all data is rendered with textContent
    assert len(body.encode("utf-8")) < 90_000  # one light page for weak 4G (no build step, no bundles)


async def test_field_page_404_when_disabled(clock):
    async with app_client(clock, enable_field_client=False) as c:
        assert (await c.get("/field")).status_code == 404
        assert (await c.get("/api/health")).status_code == 200  # rest of the app unaffected


def test_field_client_default_follows_env():
    assert Settings(env="dev").enable_field_client is True
    assert Settings(env="test").enable_field_client is True
    assert Settings(env="prod").enable_field_client is False


def test_prod_refuses_field_client():
    prod = dict(env="prod", jwt_secret="x" * 40, otp_provider="firebase", firebase_project_id="demo",
                enable_dev_endpoints=False)
    Settings(**prod).validate()  # default: off in prod, valid
    with pytest.raises(ValueError, match="ENABLE_FIELD_CLIENT"):
        Settings(**prod, enable_field_client=True).validate()


def test_load_settings_reads_field_env(monkeypatch):
    monkeypatch.setenv("ENV", "dev")
    monkeypatch.setenv("OTP_PROVIDER", "dev")
    monkeypatch.setenv("ENABLE_FIELD_CLIENT", "0")
    monkeypatch.setenv("FIELD_ACCESS_KEY", "  k3y  ")
    s = load_settings()
    assert s.enable_field_client is False
    assert s.field_access_key == "k3y"
    monkeypatch.setenv("ENABLE_FIELD_CLIENT", "1")
    monkeypatch.setenv("FIELD_ACCESS_KEY", "")
    s = load_settings()
    assert s.enable_field_client is True
    assert s.field_access_key is None


# ---------------------------------------------------------------- access key


async def test_access_key_required_when_set(clock):
    async with app_client(clock, field_access_key="s3cret-key") as c:
        r = await c.post("/api/v1/auth/otp/request", json={"phone": PHONE})
        assert r.status_code == 403
        assert r.json()["detail"]["code"] == "access_key"
        assert r.json()["detail"]["message"]

        r = await c.post("/api/v1/auth/otp/request", json={"phone": PHONE, "access_key": "wrong"})
        assert r.status_code == 403
        assert r.json()["detail"]["code"] == "access_key"

        r = await c.post("/api/v1/auth/otp/request", json={"phone": PHONE, "access_key": "s3cret-key"})
        assert r.status_code == 200, r.text
        code = r.json()["dev_code"]
        r = await c.post("/api/v1/auth/otp/verify", json={"phone": PHONE, "code": code})
        assert r.status_code == 200
        assert r.json()["token"]


class _FakeFirebase:
    """Accepts any token as a verified phone number (stands in for a real Firebase ID token)."""

    async def verify(self, id_token):
        return FirebaseIdentity(uid="fb-uid-1", phone_number="+91" + PHONE)


async def test_firebase_login_refused_when_access_key_set(clock):
    async with app_client(clock, firebase_project_id="demo", field_access_key="s3cret-key") as c:
        set_firebase_verifier(_FakeFirebase())
        try:
            r = await c.post("/api/v1/auth/firebase", json={"id_token": "x" * 40})
            assert r.status_code == 404
            assert "token" not in r.text
        finally:
            set_firebase_verifier(None)
    # Control: the same fake verifier signs in when no access key is configured.
    async with app_client(clock, firebase_project_id="demo") as c:
        set_firebase_verifier(_FakeFirebase())
        try:
            r = await c.post("/api/v1/auth/firebase", json={"id_token": "x" * 40})
            assert r.status_code == 200, r.text
            assert r.json()["token"]
        finally:
            set_firebase_verifier(None)


async def test_access_key_not_required_when_unset(client):
    r = await client.post("/api/v1/auth/otp/request", json={"phone": PHONE})
    assert r.status_code == 200
    assert "dev_code" in r.json()
    # An access key sent anyway is ignored.
    r = await client.post("/api/v1/auth/otp/request", json={"phone": "9876500002", "access_key": "anything"})
    assert r.status_code == 200


# ---------------------------------------------------------------- /api/v1/places


async def test_places_requires_auth(client):
    assert (await client.get("/api/v1/places")).status_code == 401


async def test_places_default_network(client):
    from app.engine.corridors import KANDOLI_CHOWK

    token = (await login(client))["token"]
    r = await client.get("/api/v1/places", headers=auth(token))
    assert r.status_code == 200
    everything = r.json()["places"]
    assert 0 < len(everything) <= 80
    assert all(set(p) >= {"name", "lat", "lng"} for p in everything)

    lat, lng = KANDOLI_CHOWK
    r = await client.get("/api/v1/places", params={"lat": lat, "lng": lng, "radius_m": 3000}, headers=auth(token))
    assert r.status_code == 200
    near = r.json()["places"]
    assert near and near[0]["name"] == "Kandoli Chowk"
    dists = [p["distance_m"] for p in near]
    assert dists == sorted(dists) and dists[-1] <= 3000


async def test_places_validation(client):
    token = (await login(client))["token"]
    h = auth(token)
    assert (await client.get("/api/v1/places", params={"lat": 30.4}, headers=h)).status_code == 422
    assert (await client.get("/api/v1/places", params={"lat": 30.4, "lng": 77.9, "radius_m": 20000},
                             headers=h)).status_code == 422
    assert (await client.get("/api/v1/places", params={"lat": 95, "lng": 77.9}, headers=h)).status_code == 422


class _PointsOnly:
    """A provider with .points but no .points_near (exercise the haversine fallback)."""

    def __init__(self, points):
        self.points = points


async def test_places_fallback_and_cap(client, provider_swap):
    token = (await login(client))["token"]
    h = auth(token)

    provider_swap(object())  # no points at all
    r = await client.get("/api/v1/places", params={"lat": 28.45, "lng": 77.07}, headers=h)
    assert r.status_code == 200 and r.json() == {"places": []}
    assert (await client.get("/api/v1/places", headers=h)).json() == {"places": []}

    # ~111 m apart along a meridian: 0, 111, 222, ... metres from the query point.
    pts = [NamedPoint(name=f"P{i}", point=(28.45 + i * 0.001, 77.07)) for i in range(100)]
    provider_swap(_PointsOnly(pts))
    r = await client.get("/api/v1/places", params={"lat": 28.45, "lng": 77.07, "radius_m": 500}, headers=h)
    names = [p["name"] for p in r.json()["places"]]
    assert names == ["P0", "P1", "P2", "P3", "P4"]

    r = await client.get("/api/v1/places", params={"lat": 28.45, "lng": 77.07, "radius_m": 10000}, headers=h)
    assert len(r.json()["places"]) == 80  # capped
    assert len((await client.get("/api/v1/places", headers=h)).json()["places"]) == 80


# ---------------------------------------------------------------- "Offer lift" from the field client


async def test_offer_lift_to_declined_rider_keeps_current_offer(client, clock, monkeypatch):
    """A doomed 'Offer lift' (pair already declined) must not cost the pilot the offer they have open."""
    from app.db import db
    from tests.sim import Sim

    sim = Sim(client, clock, monkeypatch)
    first = await sim.rider("Riya", at_m=3500)
    pilot = await sim.pilot("Arjun", at_m=2200)
    await sim.step()
    offer = await pilot.open_offer()
    assert offer and offer["wait_id"] == first.wait_id
    assert (await pilot.post(f"/intercepts/{offer['id']}/decline")).status_code == 200

    second = await sim.rider("Sara", at_m=4500)

    async def offered_second():
        o = await pilot.open_offer()
        return bool(o and o["wait_id"] == second.wait_id)

    assert await sim.run(200, until=offered_second)
    current = await pilot.open_offer()
    pilot.stop_at(pilot.s + 60)
    assert await sim.run(60, until=lambda: _stopped(pilot))
    await sim.run(6)
    assert (await pilot.open_offer() or {}).get("id") == current["id"]

    r = await pilot.post(f"/pilot/sessions/{pilot.session_id}/offer", {"wait_id": first.wait_id})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "already_asked"
    it = await db.intercepts.find_one({"id": current["id"]})
    assert it["state"] == "offered"  # the open offer for the other rider survives
    s = await db.pilot_sessions.find_one({"id": pilot.session_id})
    assert s["prompt_intercept_id"] == current["id"]


async def _stopped(p):
    return p.mode == "stopped"


# ---------------------------------------------------------------- server contracts the field client relies on


async def _ended_ride(client, clock, monkeypatch):
    """S1-style pickup, PIN, start and end by the pilot. Returns (sim, pilot, rider, ride_id)."""
    from tests.sim import Sim

    sim = Sim(client, clock, monkeypatch)
    rider = await sim.rider("Riya", at_m=3000)
    pilot = await sim.pilot("Arjun", at_m=1000)
    await sim.step()
    offer = await pilot.open_offer()
    assert offer
    pilot.stop_at(3000)
    assert await sim.run(400, until=lambda: _stopped(pilot))
    await sim.run(6)
    r = await pilot.accept_open_offer()
    assert r.status_code == 200, r.text
    ride_id = r.json()["id"]

    # A second Accept tap whose first reply was lost: the client reads "(confirmed)" as "already accepted".
    r = await pilot.post(f"/intercepts/{offer['id']}/accept")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "not_open"
    assert "(confirmed)" in r.json()["detail"]["message"]

    pin = (await rider.ride())["meet_pin"]
    assert (await pilot.ride_event(ride_id, "met", pin)).status_code == 200
    assert (await pilot.ride_event(ride_id, "start")).status_code == 200
    pilot.resume()
    await sim.run(30)
    r = await pilot.ride_event(ride_id, "end")
    assert r.status_code == 200 and r.json()["state"] == "ended", r.text
    return sim, pilot, rider, ride_id


async def test_end_by_both_phones_and_pilot_rating(client, clock, monkeypatch):
    """Field test 2026-11-29: both phones tapped End, and the pilot never got to rate the rider."""
    _, pilot, rider, ride_id = await _ended_ride(client, clock, monkeypatch)

    # The rider's End after the pilot's: 409 bad_state "(ended)", which the client logs as
    # "Ride already ended", not as an ERROR (RIDE_AHEAD in the page).
    r = await rider.post(f"/rides/{ride_id}/events", {"type": "end"})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "bad_state"
    assert "(ended)" in r.json()["detail"]["message"]

    # /me/state drops the ride for the pilot at once (the rider keeps it until settled), so the
    # client looks the ride up to show the pilot's rating card.
    assert (await pilot.get("/me/state")).json()["ride"] is None
    assert (await rider.get("/me/state")).json()["ride"]["id"] == ride_id
    rv = (await pilot.get(f"/rides/{ride_id}")).json()
    assert rv["role"] == "pilot" and rv["state"] == "ended" and rv["ratings"]["by_pilot"] is None
    assert rv["peer"]["first_name"] == "Riya"

    # The pilot's rating with the tags the page offers a pilot.
    r = await pilot.post(f"/rides/{ride_id}/rating", {"stars": 5, "tags": ["on_time", "easy_to_find", "polite"]})
    assert r.status_code == 200, r.text
    rv = (await pilot.get(f"/rides/{ride_id}")).json()
    assert rv["ratings"]["by_pilot"]["stars"] == 5 and rv["ratings"]["by_rider"] is None
    r = await pilot.post(f"/rides/{ride_id}/rating", {"stars": 4})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "already_rated"  # client: "Already rated"


async def test_cancel_closed_wait_is_not_waiting(client, clock, monkeypatch):
    """A second "Stop waiting" (first reply lost) answers 409 not_waiting: the client says "Wait already closed"."""
    from tests.sim import Sim

    rider = await Sim(client, clock, monkeypatch).rider("Riya", at_m=3000)
    assert (await rider.post(f"/rider/waits/{rider.wait_id}/cancel")).status_code == 200
    r = await rider.post(f"/rider/waits/{rider.wait_id}/cancel")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "not_waiting"


async def test_decline_closed_offer_is_not_open(client, clock, monkeypatch):
    """A second Decline (first reply lost) answers 409 not_open with no state in the message, so the
    client treats any not_open on decline as "Request already closed" (it can't match "(declined)")."""
    from tests.sim import Sim

    sim = Sim(client, clock, monkeypatch)
    await sim.rider("Riya", at_m=3000)
    pilot = await sim.pilot("Arjun", at_m=1000)
    await sim.step()
    offer = await pilot.open_offer()
    assert offer
    assert (await pilot.post(f"/intercepts/{offer['id']}/decline")).status_code == 200
    r = await pilot.post(f"/intercepts/{offer['id']}/decline")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "not_open"


async def test_field_page_client_behaviour(client):
    """Static checks for the field-test fixes of 2026-11-29 (the page has no JS test runner)."""
    body = (await client.get("/field")).text
    # (7) places are only requested around a GPS fix, never the all-cities list.
    assert "api('GET', '/places')" not in body
    assert "api('GET', '/places' + q + '&radius_m=3000')" in body
    # (5) a voice nudge before Go Live, and open offers read out when voice comes on or the page returns.
    assert 'id="btnVoiceHome"' in body and 'id="voiceHint"' in body
    assert body.index('id="voiceHint"') < body.index('id="btnGoLive"')
    assert "resync(true).then(speakOpenOffers" in body
    # (4) "already happened" 409s are not logged as errors.
    assert "if (!e.already) log(errLine(label, e))" in body
    assert "end: ['ended', 'settled']" in body
    assert "alreadyDone(e, ['not_open'], 'Request already closed')" in body
    # (6) the pilot is prompted to rate when the ended ride leaves /me/state.
    assert "promptRating(rv)" in body


def test_field_script_parses(tmp_path):
    """The inline script must at least parse (`node --check`); skipped where node isn't installed."""
    import re
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    page = Path(__file__).resolve().parents[1] / "app" / "field" / "static" / "index.html"
    scripts = re.findall(r"<script>(.*?)</script>", page.read_text(encoding="utf-8"), re.S)
    assert len(scripts) == 1
    js = tmp_path / "field.js"
    js.write_text(scripts[0], encoding="utf-8")
    r = subprocess.run([node, "--check", str(js)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
