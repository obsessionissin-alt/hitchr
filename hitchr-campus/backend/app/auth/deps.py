"""FastAPI dependencies for authenticated endpoints."""
from typing import Any, Dict

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.auth.tokens import TokenError, decode_token
from app.db import db

_bearer = HTTPBearer(auto_error=False)


async def current_user_id(creds: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> str:
    if creds is None or creds.scheme.lower() != "bearer":
        raise HTTPException(status_code=401, detail="Not authenticated", headers={"WWW-Authenticate": "Bearer"})
    try:
        return decode_token(creds.credentials)
    except TokenError:
        raise HTTPException(status_code=401, detail="Invalid or expired token", headers={"WWW-Authenticate": "Bearer"})


async def current_user(user_id: str = Depends(current_user_id)) -> Dict[str, Any]:
    user = await db.users.find_one({"id": user_id}, {"_id": 0})
    if not user:
        raise HTTPException(status_code=401, detail="User no longer exists")
    if user.get("disabled"):
        raise HTTPException(status_code=403, detail="Account disabled")
    return user
