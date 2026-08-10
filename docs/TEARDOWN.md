# Teardown of the 11 reference repositories

Read at commit HEAD, August 2026. Every claim below comes from source, not from a README.
Two full per-repo deep-dives are preserved verbatim in [`appendix/`](appendix/); the rest are synthesized below.

---

## Scorecard

| Repo | Lang / LOC | Backtest | Live | Perps (funding/liq/margin) | Speed | Portfolio | The one idea worth stealing |
|---|---|---|---|---|---|---|---|
| **Freqtrade** | Py, 65k | event, bar-close | yes (sync ccxt) | funding ✅ · liq ✅ isolated · cross ⚠️ | slow | ❌ | `_ft_has` capability dict; protections as pure functions |
| **Jesse** | Py, 84k | event, intrabar split | closed-source plugin | funding ⚠️ · liq ✅ · cross ✅ | medium | ❌ | Routes; intra-bar candle splitting; order type inferred from price |
| **Hummingbot** | Py+Cython, 169k | separate, close-only | yes, best connectors | ✅ full | slow | partial | The **Executor** abstraction + `POSITION_HOLD` |
| **VectorBT** | Py+Numba | vectorized only | ❌ | ❌ none | **fastest** | ✅ groups | Numba record arrays + `flex_select` + `IndicatorFactory` |
| **Backtrader** | Py, dead 2023 | event | broker plugins | ❌ TradFi only | slow | ❌ | Bar fill rules with clamped slippage; `Position.update` |
| **LEAN** | C#, 3.5k files | event | institutional | ✅ (crypto future holdings) | fast | ✅ | **Handler-swap**: same algo, swap 5 handlers → live |
| **StockSharp** | C#, huge | emulator | yes | partial | fast | ✅ | **Composable MessageAdapter chain**; Drive×Codec×Store |
| **CCXT** | multi | n/a | n/a | n/a | n/a | n/a | The normalized schemas + `features` capability tree |
| **TradingAgents** | Py | ❌ | ❌ | ❌ | n/a | ❌ | Verified-snapshot tool; two-phase alpha-scored reflection |
| **FinRL** | Py | env only | paper | ❌ | n/a | ✅ (one env) | `PortfolioOptimizationEnv` TRF commission solver |
| **TradeMaster** | Py | env only | ❌ | ❌ | n/a | ✅ | Regime labeler + policy-anchored radar scoring |

---

## 1. Freqtrade

**Layout.** `exchange/` (a 4171-line ccxt wrapper + ~20 venue subclasses), `strategy/`
(`interface.py`, 1910 lines), `optimize/` (backtesting 1978 lines, hyperopt, *analysis*),
`persistence/`, `plugins/` (22 pairlists, 4 protections), `freqai/`, `rpc/`, `leverage/`
(105 lines — the real futures math is in `exchange/`).

**IStrategy.** `INTERFACE_VERSION = 3`. Only `populate_indicators` is abstract.
`populate_entry_trend` / `populate_exit_trend` set `enter_long/enter_short/exit_*` columns.
~18 trade callbacks (`custom_stake_amount`, `leverage`, `adjust_trade_position`,
`custom_stoploss`, `custom_exit`, `confirm_trade_entry/exit`, `adjust_order_price`,
`order_filled`, …) all take `**kwargs` **by contract**, so signature additions never break
user code. Cheap, effective forward-compat.

**Same object, both modes.** Live: `analyze_pair → _analyze_ticker_internal` reads the last
row. Backtest: `ft_advise_signals` computes over the whole frame. The shared decision core
is `should_exit(..., low=None, high=None)` — `None` live, candle bounds in backtest. Exit
precedence is fixed: exit-signal → stoploss/liquidation → ROI → trailing.

**Lookahead defense (good).** All six signal columns are `.shift(1)`; row *N* carries
signals from candle *N−1*. Plus `DataProvider._set_dataframe_max_index/date` physically
slices what callbacks can read, and informative pairs are cut at
`timeframe_to_prev_date(tf, slice_date)`. Belt and braces — copy this.

**Fill model (bad).** `_get_order_filled(rate, row) = row[LOW] <= rate <= row[HIGH]`. That
is the whole thing. No queue, no partials, no depth, no maker/taker. Fee is
`self.fee = max(taker, maker)` — one scalar, from the first whitelist pair, applied to every
order. **Backtest slippage is exactly zero**, while dry-run walks the real L2 book with a 5%
cap. The dry-run fill model is strictly better than the backtest one, which is an
unacceptable divergence.

**Futures.** `MarginMode ∈ {ISOLATED, CROSS, NONE}`; each exchange declares
`_supported_trading_mode_margin_pairs`. Generic isolated liq price
`(open ∓ wallet/amount) / (1 ∓ (mmr + taker))`; **raises for cross**. `Binance` subclass
implements the real cross formula including `uPnL_other − maintMargin_other`, but in
backtest other positions' mark price falls back to their `open_rate`. Maintenance tiers come
from a **checked-in static snapshot** `binance_leverage_tiers.json`. `liquidation_buffer`
(default 0.05) exits 5% before the exchange would. Funding =
`Σ(rate × mark × amount)` over funding timestamps in `(open, close]`, merged from funding-rate
+ mark candles. Linear USDT-M only; inverse raises.

