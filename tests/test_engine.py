"""Engine invariants: no lookahead, honest fills, funding, liquidation."""

from __future__ import annotations

from decimal import Decimal

import pytest

from trident.core.enums import (
    Fidelity,
    InstrumentKind,
    MarginMode,
    OrderType,
    RejectReason,
    Side,
    SizeType,
)
from trident.core.events import Bar, FundingRate, MarkPrice, Slice
from trident.core.instrument import InstrumentId, InstrumentRegistry, synthetic_instrument
from trident.core.orders import OrderRequest
from trident.engine.feed import MemoryFeed
from trident.engine.fills import BarFillModel, FillConfig
from trident.engine.loop import EngineHandlers, run_backtest, run_engine
from trident.strategy.base import Strategy

D = Decimal
PERP = InstrumentId("binance", "BTC", "USDT", InstrumentKind.PERP)
TF = 3_600_000


def make_bars(prices, iid=PERP, start=0, high_mult=1.0, low_mult=1.0):
    out = []
    for i, (o, c) in enumerate(zip(prices, prices[1:], strict=False)):
        hi = max(o, c) * high_mult
        lo = min(o, c) * low_mult
        out.append(
            Bar(instrument=iid, ts_event=start + i * TF, ts_recv=start + (i + 1) * TF,
                open=float(o), high=float(hi), low=float(lo), close=float(c),
                volume=1000.0, interval_ms=TF)
        )
    return out


def registry_with(inst=None):
    r = InstrumentRegistry()
    r.add(inst or synthetic_instrument(PERP, price_tick="0.01", qty_step="0.001",
                                       min_notional="1", max_leverage="100"))
    return r


# --------------------------------------------------------------------------- lookahead


class RecordingStrategy(Strategy):
    warmup_bars = 1

    def __init__(self, **kw):
        super().__init__(**kw)
        self.seen: list[tuple[int, float]] = []

    async def on_bar(self, iid, view, sl):
        self.seen.append((sl.ts, float(view.close[-1])))


def test_strategy_never_sees_an_unclosed_bar():
    bars = make_bars([100, 101, 102, 103, 104])
    feed = MemoryFeed()
    feed.add(PERP, bars)
    s = RecordingStrategy()
    run_backtest(s, feed, registry_with(), initial_cash=1000)

    for ts, close in s.seen:
        bar = next(b for b in bars if b.close == pytest.approx(close))
        assert bar.close_ts <= ts, "observed a bar before it closed"
        assert ts == bar.close_ts, "slice timestamp must be the bar close"


class BuyOnceStrategy(Strategy):
    warmup_bars = 1

    def __init__(self, **kw):
        super().__init__(**kw)
        self.fill_price = None
        self.decided_at = None
        self.done = False

    async def on_bar(self, iid, view, sl):
        if self.done:
            return
        self.done = True
        self.decided_at = float(view.close[-1])
        await self.buy(iid, qty=D("0.1"))

    async def on_fill(self, fill, order):
        self.fill_price = float(fill.price)


def test_market_order_cannot_fill_inside_the_decision_bar():
    """A decision made at the close of bar N must fill on bar N+1, not at bar N's open."""
    bars = make_bars([100, 120, 90, 95])   # bar 1 closes at 120, bar 2 opens at 120
    feed = MemoryFeed()
    feed.add(PERP, bars)
    s = BuyOnceStrategy()
    run_backtest(s, feed, registry_with(), initial_cash=100_000, slippage_bps=0)
    assert s.decided_at == 120.0
    assert s.fill_price == pytest.approx(120.0), (
        "must fill at the NEXT bar's open, not this bar's open"
    )


# --------------------------------------------------------------------------- fill rules


