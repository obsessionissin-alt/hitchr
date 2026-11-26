"""JWT issue/verify (HS256). Identity is always taken from the token `sub`."""
from datetime import timedelta

import jwt

from app.clock import now
from app.config import get_settings

ALGORITHM = "HS256"
ISSUER = "hitchr"


class TokenError(Exception):
    pass


def issue_token(user_id: str) -> str:
    s = get_settings()
    issued = now()
    payload = {
        "sub": user_id,
        "iss": ISSUER,
        "iat": int(issued.timestamp()),
        "exp": int((issued + timedelta(days=s.jwt_ttl_days)).timestamp()),
    }
    return jwt.encode(payload, s.jwt_secret, algorithm=ALGORITHM)


def decode_token(token: str) -> str:
    """Return user_id or raise TokenError. Expiry is checked against the app clock."""
    s = get_settings()
    try:
        payload = jwt.decode(
            token,
            s.jwt_secret,
            algorithms=[ALGORITHM],
            issuer=ISSUER,
            options={"verify_exp": False, "require": ["sub", "exp", "iss"]},
        )
    except jwt.PyJWTError as e:
        raise TokenError(str(e)) from e
    # Verify expiry ourselves so tests on a FakeClock behave consistently.
    if payload["exp"] <= int(now().timestamp()):
        raise TokenError("token expired")
    sub = payload.get("sub")
    if not isinstance(sub, str) or not sub:
        raise TokenError("invalid subject")
    return sub
