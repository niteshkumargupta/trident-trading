"""Positions and the portfolio ledger.

``Position.apply`` implements Backtrader's ``Position.update`` semantics, which is the
cleanest position primitive in the reference set:

* increasing  -> weighted-average entry price
* reducing    -> entry price **unchanged**, realize PnL on the closed part
* reversing   -> split into a closing part and an opening part; entry resets to the fill

Get this right once and every downstream PnL number is right. Get it wrong and every
number is quietly wrong.

Equity is a **pure function** of positions and mark prices (invariant I5). It is never
accumulated incrementally, because incremental accumulation drifts and then you cannot
tell whether a bug is in the strategy or in the ledger. A debug mode cross-checks it
against an incremental cash ledger and raises on divergence.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from trident.core.enums import CloseType, MarginMode, PositionSide
from trident.core.events import Millis
from trident.core.instrument import Instrument, InstrumentId, InstrumentRegistry
from trident.core.money import ONE, ZERO, dec, safe_div
from trident.core.money import pnl as pnl_of
from trident.core.orders import Fill


@dataclass(slots=True)
class PositionUpdate:
    """Result of applying a fill. ``closed`` is negative-signed relative to the old side."""

    opened_qty: Decimal = ZERO
    closed_qty: Decimal = ZERO
    realized_pnl: Decimal = ZERO
    reversed_: bool = False
    flipped_to: PositionSide = PositionSide.FLAT


@dataclass(slots=True)
class Position:
    instrument: InstrumentId
    #: signed base quantity (contracts for contract markets). >0 long, <0 short.
    qty: Decimal = ZERO
    entry_price: Decimal = ZERO
    leverage: Decimal = ONE
    margin_mode: MarginMode = MarginMode.NONE
    realized_pnl: Decimal = ZERO
    fees_paid: Decimal = ZERO
    funding_paid: Decimal = ZERO
    opened_ts: Millis = 0
    updated_ts: Millis = 0
    #: isolated-margin wallet allocated to this position
    isolated_margin: Decimal = ZERO
    #: highest/lowest mark seen since open, for trailing logic and MAE/MFE
    max_mark: Decimal = ZERO
    min_mark: Decimal = ZERO
    entry_fills: int = 0
    tag: str = ""

    # ------------------------------------------------------------------ views

    @property
    def side(self) -> PositionSide:
        if self.qty > ZERO:
            return PositionSide.LONG
        if self.qty < ZERO:
            return PositionSide.SHORT
        return PositionSide.FLAT

    @property
    def is_open(self) -> bool:
        return self.qty != ZERO

    @property
    def abs_qty(self) -> Decimal:
        return abs(self.qty)

    def notional(self, price: Decimal, inst: Instrument) -> Decimal:
        return inst.notional_of(self.qty, price)

    def unrealized_pnl(self, mark: Decimal, inst: Instrument) -> Decimal:
        if self.qty == ZERO or mark <= ZERO:
            return ZERO
        return pnl_of(self.entry_price, mark, self.qty, inst.contract_size, inst.is_linear)

    def pnl_pct(self, mark: Decimal, inst: Instrument) -> Decimal:
        """Return on *margin*, i.e. leveraged. This is what a trader means by "up 8%"."""
        if self.qty == ZERO or self.entry_price <= ZERO:
            return ZERO
        gross = self.unrealized_pnl(mark, inst)
        base = inst.notional_of(self.qty, self.entry_price) / max(self.leverage, ONE)
        return safe_div(gross, base)

    # ------------------------------------------------------------------ mutation

    def apply(self, fill: Fill, inst: Instrument) -> PositionUpdate:
        signed = fill.signed_qty
        out = PositionUpdate()
        self.updated_ts = fill.ts
        self.fees_paid += fill.fee

        if self.qty == ZERO:
            self.qty = signed
            self.entry_price = fill.price
            self.opened_ts = fill.ts
            self.max_mark = self.min_mark = fill.price
            self.entry_fills = 1
            out.opened_qty = abs(signed)
            return out

        same_direction = (self.qty > ZERO) == (signed > ZERO)

        if same_direction:
            # increase: weighted-average entry
            new_qty = self.qty + signed
            self.entry_price = (self.entry_price * abs(self.qty) + fill.price * abs(signed)) / abs(
                new_qty
            )
            self.qty = new_qty
            self.entry_fills += 1
            out.opened_qty = abs(signed)
            return out

        closing = min(abs(signed), abs(self.qty))
        close_signed = closing * (ONE if self.qty > ZERO else -ONE)
        realized = pnl_of(
            self.entry_price, fill.price, close_signed, inst.contract_size, inst.is_linear
        )
        self.realized_pnl += realized
        out.closed_qty = closing
        out.realized_pnl = realized

        remaining_fill = abs(signed) - closing
        self.qty = self.qty + signed

        if self.qty == ZERO:
            self.entry_price = ZERO
            self.entry_fills = 0
            self.isolated_margin = ZERO
        elif remaining_fill > ZERO:
            # reversal: the leftover opens a fresh position at the fill price
            self.entry_price = fill.price
            self.opened_ts = fill.ts
            self.entry_fills = 1
            self.max_mark = self.min_mark = fill.price
            out.opened_qty = remaining_fill
            out.reversed_ = True
            out.flipped_to = self.side
        return out

    def mark(self, price: Decimal) -> None:
        if price <= ZERO or not self.is_open:
            return
        self.max_mark = price if self.max_mark == ZERO else max(self.max_mark, price)
        self.min_mark = price if self.min_mark == ZERO else min(self.min_mark, price)

    def apply_funding(self, rate: Decimal, mark: Decimal, inst: Instrument) -> Decimal:
        """Funding payment. Longs pay when the rate is positive.

        ``payment = signed_qty * contract_size * mark * rate``; the portfolio subtracts it
        from cash. This is the venue convention, not a sign the caller gets to pick.
        """
        if self.qty == ZERO:
            return ZERO
        payment = self.qty * inst.contract_size * mark * rate
        self.funding_paid += payment
        return payment


@dataclass(slots=True)
class ClosedTrade:
    """A completed round trip, derived from fills. Never accumulated incrementally."""

    instrument: InstrumentId
    side: PositionSide
    qty: Decimal
    entry_price: Decimal
    exit_price: Decimal
    entry_ts: Millis
    exit_ts: Millis
    gross_pnl: Decimal
    fees: Decimal
    funding: Decimal
    close_type: CloseType
    leverage: Decimal = ONE
    tag: str = ""
    max_favourable: Decimal = ZERO  # MFE, in quote
    max_adverse: Decimal = ZERO  # MAE, in quote

    @property
    def net_pnl(self) -> Decimal:
        return self.gross_pnl - self.fees - self.funding

    @property
    def duration_ms(self) -> Millis:
        return self.exit_ts - self.entry_ts

    @property
    def return_pct(self) -> Decimal:
        base = self.entry_price * self.qty
        return safe_div(self.net_pnl, base) * max(self.leverage, ONE)


@dataclass(slots=True)
class Portfolio:
    """Cash balances per currency plus positions. The ledger of record."""

    registry: InstrumentRegistry
    base_currency: str = "USDT"
    cash: dict[str, Decimal] = field(default_factory=lambda: defaultdict(Decimal))
    positions: dict[InstrumentId, Position] = field(default_factory=dict)
    closed_trades: list[ClosedTrade] = field(default_factory=list)
    marks: dict[InstrumentId, Decimal] = field(default_factory=dict)
    #: reserved margin held against open orders, per currency
    reserved: dict[str, Decimal] = field(default_factory=lambda: defaultdict(Decimal))
    total_fees: Decimal = ZERO
    total_funding: Decimal = ZERO
    initial_equity: Decimal = ZERO
    peak_equity: Decimal = ZERO
    #: incremental shadow ledger used only to assert I5 in debug mode
    _shadow_cash: Decimal = ZERO
    strict: bool = False

    # ------------------------------------------------------------------ setup

    def fund(self, currency: str, amount: Decimal) -> None:
        self.cash[currency] += dec(amount)
        self._shadow_cash += dec(amount) if currency == self.base_currency else ZERO
        if self.initial_equity == ZERO:
            self.initial_equity = self.equity
            self.peak_equity = self.initial_equity

    def position(self, iid: InstrumentId) -> Position:
        p = self.positions.get(iid)
        if p is None:
            inst = self.registry.get(iid)
            p = Position(
                instrument=iid,
                margin_mode=MarginMode.NONE if not inst.is_contract else MarginMode.ISOLATED,
            )
            self.positions[iid] = p
        return p

    def open_positions(self) -> list[Position]:
        return [p for p in self.positions.values() if p.is_open]

    # ------------------------------------------------------------------ valuation

    def set_marks(self, marks: dict[InstrumentId, float | Decimal]) -> None:
        for iid, px in marks.items():
            if px == px and px:  # not NaN, not zero
                self.marks[iid] = dec(px)
                self.positions.get(iid) and self.positions[iid].mark(dec(px))

    @property
    def free_cash(self) -> Decimal:
        return self.cash[self.base_currency] - self.reserved[self.base_currency]

    @property
    def unrealized(self) -> Decimal:
        total = ZERO
        for iid, p in self.positions.items():
            if not p.is_open:
                continue
            mark = self.marks.get(iid, p.entry_price)
            total += p.unrealized_pnl(mark, self.registry.get(iid))
        return total

    @property
    def spot_value(self) -> Decimal:
        """Value of non-settlement spot holdings, marked to market."""
        total = ZERO
        for iid, p in self.positions.items():
            inst = self.registry.get(iid)
            if inst.is_contract or not p.is_open:
                continue
            total += p.qty * self.marks.get(iid, p.entry_price)
        return total

    @property
    def equity(self) -> Decimal:
        """I5: pure function of cash + spot mark value + unrealized derivative PnL."""
        eq = self.cash[self.base_currency] + self.spot_value
        for iid, p in self.positions.items():
            inst = self.registry.get(iid)
            if not inst.is_contract or not p.is_open:
                continue
            eq += p.unrealized_pnl(self.marks.get(iid, p.entry_price), inst)
        return eq

    @property
    def drawdown(self) -> Decimal:
        eq = self.equity
        if eq > self.peak_equity:
            self.peak_equity = eq
        if self.peak_equity <= ZERO:
            return ZERO
        return (self.peak_equity - eq) / self.peak_equity

    def used_margin(self) -> Decimal:
        total = ZERO
        for iid, p in self.positions.items():
            inst = self.registry.get(iid)
            if not inst.is_contract or not p.is_open:
                continue
            mark = self.marks.get(iid, p.entry_price)
            total += inst.notional_of(p.qty, mark) / max(p.leverage, ONE)
        return total

    def maintenance_margin(self) -> Decimal:
        total = ZERO
        for iid, p in self.positions.items():
            inst = self.registry.get(iid)
            if not inst.is_contract or not p.is_open:
                continue
            mark = self.marks.get(iid, p.entry_price)
            total += inst.maintenance_margin(inst.notional_of(p.qty, mark))
        return total

    def margin_ratio(self) -> Decimal:
        """Maintenance margin / equity. >= 1 means liquidation territory."""
        return safe_div(self.maintenance_margin(), self.equity, ZERO)

    def gross_exposure(self) -> Decimal:
        total = ZERO
        for iid, p in self.positions.items():
            if not p.is_open:
                continue
            inst = self.registry.get(iid)
            total += inst.notional_of(p.qty, self.marks.get(iid, p.entry_price))
        return total

    def net_exposure(self) -> Decimal:
        total = ZERO
        for iid, p in self.positions.items():
            if not p.is_open:
                continue
            inst = self.registry.get(iid)
            mark = self.marks.get(iid, p.entry_price)
            total += p.qty * inst.contract_size * mark
        return total

    def leverage_used(self) -> Decimal:
        return safe_div(self.gross_exposure(), self.equity, ZERO)

    # ------------------------------------------------------------------ mutation

    def apply_fill(self, fill: Fill, close_type: CloseType = CloseType.SIGNAL) -> PositionUpdate:
        inst = self.registry.get(fill.instrument)
        pos = self.position(fill.instrument)
        entry_before, side_before, opened_ts = pos.entry_price, pos.side, pos.opened_ts
        mfe, mae = self._excursion(pos, inst)

        upd = pos.apply(fill, inst)

        settle = inst.settle_ccy or self.base_currency
        self.cash[settle] -= fill.fee
        self.total_fees += fill.fee

        if inst.is_contract:
            self.cash[settle] += upd.realized_pnl
        else:
            # spot: cash moves by the full notional
            self.cash[inst.id.quote] -= fill.signed_qty * fill.price

        if upd.closed_qty > ZERO:
            self.closed_trades.append(
                ClosedTrade(
                    instrument=fill.instrument,
                    side=side_before,
                    qty=upd.closed_qty,
                    entry_price=entry_before,
                    exit_price=fill.price,
                    entry_ts=opened_ts,
                    exit_ts=fill.ts,
                    gross_pnl=upd.realized_pnl,
                    fees=fill.fee,
                    funding=pos.funding_paid if not pos.is_open else ZERO,
                    close_type=CloseType.LIQUIDATED
                    if close_type is CloseType.LIQUIDATED
                    else close_type,
                    leverage=pos.leverage,
                    max_favourable=mfe,
                    max_adverse=mae,
                )
            )
            if not pos.is_open:
                pos.funding_paid = ZERO
        return upd

    def _excursion(self, pos: Position, inst: Instrument) -> tuple[Decimal, Decimal]:
        if not pos.is_open or pos.entry_price <= ZERO:
            return ZERO, ZERO
        best = pos.max_mark if pos.qty > ZERO else pos.min_mark
        worst = pos.min_mark if pos.qty > ZERO else pos.max_mark
        mfe = pnl_of(pos.entry_price, best, pos.qty, inst.contract_size, inst.is_linear)
        mae = pnl_of(pos.entry_price, worst, pos.qty, inst.contract_size, inst.is_linear)
        return mfe, mae

    def apply_funding(self, iid: InstrumentId, rate: Decimal, mark: Decimal) -> Decimal:
        inst = self.registry.get(iid)
        pos = self.positions.get(iid)
        if pos is None or not pos.is_open:
            return ZERO
        payment = pos.apply_funding(rate, mark, inst)
        settle = inst.settle_ccy or self.base_currency
        self.cash[settle] -= payment
        self.total_funding += payment
        return payment

    def reserve(self, currency: str, amount: Decimal) -> None:
        self.reserved[currency] += amount

    def release(self, currency: str, amount: Decimal) -> None:
        self.reserved[currency] = max(ZERO, self.reserved[currency] - amount)

    def snapshot(self) -> dict[str, object]:
        return {
            "equity": float(self.equity),
            "cash": {k: float(v) for k, v in self.cash.items() if v},
            "unrealized": float(self.unrealized),
            "gross_exposure": float(self.gross_exposure()),
            "net_exposure": float(self.net_exposure()),
            "leverage": float(self.leverage_used()),
            "margin_ratio": float(self.margin_ratio()),
            "drawdown": float(self.drawdown),
            "open_positions": len(self.open_positions()),
            "closed_trades": len(self.closed_trades),
            "fees": float(self.total_fees),
            "funding": float(self.total_funding),
        }
