"""Saved places: Home, Work, PG, College and the user's own labels. Owner-only.

A label is unique per user, ignoring case: a unique index on (user_id, label_lower) (history.ensure_indexes)
makes "one Home per user" hold even when two saves race, and save_place is a single upsert on that key.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from bson import ObjectId
from fastapi import HTTPException
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.clock import now
from app.db import db
from app.places.history import SAVED_PLACES

STANDARD_KINDS = {"home": "Home", "work": "Work", "pg": "PG", "college": "College"}  # one of each per user
MAX_SAVED_PLACES = 20
_PUBLIC = {"_id": 0, "user_id": 0, "label_lower": 0}


def kind_of(label: str) -> str:
    return label.strip().lower() if label.strip().lower() in STANDARD_KINDS else "custom"


def _clean_label(label: str) -> str:
    label = " ".join(label.split())
    if not label:
        raise HTTPException(status_code=422, detail="Label cannot be empty")
    return STANDARD_KINDS.get(label.lower(), label)


def _label_taken(label: str) -> HTTPException:
    return HTTPException(status_code=409, detail={"code": "label_taken",
                                                  "message": f"You already have a place called {label}"})


async def list_places(user_id: str) -> List[Dict[str, Any]]:
    return [p async for p in db[SAVED_PLACES].find({"user_id": user_id}, _PUBLIC).sort([("created_at", 1), ("id", 1)])]


async def save_place(user_id: str, label: str, lat: float, lng: float, name: Optional[str] = None,
                     address: Optional[str] = None) -> Dict[str, Any]:
    """Create, or replace the user's place with the same label (Home is always one place)."""
    label = _clean_label(label)
    t = now()
    fields = {"label": label, "kind": kind_of(label), "name": (name or "").strip() or label,
              "address": (address or "").strip() or None, "lat": round(lat, 7), "lng": round(lng, 7), "updated_at": t}
    same = {"user_id": user_id, "label_lower": label.lower()}
    if not await db[SAVED_PLACES].find_one(same, {"_id": 1}) and \
            await db[SAVED_PLACES].count_documents({"user_id": user_id}) >= MAX_SAVED_PLACES:
        raise HTTPException(status_code=409, detail={"code": "too_many_places",
                                                     "message": f"You can save up to {MAX_SAVED_PLACES} places"})
    update = {"$set": fields, "$setOnInsert": {"id": str(ObjectId()), "created_at": t}}
    try:
        return await db[SAVED_PLACES].find_one_and_update(same, update, upsert=True, projection=_PUBLIC,
                                                          return_document=ReturnDocument.AFTER)
    except DuplicateKeyError:  # a concurrent save inserted it first: this time the upsert updates that one
        return await db[SAVED_PLACES].find_one_and_update(same, update, upsert=True, projection=_PUBLIC,
                                                          return_document=ReturnDocument.AFTER)


async def update_place(user_id: str, place_id: str, changes: Dict[str, Any]) -> Dict[str, Any]:
    """`changes` holds only the fields the client sent. address null clears it; name null (or empty)
    falls back to the label. label, lat and lng can't be cleared (null is ignored)."""
    place = await db[SAVED_PLACES].find_one({"id": place_id, "user_id": user_id}, {"_id": 0})
    if not place:
        raise HTTPException(status_code=404, detail="Not found")
    label = place["label"]
    if changes.get("label") is not None:
        label = _clean_label(changes["label"])
        if label.lower() != place["label"].lower():
            clash = await db[SAVED_PLACES].find_one({"user_id": user_id, "id": {"$ne": place_id},
                                                     "label_lower": label.lower()}, {"_id": 1})
            if clash:
                raise _label_taken(label)
    fields: Dict[str, Any] = {"label": label, "label_lower": label.lower(), "kind": kind_of(label),
                              "updated_at": now()}
    if "name" in changes:
        fields["name"] = (changes["name"] or "").strip() or label
    if "address" in changes:
        fields["address"] = (changes["address"] or "").strip() or None
    if changes.get("lat") is not None and changes.get("lng") is not None:
        fields["lat"], fields["lng"] = round(float(changes["lat"]), 7), round(float(changes["lng"]), 7)
    try:
        await db[SAVED_PLACES].update_one({"id": place_id, "user_id": user_id}, {"$set": fields})
    except DuplicateKeyError:  # a concurrent save took the label first
        raise _label_taken(label) from None
    return await db[SAVED_PLACES].find_one({"id": place_id}, _PUBLIC)


async def delete_place(user_id: str, place_id: str) -> None:
    res = await db[SAVED_PLACES].delete_one({"id": place_id, "user_id": user_id})
    if res.deleted_count != 1:
        raise HTTPException(status_code=404, detail="Not found")