**`_ft_has` — the best idea in the repo.** ~50 keys deep-merged
`default → exchange → futures → user`: `ohlcv_candle_limit`, `stop_price_param`,
`trades_pagination` (`"time"` vs `"id"`), `order_props_in_contracts`,
`balance_includes_unrealized_pnl`, `proxy_coin_mapping`, `ws_enabled`… Most venue
differences are *data*; only different math becomes a subclass.

**Concurrency — the thing to not copy.** Three ccxt objects (sync `_api`, async
`_api_async`, ws `_ws_async`), a private event loop bridged by
`with self._loop_lock: self.loop.run_until_complete(...)`, plus `ExchangeWS` on its own
thread with a third loop. Orders go through the **sync** API.

**Plugins.** `IPairList` chain: handler[0] `gen_pairlist`, then each `filter_pairlist`.
`supports_backtesting: YES|NO|NO_ACTION|BIASED` — and it **warns explicitly about
survivorship bias** for BIASED handlers. `available_parameters()` returns typed metadata so
the web UI auto-builds config forms. `IProtection` returns `ProtectionReturn(lock, until,
reason, lock_side)` → a `PairLock` row; protections are *pure functions over closed trades*,
which is why they replay identically in backtest and live.

**Hyperopt.** Optuna (NSGA-III default), parameters declared on the strategy
(`IntParameter` etc.). The `.range` trick: during optimization it yields the full sweep, in
production a single value — one code path for both. 13 loss functions. **No walk-forward, no
purged CV, no automatic OOS.** But `optimize/analysis/` ships `LookaheadAnalysis` (rerun on
truncated ranges, `DataFrame.compare()` to name the leaking column) and `RecursiveAnalysis`
(vary `startup_candle_count` to find non-converging indicators) as CLI commands — genuinely
novel; almost nobody else has this.

**Persistence.** `LocalTrade` (plain Python, class-level backtest state) and `Trade`
(SQLAlchemy) share all P&L logic. `recalc_trade_from_orders()` replays every filled order
with decimal math to rebuild `open_rate/amount/realized_profit/funding_fees` — order-derived,
not incremental. Precision is stored **on the trade row**. Reconciliation
(`handle_onexchange_order`) adopts unknown exchange orders and auto-adjusts within 2% wallet
drift, refusing beyond.

**Verdict.** Steal: capability dict, shift+clamp lookahead defense, protections, pairlist
chain with bias flags, `.range`, leak detectors, order-replay P&L, precision-on-trade.
Avoid: Pandas positional tuples, three event loops, global class state, touch-fills with
zero slippage, scalar fee, untyped config dict, per-pair-only strategy API, no portfolio
layer, no walk-forward.

---

## 2. Jesse

**Strategy lifecycle.** `should_long/should_short` → `go_long/go_short` (set
`self.buy = qty, price`) → `on_open_position` → `update_position` each candle →
`should_cancel_entry`. Plus `before/after`, `filters()` (a list of callables that must all
pass), `on_route_open_position` broadcasts, `on_reduced_position`, `on_increased_position`,
`terminate`.

**Order type inferred from price.** `_submit_buy_orders`: `price ≈ current → MARKET`,
`price > current → STOP`, `price < current → LIMIT` (mirrored for sells). The author never
names an order type. Combined with the `[[qty, price], ...]` ndarray form, scaled entries
are the default rather than a special case. Excellent ergonomics.

**Declarative order reconciliation.** `_detect_and_handle_entry_and_exit_modifications`
keeps shadow copies of `buy/sell/stop_loss/take_profit`, diffs each cycle, and cancels /
resubmits the delta. The author expresses desired state; the framework computes orders.

**Intra-bar fills.** `_simulate_price_change_effect` + `candle_service.split_candle`: when an
order price falls inside a bar, the bar is *split at that price*, the earlier half is written
into the candle store (so `position.current_price` and any indicator read inside the fill
callback see the intra-bar state), the fill executes, and the remainder is rescanned.
`_get_fixed_jumped_candle()` prevents gap-jumping. This is materially better than
Freqtrade/Backtrader and is the right model — it just lacks queue position.

**Warmup as a first-class input.** `warmup_num × max_timeframe_minutes` extra bars fetched,
injected into the store without executing strategies, and a structured error naming the exact
missing date range if unavailable. This is what makes bar 0 of a backtest identical to bar N
of a live session.

**Routes.** Trading routes and pure `data_routes` declared separately;
`considering_candles`/`considering_timeframes` derived from them; `1m` always forced into the
set. Clean multi-symbol/multi-timeframe declaration. Restrictions to relax: one strategy per
market, single quote asset.

**Indicators.** 175 of them, uniform signature `f(candles, *params, source_type="close",
sequential=False)` — scalar by default, full array on demand, `namedtuple` for multi-output,
`@overload` stubs keyed on `Literal[True/False]`, and `slice_candles()` truncating
non-sequential calls to a fixed warmup window so backtest and live produce identical values.

