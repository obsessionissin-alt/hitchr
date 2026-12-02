"""Places anywhere, saved places, trip history, GPS trails, suggestions, privacy and speed metrics.

Mappls is always mocked here (a fake client, or httpx.MockTransport for the real client's parsing).
"""
import asyncio
import logging
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from app.db import db
from app.engine import routing
from app.engine.routing import NamedPoint
from app.places import history, mappls, metrics, search, suggest, ttl_cache
from app.places.mappls import MapplsClient, MapplsUnavailable
from tests.conftest import auth, login
from app.engine.corridors import BIDHOLI
from tests.sim import ROAD, Sim

IST = timedelta(hours=5, minutes=30)
HOME = (28.4089, 77.3178)  # Faridabad, Sector 15
WORK = (28.4950, 77.0890)  # Gurugram, Cyber City
MALL = (28.5286, 77.2190)  # Saket, Delhi
COLLEGE = (28.5450, 77.1926)
RIDER_AT = 3000.0


@pytest.fixture(autouse=True)
def _fresh_places():
    search.clear_caches()
    mappls.set_mappls_client(None)
    yield
    mappls.set_mappls_client(None)
    search.clear_caches()


def utc_for_local(days_ahead: int, weekday: int, hour: float) -> datetime:
    """A naive-UTC time in the future (TTL-safe) that is `weekday` (0=Mon) at `hour` local (IST)."""
    base = (datetime.utcnow() + IST).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=days_ahead)
    while base.weekday() != weekday:
        base += timedelta(days=1)
    return base + timedelta(hours=hour) - IST


def trip(origin, dest, started_at, name=None, role="rider"):
    hour, weekday = history.local_time(started_at)
    return {"role": role, "origin": {"lat": origin[0], "lng": origin[1]},
            "destination": {"lat": dest[0], "lng": dest[1], "name": name},
            "started_at": started_at, "local_hour": hour, "weekday": weekday}


def commute_history(weeks=4):
    """Weekday mornings home -> work, evenings work -> home, a Saturday mall trip. Newest first."""
    out = []
    for w in range(weeks):
        for d in range(5):
            day = utc_for_local(-7 * (w + 1), 0, 0) + timedelta(days=d)
            out.append(trip(HOME, (WORK[0] + 0.0004, WORK[1]), day + timedelta(hours=8.5), "Cyber Hub"))
            out.append(trip(WORK, (HOME[0], HOME[1] + 0.0005), day + timedelta(hours=18.5), "Sector 15"))
        out.append(trip(HOME, MALL, utc_for_local(-7 * (w + 1), 5, 16), "Select City Walk"))
    return sorted(out, key=lambda t: t["started_at"], reverse=True)


def saved(kind, label, point, id_=None):
    return {"id": id_ or kind, "kind": kind, "label": label, "name": label, "lat": point[0], "lng": point[1]}


# ------------------------------------------------------------------------------------ ranking (pure)


def test_new_user_without_saved_places_gets_nothing():
    assert suggest.rank([], [], HOME, utc_for_local(1, 0, 8.5)) == []


def test_cold_start_at_home_on_weekday_morning_suggests_work_first():
    places = [saved("home", "Home", HOME), saved("work", "Work", WORK), saved("custom", "Gym", MALL)]
    out = suggest.rank(places, [], HOME, utc_for_local(1, 0, 8.5))
    assert [s["name"] for s in out] == ["Work", "Gym"]  # Home itself is excluded: you're there
    assert out[0]["reason"] == "Weekday morning from Home"


def test_cold_start_out_in_the_evening_suggests_home():
    places = [saved("home", "Home", HOME), saved("work", "Work", WORK)]
    out = suggest.rank(places, [], WORK, utc_for_local(1, 2, 19))
    assert [s["name"] for s in out] == ["Home"]


def test_history_learns_the_commute_without_saved_places():
    trips = commute_history()
    morning = suggest.rank([], trips, HOME, utc_for_local(1, 1, 8.3))
    assert morning[0]["name"] == "Cyber Hub" and morning[0]["source"] == "history"
    assert morning[0]["trips"] == 20 and "weekday mornings" in morning[0]["reason"]
    evening = suggest.rank([], trips, WORK, utc_for_local(1, 3, 18.0))
    assert evening[0]["name"] == "Sector 15"
    weekend = suggest.rank([], trips, HOME, utc_for_local(1, 5, 16.0))
    assert weekend[0]["name"] == "Select City Walk"


def test_saved_place_merges_with_its_history_cluster():
    trips = commute_history()
    places = [saved("work", "Work", WORK, "w1")]
    out = suggest.rank(places, trips, HOME, utc_for_local(1, 0, 8.5))
    assert out[0]["name"] == "Work" and out[0]["place_name"] == "Work" and out[0]["trips"] == 20
    assert out[0]["saved_place_id"] == "w1" and (out[0]["lat"], out[0]["lng"]) == WORK
    assert len([s for s in out if abs(s["lat"] - WORK[0]) < 0.002]) == 1  # one chip, not two


