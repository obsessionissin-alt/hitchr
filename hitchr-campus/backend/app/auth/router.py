"""Phone OTP login: /api/v1/auth/*"""
from typing import Optional

from bson import ObjectId
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.auth.otp import OtpError, normalize_phone, request_otp, verify_otp
from app.auth.tokens import issue_token
from app.clock import now
from app.db import db
from app.events import record_event
from app.users import public_user

router = APIRouter(prefix="/auth", tags=["auth"])


class OtpRequestBody(BaseModel):
    phone: str = Field(..., max_length=20)


class OtpVerifyBody(BaseModel):
    phone: str = Field(..., max_length=20)
    code: str = Field(..., min_length=4, max_length=8)


def _phone_or_400(raw: str) -> str:
    try:
        return normalize_phone(raw)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/otp/request")
async def otp_request(body: OtpRequestBody):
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
    phone = _phone_or_400(body.phone)
    try:
        await verify_otp(phone, body.code)
    except OtpError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail)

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
        await db.users.insert_one(dict(user))
        user.pop("_id", None)
        await record_event("user.created", actor_id=user["id"], entity="user", entity_id=user["id"])
    else:
        await db.users.update_one({"id": user["id"]}, {"$set": {"last_login_at": t, "phone_verified": True}})
    await record_event("user.signed_in", actor_id=user["id"], entity="user", entity_id=user["id"])

    return {"token": issue_token(user["id"]), "user": public_user(user), "is_new": is_new}