**Metrics.** 44 keys with 365-day annualization (correct for crypto), `serenity_index`,
`ulcer_index`, `max_underwater_period`, per-side win rates, vectorized streaks,
`safe_convert → NaN`. Optimizer fitness normalizes the ratio into [0,1], multiplies by
`min(log10(trades)/log10(target), 1)`, hard-rejects `<5` trades, and always reports
train/test side by side. `_execute_for_signal_test()` evaluates raw entry signals with
position management switched off — a great diagnostic.

**Weak.** Live trading is a closed-source plugin. `jesse_rust` is a pinned out-of-tree
binary wheel, so all 175 indicators are unreadable and unpatchable. Postgres opened at module
import (`models/Order.py` runs `create_table()` at module scope; the domain `Order` *is* a
peewee model). Global singletons `store` / `router` / `config` make the engine non-reentrant
and force `store.reset()` hacks. `Strategy.py` is 1874 lines mixing lifecycle, order
management, ~350 lines of charting, ML feature recording and CSV export. Candle matrix uses
non-standard `[ts, open, close, high, low, volume]` column order. Blocking `sleep(3)` inside
strategy control flow.

---

## 3. Hummingbot

**Connectors.** `ExchangeBase` (Cython) / `ExchangePyBase` split, `ClientOrderTracker` +
`InFlightOrder` state machine with idempotent `process_order_update`/`process_trade_update`
keyed by `trade_id`, active/cached(TTL)/lost partitions, `lost_order_count_limit=3`
promotion with continued polling, and `get_exchange_order_id()` as an awaitable event so
cancel-before-ack works. `TradingRule` carries the full venue constraint set. Adaptive
`SHORT_POLL_INTERVAL`/`LONG_POLL_INTERVAL` degradation when the user stream goes stale. This
is the best live-order-tracking code in the reference set.

**BudgetChecker + OrderCandidate.** Multi-token collateral resolution, percent+fixed fee
accounting, `adjust_candidates(all_or_none)` with incremental `_locked_collateral` so a
*batch* of proposals sizes correctly against one balance. `PerpetualBudgetChecker` skips
reservation for closing orders. Far better than a scalar "enough margin?" check.

**Strategy V2 — the Executor abstraction.** *Controller decides what position; Executor owns
how to get and unwind it.* They communicate only through immutable Pydantic messages.

`RunnableBase` (async FSM: `NOT_STARTED → RUNNING → SHUTTING_DOWN → TERMINATED`) →
`ExecutorBase` (event-wired to 7 market events, budget-aware, `evaluate_max_retries()`
bounded at 10) → concrete executors. `ExecutorConfigBase` has an auto-generated base58
`sha256` id and a `Literal` `type` discriminant, so configs are serializable and executors
are restartable and storable in SQL.

`PositionExecutor` (831 LOC) is canonical: `TripleBarrierConfig{stop_loss, take_profit,
time_limit, trailing_stop{activation_price, trailing_delta}, per-barrier order type}` with
`new_instance_with_adjusted_volatility(factor)`. `control_open_order()` gates on
`_is_within_activation_bounds()` — a capital-efficiency gate keeping a limit order off the
book until mid is close enough. `control_barriers()` runs stop-loss → trailing → take-profit
→ time-limit, each re-checking status. `CloseType` has 10 members, so **PnL attribution by
exit reason is free**.

**`POSITION_HOLD`** — `force_stop_with_position_hold()` cancels what it can, snapshots filled
orders, and hands residual exposure to a durable store for the next process to adopt.
`PositionHold._process_order()` does correct incremental average-entry / realized-PnL /
position-flip accounting. This is the best *operational* idea in the entire reference set.

Other executors: `DCAExecutor` (barriers on the **blended** entry), `GridExecutor` (962 LOC,
`GridLevelStates` FSM, only levels within `activation_bounds` get real orders — a bounded
working set over an unbounded grid), `TWAPExecutor` (re-derives slice size from *remaining*
quote and slots so under-fills are absorbed), `ArbitrageExecutor` (VWAP-for-size, not
top-of-book), `OrderExecutor` with `LIMIT_CHASER`.

`ControllerBase.control_task()` puts actions on an `asyncio.Queue` and `clear()`s an
`executors_update_event` until the orchestrator reports back — clean backpressure preventing
duplicate executors. `update_config` applies all updatable fields at once via
`model_copy(update=...)` so cross-field validators never see intermediate state.

**Market making.** V1 `pure_market_making.pyx` is an explicit numbered pipeline: base
proposal → level modifiers → price modifiers (band, order optimization, tx costs) → size
modifiers (inventory skew) → budget constraint → taker filter → hanging orders → cancels →
create. **Inventory skew** is closed-form: `np.interp` current base value into `[0,0.5]` or
`[0.5,1]` → `bid_adjustment ∈ [2,0]`, `ask = 2 − bid`; at target you quote symmetric, at max
long you quote 0 bid / 2× ask. **Refresh tolerance**: if all active prices are within
`order_refresh_tolerance_pct` of the new proposal, cancellation is *deferred* so orders keep
queue priority. **Order optimization**: walk the book to
`get_price_for_volume(depth + own_size)` and quote one tick inside — joining the real queue
instead of the top-of-book ghost. **Hanging orders** (379 LOC): when one side of a pair
fills, the unfilled sibling is not cancelled — it stays to unwind the inventory, with
renewal past max age and culling beyond `hanging_orders_cancel_pct`. Real market-making
tradecraft most frameworks lack entirely.

