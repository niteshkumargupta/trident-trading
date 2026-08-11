<h1 align="center">Trident</h1>

<p align="center">
  <em>A crypto trading framework for spot and USDT-M perpetual futures —<br>
  built by tearing down eleven existing frameworks and keeping only what survives scrutiny.</em>
</p>

<p align="center">
  <a href="https://github.com/niteshkumargupta/trident-trading/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/niteshkumargupta/trident-trading/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://pypi.org/project/trident-trading/"><img alt="PyPI" src="https://img.shields.io/pypi/v/trident-trading.svg"></a>
  <img alt="Python" src="https://img.shields.io/pypi/pyversions/trident-trading.svg">
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-green.svg"></a>
  <a href="ROADMAP.md"><img alt="Status" src="https://img.shields.io/badge/status-milestone%201%20of%2010-orange.svg"></a>
</p>

<p align="center">
  <a href="docs/TEARDOWN.md">The teardown</a> ·
  <a href="docs/ARCHITECTURE.md">Architecture</a> ·
  <a href="ROADMAP.md">Roadmap</a> ·
  <a href="CONTRIBUTING.md">Contributing</a> ·
  <a href="DISCLAIMER.md">Disclaimer</a>
</p>

```
Freqtrade · Jesse · Hummingbot · VectorBT · Backtrader · LEAN
StockSharp · CCXT · TradingAgents · FinRL · TradeMaster
```

Every one of those was read at source level, not from its README. The findings are in
[`docs/TEARDOWN.md`](docs/TEARDOWN.md) — a ~9,000-word technical comparison that is useful
on its own even if you never run this code. The design that falls out of it is in
[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

> [!WARNING]
> **This is milestone 1 of 10, and it is not a money-making product.** Trading leveraged
> perpetual futures can lose you your entire account. Nothing here is financial advice and
> there is no warranty of any kind. Read [`DISCLAIMER.md`](DISCLAIMER.md) before you
> connect an API key.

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
pip install trident-trading          # import name is `trident`
```

or from source, which is what you want at this stage:

```bash
git clone https://github.com/niteshkumargupta/trident-trading.git && cd trident
pip install -e ".[dev]"
pytest -q                            # 29 tests
python examples/quickstart.py        # no network needed — synthetic data
```

```
─ Trident backtest ─ fidelity=BAR_APPROX (2023-11-15 → 2025-03-28)
  equity      10,000.00 → 10,630.67   (+6.31%)
  CAGR        +4.57%      max DD 12.68%      underwater 237.2d
  Sharpe      0.44        Sortino 0.35       Calmar 0.36
  trades      34  win 29.4%  PF 1.26  expectancy +19.84
  costs       fees 95.80  funding 370.11  (42.5% of gross)
  execution   avg slip +1.50bps  maker 0%  liquidations 0
  exposure    max lev 0.39x  time in market 55%
  exits       stop_loss=21  signal=13
  ! fills modelled from OHLC only (BAR_APPROX): no queue position, no book depth
```

Note what that output tells you that most frameworks will not: on a 3× leveraged strategy
holding a directional position half the time, **funding cost roughly 4× the exchange fees**,
and 42% of gross P&L went to costs. That is the number that decides whether a perp strategy
is real, and almost every backtester in the reference set simply does not compute it.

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

## Three findings, as a taste of what this kind of scrutiny turns up

All three were caught in *this* codebase during milestone 1. Each now has a regression
test named after it.

1. **The backtest was a time machine.** Market orders filled at the *current* bar's open —
   a price that occurred before the decision was made. The example strategy reported
   **+23.78%, Sharpe 1.87**. After forcing a decision at the close of bar *N* to fill on
   bar *N+1*, the identical strategy on identical data returned **+6.06%, Sharpe 0.38**.
   Eighteen points of return out of nothing, from one line of ordering.
2. **Funding was charged for time the account was flat.** The settlement cursor was keyed
   per instrument rather than per position, so a position opened a week after the previous
   one closed walked every funding boundary in between. It reported *more* estimated
   settlements than total settlements — the tell that something was double counting.
3. **The stop-loss was never actually placed.** `buy(..., stop_loss=...)` submitted the
   protective order alongside the entry, where it was correctly rejected as reduce-only
   against a position that did not exist yet. The strategy ran with no protection while
   appearing to have some — the exit breakdown showed `signal=24` and zero stop exits.
   Attached SL/TP now travel with the entry and are placed on fill, and the remaining leg
   is cancelled OCO-style when the position goes flat.

Most of [`docs/TEARDOWN.md`](docs/TEARDOWN.md) is findings of that shape in other people's
code. The reason this project exists is that they are extremely easy to ship and extremely
expensive to trade.

## Status

Milestone 1 of 10 is complete and tested (29 tests, all green):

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

[`ROADMAP.md`](ROADMAP.md) has the full ten milestones, each with its design already
written down in the architecture doc — which is what makes them tractable to pick up.
Items tagged `help wanted` are self-contained enough to start without deep context.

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

## Contributing

Design decisions are all written down, with the reasoning and the rejected alternative —
so you can disagree with them concretely. Start with
[`CONTRIBUTING.md`](CONTRIBUTING.md); the eight rules in it are the ones that will actually
get a PR sent back.

The single most valuable issue you can file is **"the backtest and reality disagree"**.
There is a [dedicated template](.github/ISSUE_TEMPLATE/simulation_divergence.yml) for it.

## Licence

[MIT](LICENSE). No code is vendored from any reference project — VectorBT in particular is
Apache-2.0 **with Commons Clause**, so its *ideas* are used and its source is not.

Trident is research software provided without warranty. See
[`DISCLAIMER.md`](DISCLAIMER.md).
