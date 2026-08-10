# Trident — Architecture

A crypto trading framework for **spot and USDT‑M perpetual futures**, synthesized from a
line‑by‑line teardown of Freqtrade, Jesse, Hummingbot, VectorBT, Backtrader, LEAN,
StockSharp, CCXT, TradingAgents, FinRL and TradeMaster.

The full teardown is in [`TEARDOWN.md`](TEARDOWN.md). This document is the design that
falls out of it.

---

## 0. The one-paragraph thesis

Every framework in the reference set makes the same structural mistake in a different
place: **backtest and live are two implementations.** Freqtrade's dry-run walks a real
order book while its backtester uses `low <= price <= high`. Hummingbot's
`PositionExecutorSimulator` is a vectorized close-price reimplementation of
`PositionExecutor`. VectorBT has no live path at all. Jesse's live engine is a closed-source
plugin. Only **LEAN** gets it right — one engine loop, one algorithm, and *handlers* that
are swapped for backtest / paper / live. Trident takes LEAN's handler-swap as its spine,
wraps each venue in **StockSharp's composable adapter chain**, borrows **Freqtrade's
capability-dict** approach so exchange quirks are data rather than subclasses, uses
**VectorBT's Numba record-array core** for the fast research path, and models perps
(funding, tiered maintenance margin, liquidation, cross/isolated) as first-class citizens
rather than a bolt-on.

---

## 1. Layer map

```
┌──────────────────────────────────────────────────────────────────────────────┐
│ L7  Surfaces          CLI (Typer) · REST/WS API (FastAPI) · Web dashboard     │
├──────────────────────────────────────────────────────────────────────────────┤
│ L6  Research          Optimizer (Optuna) · Walk-forward · Purged CV · PBO/DSR │
│                       LLM agent graph · RL envs (Gymnasium) · Regime labeler  │
├──────────────────────────────────────────────────────────────────────────────┤
│ L5  Strategy          Strategy ABC · Params · Indicators · Executors          │
│                       Alpha → Portfolio → Risk → Execution pipeline           │
├──────────────────────────────────────────────────────────────────────────────┤
│ L4  Engine            EngineLoop · Synchronizer · Portfolio · OrderRouter      │
│                       ┌── handlers (swapped per mode) ──────────────────────┐ │
│                       │ DataFeed · Execution · Results · Setup · Schedule   │ │
│                       └────────────────────────────────────────────────────┘ │
├──────────────────────────────────────────────────────────────────────────────┤
│ L3  Reality models    FillModel · FeeModel · SlippageModel · LatencyModel      │
│                       MarginModel · FundingModel · LiquidationEngine          │
│                       (all behind VenueRules, selected per instrument)        │
├──────────────────────────────────────────────────────────────────────────────┤
│ L2  Venue adapters    MessageAdapter chain: Heartbeat → Reconnect → RateLimit  │
│                       → SubscriptionRestore → BookRepair → BarBuilder → CCXT  │
├──────────────────────────────────────────────────────────────────────────────┤
│ L1  Core              Instrument · Bar · Trade · Book · Order · Fill ·         │
│                       Position · Money/precision · Clock · Event types        │
└──────────────────────────────────────────────────────────────────────────────┘
```

Dependencies point **downward only**. `core` imports nothing from Trident. `strategy`
never imports `venues`. This is enforced by a lint test (`tests/test_layering.py`).

---

## 2. The single engine loop

There is exactly one. It lives in `engine/loop.py` and is ~90 lines. Backtest, paper and
live differ *only* in which `EngineHandlers` bundle is constructed.

```python
async def run(h: EngineHandlers, strategy: Strategy, ctx: EngineContext) -> RunResult:
    await h.setup.setup(strategy, ctx)          # capital + existing positions
    await strategy.on_start()
    async for sl in h.synchronizer.stream():    # monotone UTC Slice stream
        ctx.clock.set(sl.ts)
        ctx.portfolio.mark(sl)                  # 1. mark to market
        await ctx.funding.scan(sl.ts, sl)       # 2. funding at 00/08/16 UTC
        await h.execution.process_pending(sl)   # 3. FILLS, before user code
        await ctx.liquidation.check(sl)         # 4. forced liquidation
        await h.schedule.set_time(sl.ts)        # 5. scheduled callbacks
        if sl.has_data:
            await strategy.on_slice(sl)         # 6. user code
            await ctx.pipeline.on_slice(sl)     # 7. alpha→portfolio→risk→execution
        await h.execution.process_pending(sl)   # 8. fills again, after user code
        await h.results.sample(sl.ts, ctx.portfolio.equity)
    return await h.results.finalize()
```

