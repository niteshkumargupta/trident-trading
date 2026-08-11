"""Quickstart: a leveraged perp trend strategy on synthetic data, no network required.

    python examples/quickstart.py

Demonstrates the whole spine end to end: synchronizer -> funding settlement -> simulated
fills with participation caps -> liquidation checks -> metrics with a fidelity tag.
"""

from __future__ import annotations

from trident import (
    InstrumentId,
    InstrumentKind,
    InstrumentRegistry,
    MemoryFeed,
    run_backtest,
    synthetic_instrument,
)
from trident.data.synthetic import funding_series, gbm_bars, mark_series
from trident.strategy.builtin.trend import EmaCrossTrend


def main() -> None:
    perp = InstrumentId("binance", "BTC", "USDT", InstrumentKind.PERP)

    registry = InstrumentRegistry()
    registry.add(
        synthetic_instrument(
            perp, price_tick="0.10", qty_step="0.001", min_notional="5", max_leverage="50"
        )
    )

    bars = gbm_bars(perp, n=3000, timeframe="4h", s0=30_000, mu=0.30, sigma=0.70)
    feed = MemoryFeed()
    feed.add(perp, bars)
    feed.add(perp, funding_series(bars, interval_hours=8))
    feed.add(perp, mark_series(bars))

    result = run_backtest(
        EmaCrossTrend(),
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