def test_clusters_within_150_m_and_excludes_where_you_are():
    t0 = utc_for_local(-3, 0, 9)
    trips = [trip(HOME, (WORK[0] + 0.0009 * i / 4, WORK[1]), t0 - timedelta(days=i), "Office") for i in range(5)]
    trips.append(trip(HOME, (WORK[0] + 0.003, WORK[1]), t0, "Cafe"))  # ~330 m away: its own place
    out = suggest.rank([], trips, HOME, utc_for_local(1, 0, 9))
    assert [s["name"] for s in out] == ["Office", "Cafe"] and out[0]["trips"] == 5
    at_office = suggest.rank([], trips, (WORK[0] - 0.0005, WORK[1]), utc_for_local(1, 0, 9))
    assert [s["name"] for s in at_office] == ["Cafe"]


def test_at_most_five_suggestions():
    places = [saved("custom", f"Place {i}", (28.40 + i * 0.01, 77.20), f"p{i}") for i in range(9)]
    assert len(suggest.rank(places, [], None, utc_for_local(1, 0, 9))) == suggest.MAX_SUGGESTIONS


# ------------------------------------------------------------------------------------ saved places API


async def test_saved_places_crud_and_owner_only(client):
    a = auth((await login(client, "9000000001"))["token"])
    b = auth((await login(client, "9000000002"))["token"])
    r = await client.post("/api/v1/me/places", json={"label": "home", "lat": HOME[0], "lng": HOME[1],
                                                     "address": "Sector 15, Faridabad"}, headers=a)
    assert r.status_code == 200, r.text
    home = r.json()
    assert home["label"] == "Home" and home["kind"] == "home" and "user_id" not in home
    # Saving Home again moves it (one Home per user).
    r = await client.post("/api/v1/me/places", json={"label": "Home", "lat": 28.41, "lng": 77.32}, headers=a)
    assert r.json()["id"] == home["id"] and r.json()["lat"] == 28.41
    r = await client.post("/api/v1/me/places", json={"label": "Mom's place", "lat": 28.6, "lng": 77.2}, headers=a)
    custom = r.json()
    assert custom["kind"] == "custom"
    places = (await client.get("/api/v1/me/places", headers=a)).json()["places"]
    assert [p["label"] for p in places] == ["Home", "Mom's place"]

    r = await client.patch(f"/api/v1/me/places/{custom['id']}", json={"label": "PG"}, headers=a)
    assert r.status_code == 200 and r.json()["kind"] == "pg"
    r = await client.patch(f"/api/v1/me/places/{custom['id']}", json={"label": "Home"}, headers=a)
    assert r.status_code == 409

    # Another user can't see, edit or delete them.
    assert (await client.get("/api/v1/me/places", headers=b)).json()["places"] == []
    assert (await client.patch(f"/api/v1/me/places/{home['id']}", json={"name": "x"}, headers=b)).status_code == 404
    assert (await client.delete(f"/api/v1/me/places/{home['id']}", headers=b)).status_code == 404
    assert (await client.delete(f"/api/v1/me/places/{home['id']}", headers=a)).json() == {"ok": True}
    assert len((await client.get("/api/v1/me/places", headers=a)).json()["places"]) == 1
    assert (await client.get("/api/v1/me/places")).status_code == 401


async def test_concurrent_saves_of_home_make_one_place(client):
    h = auth((await login(client, "9000000011"))["token"])
    posts = [client.post("/api/v1/me/places", json={"label": label, "lat": HOME[0] + i * 0.001, "lng": HOME[1]},
                         headers=h) for i, label in enumerate(("Home", "home", "HOME", "Home"))]
    replies = await asyncio.gather(*posts)
    assert all(r.status_code == 200 for r in replies), [r.text for r in replies]
    assert len({r.json()["id"] for r in replies}) == 1
    places = (await client.get("/api/v1/me/places", headers=h)).json()["places"]
    assert [p["label"] for p in places] == ["Home"] and "label_lower" not in places[0]
    # Custom labels too, ignoring case.
    replies = await asyncio.gather(*[client.post("/api/v1/me/places", json={"label": label, "lat": 28.6, "lng": 77.2},
                                                 headers=h) for label in ("Gym", "gym")])
    assert replies[0].json()["id"] == replies[1].json()["id"]
    assert await db[history.SAVED_PLACES].count_documents({}) == 2


