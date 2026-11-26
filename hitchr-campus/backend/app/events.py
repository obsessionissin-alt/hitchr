"""Append-only event log.

Every meaningful state transition is recorded here. It is the source for
debugging, simulator assertions, reliability scores and (later) corridor analytics.
Event recording must never break the request that triggered it.
"""
import logging
from typing import Any, Dict, Optional

from bson import ObjectId

from app.clock import now
from app.db import db

logger = logging.getLogger(__name__)


async def record_event(
    type: str,
    *,
    actor_id: Optional[str] = None,
    entity: Optional[str] = None,
    entity_id: Optional[str] = None,
    data: Optional[Dict[str, Any]] = None,
) -> None:
    doc = {
        "id": str(ObjectId()),
        "ts": now(),
        "type": type,
        "actor_id": actor_id,
        "entity": entity,
        "entity_id": entity_id,
        "data": data or {},
    }
    try:
        await db.events.insert_one(doc)
    except Exception as e:  # pragma: no cover - logging only
        logger.warning("Failed to record event %s: %s", type, e)


async def ensure_event_indexes() -> None:
    await db.events.create_index([("entity", 1), ("entity_id", 1), ("ts", 1)])
    await db.events.create_index([("actor_id", 1), ("ts", -1)])
    await db.events.create_index([("type", 1), ("ts", -1)])