**Perps.** `position_key(pair, side, mode)` returns `pair` in ONEWAY and `f"{pair}{side}"` in
HEDGE — the one line that makes hedge mode work everywhere else. `_place_order` takes an
explicit `position_action ∈ {OPEN, CLOSE, NIL}`; that single enum is what lets one executor
codebase serve spot and perp.

**Weak.** 60 `.pyx` / 65 `.pxd` for no remaining benefit (new development is pure Python)
plus a mandatory `build_ext` step and 19 `dummy.pyx` stubs. Two strategy frameworks in one
repo, V2 still inheriting V1's Cython base. **Backtesting is a second, divergent
implementation**: `PositionExecutorSimulator` fires barriers on `close` only, no intrabar
touch, no partials, one flat `trade_cost=0.0002`. `is_perpetual_connector()` is
`"perpetual" in connector_name.lower()`. ~50 install requires including `injective-py`,
`solders`, `aptos-sdk`, `xrpl-py`. Global singletons reached from deep inside domain code.
Executors poll at a fixed 0.5–1 s doing `Decimal` arithmetic regardless of market activity.

---

## 4. VectorBT

**Core.** One 7013-line file of `@njit` functions over 2-D float64 arrays plus NumPy
**structured record arrays**. Four kernels: `simulate_from_orders_nb`,
`simulate_from_signals_nb`, `simulate_nb` (column/group-major), `simulate_row_wise_nb`, plus
flexible variants.

**The callback ladder** — the most reusable design in the repo:

```
pre_sim → pre_group → pre_segment → [order_func → process_order → post_order]* → post_segment → post_group → post_sim
```

Each level returns a tuple spliced into its children's args. Gives portfolio rebalancing and
cross-asset logic without forking the kernel.

**State is arrays, not objects.** `last_cash, last_position, last_debt, last_free_cash,
last_val_price, last_value, last_return, last_oidx, last_pos_record`, sized `(n_cols,)` or
`(n_groups,)`. Per-order state is packed into an immutable `ProcessOrderState` NamedTuple —
Numba unboxes to registers, zero allocation in the hot loop.

**`auto_call_seq`.** `approx_order_value_nb` + `insert_argsort_nb` reorder within-bar column
calls so **sells execute before buys and free up cash**. That single trick is why a portfolio
rebalance is one pass with no two-phase netting engine.

**`SizeType` cascade** in `execute_order_nb`: `TargetPercent → TargetValue → TargetAmount →
Amount`, with `Percent` degrading to `±inf` plus a separate limit. One path handles "buy 0.5
BTC", "buy $5000", "target 30% of equity", "close", "all in".

**Fee-inverted sizing**: `max_req_cash = (cash_limit − fixed_fees) / (1 + fees)`. Closed-form
max affordable size including fees, no iteration.

**Why it's fast.** (1) **Flexible indexing**: `flex_choose_i_and_col_nb` + `flex_select_nb`
mean a 0-d, per-row, per-column or full 2-d parameter all index identically at zero
materialization cost. (2) Column-major iteration keeps a column's state in L1. (3) Sparse
records appended at a cursor; dense series reconstructed on demand from `col_map`.
(4) `cache=True` on nearly every kernel. Note: **no `prange`, no chunking** anywhere in the
sim core.

**Records + MappedArray.** `col_map_nb` is a CSR-style index (counting sort of record indices
by column + per-column lengths) giving O(1) per-column slicing on unsorted input.
`MappedArray` provides a column-aware reduction algebra without densification. Three trade
views over one order stream: `get_entry_trades_nb`, `get_exit_trades_nb`, `get_positions_nb`
(linked by `parent_id`). `log_dt` has **38 fields** — full pre-state, request, post-state,
result. A perfect audit trail.

**`StatsBuilderMixin`.** Metrics are *data*: `{title, calc_func (dotted attr path or
callable), post_calc_func, apply_to_timedelta, tags, check_*}`, with tag filtering, template
substitution and per-instance override. `IndicatorFactory` code-generates a class from
`input_names/param_names/output_names` with a **compiled** `.run()` signature (real `exec`'d
`def` so IDEs see the params), cartesian `param_product`, `run_unique` dedup,
`cache_func`/`use_cache` shared precomputation, `run_combs`, and auto-built multi-level
parameter columns.

**Cannot do.** No derivatives model at all — no funding, mark price, maintenance tiers,
liquidation, leverage. Shorting is 200%-collateral cash (`free_cash −= 2 × short_value`). No
resting orders, no order lifetime, no post-only/reduce-only/IOC/FOK, no OCO. One order per
(row, column). No live path. **Memory blows up on param grids** because every combination is
a *column*: 5 params × 10 values × 500k bars × 8 B ≈ 400 GB for one output. Apache-2.0 **with
Commons Clause** — copy ideas, do not vendor code.

---

## 5. Backtrader

