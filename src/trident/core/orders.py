"""Orders, fills and the order log.

Two deliberate choices:

* ``client_order_id`` is generated and persisted **before** the request leaves the
  process. A ``RequestTimeout`` on submit means ``OrderStatus.UNKNOWN``, never a blind
  retry: the reconciler resolves it by client id. This one discipline eliminates most
  production incidents with ccxt.
* Every order carries an ``OrderLog`` of every state transition with pre-state, request
  and post-state. VectorBT's 38-field ``log_dt`` makes "why did this not fill?" answerable
  without a debugger, and it is the natural diff target for backtest-vs-live
  reconciliation in shadow mode.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from trident.core.enums import (
    Liquidity,
    OrderStatus,
    OrderType,
    RejectReason,
    Side,
    TimeInForce,
    TriggerPriceType,
)
from trident.core.events import Millis, iso
from trident.core.instrument import InstrumentId
from trident.core.money import ZERO, dec

_counter = itertools.count(1)


def new_client_id(prefix: str = "TRI") -> str:
    """Deterministic within a process, unique across restarts via the caller's prefix."""
    return f"{prefix}-{next(_counter):09d}"


@dataclass(frozen=True, slots=True)
class OrderRequest:
    """What the strategy asked for. Immutable; the mutable state lives on ``Order``."""

    instrument: InstrumentId
    side: Side
    qty: Decimal
    order_type: OrderType = OrderType.MARKET
    price: Decimal | None = None
    trigger_price: Decimal | None = None
    trigger_by: TriggerPriceType = TriggerPriceType.MARK
    time_in_force: TimeInForce = TimeInForce.GTC
    reduce_only: bool = False
    post_only: bool = False
    close_position: bool = False
    leverage: Decimal | None = None
    client_order_id: str = ""
    tag: str = ""
    #: link to the executor / strategy leg that produced it
    parent_id: str = ""
    expire_ts: Millis | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    def with_qty(self, qty: Decimal) -> OrderRequest:
        from dataclasses import replace

        return replace(self, qty=dec(qty))


@dataclass(frozen=True, slots=True)
class Fill:
    order_id: str
    instrument: InstrumentId
    side: Side
    qty: Decimal
    price: Decimal
    fee: Decimal
    fee_ccy: str
    liquidity: Liquidity
    ts: Millis
    trade_id: str = ""
    #: realized PnL attributable to this fill (non-zero only when reducing)
    realized_pnl: Decimal = ZERO
    #: modelled slippage vs the decision price, in bps — the honesty metric
    slippage_bps: float = 0.0

    @property
    def notional(self) -> Decimal:
        return self.qty * self.price

    @property
    def signed_qty(self) -> Decimal:
        return self.qty * self.side.sign


@dataclass(slots=True)
class OrderLogEntry:
    ts: Millis
    event: str
    status: OrderStatus
    filled: Decimal
    remaining: Decimal
    avg_price: Decimal
    reason: RejectReason = RejectReason.NONE
    note: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:
        r = f" reason={self.reason.value}" if self.reason is not RejectReason.NONE else ""
        return (
            f"[{iso(self.ts)}] {self.event:<12} {self.status.value:<17} "
            f"filled={self.filled} rem={self.remaining} avg={self.avg_price}{r} {self.note}"
        )


