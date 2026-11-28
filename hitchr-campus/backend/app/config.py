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
    )
    s.validate()
    return s
