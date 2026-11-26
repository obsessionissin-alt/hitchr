"""Phone OTP challenges.

Codes are stored only as HMAC hashes. Providers deliver the code:
  dev  - logs it (and the API returns it in non-prod). Never allowed in prod.
  sms  - TODO(M1/P0): real SMS gateway (MSG91 or similar; needs DLT registration in India),
         or switch to Firebase Phone Auth (client verifies, server checks Firebase ID token).
"""
import hashlib
import hmac
import logging
import re
import secrets
from datetime import timedelta
from typing import Optional

from bson import ObjectId

from app.clock import now
from app.config import get_settings
from app.db import db

logger = logging.getLogger(__name__)

_INDIA_MOBILE = re.compile(r"^[6-9]\d{9}$")


class OtpError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def normalize_phone(raw: str) -> str:
    """Normalise an Indian mobile number to E.164 (+91XXXXXXXXXX). Raises ValueError."""
    digits = re.sub(r"[\s\-()]", "", raw or "")
    if digits.startswith("+91"):
        digits = digits[3:]
    elif digits.startswith("91") and len(digits) == 12:
        digits = digits[2:]
    elif digits.startswith("0") and len(digits) == 11:
        digits = digits[1:]
    if not _INDIA_MOBILE.match(digits):
        raise ValueError("Enter a valid 10-digit Indian mobile number")
    return "+91" + digits


def _hash_code(phone: str, code: str) -> str:
    key = get_settings().jwt_secret.encode()
    return hmac.new(key, f"{phone}:{code}".encode(), hashlib.sha256).hexdigest()


async def _deliver(phone: str, code: str) -> None:
    provider = get_settings().otp_provider
    if provider == "dev":
        logger.info("[DEV OTP] %s -> %s", phone, code)
        return
    raise OtpError(503, f"OTP provider '{provider}' is not configured yet")


async def request_otp(phone: str) -> Optional[str]:
    """Create a challenge and deliver it. Returns the code only when it may be exposed (dev)."""
    s = get_settings()
    t = now()
    window_start = t - timedelta(seconds=s.otp_request_window_seconds)
    recent = await db.otp_challenges.count_documents({"phone": phone, "created_at": {"$gte": window_start}})
    if recent >= s.otp_max_requests_per_window:
        raise OtpError(429, "Too many OTP requests. Try again in a few minutes.")

    code = f"{secrets.randbelow(1_000_000):06d}"
    await db.otp_challenges.insert_one(
        {
            "id": str(ObjectId()),
            "phone": phone,
            "code_hash": _hash_code(phone, code),
            "attempts": 0,
            "consumed": False,
            "created_at": t,
            "expires_at": t + timedelta(seconds=s.otp_ttl_seconds),
            # TTL purge happens a day later so rate limiting still sees recent requests.
            "purge_at": t + timedelta(days=1),
        }
    )
    await _deliver(phone, code)
    return code if s.expose_dev_otp else None


async def verify_otp(phone: str, code: str) -> None:
    """Consume the latest live challenge for this phone, or raise OtpError."""
    s = get_settings()
    t = now()
    challenge = await db.otp_challenges.find_one(
        {"phone": phone, "consumed": False, "expires_at": {"$gt": t}},
        sort=[("created_at", -1)],
    )
    if not challenge:
        raise OtpError(400, "Code expired or not requested. Request a new code.")
    if challenge["attempts"] >= s.otp_max_attempts:
        raise OtpError(429, "Too many wrong attempts. Request a new code.")

    # Count the attempt atomically before comparing (limits brute force under concurrency).
    await db.otp_challenges.update_one({"id": challenge["id"]}, {"$inc": {"attempts": 1}})
    if not hmac.compare_digest(challenge["code_hash"], _hash_code(phone, (code or "").strip())):
        raise OtpError(400, "Incorrect code.")

    consumed = await db.otp_challenges.update_one(
        {"id": challenge["id"], "consumed": False}, {"$set": {"consumed": True, "consumed_at": t}}
    )
    if consumed.modified_count != 1:
        raise OtpError(400, "Code already used. Request a new code.")


async def ensure_otp_indexes() -> None:
    await db.otp_challenges.create_index([("phone", 1), ("created_at", -1)])
    await db.otp_challenges.create_index("purge_at", expireAfterSeconds=0, name="ttl_purge_at")
