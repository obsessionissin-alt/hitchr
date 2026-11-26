"""Test fixtures.

Requires a MongoDB reachable at MONGO_TEST_URL (default mongodb://127.0.0.1:27018).
Each test gets its own throwaway database and a FakeClock, and background tasks are off
(tests call the sweeper explicitly so timing is deterministic).
"""
import os
import uuid
from datetime import datetime

import httpx
import pytest

from app.clock import FakeClock
from app.config import Settings
from app.main import create_app

MONGO_TEST_URL = os.environ.get("MONGO_TEST_URL", "mongodb://127.0.0.1:27018")


def make_settings(**overrides) -> Settings:
    base = dict(
        env="test",
        mongo_url=MONGO_TEST_URL,
        db_name=f"hitchr_test_{uuid.uuid4().hex[:10]}",
        start_background_tasks=False,
    )
    base.update(overrides)
    return Settings(**base)


@pytest.fixture
def clock():
    # Start at real "now": Mongo's TTL monitor uses real time, so a clock in the past
    # would let it purge test documents mid-test.
    return FakeClock(datetime.utcnow().replace(microsecond=0))


@pytest.fixture
async def app_ctx(clock):
    settings = make_settings()
    app = create_app(settings, clock=clock)
    async with app.router.lifespan_context(app):
        from app.db import db

        try:
            yield app
        finally:
            await db.client.drop_database(settings.db_name)


@pytest.fixture
async def client(app_ctx):
    transport = httpx.ASGITransport(app=app_ctx)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def login(client: httpx.AsyncClient, phone: str = "9876543210") -> dict:
    r = await client.post("/api/v1/auth/otp/request", json={"phone": phone})
    assert r.status_code == 200, r.text
    code = r.json()["dev_code"]
    r = await client.post("/api/v1/auth/otp/verify", json={"phone": phone, "code": code})
    assert r.status_code == 200, r.text
    return r.json()


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}
