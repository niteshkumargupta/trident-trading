"""Order routing and simulated execution.

``ExecutionHandler`` is the LEAN ``ITransactionHandler`` seam: the engine loop calls
``submit``/``cancel``/``process_pending`` and never knows whether the fills came from a
matching simulation or from Binance. That is what makes backtest, paper and live *one*
code path.

Intra-slice ordering inside ``process_pending`` is fixed and pessimistic:

    stop-loss  ->  take-profit  ->  resting limits  ->  new orders

because OHLC cannot order intrabar events, and assuming the good one happened first is how
backtests lie.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Protocol

from trident.core.enums import (
    CloseType,
    OrderType,
    RejectReason,
    Side,
    TradingMode,
)
from trident.core.events import Slice
from trident.core.money import ONE, ZERO, dec
from trident.core.orders import Fill, Order, OrderRequest, make_order
from trident.engine.context import EngineContext
from trident.engine.fills import BarFillModel, BookWalkFillModel, FillContext, FillModel
from trident.engine.reality import ValidationResult


class ExecutionHandler(Protocol):
    async def submit(self, req: OrderRequest) -> Order: ...
    async def cancel(self, order: Order, reason: str = "") -> bool: ...
    async def cancel_all(self, instrument=None, reason: str = "") -> int: ...
    async def process_pending(self, sl: Slice) -> list[Fill]: ...
    @property
    def open_orders(self) -> list[Order]: ...


def _priority(o: Order) -> int:
    ot = o.order_type
    if ot in (OrderType.STOP_MARKET, OrderType.STOP_LIMIT, OrderType.TRAILING_STOP):
        return 0
    if ot in (OrderType.TAKE_PROFIT_MARKET, OrderType.TAKE_PROFIT_LIMIT):
        return 1
    if ot is OrderType.LIMIT:
        return 2
    return 3


@dataclass(slots=True)
class SimulatedExecution:
    """Matching against historical or live market data.

    Used by ``backtest``, ``paper`` and ``replay`` modes, and alongside the live handler in
    ``shadow`` mode so simulated and real fills can be diffed in bps.
    """

    ctx: EngineContext
    bar_model: FillModel = field(default_factory=BarFillModel)
    book_model: FillModel = field(default_factory=BookWalkFillModel)
    #: called before every fill is applied; return False to veto (risk layer)
    pre_fill_hook: Callable[[Order, Decimal, Decimal], bool] | None = None
    on_fill: Callable[[Fill, Order], None] | None = None
    on_reject: Callable[[Order], None] | None = None

    _orders: dict[str, Order] = field(default_factory=dict)
    _attached_done: set[str] = field(default_factory=set)
    _live: list[Order] = field(default_factory=list)
    _volume_used: dict[tuple, float] = field(default_factory=lambda: defaultdict(float))

    # ------------------------------------------------------------------ submission

    async def submit(self, req: OrderRequest) -> Order:
        ctx = self.ctx
        ts = ctx.now
        inst = ctx.instrument(req.instrument)
        rules = ctx.rules_for_instrument(req.instrument)
        ref = self._reference_price(req.instrument)

        order = make_order(req, ts)
        order.decision_price = ref
        self._orders[order.client_order_id] = order
        ctx.stats.orders_submitted += 1

        if not self._mode_allows(req):
            order.reject(ts, RejectReason.TRADING_MODE, f"trading_mode={ctx.trading_mode.value}")
            return self._rejected(order)

        if not ctx.warmed_up:
            order.reject(
                ts,
                RejectReason.NOT_WARMED_UP,
                "indicators not formed; no order may be submitted before warmup",
            )
            return self._rejected(order)

        v: ValidationResult = rules.validate(req, inst, ref)
        if not v.ok:
            order.reject(ts, v.reason, v.detail)
            return self._rejected(order)
        order.request = v.adjusted or req

        margin = rules.margin_model(inst, ctx.margin_mode_for(req.instrument))
        bp = margin.check(order.request, inst, ref, ctx.portfolio)
        if not bp.ok:
            if bp.max_qty > ZERO and order.request.reduce_only:
                order.request = order.request.with_qty(bp.max_qty)
                order.record(ts, "clamped", note=f"reduce_only -> {bp.max_qty}")
            else:
                order.reject(ts, bp.reason, bp.detail)
                return self._rejected(order)
        elif order.request.reduce_only and bp.max_qty < order.request.qty:
            order.request = order.request.with_qty(bp.max_qty)
            order.record(ts, "clamped", note=f"reduce_only -> {bp.max_qty}")

        if order.request.qty <= ZERO:
            order.reject(ts, RejectReason.SIZE_ZERO_AFTER_ROUNDING)
            return self._rejected(order)

        order.open(ts)
        self._live.append(order)
        return order

    def _rejected(self, order: Order) -> Order:
        self.ctx.stats.orders_rejected += 1
        if self.on_reject:
            self.on_reject(order)
        return order

    def _mode_allows(self, req: OrderRequest) -> bool:
        tm = self.ctx.trading_mode
        if tm is TradingMode.FULL:
            return True
        if tm in (TradingMode.DISABLED, TradingMode.CANCEL_ONLY):
            return False
        pos = self.ctx.portfolio.position(req.instrument)
        reducing = req.reduce_only or (
            pos.qty != ZERO and ((pos.qty > ZERO) != (req.side is Side.BUY))
        )
        if tm is TradingMode.REDUCE_ONLY:
            return reducing
        if tm is TradingMode.LONG_ONLY:
            return req.side is Side.BUY or reducing
        if tm is TradingMode.SHORT_ONLY:
            return req.side is Side.SELL or reducing
        return True

    # ------------------------------------------------------------------ cancellation

    async def cancel(self, order: Order, reason: str = "") -> bool:
        if order.is_done:
            return False
        order.cancel(self.ctx.now, reason)
        if order in self._live:
            self._live.remove(order)
        return True

    async def cancel_all(self, instrument=None, reason: str = "") -> int:
        targets = [o for o in self._live if instrument is None or o.instrument == instrument]
        for o in targets:
            await self.cancel(o, reason)
        return len(targets)

    @property
    def open_orders(self) -> list[Order]:
        return list(self._live)

    def order_by_id(self, client_order_id: str) -> Order | None:
        return self._orders.get(client_order_id)

    @property
    def all_orders(self) -> list[Order]:
        return list(self._orders.values())

    def orders_for(self, instrument) -> list[Order]:
        return [o for o in self._live if o.instrument == instrument]

    # ------------------------------------------------------------------ matching

    async def process_pending(self, sl: Slice) -> list[Fill]:
        ctx = self.ctx
        fills: list[Fill] = []
        if not self._live:
            return fills

        self._volume_used.clear()
        for o in sorted(self._live, key=_priority):
            if o.is_done:
                continue
            if o.request.expire_ts is not None and sl.ts >= o.request.expire_ts:
                o.expire(sl.ts)
                continue
            self._update_trailing(o, sl)
            f = self._try_fill(o, sl)
            if f is not None:
                fills.append(f)

        # Attached stop-loss / take-profit are placed only once the entry has actually
        # filled. Submitting them alongside the entry — which is the obvious thing to do —
        # gets them rejected as reduce-only against a position that does not exist yet,
        # and the strategy silently runs with no protection.
        for f in fills:
            await self._place_attached(self._orders.get(f.order_id))

        # OCO by construction: once a position is flat, its remaining protective orders are
        # dead. A venue cancels them; a simulator that leaves them resting will happily
        # "fill" a stop against a position you no longer hold.
        for iid in {f.instrument for f in fills}:
            if not ctx.portfolio.position(iid).is_open:
                for o in [o for o in self._live if o.instrument == iid and o.request.reduce_only]:
                    await self.cancel(o, reason="position flat")

        self._live = [o for o in self._live if o.is_live]
        return fills

    async def _place_attached(self, o: Order | None) -> None:
        if o is None or o.client_order_id in self._attached_done:
            return
        meta = o.request.meta or {}
        sl_px, tp_px = meta.get("attach_sl"), meta.get("attach_tp")
        trail = meta.get("attach_trail")
        if not (sl_px or tp_px or trail):
            return
        self._attached_done.add(o.client_order_id)
        exit_side = o.side.opposite()
        base = o.request.tag or "attached"

        if sl_px:
            await self.submit(
                OrderRequest(
                    instrument=o.instrument,
                    side=exit_side,
                    qty=o.qty,
                    order_type=OrderType.STOP_MARKET,
                    trigger_price=dec(sl_px),
                    reduce_only=True,
                    tag=f"{base}:sl",
                    parent_id=o.client_order_id,
                )
            )
        if tp_px:
            await self.submit(
                OrderRequest(
                    instrument=o.instrument,
                    side=exit_side,
                    qty=o.qty,
                    order_type=OrderType.TAKE_PROFIT_MARKET,
                    trigger_price=dec(tp_px),
                    reduce_only=True,
                    tag=f"{base}:tp",
                    parent_id=o.client_order_id,
                )
            )
        if trail:
            await self.submit(
                OrderRequest(
                    instrument=o.instrument,
                    side=exit_side,
                    qty=o.qty,
                    order_type=OrderType.TRAILING_STOP,
                    reduce_only=True,
                    tag=f"{base}:trail",
                    parent_id=o.client_order_id,
                    meta={"trail_delta": str(trail)},
                )
            )

    def _try_fill(self, o: Order, sl: Slice) -> Fill | None:
        ctx = self.ctx
        inst = ctx.instrument(o.instrument)
        book = sl.books.get(o.instrument)
        bar = sl.bars.get(o.instrument)
        model = self.book_model if book is not None else self.bar_model
        if book is None and bar is None:
            return None
        if book is None:
            ctx.downgrade_fidelity(self.bar_model.fidelity)
            # An order decided at the close of bar N cannot fill inside bar N: bar N's
            # open, high and low all happened before the decision. It becomes eligible on
            # bar N+1. Freqtrade, Backtrader and VectorBT all get this right in different
            # ways; getting it wrong makes every backtest a time machine.
            if bar is not None and o.created_ts >= bar.close_ts:
                return None

        key = (o.instrument, sl.ts)
        fc = FillContext(
            order=o,
            instrument=inst,
            ts=sl.ts,
            bar=bar,
            book=book,
            trades=sl.trades.get(o.instrument, ()),
            mark=sl.mark(o.instrument),
            is_entry_bar=(o.created_ts > (bar.ts_event if bar else sl.ts)),
            volume_used=self._volume_used[key],
        )
        res = model.fill(fc, ctx.fill_config)
        if res.rejected:
            o.reject(sl.ts, res.reason, res.note)
            self._rejected(o)
            return None
        if not res.filled:
            if res.note:
                o.record(sl.ts, "no_fill", note=res.note)
            return None

        qty = inst.round_qty(min(res.qty, o.remaining))
        if qty <= ZERO:
            return None

        if self.pre_fill_hook and not self.pre_fill_hook(o, qty, res.price):
            o.record(sl.ts, "veto", reason=RejectReason.RISK_VETO)
            return None

        rules = ctx.rules_for_instrument(o.instrument)
        fee, fee_ccy = rules.fee_model.fee(inst, qty, res.price, res.liquidity)

        # Slippage is measured against the price the order *intended* to execute at:
        # a market order against the decision price, a limit against its limit, a stop
        # against its trigger. Comparing a stop fill to the decision price measures the
        # stop distance, not the execution quality.
        if o.order_type.is_trigger and not o.order_type.has_limit_price:
            intended = o.request.trigger_price or o.decision_price
        elif o.order_type.has_limit_price:
            intended = o.request.price or o.decision_price
        else:
            intended = o.decision_price or res.price
        slip_bps = 0.0
        if intended and intended > ZERO:
            slip_bps = float((res.price - intended) / intended) * 1e4 * o.side.sign

        fill = Fill(
            order_id=o.client_order_id,
            instrument=o.instrument,
            side=o.side,
            qty=qty,
            price=res.price,
            fee=fee,
            fee_ccy=fee_ccy or inst.settle_ccy,
            liquidity=res.liquidity,
            ts=sl.ts,
            slippage_bps=slip_bps,
        )
        o.apply_fill(fill)
        self._volume_used[key] += float(qty)

        pos = ctx.portfolio.position(o.instrument)
        pos.leverage = ctx.leverage_for(o.instrument)
        pos.margin_mode = ctx.margin_mode_for(o.instrument)
        ctx.portfolio.apply_fill(fill, close_type=self._close_type(o))
        ctx.stats.fills += 1
        if self.on_fill:
            self.on_fill(fill, o)
        return fill

    def _close_type(self, o: Order) -> CloseType:
        ot = o.order_type
        if ot in (OrderType.STOP_MARKET, OrderType.STOP_LIMIT):
            return CloseType.STOP_LOSS
        if ot is OrderType.TRAILING_STOP:
            return CloseType.TRAILING_STOP
        if ot in (OrderType.TAKE_PROFIT_MARKET, OrderType.TAKE_PROFIT_LIMIT):
            return CloseType.TAKE_PROFIT
        tag = (o.request.tag or "").lower()
        if "liquidat" in tag:
            return CloseType.LIQUIDATED
        if "time" in tag:
            return CloseType.TIME_LIMIT
        return CloseType.SIGNAL

    def _update_trailing(self, o: Order, sl: Slice) -> None:
        if o.order_type is not OrderType.TRAILING_STOP:
            return
        trail = o.request.meta.get("trail_delta")
        if trail is None:
            return
        trail = dec(trail)
        px = dec(sl.mark(o.instrument))
        if px <= ZERO:
            return
        # A SELL trailing stop follows the highs; a BUY trailing stop follows the lows.
        if o.side is Side.SELL:
            o.trail_extreme = px if o.trail_extreme is None else max(o.trail_extreme, px)
            new_trigger = o.trail_extreme * (ONE - trail)
            if o.request.trigger_price is None or new_trigger > o.request.trigger_price:
                from dataclasses import replace

                o.request = replace(o.request, trigger_price=new_trigger)
        else:
            o.trail_extreme = px if o.trail_extreme is None else min(o.trail_extreme, px)
            new_trigger = o.trail_extreme * (ONE + trail)
            if o.request.trigger_price is None or new_trigger < o.request.trigger_price:
                from dataclasses import replace

                o.request = replace(o.request, trigger_price=new_trigger)

    def _reference_price(self, iid) -> Decimal:
        sl = self.ctx.last_slice
        if sl is None:
            return ZERO
        px = sl.price(iid)
        return dec(px) if px == px else ZERO

    # ------------------------------------------------------------------ convenience

    async def close_position(self, iid, tag: str = "close") -> Order | None:
        pos = self.ctx.portfolio.position(iid)
        if not pos.is_open:
            return None
        side = Side.SELL if pos.qty > ZERO else Side.BUY
        return await self.submit(
            OrderRequest(
                instrument=iid,
                side=side,
                qty=pos.abs_qty,
                order_type=OrderType.MARKET,
                reduce_only=True,
                close_position=True,
                tag=tag,
            )
        )
