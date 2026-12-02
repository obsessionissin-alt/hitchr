"""Runtime settings, read from environment (.env supported).

ENV controls safe defaults:
  dev  - local development: dev OTP codes returned in responses, legacy + dev endpoints on
  test - automated tests: same as dev
  prod - real users: dev OTP forbidden, dev endpoints off, JWT_SECRET required
"""
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

from dotenv import load_dotenv

logger = logging.getLogger(__name__)

BACKEND_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BACKEND_DIR / ".env")

_DEV_JWT_SECRET = "dev-only-insecure-secret-change-me"
TRAIL_RETENTION_DAYS = 180  # GPS trail retention (founder-approved 2026-12-03)


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Settings:
    env: str = "dev"
    mongo_url: str = "mongodb://localhost:27017"
    db_name: str = "hitchr_campus"
    jwt_secret: str = _DEV_JWT_SECRET
    jwt_ttl_days: int = 30
    otp_provider: str = "dev"  # dev | firebase
    firebase_project_id: str = ""
    otp_ttl_seconds: int = 300
    otp_max_attempts: int = 5
    otp_max_requests_per_window: int = 3
    otp_request_window_seconds: int = 600
    enable_dev_endpoints: bool = True
    enable_legacy_api: bool = True
    start_background_tasks: bool = True
    cors_origins: List[str] = field(default_factory=lambda: ["*"])
    # Field-test web client at GET /field. None = default: on outside prod, off in prod.
    enable_field_client: Optional[bool] = None
    # When set, POST /api/v1/auth/otp/request must carry this access_key (public test tunnels),
    # and POST /api/v1/auth/firebase is switched off (404).
    field_access_key: Optional[str] = None
    # Mappls (place search / reverse geocode), server-side only. Empty = off (local places only).
    mappls_rest_key: str = field(default="", repr=False)
    mappls_client_id: str = field(default="", repr=False)
    mappls_client_secret: str = field(default="", repr=False)
    # GPS fixes in location_trails are deleted this long after they were recorded (TTL index).
    trail_retention_days: int = TRAIL_RETENTION_DAYS

    def __post_init__(self) -> None:
        if self.enable_field_client is None:
            self.enable_field_client = self.env != "prod"
        if not self.field_access_key:
            self.field_access_key = None

    @property
    def is_prod(self) -> bool:
        return self.env == "prod"

    @property
    def expose_dev_otp(self) -> bool:
        """Return OTP codes in API responses (never in prod)."""
        return self.otp_provider == "dev" and not self.is_prod

    def validate(self) -> None:
        if self.env not in ("dev", "test", "prod"):
            raise ValueError(f"ENV must be dev|test|prod, got {self.env!r}")
        if self.otp_provider not in ("dev", "firebase"):
            raise ValueError(f"OTP_PROVIDER must be dev|firebase, got {self.otp_provider!r}")
        if self.otp_provider == "firebase" and not self.firebase_project_id:
            raise ValueError("FIREBASE_PROJECT_ID is required when OTP_PROVIDER=firebase")
        if self.is_prod:
            if self.jwt_secret == _DEV_JWT_SECRET or len(self.jwt_secret) < 32:
                raise ValueError("JWT_SECRET must be set (>=32 chars) in prod")
            if self.otp_provider == "dev":
                raise ValueError("OTP_PROVIDER=dev is not allowed in prod")
            if self.enable_dev_endpoints:
                raise ValueError("ENABLE_DEV_ENDPOINTS must be false in prod")
            if self.enable_field_client:
                raise ValueError("ENABLE_FIELD_CLIENT must be false in prod")
        elif self.jwt_secret == _DEV_JWT_SECRET:
            logger.warning("Using the built-in dev JWT secret. Never use this outside local dev.")


ROUTERS = ("corridor", "hybrid")
DEFAULT_ROUTER_HOME = Path.home() / ".hitchr-dev" / "router"  # GraphHopper graph, OSM cut, road tiles


