"""Fill models — where backtest honesty lives or dies.

Three departures from every reference implementation, all deliberate:

1. **Touch is not fill.** Backtrader fills a limit when ``plimit >= plow``; VectorBT fills
   a stop when ``low <= stop <= high``; Freqtrade fills when ``low <= rate <= high``. All
   three inflate mean-reversion results, sometimes by tens of percent, because the bar
   low touching your bid does not mean the queue in front of you cleared. Strict
   penetration is the default; ``touch_fills=True`` is an explicit, logged opt-in.

2. **Slippage is clamped into the bar and may cancel the fill.** Backtrader's
   ``_slip_up``/``_slip_down`` with ``slip_match`` is the honest model; VectorBT's
   unbounded ``price * (1 ± s)`` can fill you outside the bar entirely.

3. **Participation cap.** Per-bar fill is capped at ``participation * volume``; the
   remainder rests. Without this, capacity analysis is meaningless and every backtest
   scales linearly with capital, which is a lie.

Intrabar ordering is fixed and pessimistic: stop-loss is assumed to trigger before
take-profit when both lie inside the bar, because OHLC cannot order intrabar events.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from trident.core.enums import (
    Fidelity,
    Liquidity,
    OrderType,
    RejectReason,
    Side,
    TimeInForce,
)
from trident.core.events import Bar, Millis, OrderBook, Trade
from trident.core.instrument import Instrument
from trident.core.money import ZERO, dec
from trident.core.orders import Order


@dataclass(frozen=True, slots=True)
class FillContext:
    order: Order
    instrument: Instrument
    ts: Millis
    bar: Bar | None = None
    book: OrderBook | None = None
    trades: tuple[Trade, ...] = ()
    mark: float = float("nan")
    #: True on the bar in which the order was created — used to forbid using this bar's
    #: high/low for a stop check when the entry price was not open-safe (VectorBT's
    #: ``is_open_safe``). Otherwise you get lookahead: an entry at the close "stopped out"
    #: by a low that happened before it.
    is_entry_bar: bool = False
    #: participation budget already consumed by other orders on this bar
    volume_used: float = 0.0


@dataclass(frozen=True, slots=True)
class FillResult:
    qty: Decimal = ZERO
    price: Decimal = ZERO
    liquidity: Liquidity = Liquidity.TAKER
    rejected: bool = False
    reason: RejectReason = RejectReason.NONE
    note: str = ""

    @property
    def filled(self) -> bool:
        return self.qty > ZERO and not self.rejected


@dataclass(frozen=True, slots=True)
class FillConfig:
    #: strict penetration required for a resting limit to fill
    touch_fills: bool = False
    #: fraction of bar volume we are willing to be
    participation: float = 0.10
    #: allow a slipped price to fall outside the bar range (dishonest; off by default)
    slip_out_of_bar: bool = False
    #: when a slipped price lands outside the bar, clamp to the extreme instead of
    #: cancelling (Backtrader's ``slip_match``)
    slip_match: bool = True
    #: allow same-bar close execution. Loud opt-in; combined with signals derived from
    #: that close it is straightforward lookahead.
    cheat_on_close: bool = False
    #: model queue position for maker fills when a book is available
    model_queue: bool = True


class FillModel(Protocol):
    fidelity: Fidelity

    def fill(self, ctx: FillContext, cfg: FillConfig) -> FillResult: ...


# --------------------------------------------------------------------------- helpers


def _cap_by_volume(qty: Decimal, ctx: FillContext, cfg: FillConfig) -> Decimal:
    if ctx.bar is None or cfg.participation <= 0:
        return qty
    budget = ctx.bar.volume * cfg.participation - ctx.volume_used
    if budget <= 0:
        return ZERO
    return min(qty, dec(budget))


def _clamp_into_bar(px: float, bar: Bar, cfg: FillConfig) -> float | None:
    """Return the (possibly clamped) price, or ``None`` to cancel the fill."""
    if cfg.slip_out_of_bar or bar.low <= px <= bar.high:
        return px
    if cfg.slip_match:
        return bar.high if px > bar.high else bar.low
    return None


# --------------------------------------------------------------------------- bar model


@dataclass(slots=True)
class BarFillModel:
    """OHLC-only fills. The default when all you have is candles.

    Rules (buy side shown; sell is mirrored):

    ``MARKET``      fill at this bar's open * (1 + slip), clamped into [low, high].
    ``LIMIT L``     open <= L            -> fill at open   (gap price improvement)
                    low  <  L            -> fill at L
                    low  == L            -> no fill unless ``touch_fills``
    ``STOP S``      open >= S            -> fill at open * (1 + slip)
                    high >= S            -> fill at S * (1 + slip)
    ``STOP_LIMIT``  stop rule triggers, then the limit rule applies from that point.
    """

    slippage_bps: float = 1.0
    fidelity: Fidelity = Fidelity.BAR_APPROX

    def fill(self, ctx: FillContext, cfg: FillConfig) -> FillResult:
        bar, o = ctx.bar, ctx.order
        if bar is None:
            return FillResult(note="no bar")
        buy = o.side is Side.BUY
        ot = o.order_type

        if ot.is_trigger and not o.triggered:
            trig = self._check_trigger(ctx)
            if trig is None:
                return FillResult(note="not triggered")
            o.triggered = True
            o.record(ctx.ts, "trigger", note=f"@{trig}")
            if ot in (OrderType.STOP_MARKET, OrderType.TAKE_PROFIT_MARKET, OrderType.TRAILING_STOP):
                return self._market_at(dec(trig), ctx, cfg, taker=True)
            # stop-limit: falls through to the limit branch with the limit price

        if ot is OrderType.MARKET or o.request.close_position:
            ref = bar.close if cfg.cheat_on_close else bar.open
            return self._market_at(dec(ref), ctx, cfg, taker=True)

        limit = o.request.price
        if limit is None:
            return FillResult(
                rejected=True,
                reason=RejectReason.PRICE_OUT_OF_BOUNDS,
                note="limit order without a price",
            )
        lp = float(limit)

        if buy:
            if bar.open <= lp:
                px = bar.open  # gapped through: price improvement
            elif bar.low < lp or (cfg.touch_fills and bar.low <= lp):
                px = lp
            else:
                return FillResult(note="limit not reached")
        else:
            if bar.open >= lp:
                px = bar.open
            elif bar.high > lp or (cfg.touch_fills and bar.high >= lp):
                px = lp
            else:
                return FillResult(note="limit not reached")

        if o.request.time_in_force is TimeInForce.POST_ONLY and px != lp:
            # we only get price improvement by crossing, which a post-only cannot do
            return FillResult(rejected=True, reason=RejectReason.POST_ONLY_WOULD_CROSS)

        qty = _cap_by_volume(o.remaining, ctx, cfg)
        if qty <= ZERO:
            return FillResult(note="participation cap exhausted")
        return FillResult(qty=qty, price=dec(px), liquidity=Liquidity.MAKER)

    # ------------------------------------------------------------------ internals

    def _check_trigger(self, ctx: FillContext) -> float | None:
        o, bar = ctx.order, ctx.bar
        assert bar is not None
        trig = o.request.trigger_price
        if trig is None:
            return None
        t = float(trig)
        buy = o.side is Side.BUY
        stop_like = o.order_type in (
            OrderType.STOP_MARKET,
            OrderType.STOP_LIMIT,
            OrderType.TRAILING_STOP,
        )
        if ctx.is_entry_bar:
            # Only the close is safe on the entry bar: the extremes may predate the entry.
            px = bar.close
            hit = (px >= t) if (buy if stop_like else not buy) else (px <= t)
            return t if hit else None
        if stop_like:
            if buy:
                if bar.open >= t:
                    return bar.open
                return t if bar.high >= t else None
            if bar.open <= t:
                return bar.open
            return t if bar.low <= t else None
        # take-profit trigger: buy triggers on a fall, sell on a rise
        if buy:
            if bar.open <= t:
                return bar.open
            return t if bar.low <= t else None
        if bar.open >= t:
            return bar.open
        return t if bar.high >= t else None

    def _market_at(
        self, ref: Decimal, ctx: FillContext, cfg: FillConfig, taker: bool
    ) -> FillResult:
        bar = ctx.bar
        assert bar is not None
        sign = 1 if ctx.order.side is Side.BUY else -1
        slipped = float(ref) * (1 + sign * self.slippage_bps / 1e4)
        px = _clamp_into_bar(slipped, bar, cfg)
        if px is None:
            return FillResult(
                rejected=True,
                reason=RejectReason.SLIPPAGE_OUT_OF_BAR,
                note=f"slipped {slipped:.8g} outside [{bar.low}, {bar.high}]",
            )
        qty = _cap_by_volume(ctx.order.remaining, ctx, cfg)
        if qty <= ZERO:
            return FillResult(note="participation cap exhausted")
        return FillResult(
            qty=qty,
            price=dec(px),
            liquidity=Liquidity.TAKER if taker else Liquidity.MAKER,
        )


# --------------------------------------------------------------------------- book model


@dataclass(slots=True)
class BookWalkFillModel:
    """L2 fills. Markets walk the book; makers need the book to trade *through* them.

    ``queue_ahead_frac`` is the fraction of the resting size at our price level assumed to
    be ahead of us. 1.0 = we joined the back of the queue (pessimistic and usually right);
    0.0 = we are first in line (optimistic and usually wrong).
    """

    queue_ahead_frac: float = 1.0
    fidelity: Fidelity = Fidelity.L2_QUEUE

    def fill(self, ctx: FillContext, cfg: FillConfig) -> FillResult:
        book, o = ctx.book, ctx.order
        if book is None:
            return BarFillModel().fill(ctx, cfg)
        buy = o.side is Side.BUY

        if o.order_type.is_trigger and not o.triggered:
            trig = o.request.trigger_price
            ref = ctx.mark if ctx.mark == ctx.mark else book.mid
            if trig is None:
                return FillResult(note="no trigger price")
            hit = (ref >= float(trig)) if buy else (ref <= float(trig))
            if not hit:
                return FillResult(note="not triggered")
            o.triggered = True
            o.record(ctx.ts, "trigger", note=f"@{ref}")

        want = float(o.remaining)

        if o.order_type in (
            OrderType.MARKET,
            OrderType.STOP_MARKET,
            OrderType.TAKE_PROFIT_MARKET,
            OrderType.TRAILING_STOP,
        ):
            vwap, filled = book.vwap_for_qty(o.side, want)
            if filled <= 0:
                return FillResult(
                    rejected=True, reason=RejectReason.MARKET_CLOSED, note="empty book"
                )
            return FillResult(qty=dec(filled), price=dec(vwap), liquidity=Liquidity.TAKER)

        limit = o.request.price
        if limit is None:
            return FillResult(rejected=True, reason=RejectReason.PRICE_OUT_OF_BOUNDS)
        lp = float(limit)

        crosses = (lp >= book.best_ask) if buy else (lp <= book.best_bid)
        if crosses:
            if o.request.post_only or o.request.time_in_force is TimeInForce.POST_ONLY:
                return FillResult(rejected=True, reason=RejectReason.POST_ONLY_WOULD_CROSS)
            vwap, filled = book.vwap_for_qty(o.side, want)
            # a crossing limit is capped at its own price
            if filled > 0 and ((buy and vwap <= lp) or (not buy and vwap >= lp)):
                return FillResult(qty=dec(filled), price=dec(vwap), liquidity=Liquidity.TAKER)
            return FillResult(qty=dec(filled), price=dec(lp), liquidity=Liquidity.TAKER)

        # resting maker: only the trade tape can fill us
        traded_through = 0.0
        for t in ctx.trades:
            if (
                (buy and t.price < lp)
                or (buy and t.price == lp and t.side is Side.SELL)
                or ((not buy) and t.price > lp)
                or ((not buy) and t.price == lp and t.side is Side.BUY)
            ):
                traded_through += t.qty
        if traded_through <= 0:
            return FillResult(note="no trade through the level")

        if cfg.model_queue:
            levels = book.bids if buy else book.asks
            ahead = 0.0
            for px, sz in levels:
                if (buy and float(px) >= lp) or ((not buy) and float(px) <= lp):
                    ahead += float(sz)
            ahead *= self.queue_ahead_frac
            traded_through = max(0.0, traded_through - ahead)
        qty = min(dec(traded_through), o.remaining)
        if qty <= ZERO:
            return FillResult(note="queue not cleared")
        return FillResult(qty=qty, price=dec(lp), liquidity=Liquidity.MAKER)


@dataclass(slots=True)
class LatencyFillModel:
    """Wraps another model and holds orders for ``latency_ms`` before they can fill.

    Live venues do not fill an order you have not sent yet. LEAN models this; almost
    nothing in the Python ecosystem does.
    """

    inner: FillModel
    latency_ms: int = 100

    @property
    def fidelity(self) -> Fidelity:
        return self.inner.fidelity

    def fill(self, ctx: FillContext, cfg: FillConfig) -> FillResult:
        if ctx.ts - ctx.order.created_ts < self.latency_ms:
            return FillResult(note=f"in flight ({self.latency_ms}ms latency)")
        return self.inner.fill(ctx, cfg)
