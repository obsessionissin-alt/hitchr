"""/api/v1 places endpoints. Location data is only ever returned to its owner (identity from the JWT).

  GET    /places/search?q=&lat=&lng=     search anywhere (saved, Mappls, local named points)
  GET    /places/reverse?lat=&lng=       short "where you are" label
  GET    /me/suggestions?lat=&lng=&role= likely destinations, one tap
  GET    /me/places                      saved places
  POST   /me/places                      save (same label replaces: Home is always one place)
  PATCH  /me/places/{place_id}           only the fields sent (address null clears it)
  DELETE /me/places/{place_id}
  GET    /me/trips?limit=                own trip history (outcomes, rides, shared distance)
"""
from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.auth.deps import current_user
from app.places import history, saved, search, suggest

router = APIRouter(tags=["places"])

MAX_QUERY_LEN = 80
MAX_TRIPS_LISTED = 200


def _near(lat: Optional[float], lng: Optional[float]):
    if (lat is None) != (lng is None):
        raise HTTPException(status_code=422, detail="Give both lat and lng, or neither")
    return None if lat is None else (lat, lng)


@router.get("/places/search")
async def places_search(q: str = Query(..., min_length=1, max_length=MAX_QUERY_LEN),
                        lat: Optional[float] = Query(None, ge=-90, le=90),
                        lng: Optional[float] = Query(None, ge=-180, le=180),
                        user=Depends(current_user)) -> List[Dict[str, Any]]:
    return await search.search_places(user["id"], q, _near(lat, lng))


@router.get("/places/reverse")
async def places_reverse(lat: float = Query(..., ge=-90, le=90), lng: float = Query(..., ge=-180, le=180),
                         user=Depends(current_user)):
    return await search.reverse_place(user["id"], (lat, lng))


@router.get("/me/suggestions")
async def my_suggestions(lat: Optional[float] = Query(None, ge=-90, le=90),
                         lng: Optional[float] = Query(None, ge=-180, le=180),
                         role: Optional[Literal["rider", "pilot"]] = None,
                         limit: int = Query(suggest.MAX_SUGGESTIONS, ge=1, le=suggest.MAX_SUGGESTIONS),
                         user=Depends(current_user)):
    return {"suggestions": await suggest.suggestions(user["id"], _near(lat, lng), role=role, limit=limit)}


class PlaceBody(BaseModel):
    label: str = Field(..., min_length=1, max_length=40)
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)
    name: Optional[str] = Field(None, max_length=120)
    address: Optional[str] = Field(None, max_length=300)


class PlacePatch(BaseModel):
    label: Optional[str] = Field(None, min_length=1, max_length=40)
    lat: Optional[float] = Field(None, ge=-90, le=90)
    lng: Optional[float] = Field(None, ge=-180, le=180)
    name: Optional[str] = Field(None, max_length=120)
    address: Optional[str] = Field(None, max_length=300)


@router.get("/me/places")
async def my_places(user=Depends(current_user)):
    return {"places": await saved.list_places(user["id"])}


@router.post("/me/places")
async def add_place(body: PlaceBody, user=Depends(current_user)):
    return await saved.save_place(user["id"], body.label, body.lat, body.lng, body.name, body.address)


@router.patch("/me/places/{place_id}")
async def edit_place(place_id: str, body: PlacePatch, user=Depends(current_user)):
    # Only the fields sent: an explicit null address clears it, a null name falls back to the label.
    changes = body.model_dump(exclude_unset=True)
    if (changes.get("lat") is None) != (changes.get("lng") is None):
        raise HTTPException(status_code=422, detail="Give both lat and lng")
    return await saved.update_place(user["id"], place_id, changes)


@router.delete("/me/places/{place_id}")
async def remove_place(place_id: str, user=Depends(current_user)):
    await saved.delete_place(user["id"], place_id)
    return {"ok": True}


@router.get("/me/trips")
async def my_trips(limit: int = Query(50, ge=1, le=MAX_TRIPS_LISTED), user=Depends(current_user)):
    return {"trips": await history.list_trips(user["id"], limit=limit)}
