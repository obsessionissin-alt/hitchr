import pytest

from app.auth.otp import normalize_phone
from app.config import Settings
from tests.conftest import auth, login


@pytest.mark.parametrize(
    "raw",
    ["9876543210", "+919876543210", "919876543210", "09876543210", "98765 43210", "+91-98765-43210"],
)
def test_normalize_phone_accepts_indian_mobiles(raw):
    assert normalize_phone(raw) == "+919876543210"


@pytest.mark.parametrize("raw", ["", "12345", "5876543210", "+14155552671", "98765432101", "abcdefghij"])
def test_normalize_phone_rejects_invalid(raw):
    with pytest.raises(ValueError):
        normalize_phone(raw)


async def test_login_creates_user_then_reuses_it(client):
    first = await login(client)
    assert first["is_new"] is True
    assert first["user"]["phone"] == "+919876543210"
    assert first["user"]["campus_verified"] is False  # verification is earned, never defaulted
    assert first["user"]["profile_complete"] is False

    second = await login(client)
    assert second["is_new"] is False
    assert second["user"]["id"] == first["user"]["id"]


async def test_wrong_code_then_lockout(client):
    r = await client.post("/api/v1/auth/otp/request", json={"phone": "9876543210"})
    code = r.json()["dev_code"]
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(5):
        r = await client.post("/api/v1/auth/otp/verify", json={"phone": "9876543210", "code": wrong})
        assert r.status_code == 400
    # Even the right code is refused once attempts are exhausted.
    r = await client.post("/api/v1/auth/otp/verify", json={"phone": "9876543210", "code": code})
    assert r.status_code == 429


async def test_code_expires(client, clock):
    r = await client.post("/api/v1/auth/otp/request", json={"phone": "9876543210"})
    code = r.json()["dev_code"]
    clock.advance(301)
    r = await client.post("/api/v1/auth/otp/verify", json={"phone": "9876543210", "code": code})
    assert r.status_code == 400


async def test_code_cannot_be_reused(client):
    r = await client.post("/api/v1/auth/otp/request", json={"phone": "9876543210"})
    code = r.json()["dev_code"]
    assert (await client.post("/api/v1/auth/otp/verify", json={"phone": "9876543210", "code": code})).status_code == 200
    r = await client.post("/api/v1/auth/otp/verify", json={"phone": "9876543210", "code": code})
    assert r.status_code == 400


async def test_otp_request_rate_limit(client, clock):
    for _ in range(3):
        assert (await client.post("/api/v1/auth/otp/request", json={"phone": "9876543210"})).status_code == 200
    assert (await client.post("/api/v1/auth/otp/request", json={"phone": "9876543210"})).status_code == 429
    clock.advance(601)
    assert (await client.post("/api/v1/auth/otp/request", json={"phone": "9876543210"})).status_code == 200


async def test_invalid_phone_rejected(client):
    r = await client.post("/api/v1/auth/otp/request", json={"phone": "12345"})
    assert r.status_code == 400


async def test_me_requires_valid_token(client, clock):
    assert (await client.get("/api/v1/me")).status_code == 401
    assert (await client.get("/api/v1/me", headers=auth("garbage"))).status_code == 401

    session = await login(client)
    r = await client.get("/api/v1/me", headers=auth(session["token"]))
    assert r.status_code == 200
    assert r.json()["id"] == session["user"]["id"]

    clock.advance(31 * 24 * 3600)  # past the 30-day token TTL
    assert (await client.get("/api/v1/me", headers=auth(session["token"]))).status_code == 401


async def test_token_signed_with_other_secret_rejected(client):
    import jwt

    forged = jwt.encode({"sub": "someone", "iss": "hitchr", "exp": 9999999999}, "not-the-secret", algorithm="HS256")
    assert (await client.get("/api/v1/me", headers=auth(forged))).status_code == 401


async def test_update_profile(client):
    session = await login(client)
    h = auth(session["token"])
    r = await client.patch("/api/v1/me", headers=h, json={"name": "  Aarav  ", "college": "IIT Delhi"})
    assert r.status_code == 200
    body = r.json()
    assert body["name"] == "Aarav"
    assert body["profile_complete"] is True

    assert (await client.patch("/api/v1/me", headers=h, json={"avatar": "http://insecure"})).status_code == 400
    assert (await client.patch("/api/v1/me", headers=h, json={"name": ""})).status_code == 422


async def test_login_is_recorded_in_event_log(client):
    session = await login(client)
    from app.db import db

    types = [e["type"] async for e in db.events.find({"actor_id": session["user"]["id"]})]
    assert "user.created" in types and "user.signed_in" in types


def test_prod_settings_refuse_unsafe_config():
    with pytest.raises(ValueError):
        Settings(env="prod", otp_provider="dev", enable_dev_endpoints=False, jwt_secret="x" * 40).validate()
    with pytest.raises(ValueError):
        Settings(env="prod", otp_provider="firebase", firebase_project_id="hitchr-x",
                 enable_dev_endpoints=False).validate()  # default dev secret
    with pytest.raises(ValueError):
        Settings(env="prod", otp_provider="firebase", firebase_project_id="hitchr-x",
                 enable_dev_endpoints=True, jwt_secret="x" * 40).validate()
    with pytest.raises(ValueError):
        Settings(env="prod", otp_provider="firebase", enable_dev_endpoints=False, jwt_secret="x" * 40).validate()
    ok = Settings(env="prod", otp_provider="firebase", firebase_project_id="hitchr-x",
                  enable_dev_endpoints=False, jwt_secret="x" * 40)
    ok.validate()
    assert ok.expose_dev_otp is False
