# Roadmap

Ten milestones. Milestone 1 is done; the rest are open and the design for each is already
written in [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md), which is what makes them
tractable to pick up.

Items marked **`help wanted`** are self-contained enough to start without deep context.

---

### 1 — Core, event engine, reality models ✅ *shipped in v0.1.0*

Domain model, precision math, event model with close-time emission, synchronizer with time
pulses, bar/book/latency fill models, fees, √-impact slippage, isolated + cross margin,
funding settlement, liquidation engine, simulated execution, engine loop, strategy SDK,
indicators, performance metrics, fidelity tags.

### 2 — Data layer

- Parquet store: `Drive × Codec × Store`, day-partitioned, async-iterated
- **Coverage index** so gap-fill is exact and `download --resume` is trivial `help wanted`
- CCXT downloader for OHLCV, funding rate, mark price, open interest, trades
- Validation on write: monotone timestamps, no duplicates, `high >= max(open, close)`,
  gap report `help wanted`
- `SnapshotStore` so replay can seek instead of replaying from the beginning

### 3 — Venues, paper trading, live

- `MessageAdapter` protocol + the conditional wrapper pipeline (heartbeat, reconnect,
  rate limit, subscription restore, book repair, bar builder, recorder)
- CCXT adapter with the "never trust" normalizers from `ARCHITECTURE.md` §5.3
- Capability profiles for Binance USDT-M, Bybit v5, Hyperliquid `help wanted`
- Our own priority-aware token-bucket rate limiter (ccxt collapses Binance's three
  separate budgets into one scalar)
- Order reconciliation: `client_order_id` persisted before submit, `UNKNOWN` resolution,
  startup reconcile, wallet-drift handling
- `paper` mode (live data, simulated fills) and `live` mode
- `shadow` mode: simulated and real fills side by side, diffed in bps

### 4 — Executors and risk

- `PositionExecutor` with an **intrabar** triple barrier, `DCAExecutor`, `GridExecutor`,
  `TWAPExecutor`, `LimitChaserExecutor`, `ArbitrageExecutor`, `MarketMakerExecutor`
- `POSITION_HOLD` durable position handoff
- Protections as pure functions over closed trades: `StoplossGuard`, `CooldownPeriod`,
  `MaxDrawdown`, `LowProfitPairs`, `VolatilityGuard`, `FundingCostGuard` `help wanted`
- Portfolio constraints: gross/net exposure, per-cluster caps, correlation budget, margin
  utilization ceiling, minimum distance-to-liquidation in ATRs
- Circuit breakers: daily loss, drawdown kill-switch, error rate, data staleness, fill
  divergence

### 5 — Research engine and validation

- Numba vectorized engine with record arrays, `flex_select`, the `SizeType` cascade, and
  the 38-field order log — grids as an outer `prange` loop, **not** extra matrix columns
- Golden-file cross-validation against the event engine to 1e-9
- Optuna hyperopt, multi-objective, pluggable losses
- Walk-forward (rolling + anchored) with **purge and embargo**
- PBO and Deflated Sharpe reported by default
- `lookahead-analysis` and `recursive-analysis` leak detectors as CLI commands
- 2× cost stress and the capacity curve on every result

### 6 — Strategy library

Trend, mean reversion, breakout, funding-rate carry, basis arbitrage, cross-exchange
arbitrage, grid, and a spread/inventory-skew market maker. Each with a walk-forward report
in the repo, honestly labelled. `help wanted`

### 7 — LLM agent layer

Seven parallel crypto analysts (microstructure, derivatives, on-chain, trend, narrative,
macro regime, book risk) → bull/bear → synthesizer → red team → decider. Point-in-time
guarded tools, typed `Signal` output, **isotonic calibration of conviction**, deterministic
sizer, content-addressed caching, cost ledger, full replay.

### 8 — RL layer

Gymnasium envs wrapping the *same* backtest engine. Stationary observations with a
normalizer fit on the train fold only, log-return reward with turnover/drawdown/leverage
penalties, next-bar fills, cost domain randomization, purged walk-forward evaluation with
≥10 seeds reported as median and IQR.

### 9 — Surfaces

Typer CLI (`download`, `backtest`, `optimize`, `walkforward`, `paper`, `trade`, `plot`,
`lookahead-analysis`), FastAPI control server with WebSocket telemetry, and a web dashboard
for the equity curve, trades, live positions and the cost breakdown.

### 10 — Evaluation compass

TradeMaster's regime labeler (Butterworth filter → turning points → OLS slope → DTW merge),
regime-conditional metrics, worst-regime reporting, and reference-policy-anchored scoring
(`Flat` = 0, `BuyAndHold` = 50) so results are comparable rather than absolute.

---

## Explicit non-goals

- Equities, options and TradFi futures. Crypto spot and perps only. Generality here is how
  frameworks acquire `SecurityIdentifier`-shaped scar tissue.
- A GUI strategy builder.
- Shipping signals, a copy-trading service, or anything that implies this makes money.
- A compiled core. Numba stays optional with a readable fallback.
- Two strategy frameworks in one repo. There is one, and it is versioned.