@dataclass(slots=True)
class Order:
    """Mutable order state. One per submitted request."""

    request: OrderRequest
    client_order_id: str
    venue_order_id: str | None = None
    status: OrderStatus = OrderStatus.PENDING
    filled_qty: Decimal = ZERO
    avg_fill_price: Decimal = ZERO
    fees_paid: Decimal = ZERO
    reject_reason: RejectReason = RejectReason.NONE
    created_ts: Millis = 0
    updated_ts: Millis = 0
    triggered: bool = False
    fills: list[Fill] = field(default_factory=list)
    log: list[OrderLogEntry] = field(default_factory=list)
    #: for trailing stops
    trail_extreme: Decimal | None = None
    #: reference price at the moment the strategy decided. Slippage is measured against
    #: this, not against the fill's own bar — otherwise you are measuring the overnight
    #: gap and calling it execution cost.
    decision_price: Decimal = ZERO

    # ------------------------------------------------------------------ views

    @property
    def instrument(self) -> InstrumentId:
        return self.request.instrument

    @property
    def side(self) -> Side:
        return self.request.side

    @property
    def order_type(self) -> OrderType:
        return self.request.order_type

    @property
    def qty(self) -> Decimal:
        return self.request.qty

    @property
    def remaining(self) -> Decimal:
        return max(ZERO, self.qty - self.filled_qty)

    @property
    def is_live(self) -> bool:
        return self.status.is_live

    @property
    def is_done(self) -> bool:
        return self.status.is_terminal

    @property
    def signed_filled(self) -> Decimal:
        return self.filled_qty * self.side.sign

    @property
    def notional_filled(self) -> Decimal:
        return self.filled_qty * self.avg_fill_price

    # ------------------------------------------------------------------ mutation

    def record(
        self,
        ts: Millis,
        event: str,
        *,
        reason: RejectReason = RejectReason.NONE,
        note: str = "",
        **extra: Any,
    ) -> None:
        self.updated_ts = ts
        self.log.append(
            OrderLogEntry(
                ts=ts,
                event=event,
                status=self.status,
                filled=self.filled_qty,
                remaining=self.remaining,
                avg_price=self.avg_fill_price,
                reason=reason,
                note=note,
                extra=extra,
            )
        )

    def apply_fill(self, fill: Fill) -> None:
        prev_notional = self.filled_qty * self.avg_fill_price
        self.filled_qty += fill.qty
        if self.filled_qty > ZERO:
            self.avg_fill_price = (prev_notional + fill.qty * fill.price) / self.filled_qty
        self.fees_paid += fill.fee
        self.fills.append(fill)
        self.status = OrderStatus.FILLED if self.remaining <= ZERO else OrderStatus.PARTIALLY_FILLED
        self.record(fill.ts, "fill", note=f"{fill.qty}@{fill.price} {fill.liquidity.value}")

    def open(self, ts: Millis, venue_id: str | None = None) -> None:
        self.status = OrderStatus.OPEN
        if venue_id:
            self.venue_order_id = venue_id
        self.record(ts, "open")

    def cancel(self, ts: Millis, note: str = "") -> None:
        if self.is_done:
            return
        self.status = OrderStatus.CANCELED
        self.record(ts, "cancel", note=note)

    def expire(self, ts: Millis) -> None:
        if self.is_done:
            return
        self.status = OrderStatus.EXPIRED
        self.record(ts, "expire")

    def reject(self, ts: Millis, reason: RejectReason, note: str = "") -> None:
        self.status = OrderStatus.REJECTED
        self.reject_reason = reason
        self.record(ts, "reject", reason=reason, note=note)

    def mark_unknown(self, ts: Millis, note: str = "") -> None:
        """Submit failed in a way that does not tell us whether the venue got it."""
        self.status = OrderStatus.UNKNOWN
        self.record(ts, "unknown", note=note)

    def explain(self) -> str:
        head = (
            f"{self.client_order_id} {self.instrument} {self.side.value} "
            f"{self.order_type.value} qty={self.qty} px={self.request.price} "
            f"trigger={self.request.trigger_price} tif={self.request.time_in_force.value}"
            f"{' reduce_only' if self.request.reduce_only else ''}"
            f"{' post_only' if self.request.post_only else ''}"
        )
        return "\n".join([head, *(f"  {e}" for e in self.log)])


def make_order(req: OrderRequest, ts: Millis, prefix: str = "TRI") -> Order:
    cid = req.client_order_id or new_client_id(prefix)
    o = Order(request=req, client_order_id=cid, created_ts=ts, updated_ts=ts)
    o.record(ts, "created")
    return o


# --------------------------------------------------------------------------- helpers


def infer_order_type(
    price: Decimal | None, reference: Decimal, side: Side, tolerance_bps: Decimal = Decimal(2)
) -> OrderType:
    """Jesse's ergonomic trick: the author writes ``buy = qty, price`` and never names a
    type. ``price ~= reference`` -> market; above -> stop for a buy, limit for a sell.

    Tolerance is in bps of the reference so it works across price magnitudes.
    """
    if price is None or reference <= ZERO:
        return OrderType.MARKET
    diff_bps = abs(price - reference) / reference * Decimal(10_000)
    if diff_bps <= tolerance_bps:
        return OrderType.MARKET
    above = price > reference
    if side is Side.BUY:
        return OrderType.STOP_MARKET if above else OrderType.LIMIT
    return OrderType.LIMIT if above else OrderType.STOP_MARKET