**Core.** `Cerebro.run()` → `_runonce` (vector, indicators only) or `_runnext` (true event).
`_runnext` sorts datas, takes `dt0 = min(datetimes)`, `rewind()`s any feed that returned a
later timestamp, then: timers(cheat) → `next_open()` → **broker notify** → timers →
`next()`. Lifecycle is `prenext` / `nextstart` / `next` driven by a bottom-up computed
`_minperiod`.

**Broker fill rules — the most carefully specified in the reference set** (`bbroker.py`):

- *Market*: with `coc` fill at the **creation bar's close**; else at the next bar's **open**;
  slipped only if `slip_open=True`.
- *Limit buy L*: `L >= open` → fill at open (gap improvement); `L >= low` → fill at L.
- *Stop buy S*: `open >= S` → fill at open+slip; `high >= S` → fill at S+slip.
- *StopLimit*: stop trigger, then limit; intrabar trigger uses an `open` vs `close`
  heuristic to decide same-bar reachability.
- **Slippage clamps** (`_slip_up`/`_slip_down`): a slipped price outside the bar range is
  clamped to the extreme (`slip_match`) or **cancels the fill entirely**. Strictly more
  honest than VectorBT's unbounded haircut.

But: **touching a limit = full fill at full size**, no volume, no queue, no latency, no
maker/taker distinction, and `_execute` has no proportional partial fill on insufficient cash
(the leg is zeroed and the order rejected with `Order.Margin`).

**`Position.update(size, price, dt) → (size, price, opened, closed)`** splits an order that
crosses zero into closing and opening parts, keeps a weighted-average price on increases,
leaves price unchanged on reductions, resets on reversal. The cleanest position primitive
anywhere — get this right once and every downstream PnL number is right.

**`CommInfoBase`** has `mult`, `margin`, `automargin`, `interest`, `leverage`, and
**`cashadjust`** — per-bar futures mark-to-market cash flow. It's the only funding-like
mechanism in the framework and it is date-based, not 8-hourly.

**Plugins.** Three orthogonal hook sets: `Analyzer` (`notify_order/notify_trade/
notify_cashvalue` + `get_analysis`), `Observer` (a LineIterator that writes lines, so it
plots), `Sizer` (`_getsizing(comminfo, cash, data, isbuy)`).

**Replay** (`resamplerfilter.py`) re-delivers the *forming* higher-TF bar on every lower-TF
tick, so `next()` on a daily feed sees a partial daily bar updating intrabar. Combined with
`_runnext`'s rewind/tick-fill sync, this is a correct general MTF alignment protocol and the
hardest part of Backtrader to reproduce.

**Weak.** Pure Python per-bar per-line through descriptors (~10⁴–10⁵ bars/s). Metaclass magic
(`MetaLineSeries`, `Lines._derive`, `LineAlias.__set__` doing *binding* rather than
assignment, `__getattr__` falling into params) destroys typing, IDE support and tracebacks.
`LineBuffer.array` is a Python `list`. **Unmaintained since 2023-04-19**, Python-2 shims
still in tree. No crypto derivatives. Optimization is process-forking with whole-strategy
pickling.

---

## 6. LEAN

**The handler-swap — the single most important idea in the whole reference set.**
`LeanEngineAlgorithmHandlers.FromConfiguration` resolves 11 handlers by type name from
config:

```
setup-handler        ConsoleSetupHandler        → BrokerageSetupHandler
transaction-handler  BacktestingTransactionHandler → BrokerageTransactionHandler
real-time-handler    BacktestingRealTimeHandler → LiveTradingRealTimeHandler
data-feed-handler    FileSystemDataFeed         → LiveTradingDataFeed
result-handler       BacktestingResultHandler   → LiveTradingResultHandler
```

Flip five strings and **the same user algorithm trades live**. There is no `if (live)` in
user code and only a handful in the engine.

**Algorithm Framework — the 5-stage pipeline.** Universe Selection → Alpha Model
(emits `Insight{symbol, direction, period, magnitude, confidence, weight}`) → Portfolio
Construction (emits `IPortfolioTarget{symbol, quantity}` — an **absolute** target, never a
delta) → Risk Management (may modify/veto targets) → Execution Model (works the delta).
Because targets are absolute and execution recomputes the delta from holdings *and* open
orders (`OrderSizing.GetUnorderedQuantity`), the pipeline is idempotent and crash-safe.

**Data architecture.** `Slice`, `BaseData`, `SubscriptionDataConfig`, and — critically —
`SubscriptionData.Create` sets `EmitTimeUtc` to the **end** of the interval. Lookahead is
eliminated *structurally*, not by convention. `ISynchronizer` merges N subscriptions into a
single monotone UTC frontier; fill-forward and data-normalization modes are explicit
subscription properties.

**Reality models behind `IBrokerageModel`.** `IFillModel` (Immediate, Latency, Equity, Future,
Forex…), `IFeeModel`, `ISlippageModel`, `IBuyingPowerModel` (`HasSufficientBuyingPower`,
`GetMaximumOrderQuantityForTargetBuyingPower`, `GetLeverage`, `GetReservedBuyingPower`),
`ISettlementModel`, `IMarginInterestRateModel`. Each takes a *parameter object*, never
positional args across ten implementations.