async def test_label_index_backfills_older_places(client):
    old = {"user_id": "u1", "kind": "home", "label": "Home", "name": "Home", "lat": 1.0, "lng": 2.0}
    await db[history.SAVED_PLACES].insert_many([{**old, "id": "a"}, {**old, "id": "b"}, {**old, "id": "c", "user_id": "u2"}])
    await history.ensure_indexes()  # a duplicate from before the fix is logged, not fatal
    info = await db[history.SAVED_PLACES].index_information()
    assert info[history.SAVED_LABEL_INDEX]["unique"] and info[history.SAVED_LABEL_INDEX]["key"] == [
        ("user_id", 1), ("label_lower", 1)]
    assert await db[history.SAVED_PLACES].count_documents({"label_lower": "home"}) == 2  # a (u1) and c (u2)


async def test_patch_clears_address_and_null_name_falls_back_to_label(client):
    h = auth((await login(client, "9000000012"))["token"])
    r = await client.post("/api/v1/me/places", json={"label": "Work", "lat": WORK[0], "lng": WORK[1],
                                                     "name": "Cyber office", "address": "DLF Cyber City"}, headers=h)
    pid = r.json()["id"]
    r = await client.patch(f"/api/v1/me/places/{pid}", json={"lat": 28.5}, headers=h)
    assert r.status_code == 422
    r = await client.patch(f"/api/v1/me/places/{pid}", json={"label": "College"}, headers=h)
    assert r.json()["address"] == "DLF Cyber City" and r.json()["name"] == "Cyber office"  # not sent: kept
    r = await client.patch(f"/api/v1/me/places/{pid}", json={"address": None, "name": None}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["address"] is None and r.json()["name"] == "College" and r.json()["kind"] == "college"
    assert (r.json()["lat"], r.json()["lng"]) == WORK
    r = await client.patch(f"/api/v1/me/places/{pid}", json={"address": "  Gate 2 ", "lat": 28.5, "lng": 77.1},
                           headers=h)
    assert r.json()["address"] == "Gate 2" and (r.json()["lat"], r.json()["lng"]) == (28.5, 77.1)


# ------------------------------------------------------------------------------------ suggestions API


async def test_suggestions_endpoint_is_fast_with_a_long_history(client, clock):
    session = await login(client, "9000000003")
    h, uid = auth(session["token"]), session["user"]["id"]
    for kind, point in (("Home", HOME), ("Work", WORK), ("College", COLLEGE)):
        await client.post("/api/v1/me/places", json={"label": kind, "lat": point[0], "lng": point[1]}, headers=h)
    docs, week = [], commute_history(1)
    for i in range(300):  # ~half a year of commuting, plus weekend trips
        t = week[i % 11]
        docs.append({**t, "id": f"t{i}", "ref_id": f"r{i}", "user_id": uid, "outcome": "ride_completed",
                     "started_at": t["started_at"] - timedelta(days=7 * (i // 11))})
    await db[history.TRIPS].insert_many(docs)
    clock.set(utc_for_local(1, 0, 8.5))

    r = await client.get("/api/v1/me/suggestions", params={"lat": HOME[0], "lng": HOME[1], "role": "rider"},
                         headers=h)
    assert r.status_code == 200, r.text
    out = r.json()["suggestions"]
    assert out[0]["name"] == "Work" and out[0]["reason"] and len(out) <= 5
    assert all(s["name"] != "Home" for s in out)

    t0 = time.perf_counter()
    for _ in range(10):
        await suggest.suggestions(uid, HOME, role="rider")
    per_call_ms = (time.perf_counter() - t0) * 100
    print(f"suggestions with 300 trips: {per_call_ms:.1f} ms per call")
    assert per_call_ms < 50, f"suggestions took {per_call_ms:.1f} ms"

    plan = await db[history.TRIPS].find({"user_id": uid}).sort("started_at", -1).limit(300).explain()
    assert "IXSCAN" in str(plan["queryPlanner"]["winningPlan"])


async def test_suggestions_for_a_new_user_are_empty(client):
    h = auth((await login(client, "9000000004"))["token"])
    r = await client.get("/api/v1/me/suggestions", params={"lat": HOME[0], "lng": HOME[1]}, headers=h)
    assert r.status_code == 200 and r.json() == {"suggestions": []}
    assert (await client.get("/api/v1/me/suggestions", params={"lat": 1}, headers=h)).status_code == 422


# ------------------------------------------------------------------------------------ search + reverse


class FakeMappls:
    enabled = True

    def __init__(self):
        self.calls = {"autosuggest": 0, "resolve": 0, "reverse": 0}
        self.fail = False

    async def autosuggest(self, query, near):
        self.calls["autosuggest"] += 1
        if self.fail:
            raise MapplsUnavailable("down")
        return [
            {"name": "DLF Cyber Hub", "address": "DLF Cyber City, Gurugram, Haryana", "eloc": "CYB001",
             "kind": "poi", "distance_m": 1200},
            {"name": "Cyber Park", "address": "Sector 39, Gurugram", "eloc": "BAD999", "kind": "poi"},
            {"name": "Cyber Tower", "address": "Sector 30, Gurugram", "eloc": "TWR002", "kind": "poi",
             "lat": 28.47, "lng": 77.05},
        ]

    async def resolve(self, elocs):
        self.calls["resolve"] += 1
        return {"CYB001": (28.4951, 77.0889)} if "CYB001" in elocs else {}

    async def reverse(self, point):
        self.calls["reverse"] += 1
        if self.fail:
            raise MapplsUnavailable("down")
        return {"poi": "", "poi_dist": "", "street": "Basai Road", "street_dist": "7", "subLocality": "Prem Nagar 1",
                "locality": "Sector 7", "city": "Gurugram",
                "formatted_address": "Basai Road, Prem Nagar 1, Sector 7, Gurugram, Haryana. Pin-122001 (India)"}


class FakeProvider:
    points = [NamedPoint("Cyber City Metro", (28.4946, 77.0880), kind="station"),
              NamedPoint("Kandoli Chowk", (30.3962, 77.9667))]

    def points_near(self, point, radius_m):
        from app.engine.geo import haversine_m

        found = [(p, haversine_m(point, p.point)) for p in self.points]
        return sorted([x for x in found if x[1] <= radius_m], key=lambda x: x[1])


async def test_search_uses_mappls_resolves_coordinates_and_caches(client, monkeypatch):
    monkeypatch.setattr(routing, "_provider", FakeProvider())
    fake = FakeMappls()
    mappls.set_mappls_client(fake)
    session = await login(client, "9000000005")
    h = auth(session["token"])
    await client.post("/api/v1/me/places", json={"label": "Work", "name": "Cyber office", "lat": WORK[0],
                                                 "lng": WORK[1]}, headers=h)

    r = await client.get("/api/v1/places/search", params={"q": "cyber", "lat": 28.46, "lng": 77.03}, headers=h)
    assert r.status_code == 200, r.text
    out = r.json()
    assert [x["source"] for x in out] == ["saved", "mappls", "mappls", "local"]
    assert out[0]["name"] == "Work: Cyber office"
    hub = out[1]
    assert hub["name"] == "DLF Cyber Hub" and (hub["lat"], hub["lng"]) == (28.4951, 77.0889)
    assert hub["address"].startswith("DLF Cyber City") and hub["distance_m"] > 0 and hub["ref"] == "CYB001"
    assert "Cyber Park" not in [x["name"] for x in out]  # no coordinates: can't route there
    assert out[3]["name"] == "Cyber City Metro"

    await client.get("/api/v1/places/search", params={"q": "Cyber ", "lat": 28.4601, "lng": 77.0301}, headers=h)
    assert fake.calls == {"autosuggest": 1, "resolve": 1, "reverse": 0}  # same ~1 km cell: cached


async def test_search_falls_back_to_local_points_when_mappls_fails_or_is_off(client, monkeypatch):
    monkeypatch.setattr(routing, "_provider", FakeProvider())
    h = auth((await login(client, "9000000006"))["token"])
    # Tests have no Mappls keys: local named points only.
    r = await client.get("/api/v1/places/search", params={"q": "kandoli", "lat": 30.40, "lng": 77.96}, headers=h)
    assert [(x["name"], x["source"]) for x in r.json()] == [("Kandoli Chowk", "local")]

    fake = FakeMappls()
    fake.fail = True
    mappls.set_mappls_client(fake)
    r = await client.get("/api/v1/places/search", params={"q": "cyber city"}, headers=h)
    assert r.status_code == 200 and [x["source"] for x in r.json()] == ["local"]
    assert (await client.get("/api/v1/places/search", params={"q": ""}, headers=h)).status_code == 422


async def test_reverse_label_saved_then_mappls_cached_then_local(client, monkeypatch):
    monkeypatch.setattr(routing, "_provider", FakeProvider())
    fake = FakeMappls()
    mappls.set_mappls_client(fake)
    h = auth((await login(client, "9000000007"))["token"])
    await client.post("/api/v1/me/places", json={"label": "Home", "lat": HOME[0], "lng": HOME[1]}, headers=h)

    r = await client.get("/api/v1/places/reverse", params={"lat": HOME[0] + 0.0005, "lng": HOME[1]}, headers=h)
    assert r.json()["label"] == "Home" and r.json()["source"] == "saved"

    r = await client.get("/api/v1/places/reverse", params={"lat": 28.4595, "lng": 77.0266}, headers=h)
    assert r.json() == {"lat": 28.4595, "lng": 77.0266, "label": "Basai Road, Prem Nagar 1", "source": "mappls",
                        "address": "Basai Road, Prem Nagar 1, Sector 7, Gurugram, Haryana. Pin-122001 (India)"}
    await client.get("/api/v1/places/reverse", params={"lat": 28.45955, "lng": 77.02663}, headers=h)
    assert fake.calls["reverse"] == 1  # same ~50 m cell

    fake.fail = True
    r = await client.get("/api/v1/places/reverse", params={"lat": 28.4950, "lng": 77.0885}, headers=h)
    assert r.json()["label"] == "Near Cyber City Metro" and r.json()["source"] == "local"
    r = await client.get("/api/v1/places/reverse", params={"lat": 12.0, "lng": 77.0}, headers=h)
    assert r.json()["label"] is None and r.json()["source"] == "none"


async def test_reverse_caches_no_label_for_a_shorter_time(client, monkeypatch):
    monkeypatch.setattr(routing, "_provider", FakeProvider())
    fake = FakeMappls()
    mappls.set_mappls_client(fake)
    h = auth((await login(client, "9000000013"))["token"])
    labelled, empty = {"lat": 28.4595, "lng": 77.0266}, {"lat": 12.0, "lng": 77.0}
    await client.get("/api/v1/places/reverse", params=labelled, headers=h)

    async def nothing(point):
        fake.calls["reverse"] += 1
        return None  # Mappls found nothing here

    monkeypatch.setattr(fake, "reverse", nothing)
    for _ in range(2):
        r = await client.get("/api/v1/places/reverse", params=empty, headers=h)
        assert r.json()["label"] is None and r.json()["source"] == "none"
    assert fake.calls["reverse"] == 2  # one call for each cell: the miss is cached too

    later = time.monotonic() + search.REVERSE_MISS_CACHE_S + 1  # only the caches' clock moves on
    monkeypatch.setattr(ttl_cache, "time", SimpleNamespace(monotonic=lambda: later))
    await client.get("/api/v1/places/reverse", params=empty, headers=h)
    assert fake.calls["reverse"] == 3  # the miss expired after 10 min...
    assert (await client.get("/api/v1/places/reverse", params=labelled, headers=h)).json()["source"] == "mappls"
    assert fake.calls["reverse"] == 3  # ...a label is kept for 6 h


# ------------------------------------------------------------------------------------ Mappls client parsing


def _mock_client(monkeypatch, handler) -> MapplsClient:
    client = MapplsClient("REST-SECRET-KEY", "client-id-x", "client-secret-x")
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(client, "_client", lambda: http)
    return client


async def test_mappls_client_token_reuse_resolve_retry_and_no_key_in_logs(monkeypatch, caplog):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.host == "outpost.mappls.com":
            return httpx.Response(200, json={"access_token": "tok-123", "expires_in": 86399})
        if request.url.host == "atlas.mappls.com":
            assert request.headers["Authorization"] == "bearer tok-123"
            assert request.url.params["location"] == "28.460000,77.030000"
            return httpx.Response(200, json={"suggestedLocations": [
                {"placeName": "World Tech Park", "placeAddress": "Sector 30, Gurugram", "eLoc": "75N953",
                 "type": "POI", "distance": 2915}]})
        if "route_adv" in request.url.path:
            if "ZZZZZZ" in request.url.path:
                return httpx.Response(412, json={"msg": "Getting invalid elocs", "error": "ZZZZZZ"})
            return httpx.Response(200, json={"code": "Ok", "waypoints": [
                {"location": [77.055054, 28.464394]}, {"location": [77.041773, 28.467325]}]})
        if "rev_geocode" in request.url.path:
            raise httpx.ConnectTimeout("timed out", request=request)
        return httpx.Response(404)

    client = _mock_client(monkeypatch, handler)
    caplog.set_level(logging.DEBUG)
    out = await client.autosuggest("world tech", (28.46, 77.03))
    assert out == [{"name": "World Tech Park", "address": "Sector 30, Gurugram", "eloc": "75N953", "kind": "poi",
                    "distance_m": 2915}]
    await client.autosuggest("world tech", (28.46, 77.03))
    assert seen.count("/api/security/oauth/token") == 1  # token cached

    got = await client.resolve(["75N953", "ZZZZZZ", "3H1Z5P"])
    assert got == {"75N953": (28.464394, 77.055054), "3H1Z5P": (28.467325, 77.041773)}
    single = await client.resolve(["75N953"])
    assert single == {"75N953": (28.464394, 77.055054)}

    with pytest.raises(MapplsUnavailable):
        await client.reverse((28.46, 77.03))
    with pytest.raises(MapplsUnavailable):  # breaker: no call while cooling down
        await client.autosuggest("x", None)
    assert "REST-SECRET-KEY" not in caplog.text and "client-secret-x" not in caplog.text
    assert "REST-SECRET-KEY" not in repr(client)


async def test_mappls_odd_response_shape_falls_back_instead_of_500(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "outpost.mappls.com":
            return httpx.Response(200, json={"access_token": "tok-123", "expires_in": 86399})
        return httpx.Response(200, json=["not", "an", "object"])

    client = _mock_client(monkeypatch, handler)
    with pytest.raises(MapplsUnavailable):
        await client.autosuggest("odd", None)


class CountingProvider(FakeProvider):
    def __init__(self):
        self.calls = 0

    def points_near(self, point, radius_m):
        self.calls += 1
        return super().points_near(point, radius_m)


async def test_local_pool_is_read_once_per_cell_across_keystrokes(client, monkeypatch):
    provider = CountingProvider()
    monkeypatch.setattr(routing, "_provider", provider)
    h = auth((await login(client, "9000000008"))["token"])
    for q in ("cy", "cyb", "cyber", "cyber c"):
        r = await client.get("/api/v1/places/search", params={"q": q, "lat": 28.4946, "lng": 77.0880}, headers=h)
        assert [x["name"] for x in r.json()] == ["Cyber City Metro"]
    assert provider.calls == 1


async def test_slow_mappls_search_answers_within_budget_and_trips_the_breaker(client, monkeypatch):
    monkeypatch.setattr(routing, "_provider", FakeProvider())
    monkeypatch.setattr(search, "REMOTE_BUDGET_S", 0.3)
    slow = MapplsClient("REST-SECRET-KEY", "client-id-x", "client-secret-x")
    token_calls = []

    async def slow_token():  # each Mappls call is within its own timeout, but together they're too slow
        token_calls.append(1)
        await asyncio.sleep(5)

    monkeypatch.setattr(slow, "_bearer", slow_token)
    mappls.set_mappls_client(slow)
    h = auth((await login(client, "9000000014"))["token"])
    await client.post("/api/v1/me/places", json={"label": "Cyber gym", "lat": WORK[0], "lng": WORK[1]}, headers=h)

    t0 = time.perf_counter()
    r = await client.get("/api/v1/places/search", params={"q": "cyber", "lat": 28.46, "lng": 77.03}, headers=h)
    assert time.perf_counter() - t0 < 2
    assert r.status_code == 200 and [x["source"] for x in r.json()] == ["saved", "local"]
    r = await client.get("/api/v1/places/search", params={"q": "metro", "lat": 28.46, "lng": 77.03}, headers=h)
    assert [x["source"] for x in r.json()] == ["local"] and len(token_calls) == 1  # breaker: Mappls not called
    with pytest.raises(MapplsUnavailable):
        await slow.autosuggest("cyber", None)


def test_disabled_without_keys():
    assert not MapplsClient("", "", "").enabled


# ------------------------------------------------------------------------------------ trips, trails, privacy


class ConsentingSim(Sim):
    """Recording is opt-in: these simulated users accepted the one-line notice at login."""

    async def _user(self, name: str):
        _, token = await super()._user(name)
        r = await self.client.patch("/api/v1/me", json={"data_consent": True}, headers=auth(token))
        assert r.status_code == 200, r.text
        return r.json(), token


@pytest.fixture
def sim(client, clock, monkeypatch):
    return ConsentingSim(client, clock, monkeypatch)


async def _stopped(pilot):
    return pilot.mode == "stopped"


async def test_trips_trails_and_shared_distance_end_to_end(sim, client):
    rider = await sim.rider("Riya", at_m=RIDER_AT)
    pilot = await sim.pilot("Arjun", at_m=1000)
    rtrip = await db[history.TRIPS].find_one({"ref_id": rider.wait_id}, {"_id": 0})
    assert rtrip["role"] == "rider" and rtrip["outcome"] == "open" and rtrip["destination"]["name"] == "UPES Bidholi"
    assert rtrip["origin"]["lat"] and 0 <= rtrip["local_hour"] < 24 and 0 <= rtrip["weekday"] <= 6
    ptrip = await db[history.TRIPS].find_one({"ref_id": pilot.session_id}, {"_id": 0})
    assert ptrip["role"] == "pilot" and ptrip["vehicle_type"] == "bike" and ptrip["route_m"] > 1000

    await sim.step()
    pilot.stop_at(RIDER_AT)
    await sim.run(400, until=lambda: _stopped(pilot))
    await sim.run(6)
    r = await pilot.accept_open_offer()
    assert r.status_code == 200, r.text
    ride_id = r.json()["id"]
    await sim.step()
    r = await rider.post(f"/rider/waits/{rider.wait_id}/fixes", {"fix": {"lat": 30.39, "lng": 77.96, "acc": 9}})
    assert r.status_code == 200
    pin = (await rider.ride())["meet_pin"]
    assert (await pilot.ride_event(ride_id, "met", pin)).status_code == 200
    assert (await pilot.ride_event(ride_id, "start")).status_code == 200
    pilot.resume()
    await sim.run(1500 / (pilot.speed_kmh / 3.6) + 1)
    assert (await pilot.ride_event(ride_id, "end")).json()["state"] == "ended"
    # The rider's trip is final as soon as the ride ends: no sync, the pilot is still Live.
    assert pilot.live and (await db.pilot_sessions.find_one({"id": pilot.session_id}))["state"] == "active"
    rtrip = await db[history.TRIPS].find_one({"ref_id": rider.wait_id}, {"_id": 0})
    assert rtrip["outcome"] == "ride_completed" and rtrip["ended_at"] is not None
    assert rtrip["rides_completed"] == 1 and 1300 <= rtrip["shared_distance_m"] <= 1700
    if pilot.live:
        assert (await pilot.post(f"/pilot/sessions/{pilot.session_id}/end")).status_code == 200

    rtrip = await db[history.TRIPS].find_one({"ref_id": rider.wait_id}, {"_id": 0})
    ptrip = await db[history.TRIPS].find_one({"ref_id": pilot.session_id}, {"_id": 0})
    assert rtrip["outcome"] == "ride_completed" and rtrip["rides_completed"] == 1
    assert 1300 <= rtrip["shared_distance_m"] <= 1700 and rtrip["rides"][0]["id"] == ride_id
    assert ptrip["outcome"] in ("pilot_ended", "arrived") and ptrip["shared_distance_m"] == rtrip["shared_distance_m"]
    assert ptrip["ended_at"] is not None

    pilot_fixes = await db[history.TRAILS].count_documents({"user_id": pilot.id, "role": "pilot"})
    rider_fixes = await db[history.TRAILS].count_documents({"user_id": rider.id, "role": "rider"})
    assert pilot_fixes > 50 and rider_fixes == 2  # start position + one live fix

    # Speed metrics from the event log.
    rows = await metrics.load_speed_rows(datetime.utcnow() - timedelta(days=1))
    row = next(r for r in rows if r["wait_id"] == rider.wait_id)
    assert row["offers"] >= 1 and row["rides_attempted"] == 1 and row["outcome"] == "ride_completed"
    for col in ("ready_to_first_offer_s", "offer_to_accept_s", "at_point_to_met_s", "met_to_end_s", "ready_to_met_s"):
        assert row[col] is not None and row[col] >= 0, col
    assert 1.3 <= row["shared_distance_km"] <= 1.7

    # Trip history is the owner's alone.
    mine = (await rider.get("/me/trips")).json()["trips"]
    assert [t["ref_id"] for t in mine] == [rider.wait_id]
    assert all(t["user_id"] == pilot.id for t in (await pilot.get("/me/trips")).json()["trips"])


async def test_cancelled_wait_outcome_and_consent_opt_out(sim):
    rider = await sim.rider("Riya", at_m=RIDER_AT)
    assert (await rider.post(f"/rider/waits/{rider.wait_id}/cancel")).status_code == 200
    t = await db[history.TRIPS].find_one({"ref_id": rider.wait_id})
    assert t["outcome"] == "rider_cancelled" and t["ended_at"] is not None

    r = await sim.client.patch("/api/v1/me", json={"data_consent": True}, headers=rider.headers)
    assert r.json()["data_consent"] is True and r.json()["data_consent_at"]
    r = await sim.client.patch("/api/v1/me", json={"data_consent": False}, headers=rider.headers)
    assert r.json()["data_consent"] is False and r.json()["data_consent_at"] is None

    here = ROAD.point_at(RIDER_AT)
    r = await rider.post("/rider/waits", {"location": {"lat": here[0], "lng": here[1]},
                                          "destination": {"lat": BIDHOLI[0], "lng": BIDHOLI[1], "name": "UPES"}})
    assert r.status_code == 200, r.text
    assert await db[history.TRIPS].count_documents({"ref_id": r.json()["id"]}) == 0
    assert await db[history.TRAILS].count_documents({"ref_id": r.json()["id"]}) == 0


async def test_users_who_never_answered_are_not_recorded(client, clock, monkeypatch):
    plain = Sim(client, clock, monkeypatch)  # nobody answers the consent notice
    rider = await plain.rider("Riya", at_m=RIDER_AT)
    pilot = await plain.pilot("Arjun", at_m=1000)
    assert (await rider.get("/me")).json()["data_consent"] is None
    await plain.run(9)
    r = await rider.post(f"/rider/waits/{rider.wait_id}/fixes", {"fix": {"lat": 30.39, "lng": 77.96, "acc": 9}})
    assert r.status_code == 200
    for uid in (rider.id, pilot.id):
        assert await db[history.TRIPS].count_documents({"user_id": uid}) == 0
        assert await db[history.TRAILS].count_documents({"user_id": uid}) == 0
    assert (await rider.get("/me/trips")).json() == {"trips": []}

    # Accepting starts recording from the next trip on.
    assert (await client.patch("/api/v1/me", json={"data_consent": True}, headers=rider.headers)).status_code == 200
    assert (await rider.post(f"/rider/waits/{rider.wait_id}/cancel")).status_code == 200
    here = ROAD.point_at(RIDER_AT)
    r = await rider.post("/rider/waits", {"location": {"lat": here[0], "lng": here[1]},
                                          "destination": {"lat": BIDHOLI[0], "lng": BIDHOLI[1], "name": "UPES"}})
    assert r.status_code == 200, r.text
    assert await db[history.TRIPS].count_documents({"user_id": rider.id}) == 1
    assert await db[history.TRAILS].count_documents({"ref_id": r.json()["id"]}) == 1


async def test_no_show_closes_the_riders_trip_immediately(sim):
    rider = await sim.rider("Riya", at_m=RIDER_AT, standoff_m=150)
    pilot = await sim.pilot("Arjun", at_m=RIDER_AT - 2000)
    await sim.step()
    pickup = (await rider.wait())["pickup"]
    pilot.stop_at(ROAD.project((pickup["lat"], pickup["lng"])).s)
    await sim.run(400, until=lambda: _stopped(pilot))
    await sim.run(6)
    r = await pilot.accept_open_offer()
    assert r.status_code == 200, r.text
    await sim.step()
    assert (await rider.ride())["state"] == "at_point"
    await sim.run(93)
    r = await pilot.ride_event(r.json()["id"], "no_show")
    assert r.status_code == 200 and r.json()["cancel_reason"] == "no_show_rider"
    t = await db[history.TRIPS].find_one({"ref_id": rider.wait_id})
    assert t["outcome"] == "no_show_rider" and t["ended_at"] is not None and t["rides"][0]["state"] == "cancelled"


async def test_expired_wait_outcome(sim):
    rider = await sim.rider("Riya", at_m=RIDER_AT)
    sim.clock.advance(31 * 60)
    from app.interception import matcher

    await matcher.tick()
    t = await db[history.TRIPS].find_one({"ref_id": rider.wait_id})
    assert t["outcome"] == "expired"


async def test_delete_my_data_wipes_only_the_callers_data(sim):
    a = await sim.rider("Asha", at_m=RIDER_AT)
    b = await sim.rider("Bina", at_m=RIDER_AT + 200)
    for r in (a, b):
        await sim.client.post("/api/v1/me/places", json={"label": "Home", "lat": HOME[0], "lng": HOME[1]},
                              headers=r.headers)
    r = await sim.client.delete("/api/v1/me/data", headers=a.headers)
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "deleted": {"location_trails": 1, "trips": 1, "saved_places": 1}}
    for coll in (history.TRIPS, history.TRAILS, history.SAVED_PLACES):
        assert await db[coll].count_documents({"user_id": a.id}) == 0
        assert await db[coll].count_documents({"user_id": b.id}) == 1
    assert (await sim.client.delete("/api/v1/me/data")).status_code == 401


async def test_trail_ttl_index_is_180_days(client):
    info = await db[history.TRAILS].index_information()
    assert info[history.TRAIL_TTL_INDEX]["expireAfterSeconds"] == 180 * 86400
    trips = await db[history.TRIPS].index_information()
    assert any(v.get("unique") and v["key"] == [("ref_id", 1)] for v in trips.values())


# ------------------------------------------------------------------------------------ metrics (pure)


def test_speed_rows_from_events():
    t0 = datetime(2026, 12, 7, 3, 0, 0)  # Monday 08:30 IST

    def ev(type_, s, entity_id=None, **data):
        return {"type": type_, "ts": t0 + timedelta(seconds=s), "entity_id": entity_id, "actor_id": "u1",
                "data": data}

    events = [
        ev("rider.ready", 0, "w1"),
        ev("intercept.offered", 20, "i1", wait_id="w1"),
        ev("intercept.offered", 25, "i2", wait_id="w1"),
        ev("intercept.confirmed", 50, "i1", wait_id="w1", ride_id="r1"),  # cancelled later
        ev("intercept.confirmed", 140, "i2", wait_id="w1", ride_id="r2"),
        ev("ride.at_point", 200, "r2"),
        ev("ride.met", 230, "r2"),
        ev("ride.ended", 900, "r2"),
        ev("rider.ready", 1000, "w2"),
    ]
    rows = metrics.speed_rows(events, {"w1": {"closed_reason": "ride_completed"}, "w2": {"state": "ready"}},
                              {"r2": {"state": "ended", "shared_distance_km": 6.4, "vehicle_type": "car"}})
    w1, w2 = rows
    assert (w1["ready_to_first_offer_s"], w1["offer_to_accept_s"], w1["accept_to_at_point_s"],
            w1["at_point_to_met_s"], w1["met_to_end_s"], w1["ready_to_met_s"]) == (20, 30, 60, 30, 670, 230)
    assert w1["rides_attempted"] == 2 and w1["offers"] == 2 and w1["shared_distance_km"] == 6.4
    assert w1["local_hour"] == 8.5 and w1["weekday"] == 0
    assert w2["ready_to_first_offer_s"] is None and w2["outcome"] == "ready"