Ordering is not arbitrary — it is the LEAN ordering with two perp-specific insertions
(funding before fills, liquidation after fills). Documented invariants:

| # | Invariant | Enforced by |
|---|---|---|
| I1 | A `Bar`'s `emit_ts` is the **end** of its interval, in UTC. | `Bar.emit_ts` on the base class; no data type can opt out. |
| I2 | Strategy code at slice `t` can never observe data with `emit_ts > t`. | `Synchronizer` frontier + `DataView` slicing + `LookaheadGuard` in tests. |
| I3 | Funding is charged at real funding timestamps from real historical rates. | `FundingModel` + `funding_rate` parquet dataset. |
| I4 | Fills happen *before* user code sees the slice, and again after it submits. | Loop steps 3 and 8. |
| I5 | Equity is recomputed from positions × mark price, never incrementally. | `Portfolio.equity` is a pure function; a debug mode asserts it against an incremental ledger. |

### Modes

| Mode | DataFeed | Execution | Clock | Results |
|---|---|---|---|---|
| `backtest` | `HistoricalDataFeed(ParquetStore)` | `SimulatedExecution(matching, reality models)` | `SimClock` | `BacktestResults` |
| `paper` | `LiveDataFeed(adapter chain)` | `SimulatedExecution` on **live book** | `LiveClock` | `LiveResults` |
| `live` | `LiveDataFeed(adapter chain)` | `VenueExecution(adapter chain)` | `LiveClock` | `LiveResults` |
| `replay` | `ReplayDataFeed(recorded live tape)` | `SimulatedExecution` | `SimClock` | `BacktestResults` |
| `shadow` | `LiveDataFeed` | `VenueExecution` **+** `SimulatedExecution` in parallel | `LiveClock` | diff report |

`shadow` mode is the answer to "does my backtest match reality?" — it runs the simulator
alongside live execution on the same tape and reports per-fill divergence in bps. No
reference framework does this.