def _fill(order_type, price, bar, cfg=None, side=Side.BUY, trigger=None, created=-1):
    from trident.core.orders import make_order
    from trident.engine.fills import FillContext

    inst = synthetic_instrument(PERP, qty_step="0.001", min_notional="0")
    req = OrderRequest(instrument=PERP, side=side, qty=D(1), order_type=order_type,
                       price=D(str(price)) if price is not None else None,
                       trigger_price=D(str(trigger)) if trigger is not None else None)
    o = make_order(req, created if created >= 0 else bar.ts_event - 1)
    ctx = FillContext(order=o, instrument=inst, ts=bar.close_ts, bar=bar, mark=bar.close)
    return BarFillModel(slippage_bps=0).fill(ctx, cfg or FillConfig())


def bar(o, h, l, c, ts=0):  # noqa: E741
    return Bar(instrument=PERP, ts_event=ts, ts_recv=ts + TF, open=o, high=h, low=l,
               close=c, volume=1e6, interval_ms=TF)


def test_limit_touch_does_not_fill_by_default():
    b = bar(100, 101, 95, 99)
    assert not _fill(OrderType.LIMIT, 95, b).filled, "touching the low must not fill"
    assert _fill(OrderType.LIMIT, 95, b, FillConfig(touch_fills=True)).filled


def test_limit_gets_price_improvement_on_a_gap():
    b = bar(90, 95, 88, 94)
    r = _fill(OrderType.LIMIT, 100, b)          # buy limit 100, bar opened at 90
    assert r.filled and r.price == D("90")


def test_limit_fills_at_its_own_price_on_penetration():
    b = bar(100, 101, 94, 99)
    r = _fill(OrderType.LIMIT, 95, b)
    assert r.filled and r.price == D("95")


def test_stop_fills_at_open_when_gapped_through():
    b = bar(110, 112, 109, 111)
    r = _fill(OrderType.STOP_MARKET, None, b, trigger=105)
    assert r.filled and r.price == D("110"), "gap through the stop fills at the open"


def test_slippage_cannot_push_a_fill_outside_the_bar():
    b = bar(100, 100.05, 99.95, 100)
    model = BarFillModel(slippage_bps=500)      # 5%, far outside the bar
    from trident.core.orders import make_order
    from trident.engine.fills import FillContext

    inst = synthetic_instrument(PERP, min_notional="0")
    o = make_order(OrderRequest(instrument=PERP, side=Side.BUY, qty=D(1)), b.ts_event - 1)
    ctx = FillContext(order=o, instrument=inst, ts=b.close_ts, bar=b, mark=b.close)

    r = model.fill(ctx, FillConfig(slip_match=True))
    assert r.filled and r.price == D(str(b.high)), "clamped to the bar high"

    r2 = model.fill(ctx, FillConfig(slip_match=False))
    assert r2.rejected and r2.reason is RejectReason.SLIPPAGE_OUT_OF_BAR


def test_participation_cap_produces_partial_fills():
    b = bar(100, 101, 99, 100)
    b = Bar(instrument=PERP, ts_event=0, ts_recv=TF, open=100, high=101, low=99,
            close=100, volume=10.0, interval_ms=TF)
    from trident.core.orders import make_order
    from trident.engine.fills import FillContext

    inst = synthetic_instrument(PERP, min_notional="0")
    o = make_order(OrderRequest(instrument=PERP, side=Side.BUY, qty=D(100)), -1)
    ctx = FillContext(order=o, instrument=inst, ts=b.close_ts, bar=b, mark=100)
    r = BarFillModel(slippage_bps=0).fill(ctx, FillConfig(participation=0.1))
    assert r.qty == D("1"), "10 volume * 10% participation"


# --------------------------------------------------------------------------- funding


class HoldStrategy(Strategy):
    warmup_bars = 1

    def __init__(self, **kw):
        super().__init__(**kw)
        self.opened = False

    async def on_bar(self, iid, view, sl):
        if not self.opened:
            self.opened = True
            await self.buy(iid, qty=D(1))


