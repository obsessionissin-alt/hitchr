"""Injectable clock.

All server code must read time through `now()` so tests (and the M3 simulator)
can run on virtual time. Times are naive UTC datetimes, matching what Mongo returns.
"""
from datetime import datetime, timedelta


class SystemClock:
    def now(self) -> datetime:
        return datetime.utcnow()


class FakeClock:
    """Manually advanced clock for tests and simulations."""

    def __init__(self, start: datetime | None = None):
        self._now = start or datetime(2026, 1, 1, 9, 0, 0)

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> datetime:
        self._now = self._now + timedelta(seconds=seconds)
        return self._now

    def set(self, value: datetime) -> None:
        self._now = value


_clock = SystemClock()


def set_clock(clock) -> None:
    global _clock
    _clock = clock


def get_clock():
    return _clock


def now() -> datetime:
    return _clock.now()