@dataclass
class RoutingSettings:
    """Which routing provider serves the engine (app.engine.routing.get_routing_provider).

    corridor - the curated networks only (UPES, Gurugram Sector 43); tests and the default
    hybrid   - anywhere in Delhi NCR and Dehradun: GraphHopper + road tiles (scripts/setup_router.ps1)
    """
    provider: str = "corridor"
    graphhopper_url: str = "http://127.0.0.1:8989"
    router_home: Path = DEFAULT_ROUTER_HOME
    tiles_path: Optional[Path] = None  # default: <router_home>/tiles/tiles.sqlite
    profile: str = "car"  # GraphHopper profile when the caller names none (car | two_wheeler)

    def __post_init__(self) -> None:
        if self.tiles_path is None:
            self.tiles_path = Path(self.router_home) / "tiles" / "tiles.sqlite"


def load_routing_settings() -> RoutingSettings:
    """From HITCHR_ROUTER, GRAPHHOPPER_URL, HITCHR_ROUTER_HOME, HITCHR_TILES, HITCHR_ROUTE_PROFILE.
    Readable without create_app(): the routing provider is built lazily, also in scripts and tests."""
    provider = os.environ.get("HITCHR_ROUTER", "corridor").strip().lower() or "corridor"
    if provider not in ROUTERS:
        logger.warning("HITCHR_ROUTER=%r is not one of %s; using corridor", provider, "|".join(ROUTERS))
        provider = "corridor"
    home = Path(os.environ.get("HITCHR_ROUTER_HOME", "").strip() or DEFAULT_ROUTER_HOME)
    tiles = os.environ.get("HITCHR_TILES", "").strip()
    return RoutingSettings(
        provider=provider,
        graphhopper_url=os.environ.get("GRAPHHOPPER_URL", "").strip() or "http://127.0.0.1:8989",
        router_home=home,
        tiles_path=Path(tiles) if tiles else None,
        profile=os.environ.get("HITCHR_ROUTE_PROFILE", "").strip() or "car",
    )


_settings: Settings | None = None


def set_settings(s: Settings) -> None:
    global _settings
    _settings = s


def get_settings() -> Settings:
    if _settings is None:
        raise RuntimeError("Settings not initialised; call create_app() first")
    return _settings


def load_settings() -> Settings:
    env = os.environ.get("ENV", "dev").strip().lower()
    non_prod = env != "prod"
    origins = os.environ.get("CORS_ORIGINS", "*")
    s = Settings(
        env=env,
        mongo_url=os.environ.get("MONGO_URL", "mongodb://localhost:27017"),
        db_name=os.environ.get("DB_NAME", "hitchr_campus"),
        jwt_secret=os.environ.get("JWT_SECRET", _DEV_JWT_SECRET),
        jwt_ttl_days=int(os.environ.get("JWT_TTL_DAYS", "30")),
        otp_provider=os.environ.get("OTP_PROVIDER", "dev").strip().lower(),
        firebase_project_id=os.environ.get("FIREBASE_PROJECT_ID", "").strip(),
        enable_dev_endpoints=_bool("ENABLE_DEV_ENDPOINTS", non_prod),
        enable_legacy_api=_bool("ENABLE_LEGACY_API", non_prod),
        cors_origins=[o.strip() for o in origins.split(",") if o.strip()],
        enable_field_client=_bool("ENABLE_FIELD_CLIENT", non_prod),
        field_access_key=os.environ.get("FIELD_ACCESS_KEY", "").strip() or None,
        mappls_rest_key=os.environ.get("MAPPLS_REST_KEY", "").strip(),
        mappls_client_id=os.environ.get("MAPPLS_CLIENT_ID", "").strip(),
        mappls_client_secret=os.environ.get("MAPPLS_CLIENT_SECRET", "").strip(),
        trail_retention_days=int(os.environ.get("TRAIL_RETENTION_DAYS", str(TRAIL_RETENTION_DAYS))),
    )
    s.validate()
    return s
