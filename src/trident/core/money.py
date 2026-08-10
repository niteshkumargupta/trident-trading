"""Exact quantity/price math.

Rules of the house
------------------
1. ``Decimal`` at the order and ledger boundary. ``float`` for indicators, features and
   metrics. LEAN uses ``decimal`` for every number and pays ~20x for it; VectorBT uses
   float everywhere and documents float accumulation error as an unsolved hazard. Both
   are avoidable.
2. We do **not** call ``ccxt.decimal_to_precision``: it truncates amounts, rounds prices,
   has no ROUND_UP, and mutates the *global* decimal context. Freqtrade had to
   reimplement it for the same reasons.
3. Rounding mode is always explicit at the call site. ``qty_to_step(x, step, DOWN)`` and
   ``qty_to_step(x, step, UP)`` are different operations and confusing them is how you
   end up one tick below ``min_qty``.
"""

from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_UP, ROUND_UP, Decimal
from enum import StrEnum
from typing import Final

#: Local context precision — high enough for 18-decimal tokens with headroom.
PREC: Final = 34

ZERO: Final = Decimal(0)
ONE: Final = Decimal(1)


class Rounding(StrEnum):
    DOWN = "down"        # toward zero
    UP = "up"            # away from zero
    FLOOR = "floor"      # toward -inf
    CEIL = "ceil"        # toward +inf
    NEAREST = "nearest"  # half up

    @property
    def decimal_mode(self) -> str:
        return {
            Rounding.DOWN: ROUND_DOWN,
            Rounding.UP: ROUND_UP,
            Rounding.FLOOR: ROUND_FLOOR,
            Rounding.CEIL: ROUND_CEILING,
            Rounding.NEAREST: ROUND_HALF_UP,
        }[self]


def dec(x: Decimal | float | int | str | None) -> Decimal:
    """Coerce to Decimal without going through a lossy float repr when avoidable."""
    if x is None:
        return ZERO
    if isinstance(x, Decimal):
        return x
    if isinstance(x, int):
        return Decimal(x)
    return Decimal(str(x))


def quantize_to(value: Decimal, step: Decimal, rounding: Rounding = Rounding.DOWN) -> Decimal:
    """Snap ``value`` to a multiple of ``step``.

    ``step`` is a *tick size* (0.001), not a decimal-places count. Binance, Bybit and
    Hyperliquid all use TICK_SIZE precision mode; assuming decimal places is a bug waiting
    for the first venue that uses 2.5 as a tick.
    """
    if step <= ZERO:
        return value
    n = (value / step).quantize(Decimal(1), rounding=rounding.decimal_mode)
    return (n * step).normalize() + ZERO


def qty_to_step(qty: Decimal, step: Decimal, rounding: Rounding = Rounding.DOWN) -> Decimal:
    """Quantities truncate by default: never buy more than you asked for."""
    return quantize_to(qty, step, rounding)


def price_to_tick(price: Decimal, tick: Decimal, rounding: Rounding = Rounding.NEAREST) -> Decimal:
    """Prices round to nearest by default, but a *buy limit* should round DOWN and a
    *sell limit* UP so you never cross by accident. Callers pass the mode."""
    return quantize_to(price, tick, rounding)


def price_to_tick_conservative(price: Decimal, tick: Decimal, side_sign: int) -> Decimal:
    """Round a limit price away from crossing: buys down, sells up."""
    return quantize_to(price, tick, Rounding.FLOOR if side_sign > 0 else Rounding.CEIL)


def round_half_even_bankers(value: Decimal, places: int) -> Decimal:
    return value.quantize(Decimal(1).scaleb(-places))


def steps_from_places(places: int) -> Decimal:
    """Convert a DECIMAL_PLACES precision (ccxt precisionMode 2) into a tick."""
    return Decimal(1).scaleb(-int(places))


def places_from_step(step: Decimal) -> int:
    """Number of decimals implied by a tick size, for display only."""
    s = format(step.normalize(), "f")
    return len(s.split(".")[1]) if "." in s else 0


def clamp(value: Decimal, lo: Decimal | None = None, hi: Decimal | None = None) -> Decimal:
    if lo is not None and value < lo:
        return lo
    if hi is not None and value > hi:
        return hi
    return value


def safe_div(a: Decimal, b: Decimal, default: Decimal = ZERO) -> Decimal:
    return default if b == ZERO else a / b


def max_affordable_qty(
    cash: Decimal,
    price: Decimal,
    fee_rate: Decimal,
    fixed_fee: Decimal = ZERO,
    qty_step: Decimal = ZERO,
) -> Decimal:
    """Closed-form maximum quantity affordable *including* fees.

    VectorBT's ``buy_nb`` inverts the fee equation instead of iterating:
    ``max_cash = (cash - fixed_fee) / (1 + fee_rate)``. Iterating (buy, compute fee,
    shrink, repeat) is what most frameworks do and it is both slower and wrong at the
    boundary.
    """
    if price <= ZERO:
        return ZERO
    usable = cash - fixed_fee
    if usable <= ZERO:
        return ZERO
    qty = (usable / (ONE + fee_rate)) / price
    return qty_to_step(qty, qty_step, Rounding.DOWN) if qty_step > ZERO else qty


def notional(qty: Decimal, price: Decimal, contract_size: Decimal = ONE, linear: bool = True) -> Decimal:
    """Value of a position.

    LEAN's ``CryptoFutureHolding.GetQuantityValue`` is one branch:
    linear (USDT-M) ``px * qty * mult``; inverse (COIN-M) ``qty * mult / px``.
    Getting this wrong is silent because Binance USDT-M has ``contract_size == 1``.
    """
    if price <= ZERO:
        return ZERO
    return abs(qty) * contract_size * (price if linear else ONE / price)


def pnl(entry: Decimal, exit_: Decimal, qty_signed: Decimal, contract_size: Decimal = ONE,
        linear: bool = True) -> Decimal:
    """Realized/unrealized PnL in the settlement currency."""
    if linear:
        return qty_signed * contract_size * (exit_ - entry)
    if entry <= ZERO or exit_ <= ZERO:
        return ZERO
    return qty_signed * contract_size * (ONE / entry - ONE / exit_)


def bps(a: Decimal, b: Decimal) -> Decimal:
    """Difference of ``a`` from ``b`` in basis points."""
    return safe_div(a - b, b) * Decimal(10_000)


def pct_to_bps(x: Decimal | float) -> Decimal:
    return dec(x) * Decimal(10_000)


def bps_to_frac(x: Decimal | float) -> Decimal:
    return dec(x) / Decimal(10_000)