**Crypto futures.** `CryptoFutureHolding.GetQuantityValue` branches linear vs inverse
(`px·qty·mult` vs `qty·mult/px`) and selects the collateral currency.
`BinanceFutureMarginInterestRateModel` reads a `MarginInterestRate` data type from the
security cache and applies it on the funding clock — funding as *data plus a model*, not a
hardcoded constant.

**Avoid.** String-keyed reflective plugin loading (`Composer.GetExportedValueByTypeName`,
`Assembly.LoadFrom`) turns typos into mid-backtest crashes. God objects: `QCAlgorithm` is
3841 lines, `Extensions.cs` 4696, `Global.cs` holds 15 unrelated enums. `SecurityIdentifier`
bit-packs market/type/expiry/strike into 12 bytes because equity options demanded it — wrong
shape for crypto. `decimal` for *every* number. Reflection dispatch for `OnData` overloads.

---

## 7. StockSharp

**The adapter chain — the best idea for multi-exchange work.** `Connector` sits over a
*nested* `IMessageAdapter` pipeline. `AdapterWrapperPipelineBuilder` composes wrappers
conditionally: heartbeat, reconnect, offline-queue, channel, subscription-restore,
order-book-increment, candle-builder, position-derivation, storage/recorder. **A wrapper is
inserted only when the venue's capability flags say the feature is missing.** So a venue that
lacks 5-minute candles gets a `CandleBuilderAdapter`; one that publishes them natively does
not. Adding a venue means declaring capabilities, not reimplementing plumbing.

**Message-passing over method calls.** Every interaction is a `Message` with `ServerTime` and
`LocalTime`. `TimeMessage` advances the clock through data gaps. Benefits: uniform
record/replay (the tape *is* the message stream), trivial interception (rate limiting,
latency injection, recording are all wrappers), and backtest/live symmetry by construction.

**Storage: Drive × Codec × Store.** `IMarketDataDrive` (where bytes live) ×
`IMarketDataSerializer` (binary/CSV) × `IMarketDataStorage<T>` (typed facade), day-partitioned,
with `BasketMarketDataStorage` merging N sources through a `PriorityQueue` on
`ServerTime.Ticks`. Swap local↔S3 and format independently.

**Emulator.** `HistoryEmulationConnector` / `MarketEmulator` matches orders against a
maintained book with post-only rejection, FOK, partial fills — the matcher is close to a pure
function. But it will **synthesize a fake spread from tick data without telling you**, which
is exactly the silent fidelity degradation to make loud.

**`Strategy`** has an explicit state FSM, `IsFormed` (refuse to trade before indicators are
formed — copy this), and `StrategyTradingModes` (`full/reduce_only/cancel_only/disabled`) as
a runtime kill-switch.

**Avoid.** `IMessageAdapter` has ~60 members and every wrapper carries 300 lines of
pass-through. `ExecutionMessage` is one mutable mega-message with 60 fields serving 4 roles.
Sync-over-async bridges (`AsyncHelper.Run(() => StartAsync())`). Deprecated code kept in-tree
(`StrategyOld_Obsolete.cs`, `MarketEmulatorOld.cs`); hierarchical child strategies were
shipped and then abandoned — do not build them.

---

## 8. CCXT

The connectivity layer. Key operational facts:

- `ccxt.pro.<venue>` **subclasses** `ccxt.async_support.<venue>`, so one instance gives both
  REST and WS. Use it; never instantiate two, never use sync `ccxt` in an event loop.
- Perp symbols are `BASE/QUOTE:SETTLE` (`BTC/USDT:USDT`). Spot `BTC/USDT` and swap
  `BTC/USDT:USDT` are **different markets with different precisions**.
- `amount` is in **contracts**, not base, on contract markets. Binance USDT-M has
  `contractSize == 1` so the bug is invisible until you add Bybit inverse.
- `precisionMode` is `TICK_SIZE` on Binance/Bybit/Hyperliquid. `amount_to_precision`
  **truncates**, `price_to_precision` **rounds**, both return *strings*, and truncation to
  zero raises `InvalidOrder` rather than returning `'0'`. `decimal_to_precision` mutates the
  **global decimal context**.
- `exchange.features` (since 4.4) is a per-market-type capability *tree*
  (`feature_value(symbol, 'createOrder', 'triggerPriceType')`) and is far better than the flat
  `has` map for capability gating. Note `has` values can be the string `'emulated'`, which is
  truthy but means "not native".
- `ArrayCacheBySymbolById.append` **mutates dicts you already handed out**. Deep-copy anything
  retained. `watch_order_book` returns the **live** object.
- `newUpdates=True` means `watch_trades()` yields only what arrived since your last read.
- Order-book resync: on `ChecksumError` the pro client deletes the book and rejects the
  future — you must `ex.orderbooks.pop(symbol)` and re-await.