def test_funding_is_charged_at_real_timestamps_with_real_rates():
    prices = [100.0] * 30
    bars = make_bars(prices)
    feed = MemoryFeed()
    feed.add(PERP, bars)
    # one funding settlement inside the window, at 8h
    feed.add(PERP, [FundingRate(instrument=PERP, ts_event=8 * TF, ts_recv=8 * TF,
                                rate=0.001, mark_price=100.0, interval_ms=8 * TF)])
    feed.add(PERP, [MarkPrice(instrument=PERP, ts_event=b.close_ts, ts_recv=b.close_ts,
                              price=b.close) for b in bars])

    s = HoldStrategy()
    res = run_backtest(s, feed, registry_with(), initial_cash=10_000, leverage=5,
                       slippage_bps=0)
    assert res.funding_report["events"] >= 1
    paid = [p for p in [res.funding_report] if p]
    # 1 BTC at mark 100 with rate 0.001 -> 0.10 paid by the long
    assert res.funding_report["total_paid"] == pytest.approx(0.10, abs=0.02)


def test_funding_fallback_is_counted_and_warned():
    bars = make_bars([100.0] * 30)
    feed = MemoryFeed()
    feed.add(PERP, bars)
    s = HoldStrategy()
    res = run_backtest(s, feed, registry_with(), initial_cash=10_000,
                       fallback_funding_rate=D("0.0001"), slippage_bps=0)
    assert res.funding_report["estimated_events"] >= 1
    assert any("fallback rate" in w for w in res.warnings)


# --------------------------------------------------------------------------- liquidation


def test_long_gets_liquidated_and_the_loss_is_bounded():
    # 20x long, price falls 20% -> must liquidate
    prices = [100.0, 100.0, 100.0] + [100.0 - i * 2 for i in range(1, 15)]
    bars = make_bars(prices)
    feed = MemoryFeed()
    feed.add(PERP, bars)
    feed.add(PERP, [MarkPrice(instrument=PERP, ts_event=b.close_ts, ts_recv=b.close_ts,
                              price=b.close) for b in bars])

    class Lev20(Strategy):
        warmup_bars = 1
        opened = False

        async def on_bar(self, iid, view, sl):
            if not self.opened:
                self.opened = True
                await self.buy(iid, qty=D(2))     # 200 notional on 10 equity = 20x

    res = run_backtest(Lev20(), feed, registry_with(), initial_cash=10_000, leverage=20,
                       slippage_bps=0)
    assert res.liquidation_report["count"] >= 1
    assert res.final_equity < res.initial_equity
    assert res.final_equity > 0, "an isolated liquidation must not wipe the whole account"
    assert any("liquidated" in w for w in res.warnings)


# --------------------------------------------------------------------------- guards


def test_no_orders_before_warmup():
    class Eager(Strategy):
        warmup_bars = 50

        async def on_bar(self, iid, view, sl):
            await self.buy(iid, qty=D("0.1"))

    bars = make_bars([100.0] * 10)
    feed = MemoryFeed()
    feed.add(PERP, bars)
    res = run_backtest(Eager(), feed, registry_with(), initial_cash=10_000)
    assert res.stats["fills"] == 0
    assert res.stats["orders_rejected"] == res.stats["orders_submitted"] > 0


def test_min_notional_and_step_rejections_are_named():
    from trident.engine.reality import VenueRules

    inst = synthetic_instrument(PERP, qty_step="0.001", min_notional="100")
    rules = VenueRules()
    r = rules.validate(OrderRequest(instrument=PERP, side=Side.BUY, qty=D("0.0001")),
                       inst, D(100))
    assert not r.ok and r.reason is RejectReason.SIZE_ZERO_AFTER_ROUNDING
    r = rules.validate(OrderRequest(instrument=PERP, side=Side.BUY, qty=D("0.1")),
                       inst, D(100))
    assert not r.ok and r.reason is RejectReason.MIN_NOTIONAL


def test_result_carries_a_fidelity_tag():
    bars = make_bars([100.0] * 10)
    feed = MemoryFeed()
    feed.add(PERP, bars)
    res = run_backtest(HoldStrategy(), feed, registry_with(), initial_cash=1000)
    assert res.fidelity is Fidelity.BAR_APPROX
    assert any("BAR_APPROX" in w for w in res.warnings)
