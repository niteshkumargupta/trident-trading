"""Market data events and the ``Slice``.

Invariant I1
------------
``emit_ts`` is the moment the engine is *allowed* to observe the event. For a bar it is
the **end** of the interval, in UTC. LEAN sets this in ``SubscriptionData.Create`` and it
eliminates a whole class of lookahead bugs structurally rather than by convention. No
event type may opt out: ``emit_ts`` is defined on the base class.

Every event carries both timestamps (StockSharp's ``ServerTime``/``LocalTime``):
``ts_event`` is exchange time, ``ts_recv`` is local receipt. The pair is what makes
latency modelling and honest replay possible.

Timestamps are integer **milliseconds since epoch, UTC**, everywhere. Not datetimes (too
slow in a hot loop, and tz bugs are silent), not seconds, not nanoseconds.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import ClassVar

import numpy as np

from trident.core.enums import DataKind, Side
from trident.core.instrument import InstrumentId

Millis = int


def to_ms(dt: datetime) -> Millis:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp() * 1000)


def from_ms(ms: Millis) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=UTC)


def iso(ms: Millis) -> str:
    return from_ms(ms).isoformat()


@dataclass(frozen=True, slots=True)
class MarketEvent:
    instrument: InstrumentId
    ts_event: Millis
    ts_recv: Millis = 0

    kind: ClassVar[DataKind]

    @property
    def emit_ts(self) -> Millis:
        """When the engine may see this. Overridden by interval-based types."""
        return max(self.ts_event, self.ts_recv)


@dataclass(frozen=True, slots=True)
class Bar(MarketEvent):
    """OHLCV bar. ``ts_event`` is the interval OPEN; ``emit_ts`` is the interval CLOSE."""

    open: float = 0.0
    high: float = 0.0
    low: float = 0.0
    close: float = 0.0
    volume: float = 0.0
    interval_ms: Millis = 60_000
    #: number of trades / quote volume, when the venue provides them
    trades: int = 0
    quote_volume: float = 0.0
    #: True when the bar was synthesized by a BarBuilderAdapter rather than published
    synthetic: bool = False

    kind: ClassVar[DataKind] = DataKind.OHLCV

    @property
    def emit_ts(self) -> Millis:
        return self.ts_event + self.interval_ms

    @property
    def open_ts(self) -> Millis:
        return self.ts_event

    @property
    def close_ts(self) -> Millis:
        return self.ts_event + self.interval_ms

    @property
    def typical(self) -> float:
        return (self.high + self.low + self.close) / 3.0

    @property
    def range(self) -> float:
        return self.high - self.low

    def contains(self, price: float) -> bool:
        return self.low <= price <= self.high

    def strictly_contains(self, price: float) -> bool:
        """Strict penetration. ``touch != fill`` is the default policy."""
        return self.low < price < self.high

    def sanity(self) -> bool:
        return (
            self.high >= max(self.open, self.close)
            and self.low <= min(self.open, self.close)
            and self.high >= self.low
            and self.volume >= 0
        )


@dataclass(frozen=True, slots=True)
class Trade(MarketEvent):
    price: float = 0.0
    qty: float = 0.0
    side: Side = Side.BUY          # aggressor side
    trade_id: str = ""

    kind: ClassVar[DataKind] = DataKind.TRADES

    @property
    def notional(self) -> float:
        return self.price * self.qty


@dataclass(frozen=True, slots=True)
class OrderBook(MarketEvent):
    """L2 snapshot. Bids descending, asks ascending, as numpy ``(n, 2)`` arrays."""

    bids: np.ndarray = field(default_factory=lambda: np.empty((0, 2), dtype=np.float64))
    asks: np.ndarray = field(default_factory=lambda: np.empty((0, 2), dtype=np.float64))
    sequence: int = 0

    kind: ClassVar[DataKind] = DataKind.BOOK

    @property
    def best_bid(self) -> float:
        return float(self.bids[0, 0]) if len(self.bids) else float("nan")

    @property
    def best_ask(self) -> float:
        return float(self.asks[0, 0]) if len(self.asks) else float("nan")

    @property
    def mid(self) -> float:
        b, a = self.best_bid, self.best_ask
        return (b + a) / 2.0 if b == b and a == a else float("nan")

    @property
    def spread_bps(self) -> float:
        b, a = self.best_bid, self.best_ask
        if not (b == b and a == a) or b <= 0:
            return float("nan")
        return (a - b) / ((a + b) / 2.0) * 1e4

    def imbalance(self, depth: int = 10) -> float:
        bq = float(self.bids[:depth, 1].sum()) if len(self.bids) else 0.0
        aq = float(self.asks[:depth, 1].sum()) if len(self.asks) else 0.0
        tot = bq + aq
        return (bq - aq) / tot if tot > 0 else 0.0

    def vwap_for_qty(self, side: Side, qty: float) -> tuple[float, float]:
        """Walk the book. Returns ``(vwap, filled_qty)``.

        Hummingbot's ``get_resulting_price_for_amount`` — quoting or arbitraging off
        top-of-book instead of VWAP-for-size is how paper profits evaporate.
        """
        levels = self.asks if side is Side.BUY else self.bids
        remaining, cost, filled = qty, 0.0, 0.0
        for px, sz in levels:
            take = min(remaining, float(sz))
            cost += take * float(px)
            filled += take
            remaining -= take
            if remaining <= 1e-18:
                break
        return (cost / filled if filled > 0 else float("nan")), filled


@dataclass(frozen=True, slots=True)
class FundingRate(MarketEvent):
    """The realized funding rate for the interval ENDING at ``ts_event``."""

    rate: float = 0.0
    mark_price: float = 0.0
    interval_ms: Millis = 8 * 3_600_000
    next_funding_ts: Millis = 0

    kind: ClassVar[DataKind] = DataKind.FUNDING_RATE


@dataclass(frozen=True, slots=True)
class MarkPrice(MarketEvent):
    """Mark price drives liquidation. Never use ``close`` for that."""

    price: float = 0.0
    index_price: float = 0.0

    kind: ClassVar[DataKind] = DataKind.MARK_PRICE


@dataclass(frozen=True, slots=True)
class OpenInterest(MarketEvent):
    oi_base: float = 0.0
    oi_quote: float = 0.0

    kind: ClassVar[DataKind] = DataKind.OPEN_INTEREST


@dataclass(frozen=True, slots=True)
class LiquidationPrint(MarketEvent):
    price: float = 0.0
    qty: float = 0.0
    side: Side = Side.BUY

    kind: ClassVar[DataKind] = DataKind.LIQUIDATIONS


@dataclass(frozen=True, slots=True)
class Slice:
    """Everything the engine may observe at one timestamp.

    ``is_time_pulse`` slices carry no data; they exist so the clock advances through
    gaps and scheduled work (funding, expiries, timeouts) still fires. StockSharp's
    ``TimeMessage`` and LEAN's ``IsTimePulse``.
    """

    ts: Millis
    bars: dict[InstrumentId, Bar] = field(default_factory=dict)
    trades: dict[InstrumentId, tuple[Trade, ...]] = field(default_factory=dict)
    books: dict[InstrumentId, OrderBook] = field(default_factory=dict)
    funding: dict[InstrumentId, FundingRate] = field(default_factory=dict)
    marks: dict[InstrumentId, float] = field(default_factory=dict)
    open_interest: dict[InstrumentId, OpenInterest] = field(default_factory=dict)
    liquidations: dict[InstrumentId, tuple[LiquidationPrint, ...]] = field(default_factory=dict)
    is_time_pulse: bool = False
    #: finer-grained bars for intrabar fill refinement (Freqtrade's timeframe_detail,
    #: but applied to entries as well as exits)
    detail: dict[InstrumentId, tuple[Bar, ...]] = field(default_factory=dict)

    @property
    def has_data(self) -> bool:
        return bool(self.bars or self.trades or self.books or self.funding)

    @property
    def dt(self) -> datetime:
        return from_ms(self.ts)

    def instruments(self) -> set[InstrumentId]:
        return set(self.bars) | set(self.trades) | set(self.books)

    def price(self, iid: InstrumentId) -> float:
        """Best available *transactable* reference price."""
        if (b := self.books.get(iid)) is not None:
            m = b.mid
            if m == m:
                return m
        if (bar := self.bars.get(iid)) is not None:
            return bar.close
        if (tl := self.trades.get(iid)):
            return tl[-1].price
        return float("nan")

    def mark(self, iid: InstrumentId) -> float:
        """Mark price for margin/liquidation. Falls back to last price, loudly-ish."""
        m = self.marks.get(iid)
        if m is not None and m == m:
            return m
        return self.price(iid)
