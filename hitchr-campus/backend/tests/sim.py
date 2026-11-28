"""Interception simulator: scripted pilots and riders on the real UPES road (OpenStreetMap).

Everything goes through the real HTTP API and the real matcher, on virtual time (FakeClock).
Notifications are captured per user instead of going to WebSockets.

    sim = Sim(client, clock, monkeypatch)
    rider = await sim.rider("Riya", at_m=3000)
    pilot = await sim.pilot("Arjun", at_m=1000)
    await sim.run(60)                     # 3 s steps: advance clock, send fixes, matcher tick
"""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Any, Callable, Dict, List, Optional

from app.db import db
from app.engine.corridors import BIDHOLI, upes_through_road
from app.interception import matcher
from app.realtime import notification_hub
from tests.conftest import auth, login

ROAD = upes_through_road().polyline  # Pondha → Kandoli Chowk (≈2.1 km) → UPES Bidholi, ≈5.5 km
DT = 3.0


def pt(lat_lng, **extra) -> Dict[str, Any]:
    return {"lat": lat_lng[0], "lng": lat_lng[1], **extra}


def off_road(s: float, metres: float, road=None):
    """A point `metres` to the left of the road (perpendicular to its direction) at s."""
    road = road or ROAD
    lat, lng = road.point_at(s)
    left = math.radians(road.bearing_at(s) - 90)
    return (lat + metres * math.cos(left) / 111_320.0,
            lng + metres * math.sin(left) / (111_320.0 * math.cos(math.radians(lat))))


class SimUser:
    def __init__(self, sim: "Sim", user: Dict[str, Any], token: str):
        self.sim, self.id, self.token, self.name = sim, user["id"], token, user["name"]
        self.headers = auth(token)

    @property
    def inbox(self) -> List[Dict[str, Any]]:
        return self.sim.inbox[self.id]

    def messages(self, type: str) -> List[Dict[str, Any]]:
        return [m for m in self.inbox if m["type"] == type]

    async def post(self, path: str, json: Optional[dict] = None):
        return await self.sim.client.post(f"/api/v1{path}", json=json or {}, headers=self.headers)

    async def get(self, path: str):
        return await self.sim.client.get(f"/api/v1{path}", headers=self.headers)


class SimPilot(SimUser):
    def __init__(self, sim, user, token, session, at_m, speed_kmh, direction, road=None):
        super().__init__(sim, user, token)
        self.road = road or ROAD  # the path this pilot drives along (s = metres along it)
        self.session_id = session["id"]
        self.s = at_m
        self.speed_kmh = speed_kmh
        self.direction = direction
        self.mode = "driving"  # driving | stopped | offline | detour
        self.stop_target: Optional[float] = None
        self.detour_m = 0.0
        self.acc: Optional[float] = 8.0
        self.live = True
        self.last_fix_result: Optional[dict] = None

    def stop_at(self, s: float) -> None:
        self.stop_target = s
        self.mode = "driving"

    def resume(self, speed_kmh: Optional[float] = None) -> None:
        self.mode, self.stop_target = "driving", None
        if speed_kmh:
            self.speed_kmh = speed_kmh

    @property
    def position(self):
        return off_road(self.s, self.detour_m, self.road) if self.mode == "detour" else self.road.point_at(self.s)

    async def advance(self, dt: float) -> None:
        if not self.live or self.mode == "offline":
            return
        speed = 0.0
        if self.mode in ("driving", "detour"):
            step = self.speed_kmh / 3.6 * dt * self.direction
            new_s = min(max(self.s + step, 0.0), self.road.length)
            if self.stop_target is not None and (new_s - self.stop_target) * self.direction >= 0:
                new_s, self.mode, self.stop_target = self.stop_target, "stopped", None
            speed = self.speed_kmh if self.mode != "stopped" else 0.0
            self.s = new_s
        await self.send_fix(speed)

    async def send_fix(self, speed_kmh: float, position=None, acc: Optional[float] = None) -> None:
        p = position or self.position
        r = await self.post(f"/pilot/sessions/{self.session_id}/fixes",
                            {"fixes": [pt(p, acc=acc if acc is not None else self.acc, speed_kmh=speed_kmh)]})
        if r.status_code == 409:
            self.live = False
        else:
            assert r.status_code == 200, r.text
            self.last_fix_result = r.json()
            if r.json()["state"] != "active":
                self.live = False

    async def open_offer(self) -> Optional[Dict[str, Any]]:
        return await db.intercepts.find_one({"pilot_session_id": self.session_id, "state": "offered"}, {"_id": 0})

    async def accept_open_offer(self):
        offer = await self.open_offer()
        assert offer, f"{self.name} has no open offer"
        return await self.post(f"/intercepts/{offer['id']}/accept")

    async def ride_event(self, ride_id: str, type: str, pin: Optional[str] = None):
        return await self.post(f"/rides/{ride_id}/events", {"type": type, **({"pin": pin} if pin else {})})


