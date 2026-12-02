"""Application factory.

    uvicorn server:app            (server.py re-exports `app` from here)

Mounted routers:
    /api/v1/auth/*, /api/v1/me*   authenticated (JWT), the new surface
    /api/v1/ws?token=             authenticated WebSocket
    /api/health, /api/            always
    /api/live/*, legacy campus    only when settings.enable_legacy_api (unauthenticated, frozen)
    /api/debug/*, reset, seed     only when settings.enable_dev_endpoints (never in prod)
    /field                        field-test web client, only when settings.enable_field_client (never in prod)
"""
import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI, HTTPException
from starlette.middleware.cors import CORSMiddleware

from app.auth.firebase import set_firebase_verifier
from app.auth.otp import ensure_otp_indexes
from app.auth.router import router as auth_router
from app.clock import SystemClock, set_clock
from app.config import Settings, load_settings, set_settings
from app.db import db
from app.events import ensure_event_indexes
from app.field.router import router as field_router
from app.interception import api as interception_api
from app.interception import matcher
from app.legacy import campus as legacy_campus
from app.legacy import dev as legacy_dev
from app.legacy import live as legacy_live
from app.places import history as places_history
from app.places.router import router as places_router
from app.realtime import ws_router
from app.v1.me import router as me_router

logger = logging.getLogger(__name__)

SWEEP_INTERVAL_SECONDS = 1.0


async def _ensure_indexes() -> None:
    for name, fn in (
        ("users", lambda: db.users.create_index("phone", unique=True, sparse=True)),
        ("users_id", lambda: db.users.create_index("id")),
        ("events", ensure_event_indexes),
        ("otp", ensure_otp_indexes),
        ("live", legacy_live.ensure_live_indexes),
        ("interception", matcher.ensure_indexes),
        ("places", places_history.ensure_indexes),
    ):
        try:
            await fn()
        except Exception as e:
            # Don't take the API down for an index problem on an old dev DB; make it loud.
            logger.error("Index setup failed for %s: %s", name, e)


async def _sweeper_loop() -> None:
    """Legacy live sweep every second; the interception matcher every MATCH_INTERVAL_S."""
    loop = asyncio.get_running_loop()
    next_match = 0.0
    while True:
        try:
            await legacy_live.sweep_once()
            if loop.time() >= next_match:
                next_match = loop.time() + matcher.MATCH_INTERVAL_S
                await matcher.tick()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Background tick failed")
        await asyncio.sleep(SWEEP_INTERVAL_SECONDS)


def create_app(settings: Settings | None = None, clock=None) -> FastAPI:
    settings = settings or load_settings()
    settings.validate()
    set_settings(settings)
    set_clock(clock or SystemClock())
    set_firebase_verifier(None)  # rebuilt lazily from these settings

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db.bind(settings.mongo_url, settings.db_name)
        await _ensure_indexes()
        sweeper = asyncio.create_task(_sweeper_loop()) if settings.start_background_tasks else None
        logger.info(
            "Hitchr API up (env=%s, legacy=%s, dev_endpoints=%s, field_client=%s, field_key=%s)",
            settings.env, settings.enable_legacy_api, settings.enable_dev_endpoints,
            settings.enable_field_client, "set" if settings.field_access_key else "unset",
        )
        try:
            yield
        finally:
            if sweeper:
                sweeper.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await sweeper
            db.close()

    app = FastAPI(title="Hitchr API", lifespan=lifespan)

    api = APIRouter(prefix="/api")

    @api.get("/")
    async def root():
        return {"message": "Hitchr Campus MVP v0 - Travel Together 🚗"}

    @api.get("/health")
    async def health():
        try:
            await db.client.admin.command("ping")
            return {"status": "ok", "mongo": "connected", "env": settings.env}
        except Exception as e:
            logger.error("Health check failed: %s", e)
            raise HTTPException(status_code=503, detail="MongoDB unreachable")

    v1 = APIRouter(prefix="/v1")
    v1.include_router(auth_router)
    v1.include_router(me_router)
    v1.include_router(interception_api.router)
    v1.include_router(places_router)
    api.include_router(v1)

    if settings.enable_legacy_api:
        api.include_router(legacy_campus.router)
        api.include_router(legacy_live.router)
    if settings.enable_dev_endpoints:
        api.include_router(legacy_dev.router)

    app.include_router(api)
    app.include_router(ws_router)
    if settings.enable_field_client:
        app.include_router(field_router)

    app.add_middleware(
        CORSMiddleware,
        allow_credentials=settings.cors_origins != ["*"],
        allow_origins=settings.cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    return app
