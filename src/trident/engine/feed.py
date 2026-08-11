"""Data feeds and the synchronizer.

The synchronizer merges N subscriptions into a **single monotone UTC-ordered stream of
slices**. Backtest and live differ only in what drives the frontier: the minimum next
``emit_ts`` across subscriptions, or the wall clock.

Invariant I2 falls out of the design rather than being enforced by discipline: a bar is
only placed in the slice at ``ts_event + interval_ms``, so a strategy reading
``slice.bars[x].close`` at time *t* is reading a bar that finished at or before *t*.
"""

from __future__ import annotations

import heapq
from collections.abc import AsyncIterator, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Protocol

from trident.core.clock import timeframe_ms
from trident.core.events import (
    Bar,
    FundingRate,
    LiquidationPrint,
    MarketEvent,
    MarkPrice,
    Millis,
    OpenInterest,
    OrderBook,
    Slice,
    Trade,
)
from trident.core.instrument import InstrumentId


class DataFeed(Protocol):
    def events(self) -> Iterable[MarketEvent] | AsyncIterator[MarketEvent]: ...
    @property
    def start_ts(self) -> Millis: ...
    @property
    def end_ts(self) -> Millis: ...


@dataclass(slots=True)
class MemoryFeed:
    """Events already in memory, keyed by instrument. Used by the parquet loader, by
    synthetic-data examples, and by tests."""

    streams: dict[InstrumentId, list[MarketEvent]] = field(default_factory=dict)

    def add(self, iid: InstrumentId, events: Iterable[MarketEvent]) -> None:
        self.streams.setdefault(iid, []).extend(events)

    def finalize(self) -> None:
        for evs in self.streams.values():
            evs.sort(key=lambda e: (e.emit_ts, e.ts_event))

    def events(self) -> Iterator[MarketEvent]:
        """K-way merge on ``emit_ts`` — never materializes the union."""
        iters = [iter(v) for v in self.streams.values()]
        yield from heapq.merge(*iters, key=lambda e: e.emit_ts)

    @property
    def start_ts(self) -> Millis:
        return min((e[0].emit_ts for e in self.streams.values() if e), default=0)

    @property
    def end_ts(self) -> Millis:
        return max((e[-1].emit_ts for e in self.streams.values() if e), default=0)


@dataclass(slots=True)
class Synchronizer:
    """Groups events with identical ``emit_ts`` into one ``Slice``.

    ``pulse_ms`` inserts empty time-pulse slices through data gaps so scheduled work
    (funding settlement, order expiry, executor timeouts) still fires when nothing trades.
    Without it, a weekend gap silently skips three funding settlements.
    """

    feed: DataFeed
    pulse_ms: Millis | None = None
    #: instruments whose bars should also be exposed as ``slice.detail`` for intrabar
    #: fill refinement (Freqtrade's timeframe_detail, applied to entries too)
    detail_interval_ms: Millis | None = None

    def stream(self) -> Iterator[Slice]:
        buf: dict[str, object] = {}
        current: Millis | None = None
        last_emitted: Millis | None = None

        for ev in self.feed.events():
            ts = ev.emit_ts
            if current is None:
                current = ts
            if ts != current:
                sl = self._build(current, buf)
                yield from self._with_pulses(last_emitted, sl)
                last_emitted = current
                buf, current = {}, ts
            self._accumulate(buf, ev)

        if current is not None:
            sl = self._build(current, buf)
            yield from self._with_pulses(last_emitted, sl)

    # ------------------------------------------------------------------ internals

    def _with_pulses(self, last: Millis | None, sl: Slice) -> Iterator[Slice]:
        if self.pulse_ms and last is not None:
            t = last + self.pulse_ms
            while t < sl.ts:
                yield Slice(ts=t, is_time_pulse=True)
                t += self.pulse_ms
        yield sl

    @staticmethod
    def _accumulate(buf: dict, ev: MarketEvent) -> None:
        iid = ev.instrument
        if isinstance(ev, Bar):
            d = buf.setdefault("bars", {})
            prev = d.get(iid)
            # keep the coarsest bar as the primary; finer ones become detail
            if prev is None or ev.interval_ms >= prev.interval_ms:
                if prev is not None:
                    buf.setdefault("detail", {}).setdefault(iid, []).append(prev)
                d[iid] = ev
            else:
                buf.setdefault("detail", {}).setdefault(iid, []).append(ev)
        elif isinstance(ev, Trade):
            buf.setdefault("trades", {}).setdefault(iid, []).append(ev)
        elif isinstance(ev, OrderBook):
            buf.setdefault("books", {})[iid] = ev
        elif isinstance(ev, FundingRate):
            buf.setdefault("funding", {})[iid] = ev
            if ev.mark_price:
                buf.setdefault("marks", {})[iid] = ev.mark_price
        elif isinstance(ev, MarkPrice):
            buf.setdefault("marks", {})[iid] = ev.price
        elif isinstance(ev, OpenInterest):
            buf.setdefault("oi", {})[iid] = ev
        elif isinstance(ev, LiquidationPrint):
            buf.setdefault("liq", {}).setdefault(iid, []).append(ev)

    @staticmethod
    def _build(ts: Millis, buf: dict) -> Slice:
        bars = buf.get("bars", {})
        marks = dict(buf.get("marks", {}))
        # fall back to bar close for the mark when the venue mark series is absent
        for iid, b in bars.items():
            marks.setdefault(iid, b.close)
        return Slice(
            ts=ts,
            bars=bars,
            trades={k: tuple(v) for k, v in buf.get("trades", {}).items()},
            books=buf.get("books", {}),
            funding=buf.get("funding", {}),
            marks=marks,
            open_interest=buf.get("oi", {}),
            liquidations={k: tuple(v) for k, v in buf.get("liq", {}).items()},
            detail={
                k: tuple(sorted(v, key=lambda b: b.ts_event))
                for k, v in buf.get("detail", {}).items()
            },
        )


def bars_from_arrays(
    iid: InstrumentId,
    ts: list[int],
    o: list[float],
    h: list[float],
    l: list[float],  # noqa: E741
    c: list[float],
    v: list[float],
    timeframe: str = "1h",
) -> list[Bar]:
    ms = timeframe_ms(timeframe)
    return [
        Bar(
            instrument=iid,
            ts_event=t,
            ts_recv=t + ms,
            open=oo,
            high=hh,
            low=ll,
            close=cc,
            volume=vv,
            interval_ms=ms,
        )
        for t, oo, hh, ll, cc, vv in zip(ts, o, h, l, c, v, strict=True)
    ]
