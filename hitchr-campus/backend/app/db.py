"""Database handle.

`db` is a proxy so modules can `from app.db import db` at import time, while the
actual Motor database is bound at app startup (lets tests use a throwaway DB).
"""
from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase


class _DatabaseProxy:
    def __init__(self):
        self._client: AsyncIOMotorClient | None = None
        self._db: AsyncIOMotorDatabase | None = None

    def bind(self, mongo_url: str, db_name: str) -> None:
        self._client = AsyncIOMotorClient(mongo_url, tz_aware=False)
        self._db = self._client[db_name]

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
        self._client = None
        self._db = None

    @property
    def client(self) -> AsyncIOMotorClient:
        if self._client is None:
            raise RuntimeError("Database not bound; app startup has not run")
        return self._client

    @property
    def database(self) -> AsyncIOMotorDatabase:
        if self._db is None:
            raise RuntimeError("Database not bound; app startup has not run")
        return self._db

    def __getattr__(self, name: str):
        # Collection access: db.users, db.live_sessions, ...
        return getattr(self.database, name)

    def __getitem__(self, name: str):
        # Collection access by name: db["pilot_sessions"]
        return self.database[name]


db = _DatabaseProxy()
