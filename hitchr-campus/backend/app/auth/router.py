"""Phone login: /api/v1/auth/*

Two ways to prove a phone number, one identity:
  * POST /auth/firebase       Firebase Phone Auth ID token (production path)
  * POST /auth/otp/request|verify   dev OTP (code logged/returned; disabled unless OTP_PROVIDER=dev)
Both end in sign_in_phone(), so the same number always maps to the same user.
"""
import hmac
from typing import Any, Dict, Optional

from bson import ObjectId
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.auth.firebase import FirebaseTokenError, get_firebase_verifier
from app.auth.otp import OtpError, normalize_phone, request_otp, verify_otp
from app.auth.tokens import issue_token
from app.clock import now
from app.config import get_settings
from app.db import db
from app.events import record_event
from app.users import public_user

router = APIRouter(prefix="/auth", tags=["auth"])


class OtpRequestBody(BaseModel):
    phone: str = Field(..., max_length=20)
    # Required only when FIELD_ACCESS_KEY is set (field tests behind a public tunnel).
    access_key: Optional[str] = Field(None, max_length=200)


class OtpVerifyBody(BaseModel):
    phone: str = Field(..., max_length=20)
    code: str = Field(..., min_length=4, max_length=8)


class FirebaseLoginBody(BaseModel):
    id_token: str = Field(..., min_length=20, max_length=4096)


def _phone_or_400(raw: str) -> str:
    try:
        return normalize_phone(raw)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _require_dev_otp() -> None:
    if get_settings().otp_provider != "dev":
        raise HTTPException(status_code=404, detail="Not found")


def _require_field_access_key(given: Optional[str]) -> None:
    """A public HTTPS tunnel exposes dev OTP codes; the shared key keeps strangers out."""
    expected = get_settings().field_access_key
    if not expected:
        return
    if not given or not hmac.compare_digest(given.strip().encode(), expected.encode()):
        raise HTTPException(status_code=403,
                            detail={"code": "access_key", "message": "Wrong or missing field access key"})


async def sign_in_phone(phone: str, method: str, firebase_uid: Optional[str] = None) -> Dict[str, Any]:
    """Find or create the user for a verified phone number and issue our JWT."""
    t = now()
    user = await db.users.find_one({"phone": phone}, {"_id": 0})
    is_new = user is None
    if is_new:
        user = {
            "id": str(ObjectId()),
            "phone": phone,
            "phone_verified": True,
            "name": "",
            "college": "",
            "workplace": None,
            "email": None,
            "avatar": None,
            "role": "rider",
            # Verification is earned, never defaulted (unlike the legacy /users endpoint).
            "campus_verified": False,
            "badges": [],
            "trust_score": 100,
            "created_at": t,
            "last_login_at": t,
        }
        if firebase_uid:
            user["firebase_uid"] = firebase_uid
        await db.users.insert_one(dict(user))
        await record_event("user.created", actor_id=user["id"], entity="user", entity_id=user["id"],
                           data={"method": method})
    else:
        update: Dict[str, Any] = {"last_login_at": t, "phone_verified": True}
        if firebase_uid:
            update["firebase_uid"] = firebase_uid
        await db.users.update_one({"id": user["id"]}, {"$set": update})
    await record_event("user.signed_in", actor_id=user["id"], entity="user", entity_id=user["id"],
                       data={"method": method})
    return {"token": issue_token(user["id"]), "user": public_user(user), "is_new": is_new}


@router.post("/firebase")
async def firebase_login(body: FirebaseLoginBody):
    if get_settings().field_access_key:
        # Field-test mode (public tunnel): the access-key-gated dev OTP is the only way in.
        raise HTTPException(status_code=404, detail="Not found")
    verifier = get_firebase_verifier()
    if verifier is None:
        raise HTTPException(status_code=503, detail="Firebase login is not configured")
    try:
        identity = await verifier.verify(body.id_token)
    except FirebaseTokenError as e:
        raise HTTPException(status_code=401, detail=str(e))
    try:
        phone = normalize_phone(identity.phone_number)
    except ValueError:
        raise HTTPException(status_code=400, detail="Only Indian mobile numbers are supported for now")
    return await sign_in_phone(phone, "firebase", firebase_uid=identity.uid)


@router.post("/otp/request")
async def otp_request(body: OtpRequestBody):
    _require_dev_otp()
    _require_field_access_key(body.access_key)
    phone = _phone_or_400(body.phone)
    try:
        dev_code: Optional[str] = await request_otp(phone)
    except OtpError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail)
    resp = {"ok": True, "phone": phone}
    if dev_code is not None:
        resp["dev_code"] = dev_code  # non-prod only
    return resp


@router.post("/otp/verify")
async def otp_verify(body: OtpVerifyBody):
    _require_dev_otp()
    phone = _phone_or_400(body.phone)
    try:
        await verify_otp(phone, body.code)
    except OtpError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail)
    return await sign_in_phone(phone, "dev_otp")
