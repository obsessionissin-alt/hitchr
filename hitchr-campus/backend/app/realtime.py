"""Realtime delivery: in-memory WebSocket hub + best-effort push.

Single-process only (fine for campus scale). Every push is best-effort: clients must
resync with GET /api/v1/me/state after reconnecting, never rely on having seen every event.
"""
import asyncio
import logging
import os
from typing import Any, Dict, List, Optional

import requests
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.auth.tokens import TokenError, decode_token
from app.config import get_settings
from app.db import db

logger = logging.getLogger(__name__)

WS_UNAUTHORIZED = 4401


class NotificationHub:
    """In-memory websocket registry by user_id."""

    def __init__(self):
        self._connections: Dict[str, List[WebSocket]] = {}
        self._lock = asyncio.Lock()

    async def connect(self, user_id: str, websocket: WebSocket) -> None:
        await websocket.accept()
        async with self._lock:
            self._connections.setdefault(user_id, []).append(websocket)

    async def disconnect(self, user_id: str, websocket: WebSocket) -> None:
        async with self._lock:
            conns = self._connections.get(user_id, [])
            if websocket in conns:
                conns.remove(websocket)
            if not conns and user_id in self._connections:
                del self._connections[user_id]

    def is_connected(self, user_id: str) -> bool:
        return bool(self._connections.get(user_id))

    async def send_user(self, user_id: str, payload: Dict[str, Any]) -> None:
        async with self._lock:
            conns = list(self._connections.get(user_id, []))

        stale: List[WebSocket] = []
        for conn in conns:
            try:
                await conn.send_json(payload)
            except Exception:
                stale.append(conn)

        for conn in stale:
            await self.disconnect(user_id, conn)


notification_hub = NotificationHub()


async def send_push_notification(
    user_id: str, title: str, body: str, data: Optional[Dict[str, str]] = None
) -> None:
    """Best-effort FCM legacy send; no-op when env vars/token are missing.

    TODO(P1): Google has retired the FCM legacy HTTP API; migrate to FCM HTTP v1.
    """
    server_key = os.getenv("FCM_SERVER_KEY")
    if not server_key:
        return

    user = await db.users.find_one({"id": user_id}, {"_id": 0, "fcm_token": 1})
    if not user or not user.get("fcm_token"):
        return

    headers = {"Authorization": f"key={server_key}", "Content-Type": "application/json"}
    payload = {
        "to": user["fcm_token"],
        "priority": "high",
        "notification": {"title": title, "body": body},
        "data": data or {},
    }

    def _send():
        return requests.post("https://fcm.googleapis.com/fcm/send", headers=headers, json=payload, timeout=5)

    try:
        response = await asyncio.to_thread(_send)
        if response.status_code >= 300:
            logger.warning("FCM send failed (%s): %s", response.status_code, response.text)
    except Exception as e:
        logger.warning("FCM send exception: %s", e)


async def _serve(websocket: WebSocket, user_id: str) -> None:
    await notification_hub.connect(user_id, websocket)
    try:
        await websocket.send_json({"type": "hello", "user_id": user_id})
        while True:
            # Keep connection alive; clients may send pings/no-op text.
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        await notification_hub.disconnect(user_id, websocket)


ws_router = APIRouter()


@ws_router.websocket("/api/v1/ws")
async def ws_v1(websocket: WebSocket):
    """Authenticated socket: /api/v1/ws?token=<JWT>. Identity comes only from the token."""
    token = websocket.query_params.get("token")
    try:
        if not token:
            raise TokenError("missing token")
        user_id = decode_token(token)
    except TokenError:
        await websocket.close(code=WS_UNAUTHORIZED)
        return
    await _serve(websocket, user_id)


async def _legacy_ws(websocket: WebSocket):
    """Legacy unauthenticated socket (?user_id=). Disabled unless ENABLE_LEGACY_API."""
    if not get_settings().enable_legacy_api:
        await websocket.close(code=WS_UNAUTHORIZED)
        return
    user_id = websocket.query_params.get("user_id")
    if not user_id:
        await websocket.close(code=1008)
        return
    await _serve(websocket, user_id)


@ws_router.websocket("/ws/notifications")
async def ws_legacy(websocket: WebSocket):
    await _legacy_ws(websocket)


@ws_router.websocket("/api/ws/notifications")
async def ws_legacy_api(websocket: WebSocket):
    await _legacy_ws(websocket)