- Error hierarchy splits cleanly: `OperationFailed` (NetworkError, DDoSProtection,
  RateLimitExceeded, ExchangeNotAvailable, RequestTimeout, ChecksumError) = **retry**;
  `ExchangeError` (InsufficientFunds, InvalidOrder, BadSymbol, NotSupported) = **do not
  retry**. The dangerous case is `RequestTimeout` on `create_order` — the order may have
  landed. Never blind-retry; reconcile by `clientOrderId`.
- The `Throttler` is one FIFO leaky bucket per instance. Binance has *separate* IP-weight,
  order-count-per-10s and order-count-per-day budgets; ccxt collapses them into one scalar.
  Run your own priority-aware limiter and read `x-mbx-used-weight-1m` /
  `x-mbx-order-count-10s` from `last_response_headers`.
- **Binance hedge mode inverts the side when `reduceOnly` is set** — pass the side of the
  position you want to reduce. **Bybit contract trigger orders require `triggerDirection`**.
  **Hyperliquid market orders require a `price`** (reference for the slippage-bounded IOC
  limit), rounds amounts rather than truncating, and enforces max(5, len(int part)) significant
  digits on price.
- Pin an exact version. ccxt ships daily; unified schemas are stable but parsers and `options`
  keys change without a major bump.

---

## 9. TradingAgents

13 nodes, LangGraph. Four analysts (market / sentiment / news / fundamentals) run **serially**
in a ReAct loop with a `Msg Clear X` node between them (`create_msg_delete()` emits
`RemoveMessage` for everything and inserts an instrument-anchored placeholder — a bare
`"Continue"` caused some providers to analyze the *word*). Then Bull/Bear debate → Research
Manager (deep model) → Trader → Aggressive/Conservative/Neutral risk debate → Portfolio
Manager (deep model).

**Worth stealing:**

- `get_verified_market_snapshot` — a deterministic ground-truth blob the prompt declares
  authoritative for all exact numeric claims. Direct answer to confabulation.
- Typed vendor routing with **no silent fallback**, an error taxonomy
  (`VendorRateLimitError` / `VendorNotConfiguredError` / `NoMarketDataError`), and a literal
  sentinel: `NO_DATA_AVAILABLE: … Do not estimate or fabricate values`.
- Two-phase memory: decisions stored `pending`, resolved on the *next* run against 5-day
  forward returns, scored on **alpha vs benchmark**, reflections capped at 2–4 sentences
  because they get re-injected, written atomically via tmp+replace.
- Complete `path_map` on every conditional edge so a router fall-through can never crash the
  graph. Run-signature-keyed checkpointing so a graph-shape change invalidates resume.
- Structured output helpers where schema field descriptions *are* the output instructions,
  rendered back to markdown so humans and parsers read the same artifact.

