"""Firebase Phone Auth ID token verification.

Flow: the app verifies the phone number with Firebase (SMS sent by Firebase), gets a
Firebase ID token, and posts it to /api/v1/auth/firebase. We verify it here, following
https://firebase.google.com/docs/auth/admin/verify-id-tokens ("third-party JWT library"):
  * RS256, signed by one of Google's securetoken certificates (matched by `kid`)
  * aud == project id, iss == https://securetoken.google.com/<project id>
  * exp in the future, iat and auth_time in the past, sub non-empty
Then we require a phone_number claim (sign-in provider "phone").

No service account is needed: only the public certificates and the project id.
"""
import asyncio
import logging
import re
import time
from dataclasses import dataclass
from typing import Callable, Dict, Optional, Tuple

import jwt
import requests
from cryptography.x509 import load_pem_x509_certificate

from app.clock import now
from app.config import get_settings

logger = logging.getLogger(__name__)

GOOGLE_CERTS_URL = "https://www.googleapis.com/robot/v1/metadata/x509/securetoken@system.gserviceaccount.com"
CLOCK_SKEW_SECONDS = 60


class FirebaseTokenError(Exception):
    pass


@dataclass
class FirebaseIdentity:
    uid: str
    phone_number: str  # E.164 as provided by Firebase


def _fetch_google_certs() -> Tuple[Dict[str, str], float]:
    """Return ({kid: pem}, expires_at_epoch) honouring Cache-Control max-age."""
    resp = requests.get(GOOGLE_CERTS_URL, timeout=5)
    resp.raise_for_status()
    max_age = 3600
    m = re.search(r"max-age=(\d+)", resp.headers.get("Cache-Control", ""))
    if m:
        max_age = int(m.group(1))
    return resp.json(), time.time() + max_age


class FirebaseVerifier:
    def __init__(self, project_id: str, fetch_certs: Callable[[], Tuple[Dict[str, str], float]] = _fetch_google_certs):
        if not project_id:
            raise ValueError("Firebase project id is required")
        self.project_id = project_id
        self._fetch_certs = fetch_certs
        self._certs: Dict[str, str] = {}
        self._certs_expire_at = 0.0
        self._lock = asyncio.Lock()

    async def _cert_for(self, kid: str) -> str:
        async with self._lock:
            if time.time() >= self._certs_expire_at or kid not in self._certs:
                # Refresh on expiry, or once on an unknown kid (Google rotates keys).
                self._certs, self._certs_expire_at = await asyncio.to_thread(self._fetch_certs)
        if kid not in self._certs:
            raise FirebaseTokenError("Unknown signing key")
        return self._certs[kid]

    async def verify(self, id_token: str) -> FirebaseIdentity:
        try:
            header = jwt.get_unverified_header(id_token)
        except jwt.PyJWTError as e:
            raise FirebaseTokenError("Malformed token") from e
        if header.get("alg") != "RS256" or not header.get("kid"):
            raise FirebaseTokenError("Unexpected token header")

        pem = await self._cert_for(header["kid"])
        public_key = load_pem_x509_certificate(pem.encode()).public_key()
        try:
            claims = jwt.decode(
                id_token,
                public_key,
                algorithms=["RS256"],
                audience=self.project_id,
                issuer=f"https://securetoken.google.com/{self.project_id}",
                # Time checks are done below against the app clock (testable, consistent).
                options={"verify_exp": False, "verify_iat": False, "verify_nbf": False,
                         "require": ["exp", "iat", "aud", "iss", "sub"]},
            )
        except jwt.PyJWTError as e:
            raise FirebaseTokenError(f"Invalid token: {e}") from e

        t = int(now().timestamp())
        if claims["exp"] <= t:
            raise FirebaseTokenError("Token expired")
        if claims["iat"] > t + CLOCK_SKEW_SECONDS:
            raise FirebaseTokenError("Token issued in the future")
        auth_time = claims.get("auth_time")
        if not isinstance(auth_time, (int, float)) or auth_time > t + CLOCK_SKEW_SECONDS:
            raise FirebaseTokenError("Invalid auth_time")
        sub = claims.get("sub")
        if not isinstance(sub, str) or not sub or len(sub) > 128:
            raise FirebaseTokenError("Invalid subject")
        phone = claims.get("phone_number")
        if not isinstance(phone, str) or not phone:
            raise FirebaseTokenError("Token is not from phone sign-in")
        return FirebaseIdentity(uid=sub, phone_number=phone)


_verifier: Optional[FirebaseVerifier] = None


def set_firebase_verifier(verifier: Optional[FirebaseVerifier]) -> None:
    """Test hook / explicit wiring."""
    global _verifier
    _verifier = verifier


def get_firebase_verifier() -> Optional[FirebaseVerifier]:
    global _verifier
    if _verifier is None:
        project_id = get_settings().firebase_project_id
        if project_id:
            _verifier = FirebaseVerifier(project_id)
    return _verifier
