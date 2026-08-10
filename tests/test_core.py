"""Core domain invariants."""

from __future__ import annotations

from decimal import Decimal

import pytest

from trident.core.enums import InstrumentKind, Liquidity, Side
from trident.core.instrument import InstrumentId, LeverageTier, synthetic_instrument
from trident.core.money import (
    Rounding,
    max_affordable_qty,
    notional,
    pnl,
    price_to_tick_conservative,
    qty_to_step,
)
from trident.core.orders import Fill, infer_order_type
from trident.core.position import Portfolio, Position
from trident.core.instrument import InstrumentRegistry

D = Decimal


def test_instrument_id_roundtrip():
    iid = InstrumentId("Binance", "btc", "usdt", InstrumentKind.PERP)
    assert iid.exchange == "binance" and iid.base == "BTC"
    assert iid.ccxt_symbol == "BTC/USDT:USDT"
    assert InstrumentId.parse(iid.key) == iid
    spot = InstrumentId("binance", "BTC", "USDT")
    assert spot.ccxt_symbol == "BTC/USDT"
    assert spot != iid, "spot and perp are different markets"


def test_quantity_truncates_price_rounds_conservatively():
    assert qty_to_step(D("0.0019"), D("0.001")) == D("0.001")
    assert qty_to_step(D("0.0019"), D("0.001"), Rounding.UP) == D("0.002")
    # a buy limit must never round UP into a cross
    assert price_to_tick_conservative(D("100.017"), D("0.01"), +1) == D("100.01")
    assert price_to_tick_conservative(D("100.011"), D("0.01"), -1) == D("100.02")


def test_max_affordable_is_closed_form_and_exact():
    cash, px, fee = D(1000), D(100), D("0.001")
    q = max_affordable_qty(cash, px, fee)
    assert q * px * (1 + fee) <= cash
    # and it is tight: one more step would not fit
    assert (q + D("0.0001")) * px * (1 + fee) > cash


def test_linear_vs_inverse_notional():
    assert notional(D(2), D(100), D(1), linear=True) == D(200)
    assert notional(D(2), D(100), D(1), linear=False) == D("0.02")
    assert pnl(D(100), D(110), D(2), D(1), linear=True) == D(20)


def test_position_weighted_average_and_reversal():
    inst = synthetic_instrument("binance:BTC-USDT:perp")
    p = Position(instrument=inst.id)

    def f(side, qty, px, ts=0):
        return Fill("o", inst.id, side, D(qty), D(px), D(0), "USDT", Liquidity.TAKER, ts)

    p.apply(f(Side.BUY, 1, 100), inst)
    p.apply(f(Side.BUY, 1, 200), inst)
    assert p.qty == D(2) and p.entry_price == D(150), "increase -> weighted average"

    u = p.apply(f(Side.SELL, 1, 250), inst)
    assert p.entry_price == D(150), "reduction must not move the entry price"
    assert u.realized_pnl == D(100) and p.qty == D(1)

    u = p.apply(f(Side.SELL, 3, 300), inst)
    assert u.reversed_ and p.qty == D(-2)
    assert p.entry_price == D(300), "reversal resets entry to the fill price"
    assert u.closed_qty == D(1) and u.realized_pnl == D(150)


def test_portfolio_equity_is_a_pure_function():
    reg = InstrumentRegistry()
    inst = synthetic_instrument("binance:BTC-USDT:perp")
    reg.add(inst)
    pf = Portfolio(registry=reg)
    pf.fund("USDT", D(10_000))

    pf.apply_fill(Fill("o", inst.id, Side.BUY, D(1), D(100), D(0), "USDT",
                       Liquidity.TAKER, 0))
    # 1 contract, contract_size 1: uPnL = 1 * (110 - 100) = 10
    pf.set_marks({inst.id: D(110)})
    assert pf.equity == D(10_010)
    pf.set_marks({inst.id: D(90)})
    assert pf.equity == D(9_990)
    # recompute twice: no accumulation drift
    assert pf.equity == pf.equity


def test_maintenance_margin_uses_tiers():
    from dataclasses import replace

    inst = synthetic_instrument("binance:BTC-USDT:perp")

    tiered = replace(
        inst,
        tiers=(
            LeverageTier(1, D(0), D(50_000), D("0.004"), D(0), D(125)),
            LeverageTier(2, D(50_000), D(250_000), D("0.005"), D(50), D(100)),
        ),
    )
    assert tiered.tier_for(D(10_000)).tier == 1
    assert tiered.tier_for(D(100_000)).tier == 2
    assert tiered.maintenance_margin(D(100_000)) == D(100_000) * D("0.005") - D(50)


@pytest.mark.parametrize(
    ("side", "price", "ref", "expected"),
    [
        (Side.BUY, 100, 100, "market"),
        (Side.BUY, 110, 100, "stop_market"),
        (Side.BUY, 90, 100, "limit"),
        (Side.SELL, 110, 100, "limit"),
        (Side.SELL, 90, 100, "stop_market"),
    ],
)
def test_order_type_inferred_from_price(side, price, ref, expected):
    assert infer_order_type(D(price), D(ref), side).value == expected