**Weak.** Equity-only data (yfinance/AlphaVantage/FRED/StockTwits); crypto support is
"drop the fundamentals analyst and add a prompt line". No funding, OI, basis, liquidations,
book or on-chain anything. `TraderProposal.position_sizing: str` — *prose* ("5% of
portfolio"). Terminal artifact is a 5-tier string parsed by a regex that falls back to "first
rating word anywhere in the prose". Debate state is string concatenation, terminated by a
counter only, and the full history plus all four reports are re-sent to every risk debater.
No cost cap, no LLM cache, no evaluation harness — ~50 test files, all plumbing, none
measuring decision quality. There is a live bug where a trailing comma makes a
`system_message` a 1-tuple and the tuple `repr` is interpolated into the prompt.

---

## 10. FinRL

`StockTradingEnv` observation is `[cash] + close(D) + shares(D) + tech(D×|ind|)` declared as
`Box(-inf, +inf)`. Cash ~1e6, prices ~1e2, indicators ~1e0 — no normalization. Every other
env in the repo "fixes" this with hardcoded constants (`tech * 2**-7`, `cash*2**-18`,
`stocks*2**-3`), and `env_multiple_crypto._generate_action_normalizer` derives per-asset
scale from `len(str(price)) - 7` — the **number of characters in the price string**.

Reward is `Δdollars × reward_scaling` — non-stationary in account size. Fills happen at
`self.state[index+1]` = **today's close**, the same bar the observation came from, with
sells-before-buys and instant T+0 reinvestment. `actions.astype(int)` truncates.
`state[index + 2*stock_dim + 1] != True` reads the *first technical indicator column* as a
tradability boolean. `reset(seed=…)` never passes the seed on. The terminal branch returns
the *previous* step's reward. No shorting, no leverage, no funding.

Data hygiene: `clean_data` does `merged_closes.dropna(axis=1)` — **survivorship by
construction**; `preprocess_data` ends with `df.ffill().bfill()` — **backfill is lookahead**.

**Worth stealing.** `PortfolioOptimizationEnv` is the one well-built env: `Box(0,1,(N+1,))`
weights, `reward = log(V_t/V_{t-1})`, `normalize_df="by_previous_time"`, an `(F,N,T)` lookback
tensor, and a proper **transaction-remainder-factor commission model solved by fixed-point
iteration** — the correct way to charge rebalancing cost on weight vectors. Also
`GroupByScaler` (per-symbol scalers fit on train only), `env_stocktrading_np`'s **domain
randomization at reset** (`initial_stocks + randint(0,64)`, `capital × uniform(0.95,1.05)`),
and the rolling-window retraining script.

---

## 11. TradeMaster

mmcv-style `Registry` + `build_from_cfg` + `_base_` config composition across
dataset/environment/agent/trainer/loss/optimizer/net/transition. Tasks: algorithmic trading,
portfolio management, order execution, HFT, market-dynamics modeling. The HFT env is the most
realistic execution model of the three AI repos — `sell_value`/`buy_value` **walk the L5
book** with partial-fill accounting and a 5 bps cost.

**The strongest contribution, and the reason to read this repo: regime-conditional
evaluation.**

1. 4th-order Butterworth low-pass with `filtfilt` (zero phase).
2. `find_index_of_turning` → indices where neighbouring slopes flip sign; short segments
   merged left.
3. Per-segment `LinearRegression`; normalized slope = `100 × coef / value_at_start`.
4. Up to 20 merge rounds: segments shorter than `max_length_expectation` merge with whichever
   neighbour has the smaller **DTW distance**, gated by a `merging_dynamic_constraint` that
   forbids gluing a bull segment to a bear one.
5. Labels via `slope`, `quantile` (self-calibrating, the default) or `DTW` k-means.
6. Per-regime CSV slices → per-regime test environments.

Then `create_radar_score_baseline` / `calculate_radar_score`: assume scores are normal, anchor
`Do_Nothing` at the 50th percentile (score 0) and `Blind_Bid` at the 75th (score 50 = 0.675σ),
so `σ = |zero − fifty| / 0.675` and `score = Φ((x−x₀)/σ)·200 − 100 ∈ (−100, 100)`.

**The lesson: a metric is meaningless unless it is (a) conditioned on regime, (b) averaged
over seeds, and (c) normalized against named reference policies rather than reported in
absolute units.** Nobody else in the reference set does this.

**Weak.** `requirements.txt` is a graveyard (`mmcv==1.7.1` whose `Registry` moved to
`mmengine` in 2.x, `ray[rllib]==1.13.0`, unused `tensorflow==2.11.0`, `pydantic==1.10.2`,
unpinned `git+optuna`). `sys.path.append(ROOT)` in nearly every module. Environments
`pd.read_csv` in `__init__` from paths baked into configs, and the CSVs aren't in the repo.
`configs/finagent/exp/` is six near-identical variants × six tickers. The metrics themselves
are non-standard: `cr = Σr/mdd` is not Calmar, `sor = Σr/std(r<0)/√n` is not Sortino.

---

## Synthesis: the 20 decisions that define Trident

1. **One engine loop; swap handlers** for backtest/paper/live/replay/shadow. *(LEAN)*
2. **`emit_ts` = end of interval, in UTC**, on the base event class. *(LEAN)*
3. **Signals shifted by one bar AND a hard data-visibility clamp.** *(Freqtrade)*
4. **Composable venue adapter chain**, wrappers inserted only where capabilities are missing. *(StockSharp)*
5. **Capabilities as a deep-merged data dict**, not a subclass hierarchy. *(Freqtrade `_ft_has`)*
6. **Reality models** (fill/fee/slippage/margin/funding/liquidation) swappable per instrument behind `VenueRules`. *(LEAN)*
7. **Every result carries a fidelity tag** (`L2_QUEUE` / `TAPE` / `BAR_APPROX`). *(anti-StockSharp)*
8. **Touch ≠ fill; slippage clamped into the bar and able to cancel a fill; participation-capped partials.** *(Backtrader, corrected)*
9. **Intra-bar fills by candle splitting** so callbacks see intra-bar state. *(Jesse)*
10. **Funding as market data + a model on a clock; tiered maintenance margin; a real liquidation engine marked on mark price.** *(LEAN + Freqtrade, both fixed)*
11. **Order-replay P&L with decimal math; precision stored on the trade.** *(Freqtrade)*
12. **Controller/Executor split with serializable configs, `TripleBarrierConfig`, a 10-member `CloseType`, and `POSITION_HOLD` handoff.** *(Hummingbot)*
13. **Declarative order-state reconciliation; order type inferred from price.** *(Jesse)*
14. **Protections as pure functions over closed trades**, plus the portfolio constraints Freqtrade lacks. *(Freqtrade, extended)*
15. **Numba record arrays, `flex_select`, `SizeType` cascade, 38-field order log** for the research engine — with grids as an outer `prange` loop, not extra columns. *(VectorBT, fixed)*
16. **Declarative metrics and an indicator factory** with a compiled `.run()` signature. *(VectorBT)*
17. **Walk-forward with purge+embargo, PBO, Deflated Sharpe, leak detectors, 2× cost stress, capacity curve.** *(Freqtrade's analysis + literature)*
18. **Regime-conditional, seed-averaged, reference-policy-anchored evaluation.** *(TradeMaster)*
19. **LLM emits a typed signal with calibrated confidence; a deterministic sizer produces the order.** Point-in-time-guarded tools, content-addressed caching, cost ledger, full replayability. *(TradingAgents, fixed)*
20. **RL env is an adapter over the same backtest engine**, stationary observations, log-return reward, next-bar fills, cost domain randomization, purged walk-forward evaluation. *(FinRL, fixed)*