class SimRider(SimUser):
    def __init__(self, sim, user, token, wait):
        super().__init__(sim, user, token)
        self.wait_id = wait["id"]

    async def wait(self) -> Dict[str, Any]:
        return await db.rider_waits.find_one({"id": self.wait_id}, {"_id": 0})

    async def opportunities(self) -> Dict[str, Any]:
        r = await self.get(f"/rider/waits/{self.wait_id}/opportunities")
        assert r.status_code == 200, r.text
        return r.json()

    async def ride(self) -> Optional[Dict[str, Any]]:
        w = await self.wait()
        if not w.get("ride_id"):
            return None
        return (await self.get(f"/rides/{w['ride_id']}")).json()


class Sim:
    def __init__(self, client, clock, monkeypatch):
        self.client, self.clock = client, clock
        self.inbox: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        self.pilots: List[SimPilot] = []
        self._n = 0

        async def capture(user_id: str, payload: Dict[str, Any]) -> None:
            self.inbox[user_id].append({**payload, "_t": clock.now()})

        monkeypatch.setattr(notification_hub, "send_user", capture)

    async def _user(self, name: str):
        self._n += 1
        session = await login(self.client, f"98{self._n:08d}")
        r = await self.client.patch("/api/v1/me", json={"name": name, "college": "UPES"}, headers=auth(session["token"]))
        assert r.status_code == 200, r.text
        return r.json(), session["token"]

    async def pilot(self, name: str, at_m: float, to=BIDHOLI, speed_kmh: float = 35, seats: int = 1,
                    direction: int = 1, wait_window_s: int = 0, vehicle: str = "bike", road=None,
                    dest_name: str = "UPES Bidholi") -> SimPilot:
        """`road`: the polyline the pilot drives along (default Pondha → Bidholi); `to` must lie on it."""
        road = road or ROAD
        user, token = await self._user(name)
        r = await self.client.post(
            "/api/v1/pilot/sessions",
            json={"location": pt(road.point_at(at_m)), "destination": pt(to, name=dest_name),
                  "seats": seats, "vehicle_type": vehicle, "wait_window_s": wait_window_s},
            headers=auth(token),
        )
        assert r.status_code == 200, r.text
        p = SimPilot(self, user, token, r.json(), at_m, speed_kmh, direction, road=road)
        self.pilots.append(p)
        return p

    async def rider(self, name: str, at_m: float = 0.0, to=BIDHOLI, standoff_m: float = 0.0,
                    dest_name: str = "UPES Bidholi", at=None) -> SimRider:
        """Stands at `at` (lat, lng) if given, else at_m along the Pondha → Bidholi road."""
        user, token = await self._user(name)
        loc = at if at is not None else (off_road(at_m, standoff_m) if standoff_m else ROAD.point_at(at_m))
        r = await self.client.post("/api/v1/rider/waits",
                                   json={"location": pt(loc), "destination": pt(to, name=dest_name)},
                                   headers=auth(token))
        assert r.status_code == 200, r.text
        return SimRider(self, user, token, r.json())

    async def step(self, dt: float = DT) -> None:
        self.clock.advance(dt)
        for p in self.pilots:
            await p.advance(dt)
        await matcher.tick()

    async def run(self, seconds: float, until: Optional[Callable] = None, dt: float = DT) -> bool:
        elapsed = 0.0
        while elapsed < seconds:
            await self.step(dt)
            elapsed += dt
            if until is not None and await until():
                return True
        return until is None

    async def intercepts(self, **query) -> List[Dict[str, Any]]:
        return [i async for i in db.intercepts.find(query, {"_id": 0}).sort("created_at", 1)]

    async def events(self, prefix: str = "") -> List[Dict[str, Any]]:
        q = {"type": {"$regex": f"^{prefix}"}} if prefix else {}
        return [e async for e in db.events.find(q, {"_id": 0}).sort("ts", 1)]
