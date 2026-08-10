"""Quickstart: a leveraged perp trend strategy on synthetic data, no network required.

    python examples/quickstart.py

Demonstrates the whole spine end to end: synchronizer -> funding settlement -> simulated
fills with participation caps -> liquidation checks -> metrics with a fidelity tag.
"""

from __future__ import annotations

from decimal import Decimal

from trident import (
    InstrumentId,
    InstrumentKind,
    InstrumentRegistry,
    MemoryFeed,
    SizeType,
    Slice,
    Strategy,
    run_backtest,
    synthetic_instrument,
)
from trident.data.synthetic import funding_series, gbm_bars, mark_series
from trident.strategy.indicators.core import atr, crossed_above, crossed_below, ema


class DonchianTrend(Strategy):
    """Long/short trend following with an ATR stop and an ATR-based position size.

    Deliberately simple — the point of the example is the engine underneath, not the edge.
    """

    warmup_bars = 60
    fast = 20
    slow = 60
    atr_period = 14
    atr_stop_mult = 2.5
    risk_per_trade = Decimal("0.01")

    async def on_bar(self, iid: InstrumentId, view, sl: Slice) -> None:
        if not view.ready(self.slow + 2) or not self.is_warmed_up:
            return

        fast = ema(view, self.fast, sequential=True)
        slow = ema(view, self.slow, sequential=True)
        a = atr(view, self.atr_period)
        if a != a or a <= 0:
            return

        px = self.price(iid)
        pos = self.position(iid)

        long_signal = crossed_above(fast, slow)
        short_signal = crossed_below(fast, slow)

        if pos.is_open:
            # exit on the opposite cross; the ATR stop handles the bad case
            if (pos.qty > 0 and short_signal) or (pos.qty < 0 and long_signal):
                await self.close(iid, tag="signal_exit")
            else:
                return

        if long_signal:
            stop = px - Decimal(str(a * self.atr_stop_mult))
            qty = self.size_for(iid, self.risk_per_trade, SizeType.RISK_FRACTION,
                                price=px, stop_price=stop)
            if qty > 0:
                await self.buy(iid, qty=qty, stop_loss=stop, tag="trend_long")
        elif short_signal:
            stop = px + Decimal(str(a * self.atr_stop_mult))
            qty = self.size_for(iid, self.risk_per_trade, SizeType.RISK_FRACTION,
                                price=px, stop_price=stop)
            if qty > 0:
                await self.sell(iid, qty=qty, stop_loss=stop, tag="trend_short")


def main() -> None:
    perp = InstrumentId("binance", "BTC", "USDT", InstrumentKind.PERP)

    registry = InstrumentRegistry()
    registry.add(
        synthetic_instrument(perp, price_tick="0.10", qty_step="0.001",
                             min_notional="5", max_leverage="50")
    )

    bars = gbm_bars(perp, n=3000, timeframe="4h", s0=30_000, mu=0.30, sigma=0.70)
    feed = MemoryFeed()
    feed.add(perp, bars)
    feed.add(perp, funding_series(bars, interval_hours=8))
    feed.add(perp, mark_series(bars))

    result = run_backtest(
        DonchianTrend(),
        feed,
        registry,
        initial_cash=10_000,
        leverage=3,
        slippage_bps=1.5,
    )
    print(result.summary())
    print()
    print("funding:", result.funding_report)
    print("liquidations:", result.liquidation_report)
    print("engine stats:", result.stats)


if __name__ == "__main__":
    main()
