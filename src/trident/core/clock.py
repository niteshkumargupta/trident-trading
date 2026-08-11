"""Time.

The single most important abstraction for backtest/live symmetry: nothing in the engine
or in strategy code may call ``time.time()`` or ``datetime.now()``. They ask the clock.
Swapping ``SimClock`` for ``LiveClock`` is the *only* difference in how a strategy
experiences time.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol, runtime_checkable

from trident.core.events import Millis, from_ms

_TF_MS: dict[str, int] = {
    "1s": 1_000,
    "5s": 5_000,
    "15s": 15_000,
    "30s": 30_000,
    "1m": 60_000,
    "3m": 180_000,
    "5m": 300_000,
    "15m": 900_000,
    "30m": 1_800_000,
    "1h": 3_600_000,
    "2h": 7_200_000,
    "4h": 14_400_000,
    "6h": 21_600_000,
    "8h": 28_800_000,
    "12h": 43_200_000,
    "1d": 86_400_000,
    "3d": 259_200_000,
    "1w": 604_800_000,
}


def timeframe_ms(tf: str) -> Millis:
    try:
        return _TF_MS[tf]
    except KeyError as e:
        raise ValueError(f"unknown timeframe {tf!r}; known: {sorted(_TF_MS)}") from e


def timeframe_name(ms: Millis) -> str:
    for k, v in _TF_MS.items():
        if v == ms:
            return k
    return f"{ms}ms"


def floor_ts(ts: Millis, interval_ms: Millis) -> Millis:
    return ts - (ts % interval_ms)


def ceil_ts(ts: Millis, interval_ms: Millis) -> Millis:
    r = ts % interval_ms
    return ts if r == 0 else ts + (interval_ms - r)


@runtime_checkable
class Clock(Protocol):
    def now(self) -> Millis: ...
    def now_dt(self) -> datetime: ...


@dataclass(slots=True)
class SimClock:
    """Advanced only by the synchronizer frontier. Monotone by assertion."""

    ts: Millis = 0
    allow_rewind: bool = False

    def now(self) -> Millis:
        return self.ts

    def now_dt(self) -> datetime:
        return from_ms(self.ts)

    def set(self, ts: Millis) -> None:
        if ts < self.ts and not self.allow_rewind:
            raise RuntimeError(
                f"clock rewind {from_ms(self.ts)} -> {from_ms(ts)}; "
                "the data feed is out of order or a subscription is unsynchronized"
            )
        self.ts = ts

    def advance(self, delta_ms: Millis) -> None:
        self.set(self.ts + delta_ms)


@dataclass(slots=True)
class LiveClock:
    """Wall clock, with a venue offset applied.

    The offset is sampled from the venue's server time; ``-1021 Timestamp for this
    request`` on Binance is otherwise routine.
    """

    offset_ms: Millis = 0

    def now(self) -> Millis:
        return int(time.time() * 1000) + self.offset_ms

    def now_dt(self) -> datetime:
        return datetime.now(UTC)

    def set(self, ts: Millis) -> None:  # no-op; keeps the Protocol uniform
        return None

    def sync(self, server_ts: Millis) -> None:
        self.offset_ms = server_ts - int(time.time() * 1000)


@dataclass(slots=True)
class ScheduledTask:
    next_ts: Millis
    interval_ms: Millis
    name: str
    fn: object
    repeat: bool = True


@dataclass(slots=True)
class Scheduler:
    """Fires callbacks on the engine clock, including through data gaps.

    Backed by time-pulse slices, so funding, expiries and timeouts happen on schedule even
    when nothing trades.
    """

    tasks: list[ScheduledTask] = field(default_factory=list)
    _last_ts: Millis = 0

    def every(self, interval_ms: Millis, fn, name: str = "", start_ts: Millis = 0) -> None:
        self.tasks.append(
            ScheduledTask(
                next_ts=ceil_ts(max(start_ts, self._last_ts), interval_ms),
                interval_ms=interval_ms,
                name=name or getattr(fn, "__name__", "task"),
                fn=fn,
            )
        )

    def at(self, ts: Millis, fn, name: str = "") -> None:
        self.tasks.append(ScheduledTask(next_ts=ts, interval_ms=0, name=name, fn=fn, repeat=False))

    async def set_time(self, ts: Millis) -> None:
        self._last_ts = ts
        due = [t for t in self.tasks if t.next_ts <= ts]
        for t in sorted(due, key=lambda t: t.next_ts):
            res = t.fn(ts)
            if hasattr(res, "__await__"):
                await res
            if t.repeat:
                t.next_ts = ceil_ts(ts + 1, t.interval_ms)
            else:
                self.tasks.remove(t)


def funding_times(start: Millis, end: Millis, interval_hours: int = 8) -> list[Millis]:
    """Funding timestamps in ``(start, end]``, aligned to the UTC day.

    Binance/Bybit settle at 00/08/16 UTC; Hyperliquid hourly. The interval comes from the
    instrument, never from a constant in the engine.
    """
    step = interval_hours * 3_600_000
    first = ceil_ts(start + 1, step)
    return list(range(first, end + 1, step)) if first <= end else []
