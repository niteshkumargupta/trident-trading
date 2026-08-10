"""Reality models: fees, slippage, margin, funding, liquidation, and venue rules.

LEAN's ``IBrokerageModel`` is the shape: a per-instrument bundle of swappable models,
each taking a parameter object rather than positional arguments across ten
implementations. Freqtrade collapses fees to ``self.fee = max(taker, maker)`` for the
entire universe and models slippage as zero; VectorBT, Backtrader and FinRL have no perp
mechanics at all. This module is where the difference is made up.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Protocol

from trident.core.enums import Liquidity, MarginMode, RejectReason, Side
from trident.core.events import Bar, Millis, OrderBook
from trident.core.instrument import Instrument
from trident.core.money import ONE, ZERO, dec, safe_div
from trident.core.orders import Order, OrderRequest
from trident.core.position import Portfolio, Position

# =============================================================================== fees


class FeeModel(Protocol):
    def fee(self, inst: Instrument, qty: Decimal, price: Decimal,
            liquidity: Liquidity) -> tuple[Decimal, str]: ...


@dataclass(slots=True)
class TieredFeeModel:
    """Per-instrument maker/taker with an optional VIP-tier and discount multiplier.

    Maker vs taker is selected by **how the fill happened**, never by the order type. A
    limit order that crosses the spread pays taker.
    """

    maker_override: Decimal | None = None
    taker_override: Decimal | None = None
    #: e.g. 0.75 for a 25% BNB discount
    discount: Decimal = ONE
    #: negative maker fee = rebate
    allow_rebates: bool = True

    def fee(self, inst: Instrument, qty: Decimal, price: Decimal,
            liquidity: Liquidity) -> tuple[Decimal, str]:
        rate = (
            (self.maker_override if self.maker_override is not None else inst.maker_fee)
            if liquidity is Liquidity.MAKER
            else (self.taker_override if self.taker_override is not None else inst.taker_fee)
        )
        rate = rate * self.discount
        if not self.allow_rebates and rate < ZERO:
            rate = ZERO
        notional = inst.notional_of(qty, price)
        return notional * rate, inst.settle_ccy


# =========================================================================== slippage


class SlippageModel(Protocol):
    def slippage_bps(self, inst: Instrument, side: Side, qty: Decimal,
                     price: Decimal, bar: Bar | None, book: OrderBook | None) -> float: ...


@dataclass(slots=True)
class SquareRootImpactModel:
    """``half_spread + k * sqrt(participation)`` in bps.

    The square-root law is the standard market-impact functional form and is far closer to
    reality than a constant. ``k`` is calibrated per venue/instrument from shadow-mode
    fill divergence; the default is a conservative crypto-majors value.
    """

    k_bps: float = 12.0
    min_half_spread_bps: float = 0.5
    max_bps: float = 200.0

    def slippage_bps(self, inst: Instrument, side: Side, qty: Decimal, price: Decimal,
                     bar: Bar | None, book: OrderBook | None) -> float:
        half_spread = self.min_half_spread_bps
        if book is not None:
            s = book.spread_bps
            if s == s:
                half_spread = max(self.min_half_spread_bps, s / 2.0)
        participation = 0.0
        if bar is not None and bar.volume > 0:
            participation = min(1.0, float(qty) / bar.volume)
        return min(self.max_bps, half_spread + self.k_bps * math.sqrt(participation))


@dataclass(slots=True)
class FixedSlippageModel:
    bps: float = 1.0

    def slippage_bps(self, inst, side, qty, price, bar, book) -> float:  # noqa: ANN001
        return self.bps


# ============================================================================= margin


@dataclass(frozen=True, slots=True)
class BuyingPowerResult:
    ok: bool
    max_qty: Decimal = ZERO
    reason: RejectReason = RejectReason.NONE
    detail: str = ""


class MarginModel(Protocol):
    def initial_margin(self, inst: Instrument, qty: Decimal, price: Decimal,
                       leverage: Decimal) -> Decimal: ...

    def maintenance_margin(self, inst: Instrument, qty: Decimal, mark: Decimal) -> Decimal: ...

    def check(self, req: OrderRequest, inst: Instrument, price: Decimal,
              pf: Portfolio) -> BuyingPowerResult: ...

    def liquidation_price(self, pos: Position, inst: Instrument,
                          pf: Portfolio) -> Decimal | None: ...


@dataclass(slots=True)
class SpotCashModel:
    """No leverage, no liquidation. Cash must cover notional plus fee."""

    def initial_margin(self, inst, qty, price, leverage) -> Decimal:  # noqa: ANN001
        return inst.notional_of(qty, price)

    def maintenance_margin(self, inst, qty, mark) -> Decimal:  # noqa: ANN001
        return ZERO

    def check(self, req: OrderRequest, inst: Instrument, price: Decimal,
              pf: Portfolio) -> BuyingPowerResult:
        if req.side is Side.SELL:
            held = pf.position(inst.id).qty
            if req.qty > held:
                return BuyingPowerResult(False, max(ZERO, held), RejectReason.INSUFFICIENT_CASH,
                                         f"holding {held}, tried to sell {req.qty}")
            return BuyingPowerResult(True, req.qty)
        cost = inst.notional_of(req.qty, price) * (ONE + inst.taker_fee)
        free = pf.free_cash
        if cost > free:
            from trident.core.money import max_affordable_qty

            mx = max_affordable_qty(free, price, inst.taker_fee, ZERO, inst.qty_step)
            return BuyingPowerResult(False, mx, RejectReason.INSUFFICIENT_CASH,
                                     f"need {cost}, free {free}")
        return BuyingPowerResult(True, req.qty)

    def liquidation_price(self, pos, inst, pf) -> Decimal | None:  # noqa: ANN001
        return None


@dataclass(slots=True)
class IsolatedPerpModel:
    """Isolated linear perps with tiered maintenance margin.

    Liquidation price for a position with wallet balance ``w`` allocated to it:

        long :  liq = (entry*qty - w + maint_amt) / (qty * (1 - mmr))
        short:  liq = (entry*qty + w - maint_amt) / (qty * (1 + mmr))

    ``liq_buffer`` pulls the trigger toward entry so the engine exits before the venue
    does (Freqtrade's ``liquidation_buffer``, default 5%). Set it to 0 to model the
    venue exactly.
    """

    liq_buffer: Decimal = Decimal("0.05")

    def initial_margin(self, inst: Instrument, qty: Decimal, price: Decimal,
                       leverage: Decimal) -> Decimal:
        return safe_div(inst.notional_of(qty, price), max(leverage, ONE))

    def maintenance_margin(self, inst: Instrument, qty: Decimal, mark: Decimal) -> Decimal:
        return inst.maintenance_margin(inst.notional_of(qty, mark))

    def check(self, req: OrderRequest, inst: Instrument, price: Decimal,
              pf: Portfolio) -> BuyingPowerResult:
        pos = pf.position(inst.id)
        lev = req.leverage or pos.leverage or ONE
        if lev > inst.max_leverage:
            return BuyingPowerResult(False, ZERO, RejectReason.MAX_LEVERAGE,
                                     f"{lev}x > venue max {inst.max_leverage}x")
        # reducing exposure never needs margin
        reducing = req.reduce_only or (pos.qty != ZERO and (pos.qty > ZERO) != (req.side is Side.BUY))
        if reducing:
            if req.reduce_only and req.qty > pos.abs_qty:
                return BuyingPowerResult(True, pos.abs_qty, RejectReason.NONE, "clamped to position")
            return BuyingPowerResult(True, req.qty)

        im = self.initial_margin(inst, req.qty, price, lev)
        fee = inst.notional_of(req.qty, price) * inst.taker_fee
        free = pf.free_cash
        if im + fee > free:
            max_notional = max(ZERO, (free - fee)) * lev
            mx = inst.round_qty(safe_div(max_notional, price * inst.contract_size))
            return BuyingPowerResult(False, mx, RejectReason.INSUFFICIENT_MARGIN,
                                     f"need {im + fee}, free {free}")
        return BuyingPowerResult(True, req.qty)

    def liquidation_price(self, pos: Position, inst: Instrument,
                          pf: Portfolio) -> Decimal | None:
        if not pos.is_open or pos.entry_price <= ZERO:
            return None
        qty = pos.abs_qty * inst.contract_size
        entry = pos.entry_price
        wallet = pos.isolated_margin or safe_div(entry * qty, max(pos.leverage, ONE))
        tier = inst.tier_for(entry * qty)
        mmr, ma = tier.maintenance_margin_rate, tier.maintenance_amount
        denom_long = qty * (ONE - mmr)
        denom_short = qty * (ONE + mmr)
        if pos.qty > ZERO:
            if denom_long <= ZERO:
                return None
            liq = (entry * qty - wallet + ma) / denom_long
        else:
            if denom_short <= ZERO:
                return None
            liq = (entry * qty + wallet - ma) / denom_short
        if liq <= ZERO:
            return None
        if self.liq_buffer > ZERO:
            gap = (entry - liq) * self.liq_buffer
            liq = liq + gap
        return liq


@dataclass(slots=True)
class CrossPerpModel(IsolatedPerpModel):
    """Cross margin: the whole wallet backs every position.

    Freqtrade's generic model *raises* for cross, and its Binance override fakes other
    positions' mark price as their open rate during backtests. We have every mark price
    in the slice, so we use them.
    """

    def liquidation_price(self, pos: Position, inst: Instrument,
                          pf: Portfolio) -> Decimal | None:
        if not pos.is_open or pos.entry_price <= ZERO:
            return None
        qty_signed = pos.qty * inst.contract_size
        entry = pos.entry_price

        wallet = pf.cash[inst.settle_ccy or pf.base_currency]
        other_upnl = ZERO
        other_mm = ZERO
        for iid, p in pf.positions.items():
            if iid == pos.instrument or not p.is_open:
                continue
            other = pf.registry.get(iid)
            if not other.is_contract:
                continue
            mark = pf.marks.get(iid, p.entry_price)
            other_upnl += p.unrealized_pnl(mark, other)
            other_mm += other.maintenance_margin(other.notional_of(p.qty, mark))

        tier = inst.tier_for(abs(qty_signed) * entry)
        mmr, ma = tier.maintenance_margin_rate, tier.maintenance_amount
        side = ONE if pos.qty > ZERO else -ONE
        denom = abs(qty_signed) * mmr - qty_signed
        if denom == ZERO:
            return None
        liq = ((wallet + other_upnl - other_mm + ma) - qty_signed * entry) / denom
        if liq <= ZERO:
            return None
        if self.liq_buffer > ZERO:
            liq = liq + (entry - liq) * self.liq_buffer * side * side
        return liq


# ============================================================================ funding


class FundingModel(Protocol):
    def interval_ms(self, inst: Instrument) -> Millis: ...

    def payment(self, pos: Position, inst: Instrument, rate: Decimal,
                mark: Decimal) -> Decimal: ...


@dataclass(slots=True)
class StandardFundingModel:
    """Funding is *data plus a model*, never a constant.

    ``payment = signed_qty * contract_size * mark * rate``. Longs pay when the rate is
    positive. The interval comes from the instrument (8h on Binance/Bybit, 1h on
    Hyperliquid), never from a hardcoded engine constant.
    """

    def interval_ms(self, inst: Instrument) -> Millis:
        return inst.funding_interval_hours * 3_600_000

    def payment(self, pos: Position, inst: Instrument, rate: Decimal,
                mark: Decimal) -> Decimal:
        if not pos.is_open:
            return ZERO
        return pos.qty * inst.contract_size * mark * rate


# ======================================================================== venue rules


@dataclass(slots=True)
class ValidationResult:
    ok: bool
    reason: RejectReason = RejectReason.NONE
    detail: str = ""
    adjusted: OrderRequest | None = None


@dataclass(slots=True)
class VenueRules:
    """LEAN's ``IBrokerageModel``: everything environment-specific for one venue."""

    name: str = "generic"
    fee_model: FeeModel = field(default_factory=TieredFeeModel)
    slippage_model: SlippageModel = field(default_factory=SquareRootImpactModel)
    spot_margin: MarginModel = field(default_factory=SpotCashModel)
    isolated_margin: MarginModel = field(default_factory=IsolatedPerpModel)
    cross_margin: MarginModel = field(default_factory=CrossPerpModel)
    funding_model: FundingModel = field(default_factory=StandardFundingModel)

    def margin_model(self, inst: Instrument, mode: MarginMode) -> MarginModel:
        if not inst.is_contract:
            return self.spot_margin
        return self.cross_margin if mode is MarginMode.CROSS else self.isolated_margin

    def validate(self, req: OrderRequest, inst: Instrument,
                 reference_price: Decimal) -> ValidationResult:
        """Tick/lot/min-notional/price-bound checks, with rounding applied.

        Rounding happens *before* the fill, exactly as the venue would do it, so a
        backtest cannot fill a size the venue would have rejected.
        """
        qty = inst.round_qty(req.qty)
        if qty <= ZERO:
            return ValidationResult(False, RejectReason.SIZE_ZERO_AFTER_ROUNDING,
                                    f"{req.qty} rounded to 0 at step {inst.qty_step}")
        if qty < inst.min_qty:
            return ValidationResult(False, RejectReason.MIN_QTY,
                                    f"{qty} < min_qty {inst.min_qty}")
        if inst.max_qty is not None and qty > inst.max_qty:
            return ValidationResult(False, RejectReason.MAX_QTY,
                                    f"{qty} > max_qty {inst.max_qty}")

        px = req.price
        if px is not None:
            px = inst.round_price(px)
            if inst.min_price is not None and px < inst.min_price:
                return ValidationResult(False, RejectReason.PRICE_OUT_OF_BOUNDS, f"{px}")
            if inst.max_price is not None and px > inst.max_price:
                return ValidationResult(False, RejectReason.PRICE_OUT_OF_BOUNDS, f"{px}")

        trig = inst.round_price(req.trigger_price) if req.trigger_price is not None else None

        ref = px or reference_price
        if ref > ZERO:
            notional = inst.notional_of(qty, ref)
            if notional < inst.min_notional:
                return ValidationResult(False, RejectReason.MIN_NOTIONAL,
                                        f"{notional} < {inst.min_notional}")
            if inst.max_notional is not None and notional > inst.max_notional:
                return ValidationResult(False, RejectReason.MAX_NOTIONAL, f"{notional}")

        from dataclasses import replace

        adjusted = replace(req, qty=qty, price=px, trigger_price=trig)
        return ValidationResult(True, adjusted=adjusted)


def binance_usdm_rules() -> VenueRules:
    return VenueRules(
        name="binance_usdm",
        fee_model=TieredFeeModel(),
        slippage_model=SquareRootImpactModel(k_bps=10.0),
        isolated_margin=IsolatedPerpModel(liq_buffer=Decimal("0.03")),
        cross_margin=CrossPerpModel(liq_buffer=Decimal("0.03")),
    )


def bybit_rules() -> VenueRules:
    return VenueRules(name="bybit", slippage_model=SquareRootImpactModel(k_bps=14.0))


def hyperliquid_rules() -> VenueRules:
    return VenueRules(
        name="hyperliquid",
        slippage_model=SquareRootImpactModel(k_bps=18.0),
        # Hyperliquid settles funding hourly; the instrument carries the interval, this is
        # just the venue default used when building instruments.
    )


VENUE_RULES: dict[str, callable] = {
    "binance": binance_usdm_rules,
    "binanceusdm": binance_usdm_rules,
    "bybit": bybit_rules,
    "hyperliquid": hyperliquid_rules,
}


def rules_for(exchange: str) -> VenueRules:
    factory = VENUE_RULES.get(exchange.lower())
    return factory() if factory else VenueRules(name=exchange)