Handlers are built by **explicit typed factories**, never string→class reflection
(LEAN's `Composer.GetExportedValueByTypeName` is the thing to avoid).

---

## 3. Core domain model

### 3.1 Identity

```python
InstrumentId(exchange="binance", base="BTC", quote="USDT", kind=PERP)
# → "binance:BTC/USDT:USDT"
```

Four fields. Not a bit-packed universal identifier (LEAN's `SecurityIdentifier` is driven
by equity options and is wrong for crypto).

`Instrument` carries the frozen venue metadata that must be *stored with the trade*, not
looked up live — Freqtrade's best persistence idea:

```python
price_tick, qty_step, min_qty, min_notional, contract_size,
max_leverage, maker_fee, taker_fee, margin_asset, is_linear, tiers
```

When a venue changes its tick size, historical reprocessing stays correct.

### 3.2 Numbers

`Decimal` **only** at the order/ledger boundary (quantities, prices, cash, fees).
`float`/`numpy` everywhere else (indicators, features, metrics). LEAN's "Decimal for every
number" costs ~20× and is hostile to vectorization; Hummingbot pays the same tax in a 1 Hz
polling loop.

Precision math lives in `core/money.py` and re-implements ccxt's `decimal_to_precision`
with an explicit rounding mode per call site, because ccxt truncates amounts and rounds
prices and has no ROUND_UP (Freqtrade had to do the same).

### 3.3 Events

All market events are frozen slotted dataclasses carrying **both** timestamps
(StockSharp's `ServerTime` / `LocalTime`):

```python
ts_event   # exchange time
ts_recv    # local receipt — enables latency modelling and honest replay
emit_ts    # when the engine is allowed to see it (END of interval for bars)
```

`Bar`, `Trade`, `BookDelta`, `OrderBook`, `FundingRate`, `MarkPrice`, `OpenInterest`,
`Liquidation`. A `Slice` bundles everything for one timestamp, plus `is_time_pulse` so the
clock advances through data gaps (funding, expiries, timeouts fire on schedule even when
nothing trades).

---

## 4. Reality models — where the honesty lives

This is the layer every reference framework under-invests in, and it is the difference
between a backtest and a fantasy.

### 4.1 Fill models, in fidelity order

| Model | Requires | Fidelity tag |
|---|---|---|
| `BookWalkFillModel` | L2 book + queue estimate | `L2_QUEUE` |
| `BookTouchFillModel` | L2 book | `L2_TOUCH` |
| `TradeTapeFillModel` | trade prints (maker fills only when traded *through*) | `TAPE` |
| `BarFillModel` | OHLC | `BAR_APPROX` |

**Every `RunResult` carries its fidelity tag.** StockSharp silently synthesizes a spread
from tick data; that is exactly the failure mode to make loud.

### 4.2 The bar fill rules (the default path)

Derived from Backtrader's `_try_exec_*` with the optimism removed:

```
Market      : fill at next bar open × (1 ± slip), clamped into [low, high]. Taker.
Limit buy L : open <= L            → fill at open      (gap improvement). Maker.
              low  <  L            → fill at L.        Maker.
              low ==  L            → NO FILL by default (`touch_fills=False`).
Stop buy S  : open >= S            → fill at open × (1+slip). Taker.
              high >= S            → fill at S × (1+slip).    Taker.
StopLimit   : stop rule to trigger, then limit rule from the trigger point.
```

Three departures from every reference implementation:

1. **Touch ≠ fill.** Backtrader's `plimit >= plow` and VectorBT's `low <= stop <= high`
   both inflate mean-reversion results by tens of percent. Strict penetration is the
   default; touch fills are an explicit, logged opt-in.
2. **Bar-clamped slippage** (Backtrader's `slip_match`): slippage can never push a fill
   outside the bar range, and *can cancel the fill outright*. VectorBT's unbounded
   `price × (1 ± s)` is dishonest.
3. **Volume participation cap.** Per-bar fill ≤ `participation × volume`. The remainder
   rests. This is what makes the capacity curve meaningful.

Within a bar the ordering is fixed and pessimistic: funding → liquidation → stop-loss →
take-profit → resting limits → new orders. **Stop-loss is assumed to hit before
take-profit** when both are inside the bar, because OHLC cannot order intrabar events.

Optional **intrabar refinement**: like Freqtrade's `timeframe_detail`, signals run on the
strategy timeframe while fills are simulated on 1m bars — but unlike Freqtrade, entries are
refined too, not just exits.

### 4.3 Perp mechanics

The part Freqtrade half-implements, Jesse approximates, and VectorBT/Backtrader/FinRL
simply do not have.

**Funding.** A market-data type (`FundingRate`), not a constant. Charged at real venue
timestamps from downloaded history; sign convention `cash -= position_signed × mark ×
rate`. The interval is read from the venue (8h on Binance/Bybit, 1h on Hyperliquid),
never hardcoded.

**Margin.** `MarginModel` implementations: `SpotCashModel`, `IsolatedPerpModel`,
`CrossPerpModel`. Maintenance margin comes from **tiered notional brackets** fetched from
the venue and versioned into the data store — not a checked-in static JSON snapshot the
way Freqtrade ships `binance_leverage_tiers.json`.

**Liquidation.** A real engine, checked every slice against the *mark* price (not close):

```
isolated long:  liq = (entry·qty − wallet − maint_amt) / (qty·(1 − mmr))
cross:          includes uPnL and maintenance margin of all other positions
```

On trigger: force-close at the liquidation price with taker fee **plus** the venue's
liquidation clearance fee, emit a `Liquidation` event, and record it as a named exit reason
so PnL attribution shows it. Freqtrade's backtest fakes other positions' mark price as
their open rate; Trident marks them properly because the synchronizer already has every
mark price in the slice.

**Linear vs inverse** is one branch in `quantity_value()` (LEAN's
`CryptoFutureHolding.GetQuantityValue`): `px·qty·mult` for USDT-M, `qty·mult/px` for
COIN-M. Inverse is not the initial target but the seam exists so it is not a rewrite.

### 4.4 Fees

Per-instrument maker/taker, fee tiers, BNB/discount handling, rebates. Not Freqtrade's
`self.fee = max(taker, maker)` scalar applied to every order on every pair.
**Maker vs taker is selected by *how the fill happened*, not by the order type** — a limit
order that crosses pays taker.

---

## 5. Venue layer

### 5.1 Adapter chain (StockSharp's best idea)

A venue is a `MessageAdapter` with two methods (`send`, `stream`) and a `Capabilities`
dataclass. Missing capabilities are **filled in by wrapping**, not by subclassing:

```
CcxtAdapter(binance)
  └─ SequenceGapAdapter        (detect missing seq numbers)
     └─ BookSnapshotRepair     (REST resnapshot on ChecksumError)
        └─ BarBuilderAdapter   (synthesize 5m bars if venue lacks them)
           └─ RateLimitAdapter (our own priority-aware token buckets)
              └─ ReconnectAdapter
                 └─ HeartbeatAdapter  (watchdog: no event in k·interval → rebuild)
                    └─ RecorderAdapter (write the tape for replay mode)
```

The pipeline builder inserts a wrapper **only when `Capabilities` says the venue lacks the
feature**. This is the highest-value single idea for multi-exchange crypto.

### 5.2 Capabilities as data (Freqtrade's `_ft_has`)

Exchange quirks are a frozen dataclass deep-merged `default → venue → market-kind → user`.
Only genuinely different *math* (liquidation formulas, sizing rules) becomes a subclass.

### 5.3 What we never trust from CCXT

Documented in `venues/ccxt_adapter.py` and enforced by normalizers:

- `set_leverage` / `set_margin_mode` return raw dicts → always verify with a fetch.
- `position['liquidationPrice']`, `marginRatio`, `initialMargin` are often `None` or
  venue-approximated → we compute our own from tiers.
- Any float for money → re-derive from `info` strings with `Decimal`.
- `order['fee']` before close → reconcile from `fetch_my_trades`.
- WebSocket state after reconnect → REST is the source of truth; WS is an optimization.
- The returned `OrderBook` object is **live and mutated in place** → copy before enqueue.

### 5.4 Order lifecycle discipline

Generate a `client_id` and persist it **before** the request. `RequestTimeout` on submit →
`status=UNKNOWN`, never a blind retry; resolve by `clientOrderId` via `fetch_orders`.
Binance's hedge-mode reduce-only side inversion is absorbed inside the adapter so callers
always pass the natural side. This single discipline eliminates most production incidents.

---

## 6. Strategy layer

### 6.1 One class, three environments

```python
class Strategy:
    async def on_start(self)                      # once
    def on_universe(self, ctx) -> list[InstrumentId]
    def indicators(self, df: pl.DataFrame, inst) -> pl.DataFrame   # vectorized, panel
    def entries(self, df, inst) -> pl.DataFrame   # sets enter_long / enter_short / tag
    def exits(self, df, inst) -> pl.DataFrame
    async def on_slice(self, sl: Slice)           # event-driven escape hatch
    # trade callbacks (all **kwargs for forward compat — Freqtrade's trick)
    def sizing(self, ...) -> Decimal
    def leverage(self, ...) -> Decimal
    def custom_stop(self, ...) -> Decimal | None
    def custom_exit(self, ...) -> str | None
    def adjust_position(self, ...) -> Decimal | None       # DCA / partial exit
    def confirm_entry(self, ...) -> bool
    def on_order_event(self, ev)
```

Two authoring styles that share one engine:

- **Panel style** (Freqtrade/VectorBT): `indicators/entries/exits` over a Polars panel.
  Signals are **shifted by one bar** and the `DataView` is *hard-clamped* to the current
  index so a strategy physically cannot see the future even if the author writes bad code.
- **Event style** (Jesse/Hummingbot): `on_slice` + executors, for market making,
  grids, arbitrage, anything intrabar.

Cross-sectional strategies are first class: the panel is `(instrument × time)`, so ranking
the universe and building market-neutral baskets needs no `informative_pairs` hack.

### 6.2 Executors (Hummingbot's best idea)

**A Controller decides *what position to have*; an Executor owns *how to get and unwind
it*.** Executors are `RunnableBase` state machines driven by immutable Pydantic configs
with a `Literal` type discriminant and a deterministic hashed id — so they are
serializable, restartable and independently testable.

Shipped: `PositionExecutor` (triple barrier), `DCAExecutor`, `GridExecutor`,
`TWAPExecutor`, `LimitChaserExecutor`, `ArbitrageExecutor`, `MarketMakerExecutor`.

`TripleBarrierConfig{stop_loss, take_profit, time_limit, trailing_stop{activation, delta},
per-barrier order type}` with `new_instance_with_adjusted_volatility(factor)`.
`CloseType` names every terminal state (`TAKE_PROFIT`, `STOP_LOSS`, `TRAILING_STOP`,
`TIME_LIMIT`, `LIQUIDATED`, `POSITION_HOLD`, …) so PnL attribution by exit reason is free.

Two fixes to Hummingbot's version: barriers are evaluated **intrabar** (theirs use
close-only PnL), and executors are **event-driven on fills/book updates** with polling only
as a safety net (theirs poll at a fixed 0.5–1 s regardless of activity).

`POSITION_HOLD` — an executor dying but handing residual exposure to a durable store for
the next process to adopt — is copied verbatim. It is the best operational idea in the
reference set.

### 6.3 Declarative order reconciliation (Jesse)

The strategy expresses *desired order state*; the framework diffs against shadow copies and
computes cancel/submit deltas. Order type is inferred from price relative to mid
(`≈ mid → market`, `above → stop`, `below → limit`), so scaled entries
`self.buy = [[qty, px], ...]` are the default rather than a special case.

### 6.4 Parameters

Freqtrade's `IntParameter`/`DecimalParameter`/`CategoricalParameter` with the
`.range` trick: during optimization `.range` yields the whole sweep, in production it
yields one value — so `for p in self.ma_period.range:` computes 40 indicators under hyperopt
and exactly 1 in production, from identical code.

### 6.5 Indicators

Signature convention from Jesse: `f(candles, *params, source="close", sequential=False)` —
scalar by default, full series on demand, `namedtuple` for multi-output. Implemented as
Polars expressions with Numba kernels for the path-dependent ones, and a `slice_candles`
warmup truncation so **bar 0 of a backtest equals bar N of a live session**.

---

## 7. The research core (VectorBT's contribution)

A second, *vectorized* engine for parameter sweeps — not a second semantics.

- Simulation state lives in parallel NumPy arrays inside `@njit` kernels; there are no
  objects in the hot loop.
- **Flexible indexing** (`flex_select`): a scalar, per-row, per-column or full matrix
  parameter all index identically at zero memory cost.
- Orders/trades/drawdowns are **structured record arrays** appended at a cursor, with a
  CSR-style `col_map` for O(1) per-column slicing. Dense series are reconstructed on demand.
- A full **38-field order log** (pre-state, request, post-state, result) makes "why did this
  not fill?" answerable without a debugger, and is the natural diff target for
  backtest-vs-live reconciliation.
- `SizeType` cascade: `TargetPercent → TargetValue → TargetAmount → Amount`, plus
  fee-inverted max size `(cash − fixed_fee)/(1 + fee)` so "all in" is exact.

**Two departures from VectorBT.** Parameter grids are *not* extra columns (that is what
makes VectorBT blow up memory) — they are an outer loop over combos with `prange` and
per-combo records. And the vector engine is **cross-validated against the event engine** by
a golden-file test: same data, same strategy, results must match to 1e-9. If they diverge,
the vector engine is wrong, not the event engine.

Licensing note: VectorBT is Apache-2.0 **with Commons Clause**. Its *ideas* are copied; none
of its source is vendored.

---

## 8. Risk

Risk is not a strategy callback. It is a layer with veto power, and it runs in **both**
backtest and live from the same code — Freqtrade's protections idea generalized.

- **Protections as pure functions over closed trades** returning `Lock` rows
  (`StoplossGuard`, `CooldownPeriod`, `MaxDrawdown`, `LowProfitPairs`, `VolatilityGuard`,
  `FundingCostGuard`). Zero backtest/live divergence because they are replayable.
- **Portfolio constraints** Freqtrade lacks entirely: gross/net exposure caps, per-asset and
  per-cluster limits, correlation budget, margin utilization ceiling, minimum
  distance-to-liquidation in ATRs, max leverage, VaR/ES budget.
- **Circuit breakers**: daily loss limit, drawdown kill-switch, error-rate breaker,
  data-staleness breaker, fill-divergence breaker (shadow mode).
- **`TradingMode`** kill-switch from StockSharp: `full | reduce_only | cancel_only |
  long_only | disabled`, changeable at runtime.
- **`is_warmed_up` gate**: no order may be submitted before indicators are formed.

Sizing is a deterministic function, never an LLM output: volatility-targeted base size,
Kelly-fraction scaled by calibrated edge, capped by participation, margin and venue limits.

---

## 9. Optimization and validation

Where Freqtrade stops at `hyperopt_min_trades`, Trident treats overfitting as the primary
enemy.

- **Optuna** backend, multi-objective (NSGA-III) or TPE, with pluggable loss functions.
- **Walk-forward**: rolling and anchored, with **purging and an embargo** at every boundary
  sized to `max(feature lookback, label horizon)`.
- **Combinatorial purged CV** → **PBO** (probability of backtest overfitting) and
  **Deflated Sharpe Ratio** corrected for the number of trials. Reported by default.
- **Leak detectors as first-class commands** — Freqtrade's genuinely novel contribution:
  `lookahead-analysis` reruns on truncated ranges and diffs indicator columns to name the
  leaking column; `recursive-analysis` varies warmup to find indicators that never converge.
- **Cost stress**: every result reported again at 2× fees and 2× slippage. A strategy that
  dies at 2× costs is not a strategy.
- **Capacity curve**: PnL vs deployed notional under participation caps.
- **Regime-conditional evaluation** (TradeMaster's strongest contribution): a
  Butterworth-filter → turning-point slice → OLS-slope → DTW-merge labeler segments the
  test window into bull/bear/sideways regimes, and metrics are reported **per regime and
  worst-regime**, normalized against named reference policies (`Flat` = 0,
  `BuyAndHold` = 50) rather than in absolute units.

---

## 10. LLM agent layer

TradingAgents' graph, rebuilt for crypto and for determinism.

**Roster** (parallel fan-out, not TradingAgents' serial chain):
`Microstructure` · `Derivatives` (funding, OI, basis, liquidations, skew) · `OnChain` ·
`Trend` · `Narrative` · `MacroRegime` · `BookRisk` → `Bull`/`Bear` thesis (≤2 rounds) →
`Synthesizer` → `RedTeam` → `Decider`.

The three-way risk debate is replaced by a **deterministic RiskEngine + one adversary** —
aggressive/neutral/conservative are three LLM calls producing prose that a policy already
encodes.

**Hard rules:**

1. The LLM **never** emits notional. It emits `direction`, `conviction`, `expected_move_bps`,
   `stop_distance_bps`, `horizon`, `invalidation`. A deterministic sizer converts.
2. `conviction` is mapped to `p_up` through an **isotonic calibrator** refit on realized
   outcomes. Without calibration, conviction is an uncalibrated vibe and Kelly is meaningless.
3. Every tool call is **point-in-time guarded**: a decorator asserts
   `max(returned_timestamp) <= ctx.as_of` and raises `LookaheadError` otherwise.
4. Missing data returns a typed sentinel with an explicit "do not estimate or fabricate"
   instruction (TradingAgents proved this works), never a silent gap.
5. State is **frozen Pydantic models**, never concatenated strings. Debate context is
   bounded: each round sees the last argument per side plus a deduplicated claim list.
   Termination is on counter **or** semantic non-novelty (cosine ≥ 0.92) **or** unchanged
   provisional stance.
6. **Content-addressed caching** of tool results and LLM calls + a `CostLedger` with
   per-signal and per-day USD caps. Budget exhaustion **degrades** (cheaper model, then skip
   node, set `degraded=True`); it never aborts.
7. **Replayable**: every run writes a manifest (`as_of`, git sha, config hash, model ids,
   seed) and a full transcript. Backtests run in `replay` (bit-exact, free) or `generative`
   (walk historical `as_of` once, then it becomes a replay corpus forever).

Memory is TradingAgents' two-phase reflection, scored on **alpha vs benchmark** rather than
raw return, with length-capped reflections because they are re-injected.

---

## 11. RL layer

FinRL's ideas with FinRL's bugs removed.

**The env is an adapter, not a simulator.** `PerpTradingEnv` wraps the *same*
`BacktestEngine` used everywhere else — one fee/funding/matching implementation, no drift.

| FinRL does | Trident does |
|---|---|
| `[cash] + prices + shares + tech`, `Box(-inf, inf)`, magic `2**-15` constants | `spaces.Dict` of **stationary** features; normalizer fit on the train fold only and versioned with the weights |
| `reward = Δdollars × 1e-4` | `100·log(E_t/E_{t-1}) − λ_turn·turnover − λ_dd·excess_dd − λ_lev·excess_lev` |
| Fills at the same close the observation came from | Decide at close of `t`, fill on `t+1` through the real fill model |
| `actions.astype(int)`, T+0 instant re-investment | continuous **target position** as a fraction of the leverage cap, with a deadband |
| `reset(seed=…)` ignores the seed | seeded through `self.np_random`; correct 5-tuple; `terminated` on liquidation |
| single fixed train/test split, `ffill().bfill()` | anchored walk-forward with purge+embargo; no backfill, ever |
| — | cost domain randomization at reset (fee tier, slippage coef, latency, funding) |

Evaluation: ≥10 seeds, median and IQR (never the best seed), per-regime and worst-regime
metrics, reference-policy-anchored radar scores, and the 2× cost stress test.

---

## 12. Storage

Three orthogonal axes (StockSharp): **Drive** (where bytes live: local, S3) × **Codec**
(parquet, arrow) × **Store** (typed facade). Day-partitioned, async-iterated.

```
data/{exchange}/{kind}/{symbol}/{dataset}/{timeframe}/{YYYY}/{YYYY-MM-DD}.parquet
datasets: ohlcv | trades | book_snapshots | funding_rate | mark_price | open_interest | liquidations
```

Every dataset carries a **coverage index** (contiguous ranges actually present) so gap-fill
is exact and `download --resume` is trivial. Validation on write: monotone timestamps, no
duplicates, no zero volume where impossible, `high >= max(open, close)`, gap report.

A `SnapshotStore` lets replay **seek** rather than replaying from the beginning.

---

## 13. What we deliberately do *not* copy

| Anti-pattern | Where it came from |
|---|---|
| Pandas + `df.values.tolist()` + positional index constants (`DATE_IDX=0`) | Freqtrade |
| Sync CCXT for orders + a private event loop bridged under a global lock + a second loop on a thread | Freqtrade |
| Global mutable state (`LocalTrade.bt_trades`, `store`, `router`, `MarketsRecorder.get_instance()`) | Freqtrade, Jesse, Hummingbot |
| A separate vectorized reimplementation of live execution logic | Hummingbot |
| Cython in the core loop / an out-of-tree pinned binary indicator wheel | Hummingbot, Jesse |
| A database connection opened at module import | Jesse |
| Config as untyped `dict[str, Any]` + a 1500-line hand-written JSON Schema | Freqtrade |
| String-keyed reflective plugin loading | LEAN |
| A 60-member adapter interface, one mutable mega-message with 60 fields | StockSharp |
| `Decimal` for every number | LEAN |
| Behavior inferred from strings (`"perpetual" in name.lower()`) | Hummingbot |
| Parameter grids as extra matrix columns | VectorBT |
| Unnormalized observations, dollar-denominated rewards, same-bar fills | FinRL |
| Prose as the terminal artifact (`position_sizing: str = "5% of portfolio"`) | TradingAgents |
| `mmcv==1.7.1`, `sys.path.append(ROOT)` in every module | TradeMaster |

---

## 14. Build order

1. **Core + data + event engine + bar fill models + perp mechanics** ← *this milestone*
2. Venue adapters (CCXT chain, Binance/Bybit/Hyperliquid), paper trading
3. Strategy SDK, indicators, executors, built-in strategies
4. Risk engine, protections, portfolio constraints
5. Vectorized Numba engine + Optuna + walk-forward + PBO/DSR + leak detectors
6. Live trading, reconciliation, shadow mode
7. LLM agent layer
8. RL envs + training harness
9. CLI, FastAPI, dashboard
10. Regime labeler, capacity/cost stress, full evaluation compass
