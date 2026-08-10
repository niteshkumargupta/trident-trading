# Trident

A crypto trading framework for **spot and USDT-M perpetual futures**, built by tearing
down eleven existing frameworks and keeping only what survives scrutiny.

```
Freqtrade · Jesse · Hummingbot · VectorBT · Backtrader · LEAN
StockSharp · CCXT · TradingAgents · FinRL · TradeMaster
```

The teardown is in [`docs/TEARDOWN.md`](docs/TEARDOWN.md); the design that falls out of it
is in [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

---

## The core bet

**One engine loop. Backtest, paper and live are the same code path with different
handlers.** Every framework in the reference set violates this somewhere — Freqtrade's
dry-run walks a real order book while its backtester uses `low <= price <= high`;
Hummingbot's backtest is a separate vectorized reimplementation of its live executors;
VectorBT has no live path; Jesse's live engine is closed source. Only LEAN gets it right,
and Trident takes LEAN's handler-swap as its spine.

Around that spine:

| | |
|---|---|
| **Honest fills** | touch ≠ fill · slippage clamped into the bar and able to cancel a fill · volume participation caps · queue modelling when L2 is available |
| **Real perp mechanics** | funding as downloaded data settled at real timestamps · tiered maintenance margin · a liquidation engine marked on **mark price** · cross and isolated |
| **Fidelity tags** | every result says whether it came from `BAR_APPROX`, `TAPE`, `L2_TOUCH` or `L2_QUEUE`. A backtest that invented its funding rates says so. |
| **No lookahead by construction** | bars are emitted at interval *close*; a decision at bar *N* fills on bar *N+1*; the data view has no way to reach forward |
| **No global state** | an explicit `EngineContext`; you can run N backtests in one process |

---

## Quickstart

```bash
pip install -e ".[dev]"
python examples/quickstart.py
```

```
─ Trident backtest ─ fidelity=BAR_APPROX (2023-11-15 → 2025-03-28)
  equity      10,000.00 → 10,606.41   (+6.06%)
  CAGR        +4.39%      max DD 15.42%      underwater 207.7d
  Sharpe      0.38        Sortino 0.40       Calmar 0.28
  trades      66  win 25.8%  PF 1.17  expectancy +10.11
  costs       fees 128.96  funding 545.51  (52.7% of gross)
  execution   avg slip +1.50bps  maker 0%  liquidations 0
  exposure    max lev 0.39x  time in market 96%
  exits       signal=43  stop_loss=23
  ! 25 of 1441 funding settlements used a fallback rate — download funding_rate history
  ! fills modelled from OHLC only (BAR_APPROX): no queue position, no book depth
```

Note what that output tells you that most frameworks will not: **funding cost 4× more than
fees** on a strategy that held a leveraged long 96% of the time, and just over half the
gross P&L went to costs. That is the number that decides whether a perp strategy is real.

## Writing a strategy

```python
from decimal import Decimal
from trident import Strategy, SizeType
from trident.strategy.indicators.core import ema, atr, crossed_above

class Trend(Strategy):
    warmup_bars = 60

    async def on_bar(self, iid, view, sl):
        fast, slow = ema(view, 20, sequential=True), ema(view, 60, sequential=True)
        if self.position(iid).is_open or not crossed_above(fast, slow):
            return
        px   = self.price(iid)
        stop = px - Decimal(str(atr(view, 14) * 2.5))
        qty  = self.size_for(iid, self.risk_per_trade, SizeType.RISK_FRACTION,
                             price=px, stop_price=stop)
        await self.buy(iid, qty=qty, stop_loss=stop, tag="trend")
```

The same class runs in `backtest`, `paper` and `live` — only the handler bundle changes.

## Status

Milestone 1 of 10 is complete and tested (26 tests, all green):

- [x] Core domain model — instruments, precision, orders, positions, portfolio ledger
- [x] Event model, synchronizer, time pulses, `SimClock`/`LiveClock`
- [x] Bar and book fill models, latency wrapper, participation caps
- [x] Fees, slippage (√-impact), isolated/cross margin, funding, liquidation
- [x] Simulated execution, engine loop, results with fidelity tags
- [x] Strategy SDK, `DataView`, indicators, performance metrics
- [ ] Parquet store + CCXT downloader with coverage index
- [ ] Venue adapter chain, paper and live trading
- [ ] Executors (position / DCA / grid / TWAP / market-maker), risk engine
- [ ] Numba vectorized research engine + Optuna + walk-forward + PBO/DSR
- [ ] LLM agent layer, RL environments, CLI, dashboard

See [`docs/ARCHITECTURE.md` §14](docs/ARCHITECTURE.md) for the full build order.

## Layout

```
src/trident/
  core/       instruments, money, events, orders, positions, clock, errors
  engine/     loop, context, execution, fills, reality models, funding, liquidation, results
  strategy/   Strategy SDK, DataView, indicators
  metrics/    performance statistics
  data/       synthetic generators (parquet store next)
  venues/     exchange adapters (next)
  risk/ optimize/ ai/ cli/ api/
docs/         ARCHITECTURE.md, TEARDOWN.md, appendix/
tests/        core invariants, engine invariants
examples/     quickstart.py
```

## Licence

MIT. No code is vendored from any reference project — VectorBT in particular is Apache-2.0
**with Commons Clause**, so its *ideas* are used and its source is not.
