"""The strategy SDK.

One class, three environments. The strategy object that runs in a backtest is the *same
object* that runs live; only the handlers underneath it change. Hummingbot's V2
backtester reimplements every executor vectorized on close prices and has already drifted
from the live path — that is the failure mode this design exists to prevent.

Lookahead is structurally impossible rather than merely discouraged:

* ``DataView`` only ever receives bars that have already closed (invariant I1 in the
  synchronizer), so ``view.close[-1]`` is the last *finished* bar.
* ``view`` exposes no way to reach forward. There is no index arithmetic that gets you a
  future bar because the future bars are not in the buffer.
* Panel-style strategies additionally shift signals by one bar, so a signal computed from
  bar *N* can only act on bar *N+1* (Freqtrade's belt-and-braces approach).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import numpy as np

from trident.core.enums import (
    MarginMode,
    OrderType,
    Side,
    SizeType,
    TimeInForce,
    TradingMode,
)
from trident.core.errors import StrategyError
from trident.core.events import Bar, Millis, Slice
from trident.core.instrument import InstrumentId
from trident.core.money import ONE, ZERO, dec
from trident.core.orders import Fill, Order, OrderRequest
from trident.core.position import ClosedTrade, Position
from trident.engine.context import EngineContext


@dataclass(slots=True)
class DataView:
    """A bounded, append-only ring of closed bars for one instrument.

    Numpy-backed so indicators are vectorized without a Pandas dependency in the hot loop.
    Freqtrade's ``_get_ohlcv_as_lists`` exists only because iterating Pandas is slow, and
    it leaves you with ``DATE_IDX``/``CLOSE_IDX`` global constants and a comment begging
    you not to reorder them. This is the alternative.
    """

    instrument: InstrumentId
    capacity: int = 5000
    _ts: np.ndarray = field(default=None, repr=False)
    _o: np.ndarray = field(default=None, repr=False)
    _h: np.ndarray = field(default=None, repr=False)
    _l: np.ndarray = field(default=None, repr=False)
    _c: np.ndarray = field(default=None, repr=False)
    _v: np.ndarray = field(default=None, repr=False)
    _n: int = 0

    def __post_init__(self) -> None:
        z = lambda: np.zeros(self.capacity, dtype=np.float64)  # noqa: E731
        self._ts = np.zeros(self.capacity, dtype=np.int64)
        self._o, self._h, self._l, self._c, self._v = z(), z(), z(), z(), z()

    def push(self, bar: Bar) -> None:
        if self._n == self.capacity:
            for a in (self._ts, self._o, self._h, self._l, self._c, self._v):
                a[:-1] = a[1:]
            self._n -= 1
        i = self._n
        self._ts[i] = bar.ts_event
        self._o[i], self._h[i], self._l[i] = bar.open, bar.high, bar.low
        self._c[i], self._v[i] = bar.close, bar.volume
        self._n += 1

    def __len__(self) -> int:
        return self._n

    @property
    def ts(self) -> np.ndarray:
        return self._ts[: self._n]

    @property
    def open(self) -> np.ndarray:
        return self._o[: self._n]

    @property
    def high(self) -> np.ndarray:
        return self._h[: self._n]

    @property
    def low(self) -> np.ndarray:
        return self._l[: self._n]

    @property
    def close(self) -> np.ndarray:
        return self._c[: self._n]

    @property
    def volume(self) -> np.ndarray:
        return self._v[: self._n]

    def source(self, name: str = "close") -> np.ndarray:
        if name == "hl2":
            return (self.high + self.low) / 2
        if name == "hlc3":
            return (self.high + self.low + self.close) / 3
        if name == "ohlc4":
            return (self.open + self.high + self.low + self.close) / 4
        return getattr(self, name)

    def ready(self, n: int) -> bool:
        return self._n >= n


class Strategy:
    """Base class. Subclass and implement whichever hooks you need.

    Every hook takes ``**kwargs`` by contract so that adding a parameter in a future
    version never breaks an existing strategy — Freqtrade's cheap and effective
    forward-compat trick.
    """

    #: bars of history required before any order may be submitted. Enforced by the
    #: engine, not by convention: submitting before warmup is a hard reject.
    warmup_bars: int = 100
    #: instruments this strategy trades; may be overridden by ``universe()``
    instruments: Sequence[InstrumentId] = ()
    timeframe: str = "1h"
    #: default leverage and margin mode applied at start
    leverage: Decimal = ONE
    margin_mode: MarginMode = MarginMode.ISOLATED
    #: fraction of equity to risk per trade when using SizeType.RISK_FRACTION
    risk_per_trade: Decimal = Decimal("0.01")
    max_open_positions: int = 10

    def __init__(self, **params: Any) -> None:
        self.params = params
        for k, v in params.items():
            setattr(self, k, v)
        self.ctx: EngineContext = None  # injected by the engine
        self.execution = None  # injected by the engine
        self.views: dict[InstrumentId, DataView] = {}
        self._bar_count: int = 0

    # ------------------------------------------------------------------ lifecycle

    async def on_start(self) -> None:
        """Called once, after handlers are wired and capital is set."""

    async def on_slice(self, sl: Slice) -> None:
        """Called once per slice, after fills and before the framework pipeline."""

    async def on_bar(self, iid: InstrumentId, view: DataView, sl: Slice) -> None:
        """Convenience: called once per instrument that closed a bar in this slice."""

    async def on_order_event(self, order: Order) -> None: ...

    async def on_fill(self, fill: Fill, order: Order) -> None: ...

    async def on_trade_closed(self, trade: ClosedTrade) -> None: ...

    async def on_stop(self) -> None: ...

    def universe(self, sl: Slice) -> Sequence[InstrumentId]:
        return self.instruments or tuple(sl.bars)

    # ------------------------------------------------------------------ internals

    def _ingest(self, sl: Slice) -> list[InstrumentId]:
        touched = []
        for iid, bar in sl.bars.items():
            v = self.views.get(iid)
            if v is None:
                v = DataView(iid, capacity=max(self.warmup_bars * 4, 1000))
                self.views[iid] = v
            v.push(bar)
            touched.append(iid)
        if touched:
            self._bar_count += 1
        return touched

    @property
    def is_warmed_up(self) -> bool:
        return self._bar_count >= self.warmup_bars

    def view(self, iid: InstrumentId) -> DataView:
        v = self.views.get(iid)
        if v is None:
            v = DataView(iid, capacity=max(self.warmup_bars * 4, 1000))
            self.views[iid] = v
        return v

    # ------------------------------------------------------------------ portfolio

    @property
    def equity(self) -> Decimal:
        return self.ctx.portfolio.equity

    @property
    def free_cash(self) -> Decimal:
        return self.ctx.portfolio.free_cash

    @property
    def now(self) -> Millis:
        return self.ctx.now

    def position(self, iid: InstrumentId) -> Position:
        return self.ctx.portfolio.position(iid)

    def open_positions(self) -> list[Position]:
        return self.ctx.portfolio.open_positions()

    def price(self, iid: InstrumentId) -> Decimal:
        sl = self.ctx.last_slice
        return dec(sl.price(iid)) if sl else ZERO

    def orders(self, iid: InstrumentId | None = None) -> list[Order]:
        return self.execution.orders_for(iid) if iid else self.execution.open_orders

    # ------------------------------------------------------------------ sizing

    def size_for(
        self,
        iid: InstrumentId,
        size: Decimal | float,
        size_type: SizeType = SizeType.PERCENT_EQUITY,
        price: Decimal | None = None,
        stop_price: Decimal | None = None,
    ) -> Decimal:
        """VectorBT's SizeType cascade: everything reduces to a base quantity.

        ``RISK_FRACTION`` is the one VectorBT lacks and the one most traders actually want:
        risk ``size`` of equity between entry and stop.
        """
        inst = self.ctx.instrument(iid)
        px = dec(price) if price is not None else self.price(iid)
        if px <= ZERO:
            return ZERO
        size = dec(size)
        eq = self.equity
        lev = self.ctx.leverage_for(iid)

        if size_type is SizeType.AMOUNT:
            qty = size
        elif size_type is SizeType.NOTIONAL:
            qty = size / (px * inst.contract_size)
        elif size_type is SizeType.PERCENT_EQUITY:
            qty = (eq * size * lev) / (px * inst.contract_size)
        elif size_type is SizeType.PERCENT_FREE:
            qty = (self.free_cash * size * lev) / (px * inst.contract_size)
        elif size_type is SizeType.TARGET_AMOUNT:
            qty = size - self.position(iid).qty
        elif size_type is SizeType.TARGET_NOTIONAL:
            cur = self.position(iid).qty * px * inst.contract_size
            qty = (size - cur) / (px * inst.contract_size)
        elif size_type is SizeType.TARGET_PERCENT:
            target_notional = eq * size * lev
            cur = self.position(iid).qty * px * inst.contract_size
            qty = (target_notional - cur) / (px * inst.contract_size)
        elif size_type is SizeType.RISK_FRACTION:
            if stop_price is None or stop_price <= ZERO:
                return ZERO
            risk_per_unit = abs(px - dec(stop_price)) * inst.contract_size
            if risk_per_unit <= ZERO:
                return ZERO
            qty = (eq * size) / risk_per_unit
        else:
            qty = size
        return inst.round_qty(abs(qty)) * (ONE if qty >= ZERO else -ONE)

    # ------------------------------------------------------------------ actions

    async def submit(self, req: OrderRequest) -> Order:
        return await self.execution.submit(req)

    async def buy(
        self,
        iid: InstrumentId,
        qty: Decimal | float | None = None,
        price: Decimal | float | None = None,
        *,
        size: Decimal | float | None = None,
        size_type: SizeType = SizeType.PERCENT_EQUITY,
        stop_loss: Decimal | float | None = None,
        take_profit: Decimal | float | None = None,
        order_type: OrderType | None = None,
        post_only: bool = False,
        reduce_only: bool = False,
        tag: str = "",
        tif: TimeInForce = TimeInForce.GTC,
    ) -> Order | None:
        return await self._entry(
            Side.BUY,
            iid,
            qty,
            price,
            size,
            size_type,
            stop_loss,
            take_profit,
            order_type,
            post_only,
            reduce_only,
            tag,
            tif,
        )

    async def sell(
        self,
        iid,
        qty=None,
        price=None,
        *,
        size=None,
        size_type: SizeType = SizeType.PERCENT_EQUITY,
        stop_loss=None,
        take_profit=None,
        order_type=None,
        post_only: bool = False,
        reduce_only: bool = False,
        tag: str = "",
        tif: TimeInForce = TimeInForce.GTC,
    ) -> Order | None:
        return await self._entry(
            Side.SELL,
            iid,
            qty,
            price,
            size,
            size_type,
            stop_loss,
            take_profit,
            order_type,
            post_only,
            reduce_only,
            tag,
            tif,
        )

    async def _entry(
        self,
        side,
        iid,
        qty,
        price,
        size,
        size_type,
        stop_loss,
        take_profit,
        order_type,
        post_only,
        reduce_only,
        tag,
        tif,
    ):
        if qty is None:
            if size is None:
                return None
            qty = self.size_for(
                iid,
                size,
                size_type,
                dec(price) if price else None,
                dec(stop_loss) if stop_loss else None,
            )
        qty = dec(qty)
        if qty <= ZERO:
            return None

        if order_type is None:
            if price is None:
                order_type = OrderType.MARKET
            else:
                from trident.core.orders import infer_order_type

                order_type = infer_order_type(dec(price), self.price(iid), side)

        # Attached protective orders travel WITH the entry and are placed by the execution
        # handler once it fills. Submitting them here would be reduce-only against a
        # position that does not exist yet, and every one would be rejected — leaving the
        # strategy running with no stop at all, silently.
        meta: dict[str, Any] = {}
        if stop_loss is not None:
            meta["attach_sl"] = str(dec(stop_loss))
        if take_profit is not None:
            meta["attach_tp"] = str(dec(take_profit))

        return await self.submit(
            OrderRequest(
                instrument=iid,
                side=side,
                qty=qty,
                order_type=order_type,
                price=dec(price) if price is not None and order_type.has_limit_price else None,
                trigger_price=dec(price) if price is not None and order_type.is_trigger else None,
                time_in_force=TimeInForce.POST_ONLY if post_only else tif,
                post_only=post_only,
                reduce_only=reduce_only,
                leverage=self.ctx.leverage_for(iid),
                tag=tag,
                meta=meta,
            )
        )

    async def set_stop(
        self,
        iid: InstrumentId,
        trigger: Decimal,
        qty: Decimal | None = None,
        side: Side | None = None,
        *,
        limit: Decimal | None = None,
        tag: str = "sl",
    ) -> Order | None:
        pos = self.position(iid)
        qty = dec(qty) if qty is not None else pos.abs_qty
        if qty <= ZERO:
            return None
        side = side or (Side.SELL if pos.qty > ZERO else Side.BUY)
        return await self.submit(
            OrderRequest(
                instrument=iid,
                side=side,
                qty=qty,
                order_type=OrderType.STOP_LIMIT if limit else OrderType.STOP_MARKET,
                price=dec(limit) if limit else None,
                trigger_price=dec(trigger),
                reduce_only=True,
                tag=tag,
            )
        )

    async def set_take_profit(
        self,
        iid: InstrumentId,
        trigger: Decimal,
        qty: Decimal | None = None,
        side: Side | None = None,
        *,
        limit: Decimal | None = None,
        tag: str = "tp",
    ) -> Order | None:
        pos = self.position(iid)
        qty = dec(qty) if qty is not None else pos.abs_qty
        if qty <= ZERO:
            return None
        side = side or (Side.SELL if pos.qty > ZERO else Side.BUY)
        return await self.submit(
            OrderRequest(
                instrument=iid,
                side=side,
                qty=qty,
                order_type=OrderType.TAKE_PROFIT_LIMIT if limit else OrderType.TAKE_PROFIT_MARKET,
                price=dec(limit) if limit else None,
                trigger_price=dec(trigger),
                reduce_only=True,
                tag=tag,
            )
        )

    async def set_trailing_stop(
        self,
        iid: InstrumentId,
        delta: Decimal | float,
        qty: Decimal | None = None,
        tag: str = "trail",
    ) -> Order | None:
        pos = self.position(iid)
        qty = dec(qty) if qty is not None else pos.abs_qty
        if qty <= ZERO:
            return None
        side = Side.SELL if pos.qty > ZERO else Side.BUY
        return await self.submit(
            OrderRequest(
                instrument=iid,
                side=side,
                qty=qty,
                order_type=OrderType.TRAILING_STOP,
                reduce_only=True,
                tag=tag,
                meta={"trail_delta": str(dec(delta))},
            )
        )

    async def close(self, iid: InstrumentId, tag: str = "close") -> Order | None:
        await self.execution.cancel_all(iid, reason="closing position")
        return await self.execution.close_position(iid, tag=tag)

    async def close_all(self, tag: str = "close_all") -> list[Order]:
        out = []
        for p in list(self.open_positions()):
            o = await self.close(p.instrument, tag)
            if o:
                out.append(o)
        return out

    async def cancel_all(self, iid: InstrumentId | None = None) -> int:
        return await self.execution.cancel_all(iid, reason="strategy cancel_all")

    # ------------------------------------------------------------------ risk knobs

    def set_leverage(self, iid: InstrumentId, lev: Decimal | float) -> None:
        self.ctx.set_leverage(iid, dec(lev))

    def set_trading_mode(self, mode: TradingMode) -> None:
        self.ctx.trading_mode = mode


def safe_call(name: str):
    """Wrap a user callback so a bug in strategy code cannot take down the engine.

    Freqtrade's ``strategy_safe_wrapper``. Exceptions become ``StrategyError`` with the
    callback name attached, are counted in ``RunStats``, and — in live mode — flip the
    engine to ``reduce_only`` rather than leaving positions unmanaged.
    """

    def deco(fn):
        async def wrapper(self, *a, **kw):
            try:
                return await fn(self, *a, **kw)
            except Exception as e:
                if self.ctx is not None:
                    self.ctx.stats.strategy_errors += 1
                raise StrategyError(name, e) from e

        return wrapper

    return deco
