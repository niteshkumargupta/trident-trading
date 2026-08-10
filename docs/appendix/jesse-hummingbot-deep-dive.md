
Commits reviewed: Jesse `c2d14e9` (2026-08-08, ~84k LOC Python), Hummingbot `2bfaccc` (2026-07-30, ~169k LOC Python + 60 `.pyx` / 65 `.pxd`).

---

## PART 1 — JESSE

### 1.1 Package layout & module boundaries

`/root/ref/jesse/jesse/` splits into:

- `strategies/` — `Strategy.py` (1,874 LOC ABC) + ~160 `TestXX/` regression strategies used as the executable spec of the engine. Every semantic edge case (liquidation in isolated/cross, oversized reduce-only, spot balance handling on cancel, `on_route_*` broadcast) has a named strategy directory. This *is* the test suite.
- `models/` — `Position`, `Order`, `ClosedTrade`, `Exchange`/`FuturesExchange`/`SpotExchange`, `Route`, plus DB-session models (`BacktestSession`, `OptimizationSession`, `MonteCarloSession`).
- `store/` — `StoreClass` singleton aggregating `AppState`, `CandlesState`, `OrdersState`, `PositionsState`, `ClosedTrades`, `ExchangesState`, `TickersState`, `TradesState`, `OrderbookState`, `LogsState`. Pure in-memory mutable global.
- `services/` — behaviour extracted out of the models: `order_service.py`, `position_service.py`, `closed_trade_service.py`, `candle_service.py`, `broker.py`, `metrics.py`, `report.py`, `charts.py`, `db.py`. This is a recent and good refactor — models are dumb data, services own state transitions.
- `repositories/` — persistence layer (`candle_repository`, `order_repository`, …), the only place peewee/Postgres is touched (mostly).
- `modes/` — `backtest_mode.py` (1,523 LOC), `optimize_mode/`, `monte_carlo_mode/`, `significance_test_mode/`, `import_candles_mode/` (per-exchange candle drivers).
- `indicators/` (175 indicators), `routes/`, `controllers/` (FastAPI), `research/` (public library API), `mcp/` (MCP server for LLM agents), `libs/dynamic_numpy_array/`.

Boundary quality: decent for backtest, but everything funnels through the `store` global singleton, which makes the engine non-reentrant. `jesse.research.backtest()` works around this by resetting the global store per call.

### 1.2 The Strategy base class — full lifecycle

`jesse/strategies/Strategy.py`. Two `@abstractmethod`s only: `should_long()` and `go_long()`.

**Per-candle entry point** — `_execute()` (L1308):
```
_is_executing = True
_cached_price = self.close          # freeze price for the whole cycle
before()                            # user hook
_check()                            # the engine
after()                             # user hook
if not is_live: update_chart()
_clear_cached_methods(); index += 1
```
`self.price` returns `_cached_price` while `_is_executing` — a deliberate guard so all decisions in one bar see one price. **Steal this.**

**`_check()` (L1061)** in order:
1. `_wait_until_executing_orders_are_fully_handled()` — blocks if an order-update callback is mid-flight (`_is_handling_updated_order`).
2. If entry orders exist, position closed, and `should_cancel_entry()` (default `True`) → `_execute_cancel()`: cancel all, `_reset()`, broadcast `route-canceled`, call `on_cancel()`.
3. If `position.is_open` → `_update_position()`: calls user `update_position()`, then `_detect_and_handle_entry_and_exit_modifications()`.
4. `_simulate_market_order_execution()` — drains `store.orders.to_execute` in backtest/paper.
5. If flat and no entry orders: `_reset()`, then `should_short()` then `should_long()`. Both true → `ConflictingRules`. `should_short()` true on spot → `InvalidStrategy`.
6. `_execute_long()` / `_execute_short()`.

**`_execute_long()` (L611)**: calls `go_long()`; validates `self.buy` is set and is tuple/list; `_prepare_buy()` normalizes to an `np.ndarray` of `[[qty, price], ...]` via `_get_formatted_order()` (validates price > 0, rounds to exchange precision in live); validates/prepares `self.take_profit` and `self.stop_loss` (both rejected in `go_long()` for spot); then `_execute_filters()`; then `_submit_buy_orders()`.

**Order-type inference from price** — `_submit_buy_orders()` (L653): for each `(qty, price)`, if `jh.is_price_near(price, current)` → **MARKET**; if `price > current` → **STOP** (`broker.start_profit_at`); if `price < current` → **LIMIT**. The strategy author never names an order type. Mirrored for sells. This is the single most elegant API idea in Jesse.

**Filters** — `filters()` returns a list of *bound methods, uncalled*. `_execute_filters()` (L786) invokes each; on `TypeError` it raises a message explicitly telling you not to add parentheses. First falsy return → log the filter's `__name__`, `_reset()`, abort entry. Filters run *after* `self.buy`/`stop_loss`/`take_profit` are computed, so a filter can inspect `self.average_entry_price`, `has_long_entry_orders`, computed R:R, etc.

**Mutation detection** — `_detect_and_handle_entry_and_exit_modifications()` (L912) is the heart of live position management. Each of `buy/sell/stop_loss/take_profit` has a shadow `_buy/_sell/_stop_loss/_take_profit`. Each cycle it re-formats the public var and compares via `_np_array_equal` (a hand-rolled fast path: scalar loop for ≤8 elements to dodge ufunc dispatch). On difference: cancel the affected orders (only `is_active or is_queued`), copy new → shadow, resubmit. Single-element SL/TP whose price equals the current price is forced to a MARKET order. It re-checks `position.is_close` between each submission because live positions can close mid-loop. Raises if `stop_loss == take_profit`.

**Position event dispatch** — `_on_updated_position(order)` (L541) classifies the delta using `position.previous_qty` vs `position.qty` against `_min_qty`:
`opening_position` / `closing_position` / `increased_position` / `reduced_position` → `_on_open_position` / `_on_close_position` / `_on_increased_position` / `_on_reduced_position`. Each `_on_*`:
- `_on_open_position` (L1161): sets `increased_count = 1`, broadcasts `route-open-position`, then submits the SL/TP orders queued in `go_long()`, **with a sanity override**: if a long's stop-loss is ≥ entry price, it becomes an immediate market sell (same for TP ≤ entry, and mirrored for shorts). Tags submitted orders with `submitted_via = STOP_LOSS | TAKE_PROFIT`. Then `on_open_position(order)`, then mutation detection.
- `_on_close_position` (L1219): records `last_trade_index`, grabs `store.closed_trades.trades[-1]`, broadcasts, `_execute_cancel()`, then `on_close_position(order, closed_trade)`.
- `_on_increased_position` / `_on_reduced_position`: bump counters, broadcast, call user hook, re-run mutation detection.

**Cross-route broadcast** — `_broadcast(msg)` (L495) iterates `router.routes`, skips self by `strategy.id`, and calls `on_route_open_position(self)` / `on_route_close_position` / `on_route_increased_position` / `on_route_reduced_position` / `on_route_canceled` on every *other* strategy, then forces each one to re-run `_detect_and_handle_entry_and_exit_modifications()`. That last line is what makes cross-route reactions actually place orders in the same tick.

**Full user-overridable surface**: `should_long`, `should_short`, `should_cancel_entry`, `go_long`, `go_short`, `filters`, `hyperparameters`, `dna`, `before`, `after`, `update_position`, `update_chart`, `on_open_position`, `on_close_position`, `on_increased_position`, `on_reduced_position`, `on_cancel`, `on_route_*` (5), `before_terminate`, `terminate`, `watch_list`, `candles_pipeline`, `ml_features`.

**Termination** — `_terminate()` (L1374): `before_terminate()` → mutation detection → drain simulated market orders → if position open, force-close at `position.current_price` and accrue to `store.app.total_open_pl` → else cancel entries → `terminate()`.

**Convenience properties worth copying**: `price/open/close/high/low/volume`, `candles`, `get_candles(exchange, symbol, timeframe)`, `is_long/is_short/is_open/is_close`, `average_entry_price` / `average_stop_loss` / `average_take_profit` (all notional-weighted: `Σ|qty·price| / Σ|qty|`), `entry_orders` / `exit_orders` / `active_orders`, `increased_count` / `reduced_count`, `liquidate()` (routes through TP or SL depending on sign of PnL so the exit accounting stays consistent), `shared_vars` (cross-route dict), `metrics` (live metrics memoized on `trades_count`), `portfolio_value`, `daily_balances`, `leverage`, `mark_price`, `funding_rate`, `next_funding_timestamp`, `liquidation_price`, `is_backtesting/is_livetrading/is_papertrading/is_live`.

### 1.3 Positions / orders / exchanges in backtest — futures specifics

`models/Position.py` is a plain object (not ORM). Key derived props:
- `type` → `'long' | 'short' | 'close'` compared against `_min_qty` (nonzero only for live spot).
- `total_cost = entry_price·|qty| / leverage` — i.e. **initial margin**, not notional.
- `pnl = value - |entry_price·qty|`, negated for shorts. `roi = pnl / total_cost · 100`.
- `_initial_margin_rate = 1 / leverage`.
- `bankruptcy_price = entry·(1 ∓ 1/lev)`.
- `liquidation_price`: **isolated only** — `entry·(1 - 1/lev + 0.004)` long, `entry·(1 + 1/lev - 0.004)` short (Bybit USDT-perp formula, hardcoded 0.4% maintenance margin). **Cross mode returns `np.nan` — cross is not simulated at all.**

`models/FuturesExchange.py`: `available_margin` = `wallet_balance − Σ(open position total_cost − unrealized pnl) − max(Σ|buy orders|, Σ|sell orders|)/leverage`. `on_order_submission()` raises `InsufficientMargin` if `|qty·price|/leverage > available_margin` for non-reduce-only orders. Buy/sell order books are kept as `DynamicNumpyArray` of `[qty, price]`; removal on execution/cancel is an exact-row match (`np.where(np.all(... == order_array, axis=1))`) — fragile if two identical orders exist. `find_order_index` is delegated to Rust.

Liquidation in backtest — `modes/backtest_mode.py::_check_for_liquidations()` (L986): skips unless `mode == 'isolated'`; if the 1m candle's `[low, high]` contains `liquidation_price`, it fabricates a reduce-only MARKET order **priced at `bankruptcy_price`** and executes it, incrementing `store.app.total_liquidations`. No funding-rate accrual anywhere in backtest (`Position.funding_rate` returns 0 when not live). No maintenance-margin ladder, no ADL, no partial liquidation.

Fill simulation — `_simulate_price_change_effect()` (L926): collects orders whose price lies inside the current 1m candle; if >1, sorts them by likely touch order (`_sort_execution_orders`); then repeatedly `split_candle(candle, price)` into (earlier, later) halves, writes the earlier half into the candle store so indicators/`position.current_price` see the intra-bar state at fill time, executes the order, and re-scans. After the loop it restores the real candle. **This is a genuinely good intra-bar fill model** — most frameworks just fill at candle close.

`_get_fixed_jumped_candle()` (L902) forces `candle.open = prev.close` and stretches high/low accordingly, so gaps can't be jumped over by stop orders.

`exchanges/exchange.py` defines the driver ABC (`market_order`, `limit_order`, `stop_order`, `cancel_all_orders`, `cancel_order`, `_fetch_precisions`); `exchanges/sandbox/Sandbox.py` is the only open-source implementation.

### 1.4 Candle store / warmup / lookahead avoidance

`store/state_candles.py::CandlesState` holds `storage[f'{exchange}-{symbol}-{timeframe}'] → DynamicNumpyArray((bucket, 6))`, columns `[timestamp, open, close, high, low, volume]` (note: **close before high/low**, non-standard OHLCV order).

`libs/dynamic_numpy_array/` is a geometric-growth ring: `append()` doubles capacity; optional `drop_at` trims the head to bound memory in live.

Lookahead avoidance is structural:
- The simulator drives forward one **1m** candle at a time. Higher timeframes only materialize when `(i+1) % timeframe_minutes == 0`, via `generate_candle_from_one_minutes(tf, candles[i+1-count : i+1])`. A route on `4h` only has `strategy._execute()` called on the 4h boundary.
- `candle_service.get_candles()` (L631) returns the *completed* series; in non-live mode it optionally appends a **forming** candle computed from the partial 1m block, added with `with_execution=False, with_generation=False` so it can't trigger fills.
- `forming_estimation()` computes `dif = len(1m_storage) % tf_minutes` to know how much of the current bar is formed.
- `helpers.slice_candles(candles, sequential)` caps non-sequential indicator calls to the last `warmup_candles_num` (default 240) rows — so an indicator's last value is deterministic regardless of how much history has accumulated. **This is the mechanism that makes backtest values match live values exactly.** Copy it.

Warmup — `load_candles()` (L449) fetches `warmup_num × max_timeframe_minutes` extra minutes *before* the start date via `candle_service.get_candles_from_db(..., warmup_num, is_for_jesse=True)` returning `(warmup_arr, trading_arr)`. `_handle_warmup_candles()` calls `inject_warmup_candles_to_store()` which populates 1m and all higher-TF buffers *without* running strategies. Missing warmup data raises a structured `CandlesNotFound` payload with the exact date to import. `research.backtest()` accepts `warmup_candles=` as a first-class dict.

Two simulators: `_step_simulator` (per-minute, exact) and `_skip_simulator` (`fast_mode=True`), which advances by `np.gcd.reduce(all route timeframes)` minutes per step and bulk-appends. Both share a "prefill" optimization: when a pair has no candle pipeline, monotonic timestamps, float64, writeable — gap-fix the entire array in Rust once, memcpy into the storage buffer, and per-minute "append" degenerates to `storage.index += 1`. Correctness guards are enumerated inline. Nice pattern, gnarly code.

### 1.5 Indicators library design

175 indicators in `jesse/indicators/`, all re-exported flat from `__init__.py` (`import jesse.indicators as ta; ta.rsi(...)`).

Uniform signature: `f(candles: np.ndarray, *params, source_type: str = "close", sequential: bool = False) -> float | np.ndarray`. Contract:
- `sequential=False` → scalar (last value), the default.
- `sequential=True` → full `np.ndarray` aligned to input, NaN-padded at the head.
- Multi-output indicators return a `namedtuple` (e.g. `SuperTrend = namedtuple("SuperTrend", ["trend", "changed"])`, `bollinger_bands` → upper/middle/lower). With `sequential=True` each field is an array; with `False` each field is a scalar — same type, different element type.
- Every indicator begins `candles = slice_candles(candles, sequential)` then `source = get_candle_source(candles, source_type)` (`close/open/high/low/hl2/hlc3/ohlc4`).
- `@overload` stubs with `Literal[False]`/`Literal[True]` give correct static types for the scalar/array split. Genuinely good ergonomics.
- Also accepts a bare 1-D array instead of a candle matrix (`if len(candles.shape) == 1: source = candles`) — lets indicators compose.

Performance: implementations are in the **Rust** extension `jesse_rust==1.2.0` (not Cython, not numba). Two kernels per indicator: `rsi(p, period)` (full series) and `rsi_last(p, period)` (scalar), with comments asserting bit-exactness between `f_last(x)` and `f(x)[-1]`. The `_last` variants avoid allocating the full series on every bar — the single biggest backtest win.

### 1.6 Routes system

`jesse/routes/__init__.py` — 159 LOC, a singleton `router: RouterClass`.

```python
routes = [
    {'exchange': 'Binance Perpetual Futures', 'symbol': 'BTC-USDT',
     'timeframe': '4h', 'strategy': 'MyStrategy'},
]
data_routes = [
    {'exchange': 'Binance Perpetual Futures', 'symbol': 'ETH-USDT', 'timeframe': '1h'},
]
router.initiate(routes, data_routes)
```

Two route classes:
- **Trading routes** (`router.routes`): each gets its own `Strategy` instance, `Position`, and `Broker`. Validation: each `(exchange, symbol)` pair may appear **exactly once**; all routes must share the same **quote asset** (otherwise portfolio metrics are meaningless). A strategy can be passed as a class object, not just a name string.
- **Data routes** (`router.data_routes`): extra `(exchange, symbol, timeframe)` streams loaded and stepped but never traded — reachable from any strategy via `self.get_candles(exchange, symbol, timeframe)`. This cleanly solves multi-timeframe and cross-asset signals (e.g. trade BTC on 4h using ETH 1h and BTC 15m) without pretending they're strategies.

`initiate()` derives and writes into global config: `considering_candles` (set of `(exchange, symbol)` to load), `considering_exchanges`, `considering_symbols`, `considering_timeframes` (**always includes `'1m'`**), and separately `trading_*` variants. The simulator then loads exactly the union and steps everything on the 1m clock. Strategies get `self.routes`, `self.data_routes`, `self.current_route_index`, and `self.all_positions`.

This declarative split — *what data to load* vs *what to trade* — is the single best structural idea in Jesse. Steal it verbatim (with the duplicate/quote restrictions relaxed).

### 1.7 Optimization mode + metrics

**Optimization is no longer genetic.** `modes/optimize_mode/Optimize.py` (614 LOC) uses **Optuna** (SQLite-backed study at `./storage/temp/optuna/optuna_study.db`) for parameter suggestion, and **Ray** for parallel evaluation (`@ray.remote def ray_evaluate_trial`, `ray.put()` for shared candle arrays, `ray.wait(..., num_returns=1)` polling). Trials are created via `optuna.create_trial()` with explicit `IntDistribution`/`FloatDistribution`/`CategoricalDistribution` reconstructed from the strategy's `hyperparameters()` list — `[{'name','type','min','max','default'}]` or `{'name','type':str,'options':[...]}`. Legacy "DNA" strings survive as a display artifact only (`metrics.hyperparameters()`).

Fitness (`optimize_mode/fitness.py`): train/test split is built into the loop. Runs `_isolated_backtest` on the **training** window; requires `total > 5` trades or score = 0.0001; picks the objective ratio from `env.optimization.objective_function` ∈ {sharpe, calmar, sortino, omega, serenity, smart sharpe, smart sortino}; normalizes it into [0,1] with per-metric bounds (`sharpe: [-0.5, 5]`, `calmar: [-0.5, 30]`, `sortino/serenity/smart sortino: [-0.5, 15]`); rejects negative ratios outright; then multiplies by `total_effect_rate = min(log10(trades)/log10(optimal_total), 1)` — an explicit **trade-count penalty** so 3-trade flukes can't win. Only then does it run the **testing** window, reporting `train / test` side by side per candidate. Steal the whole fitness shape.

**Every metric in `jesse/services/metrics.py::trades()`** (44 keys):
`total`, `total_winning_trades`, `total_losing_trades`, `starting_balance`, `finishing_balance`, `win_rate`, `win_rate_longs`, `win_rate_shorts`, `ratio_avg_win_loss`, `longs_count`, `longs_percentage`, `shorts_count`, `shorts_percentage`, `fee`, `net_profit`, `net_profit_percentage`, `average_win`, `average_loss`, `expectancy`, `expectancy_percentage`, `expected_net_profit_every_100_trades`, `average_holding_period`, `average_winning_holding_period`, `average_losing_holding_period`, `gross_profit`, `gross_loss`, `max_drawdown`, `max_underwater_period`, `annual_return`, `sharpe_ratio`, `calmar_ratio`, `sortino_ratio`, `omega_ratio`, `serenity_index`, `total_open_trades`, `open_pl`, `winning_streak`, `losing_streak`, `largest_losing_trade`, `largest_winning_trade`, `current_streak`, `avg_trades_per_day`, `avg_trades_per_week`, `avg_trades_per_month`.

Supporting functions: `sharpe_ratio(returns, rf, periods=365, annualize, smart)`, `sortino_ratio`, `calmar_ratio`, `omega_ratio`, `serenity_index`, `ulcer_index`, `to_drawdown_series`, `conditional_value_at_risk(confidence=0.95)`, `autocorr_penalty` (the "smart" variants divide by `sqrt(1 + 2Σ((n-k)/n)·ρ^k)`), `cagr`, `max_drawdown`, `calculate_max_underwater_period`. **All annualization uses 365, not 252** — correct for crypto. Streaks are computed vectorized with `cumsum`/`maximum.accumulate` rather than a Python loop. Every value passes through `safe_convert()` returning `np.nan` on failure.

Also present: `research/monte_carlo/` (bootstrap over trades and over candles), `research/rule_significance_testing/` (drives `Strategy._execute_for_signal_test()` which runs `before/should_long/should_short/after` and returns `(+1/-1/0, close)` **without submitting any orders** — pure signal evaluation decoupled from position management). That separation is worth copying.

### 1.8 Jesse — what's weak

1. **Live trading is a closed-source paid plugin.** `jesse_live` is imported in `cli.py`, `controllers/live_controller.py`, `services/installer.py`, `helpers.py:1291`. The OSS repo can only backtest/paper-trade against `Sandbox`. There is no reference implementation of a real exchange connector, no WS order-update handling, no reconnect/resync logic.
2. **Hard Postgres dependency, at import time.** `models/Order.py` executes `database.open_connection()` at module scope and `Order.create_table()` at the bottom. `peewee` + `psycopg2-binary` are mandatory. `Order` being a peewee `Model` means the hot-loop object carries ORM machinery.
3. **Global mutable singletons** (`store`, `router`, `config`). Not reentrant, not thread-safe, no way to run two backtests in one process without `store.reset()`. Optimization sidesteps this by shipping whole processes via Ray.
4. **Non-Python-native perf layer.** `jesse_rust==1.2.0` is a pinned binary wheel from a separate repo — indicators cannot be read or patched from the Python side. `numpy~=1.26.4` and `pandas~=2.2.3` are pinned narrowly.
5. **Futures modeling is thin.** Cross margin is unmodeled (`liquidation_price → nan`); maintenance margin is a hardcoded 0.4%; no funding payments in backtest; no ADL; leverage is a single account-wide `futures_leverage` int, not per-symbol.
6. **One strategy per (exchange, symbol)**, all routes must share a quote asset. No portfolio-level allocator, no ability to run two strategies on the same market.
7. **Candle column order `[ts, open, close, high, low, volume]`** is unlike every other library and every exchange API — a permanent source of bugs.
8. **`sleep()` inside the strategy hot path** (`_wait_until_executing_orders_are_fully_handled` sleeps 3s; `_check` sleeps 0.2s in loops). Synchronous blocking design; the framework is not async.
9. **Order-array identity matching** in `FuturesExchange.on_order_execution` matches by `[qty, price]` value, not order id.
10. Chart/plot state, ML feature recording, and CSV export are all baked into the `Strategy` base class — ~350 LOC of `Strategy.py` is charting.

---

## PART 2 — HUMMINGBOT

### 2.1 Package layout & connector architecture

`hummingbot/`: `connector/` (exchange, derivative, gateway, other), `core/` (clock, events, data types, throttler, web_assistant, rate_oracle), `strategy/` (V1, Cython), `strategy_v2/` (V2, pure Python), `data_feed/` (candles_feed, market_data_provider), `client/` (CLI/UI/config), `model/` (SQLAlchemy persistence), `remote_iface/` (MQTT).

Connector class hierarchy:
```
PubSub (.pyx)
 └── TimeIterator (.pyx)          core/time_iterator.pyx
      └── NetworkIterator (.pyx)  core/network_iterator.pyx
           └── ConnectorBase (.pyx)   connector/connector_base.pyx
                └── ExchangeBase (.pyx)  connector/exchange_base.pyx
                     ├── ExchangePyBase (.py)         connector/exchange_py_base.py (1,137 LOC)
                     │    └── PerpetualDerivativePyBase (.py)  (526 LOC)
                     └── PaperTradeExchange (.pyx)
```

The **ExchangeBase/ExchangePyBase split** is the migration seam: `ExchangeBase` (Cython) holds the legacy `c_buy/c_sell/c_cancel/c_get_price/c_quantize_*` cdef API that V1 Cython strategies call directly; `ExchangePyBase` is the modern pure-Python template. Every new connector subclasses `ExchangePyBase`. `dummy.pyx` files exist in ~19 connector dirs purely to force Cython to build those packages — pure build-system debt.

A connector is a fixed 6-file package (e.g. `connector/derivative/binance_perpetual/`): `*_derivative.py` (the `ExchangePyBase` subclass), `*_auth.py` (`AuthBase` subclass), `*_constants.py` (URLs + `RateLimit` table), `*_web_utils.py` (`WebAssistantsFactory` builder, time sync), `*_api_order_book_data_source.py`, `*_user_stream_data_source.py`. Roughly 27 spot + 19 perp connectors.

`ExchangePyBase` is a **template method** class: ~25 `@abstractmethod`s (`_place_order`, `_place_cancel`, `_format_trading_rules`, `_update_balances`, `_all_trade_updates_for_order`, `_request_order_status`, `_user_stream_event_listener`, `_create_web_assistants_factory`, `_create_order_book_data_source`, `_create_user_stream_data_source`, `authenticator`, `rate_limits_rules`, `domain`, `client_order_id_prefix/max_length`, …) plus ~20 concrete `@property`s the connector must define. Everything else — polling loops, retry, tracking, event emission — is inherited. `start_network()` spawns `_status_polling_loop`, `_trading_rules_polling_loop` (30 min), `_trading_fees_polling_loop` (12 h), `_user_stream_tracker_task`, `_user_stream_event_listener_task`, `_lost_orders_update_polling_loop`. `_get_poll_interval()` returns `SHORT_POLL_INTERVAL=5.0` when the user stream is stale and `LONG_POLL_INTERVAL=120.0` when WS is healthy — an elegant automatic degradation.

`_create_order()` (L400) does all validation before touching the network: quantize price and amount, `start_tracking_order` **first** (so a fill arriving before the HTTP response is not orphaned), reject unsupported `order_type`, reject `amount < trading_rule.min_order_size`, reject `notional < trading_rule.min_notional_size`, then `_place_order_and_process_update()` which calls `_place_order()` and immediately pushes an `OrderUpdate(new_state=OPEN)` into the tracker. Failure → `_on_order_failure()`.

**`ClientOrderTracker`** (`connector/client_order_tracker.py`, 444 LOC) is the single most reusable piece in the repo. It owns four dicts: `_in_flight_orders`, `_cached_orders` (TTL `CACHED_ORDER_TTL = 30 min`), `_lost_orders`, plus derived views `all_fillable_orders`, `all_updatable_orders`, `all_fillable_orders_by_exchange_order_id`. `process_order_update(OrderUpdate)` and `process_trade_update(TradeUpdate)` are the only mutation entry points; both are idempotent (`TradeUpdate.trade_id` dedupe). `process_order_not_found(client_order_id)` increments a per-order not-found counter and promotes the order to **lost** after `lost_order_count_limit = 3` — lost orders keep being polled and can still emit fills, which is exactly the right behavior for exchanges with eventually-consistent order APIs. State transitions fire `BuyOrderCreatedEvent`, `OrderFilledEvent`, `BuyOrderCompletedEvent`, `OrderCancelledEvent`, `MarketOrderFailureEvent`.

`InFlightOrder` (`core/data_type/in_flight_order.py`): `OrderState` enum = `PENDING_CREATE, OPEN, PENDING_CANCEL, CANCELED, PARTIALLY_FILLED, FILLED, FAILED, PENDING_APPROVAL, APPROVED, CREATED, COMPLETED`. Holds `order_fills: Dict[trade_id, TradeUpdate]`, `executed_amount_base/quote`, `average_executed_price`, `cumulative_fee_paid(token)`, and an `asyncio.Event` for `get_exchange_order_id()` with a 10 s timeout — so cancel-before-ack is handled by waiting for the id rather than racing.

`TradingRule` (`connector/trading_rule.pyx`): `min_order_size`, `max_order_size`, `min_price_increment`, `min_base_amount_increment`, `min_quote_amount_increment`, `min_notional_size`, `min_order_value`, `max_price_significant_digits`, `supports_limit_orders`, `supports_market_orders`, `buy_order_collateral_token`, `sell_order_collateral_token`. Copy this struct wholesale.

### 2.2 Budget checker + order candidate flow

`core/data_type/order_candidate.py` + `connector/budget_checker.py`. An `OrderCandidate(trading_pair, is_maker, order_type, order_side, amount, price)` is a *proposal*. `BudgetChecker.adjust_candidates(candidates, all_or_none=True)`:

1. `populate_collateral_entries(exchange)` → fills `order_collateral: TokenAmount`, `percent_fee_collateral`, `fixed_fee_collaterals: List[TokenAmount]`, `potential_returns`, `percent_fee_value`. Fees come from `build_trade_fee`/`build_perpetual_trade_fee`.
2. `_get_available_balances()` = `exchange.get_available_balance(token) - self._locked_collateral[token]`.
3. `candidate.adjust_from_balances()` scales the candidate down and sets `resized = True`.
4. If resized: `all_or_none=True` → `set_to_zero()`; else re-quantize via `exchange.quantize_order_amount` and repopulate collateral.
5. `_lock_available_collateral(candidate)` reserves the tokens so the *next* candidate in the same batch sees reduced balance. `reset_locked_collateral()` frees them.

`PerpetualBudgetChecker` overrides only `_lock_available_collateral` to skip reservation when `PerpetualOrderCandidate.position_close` is set, and resolves collateral tokens through `get_buy_collateral_token`/`get_sell_collateral_token` (so inverse contracts work). This multi-token, fee-aware, incrementally-locking sizer is far better than any "do I have enough quote?" check and is directly portable.

`RateOracle` (`core/rate_oracle/rate_oracle.py`) is a `NetworkBase` singleton with a pluggable `RateSourceBase` (`sources/`: binance, coingecko, coincap, kucoin, gate_io, …) and a configurable `quote_token`. `register_connector()` lets live connector mid-prices take priority over the external source (`_get_rate_from_connectors`). API: `get_pair_rate(pair)` (sync, cached), `rate_async(pair)`, `get_value(amount, base_token)`, `stored_or_live_rate(pair)`, `set_price(pair, price)` (used to inject fixed rates in backtest). It also handles triangulation through the quote token. Necessary for any multi-quote portfolio; Jesse simply forbids that case.

### 2.3 Strategy V2: Controllers, Executors, Orchestrator

The abstraction: **Controller decides *what* position to have; Executor owns *how* to get and unwind it.** They communicate only through immutable pydantic messages.

**`RunnableBase`** (`strategy_v2/runnable_base.py`, 95 LOC) — the shared async lifecycle. `_status: RunnableStatus ∈ {NOT_STARTED, RUNNING, SHUTTING_DOWN, TERMINATED}`, `terminated: asyncio.Event`, `update_interval`. `start()` → `safe_ensure_future(control_loop())`; `control_loop()` = `await on_start()` then `while not terminated: await control_task(); await asyncio.sleep(update_interval)` then `on_stop()`. Both Executors and Controllers extend it.

**`ExecutorBase`** (`executors/executor_base.py`, 490 LOC) adds: a `config: ExecutorConfigBase`, a filtered `connectors` dict, event forwarders wired to seven `MarketEvent`s (`OrderCancelled`, `BuyOrderCreated`, `SellOrderCreated`, `OrderFilled`, `BuyOrderCompleted`, `SellOrderCompleted`, `OrderFailure`) via `SourceInfoEventForwarder`, registered on `start()` and unregistered on `stop()`. Overridable: `control_task`, `on_start`, `on_stop`, `validate_sufficient_balance`, `early_stop(keep_position)`, `get_net_pnl_quote/pct`, `get_cum_fees_quote`, `get_custom_info`, `process_order_*_event` (5). Helpers: `place_order`, `get_price`, `get_trading_rules`, `get_balance`, `adjust_order_candidates` (→ budget checker). `evaluate_max_retries()` runs after every `control_task` and closes the executor as `FAILED` past `max_retries=10`. `force_stop_with_position_hold()` is the shutdown-deadline escape hatch: cancel what you can synchronously, snapshot filled orders into `_held_position_orders`, set `close_type = POSITION_HOLD`, stop. **The `POSITION_HOLD` concept — an executor dying but handing its residual exposure to a durable position store for the next process to adopt — is the single best operational idea in the repo.**

`ExecutorConfigBase` (pydantic): `id` (base58 of `sha256(timestamp-nonce)`, auto-generated by a `model_validator`), `type` (a `Literal` discriminant), `timestamp`, `controller_id`. Every executor config subclasses it. Configs are serializable → executors are restartable and storable in SQL.

**`PositionExecutor`** (831 LOC) — the canonical one. Config: `trading_pair, connector_name, side, entry_price, amount, leverage, activation_bounds, level_id, triple_barrier_config`. `TripleBarrierConfig` = `{stop_loss, take_profit, time_limit, trailing_stop: {activation_price, trailing_delta}, open_order_type, take_profit_order_type, stop_loss_order_type, time_limit_order_type}` — plus `new_instance_with_adjusted_volatility(factor)` to scale barriers by realized vol. Lifecycle:

- `on_start()` → `validate_sufficient_balance()` (builds a `PerpetualOrderCandidate` when `is_perpetual`), then bail with `CloseType.EXPIRED` if already past `end_time`.
- `control_task()`: if `RUNNING` → `control_open_order()` + `control_barriers()`; if `SHUTTING_DOWN` → `await control_shutdown_process()`.
- `control_open_order()`: place the open order only if `_is_within_activation_bounds()` — a capital-efficiency gate that keeps a limit order off the book until mid-price is close enough, and cancels it when mid drifts away. Different geometry for limit vs market types.
- `control_barriers()` gated on `open_filled_amount >= min_order_size and open_filled_amount_quote >= min_notional_size`, then in order: `control_stop_loss()` (`net_pnl_pct <= -stop_loss`), `control_trailing_stop()` (arms `_trailing_stop_trigger_pct` once `net_pnl_pct > activation_price`, ratchets up, fires on retrace by `trailing_delta`), `control_take_profit()` (limit-type → maintain a resting TP limit order, re-evaluated against activation bounds; market-type → fire on `net_pnl_pct >= take_profit`), then always `control_time_limit()`. Each step re-checks `status != RUNNING` before continuing.
- `place_close_order_and_cancel_open_orders(close_type, price)`: cancel opens, market-close `amount_to_close`, set `close_type`, `_status = SHUTTING_DOWN`.
- `control_shutdown_process()`: wait for `all_orders_completed()`; if `POSITION_HOLD` → snapshot fills and stop; if `open_and_close_volume_match()` → stop; else retry `control_close_order()` (re-fetching the in-flight order and forcing a connector-side status update through `_update_orders_with_error_handler`) and increment retries; sleeps 5 s.

`CloseType` = `TIME_LIMIT, STOP_LOSS, TAKE_PROFIT, EXPIRED, EARLY_STOP, TRAILING_STOP, INSUFFICIENT_BALANCE, FAILED, COMPLETED, POSITION_HOLD`. Every terminal state is named — you can attribute PnL by exit reason for free.

`TrackedOrder` wraps `(order_id, InFlightOrder)` and null-safely exposes `price, average_executed_price, executed_amount_base/quote, cum_fees_base/quote, is_done/is_open/is_filled`. Executors hold `TrackedOrder`s, never raw ids.

Other executors, same shape:
- **`DCAExecutor`** (562 LOC): `amounts_quote: List[Decimal]`, `prices: List[Decimal]`, `mode: DCAMode ∈ {MAKER, TAKER}`. Barriers are computed against `current_position_average_price` vs `target_position_average_price`, i.e. stop-loss is on the *blended* entry. `max_loss_quote` is precomputed from the full ladder.
- **`GridExecutor`** (962 LOC): `start_price, end_price, limit_price, total_amount_quote, min_spread_between_orders, min_order_amount_quote, max_open_orders=5, max_orders_per_batch, order_frequency, activation_bounds, safe_extra_spread, keep_position`. `_generate_grid_levels()` builds `GridLevel(id, price, amount_quote, take_profit, …)` with a `GridLevelStates` FSM (`NOT_ACTIVE → OPEN_ORDER_PLACED → OPEN_ORDER_FILLED → CLOSE_ORDER_PLACED → COMPLETE`) and `reset_open_order()/reset_close_order()/reset_level()`. Only levels within `activation_bounds` of mid get real orders, sorted by proximity — a bounded working set over an unbounded grid. Plus a whole-grid triple barrier (`take_profit_condition`, `stop_loss_condition`, `limit_price_condition`, `trailing_stop_condition`).
- **`TWAPExecutor`** (315 LOC): `total_amount_quote, total_duration, order_interval, mode ∈ {MAKER, TAKER}, limit_order_buffer, order_resubmission_time`. Derived: `number_of_orders = duration // interval + 1`. Keeps `_order_plan: Dict[timestamp, TrackedOrder]`; `create_order(ts)` re-derives the slice size from *remaining* quote and *remaining* slots, so under-fills are absorbed by later slices. MAKER mode resubmits stale limits after `order_resubmission_time`.
- **`ArbitrageExecutor`** (357 LOC): `buying_market/selling_market: ConnectorPair`, `order_amount`, `min_profitability`, `gas_conversion_price`. `control_task` recomputes `trade_pnl_pct` from `get_resulting_price_for_amount` (VWAP-for-size, not top-of-book) minus `update_tx_cost()`, and fires both legs when profitable. `_are_tokens_interchangeable` handles USDT/USDC-style equivalence.
- **`OrderExecutor`** (450 LOC): `execution_strategy ∈ {LIMIT, LIMIT_MAKER, MARKET, LIMIT_CHASER}` with `LimitChaserConfig{distance, refresh_threshold}` — a reusable "get filled without crossing" primitive.
- **`XEMMExecutor`**, **`LPExecutor`** (1,226 LOC, AMM).

**`ExecutorOrchestrator`** (833 LOC): owns `_executor_mapping: {type_string → class}`, `active_executors: Dict[controller_id, List]`, `positions_held: Dict[controller_id, List[PositionHold]]`, `cached_performance: Dict[controller_id, PerformanceReport]`. `execute_action(action)` dispatches on `CreateExecutorAction` / `StopExecutorAction` / `StoreExecutorAction`. `create_executor` instantiates from the config's `type` discriminant and calls `.start()`. `stop_executor` calls `executor.early_stop(keep_position)`. `_update_positions_from_done_executors()` folds `POSITION_HOLD` executors into `PositionHold` objects, whose `_process_order(is_buy, amount_base, amount_quote)` does proper incremental average-entry / realized-PnL accounting including position flips. Reports: `get_executors_report()`, `get_positions_report()`, `get_all_reports()`, `generate_performance_report(controller_id)`. `stop()` runs a bounded shutdown (`max_executors_close_attempts=3`), then `force_stop_with_position_hold()` on stragglers, then `store_all_positions()` via `MarketsRecorder`.

**`ControllerBase`** (869 LOC): also a `RunnableBase`. `control_task()` = `if market_data_provider.ready and executors_update_event.is_set(): await update_processed_data(); actions = determine_executor_actions(); await send_actions(actions)` — actions go onto an `asyncio.Queue`, and `executors_update_event.clear()` blocks further decisions until the orchestrator reports back. That's the backpressure mechanism preventing duplicate executors. `filter_executors(executors, ExecutorFilter, filter_func)` with an 18-field `ExecutorFilter` dataclass (ids, connectors, pairs, types, statuses, sides, is_active, is_trading, close_types, pnl bounds, timestamp bounds). `update_config(new_config)` applies only fields marked `is_updatable` in `json_schema_extra`, and applies them **all at once** via `model_copy(update=...)` so cross-field validators don't see intermediate states — a nice detail.

Round trip in `StrategyV2Base` (`strategy/strategy_v2_base.py`, 821 LOC): `tick()` → `on_tick()` → `update_executors_info()` (pushes reports into every controller and sets `executors_update_event`) → `determine_executor_actions()` → `executor_orchestrator.execute_action()`. Separately, `listen_to_executor_actions()` drains `actions_queue` fed by the controllers' own async loops. So there are two paths into the orchestrator: synchronous (clock tick) and asynchronous (controller queue).

### 2.4 Market making: spreads, skew, refresh, hanging orders

**V1 — `strategy/pure_market_making/pure_market_making.pyx`** (1,330 LOC). `c_tick()` is an explicit numbered pipeline:

```
1. c_create_base_proposal()        # bid_spread/ask_spread + order_level_spread × level
2. c_apply_order_levels_modifiers()  # ping-pong, order-level count limits
3. c_apply_order_price_modifiers()   # price band, moving price band, order optimization, tx costs
4. c_apply_order_size_modifiers()    # inventory skew
5. c_apply_budget_constraint()       # per-order balance drawdown incl. fee
6. c_filter_out_takers()             # drop bids >= top ask, asks <= top bid
   hanging_orders_tracker.process_tick()
   c_cancel_active_orders_on_max_age_limit()
   c_cancel_active_orders(proposal)  # refresh-tolerance check
   c_cancel_orders_below_min_spread()
   if c_to_create_orders(proposal): c_execute_orders_proposal(proposal)
```

- Base proposal: `bid_price[i] = ref × (1 − bid_spread − i·order_level_spread)`, `size[i] = order_amount + i·order_level_amount`, each quantized. `ref` is the mid, or an `AssetPriceDelegate` (external index), or clamped by `InventoryCostPriceDelegate` (never sell below your inventory cost basis).
- **Inventory skew** (`inventory_skew_calculator.pyx`): given `(base_amt, quote_amt, price, target_base_pct, base_asset_range)`, compute `total_portfolio_value`, `target_base_asset_value`, and a symmetric window `±min(range·price, 0.5·portfolio)`. Then `np.interp` the current base value into `[0, 0.5]` or `[0.5, 1]` and map to `bid_adjustment ∈ [2, 0]`, with `ask_adjustment = 2 − bid_adjustment`. Bid/ask *sizes* are multiplied by these ratios, so at target you quote symmetric, at max long you quote 0 bid / 2× ask. Clean, closed-form, no PID.
- **Refresh with tolerance**: `c_cancel_active_orders()` returns early if `_cancel_timestamp > now`; if `order_refresh_tolerance_pct >= 0` and all active bid and ask prices are within tolerance of the new proposal (`c_is_within_tolerance`), cancellation is *deferred* — orders keep their queue priority instead of being churned. Separately `c_cancel_active_orders_on_max_age_limit()` force-cancels anything older than `max_order_age`, and `c_cancel_orders_below_min_spread()` pulls orders that drifted inside `minimum_spread`. `c_to_create_orders()` additionally requires `in_flight_cancels == 0` when `_should_wait_order_cancel_confirmation`.
- **Order optimization** (`c_apply_order_optimization`): rather than quoting a fixed spread, walk the book to `get_price_for_volume(bid_order_optimization_depth + own_size)` and quote one tick inside that level — joining the real queue instead of the top-of-book ghost. Excludes your own size from the depth calculation.
- **Hanging orders** (`strategy/hanging_orders_tracker.py`, 379 LOC): when one side of a bid/ask pair fills, the unfilled sibling is *not* cancelled on the next refresh — it becomes a "hanging" order that stays to unwind the resulting inventory. `CreatedPairOfOrders.get_unfilled_order()` identifies it; `add_current_pairs_of_proposal_orders_executed_by_strategy()` registers pairs; `_add_hanging_orders_based_on_partially_executed_pairs()` promotes; `renew_hanging_orders_past_max_order_age()` re-places aged hangs; `remove_orders_far_from_price()` culls beyond `hanging_orders_cancel_pct`. Budget and cancel logic explicitly exclude hanging orders (`active_non_hanging_orders`). This is real market-making tradecraft that most frameworks lack entirely.
- `c_apply_add_transaction_costs()` widens each quote by the fee percentage so displayed spread is net.

**V2 — `MarketMakingControllerBase`** (414 LOC) reframes the same thing as executor levels. Config: `buy_spreads: List[float]`, `sell_spreads`, `buy_amounts_pct`, `sell_amounts_pct` (auto-normalized so `Σ` = `total_amount_quote`), `executor_refresh_time=300`, `cooldown_time=15`, `leverage`, `position_mode`, plus the triple barrier. Each level is an id `"buy_0"`, `"sell_1"`. `get_levels_to_execute()` = all level ids minus those with an active executor or a `STOP_LOSS` executor still inside `cooldown_time`. `get_price_and_amount(level_id)` = `ref × (1 ± spread[level] × spread_multiplier)`. `update_processed_data()` (overridable) publishes `{"reference_price", "spread_multiplier"}` — that's the whole hook for volatility-scaled spreads or a skewed reference. `executors_to_refresh()` stops executors that are `is_active and not is_trading` past `executor_refresh_time`. `check_position_rebalance()` emits an `OrderExecutor` MARKET order when spot base inventory drifts more than `position_rebalance_threshold_pct` from what the sell ladder requires. `DirectionalTradingControllerBase` (224 LOC) is the mirror: `update_processed_data()` publishes `{"signal": -1|0|1, "features": DataFrame}`, and `can_create_executor()` gates on `max_executors_per_side` + `cooldown_time`.

### 2.5 Clock / TimeIterator; backtest vs live time

`core/clock.pyx` + `core/time_iterator.pyx`. `TimeIterator` (extends `PubSub`) holds `_current_timestamp` and `_clock`, with cdef `c_start/c_stop/c_tick`. Everything time-aware — connectors, strategies, `NetworkIterator` — is a `TimeIterator`.

`Clock(clock_mode: ClockMode, tick_size=1.0, start_time, end_time)` holds `_child_iterators` and is a context manager (`with clock: await clock.run()`), non-reentrant. Two drive modes:

- `ClockMode.REALTIME` → `async def run_til(timestamp)`: `next_tick_time = ((now // tick_size) + 1) × tick_size; await asyncio.sleep(next_tick_time - now)`, then `c_tick(next_tick_time)` on each child, each wrapped in its own try/except so one bad iterator can't kill the loop. Ticks are aligned to wall-clock boundaries, not to `now + 1`.
- `ClockMode.BACKTEST` → `def backtest_til(timestamp)`: synchronous `while current_tick < timestamp: current_tick += tick_size; child.c_tick(...)`. `StopIteration` propagates (data exhausted).

So: *one* time abstraction, and swapping live↔backtest is swapping the driver. But note what this buys and does not buy — a backtest through `Clock.backtest()` needs a `PaperTradeExchange` with a real order book replay, which is what `connector/exchange/paper_trade/paper_trade_exchange.pyx` provides. **Strategy V2 does not use the Clock at all for backtesting.**

`strategy_v2/backtesting/backtesting_engine_base.py` (647 LOC) runs an entirely parallel path: `prepare_market_data()` builds a pandas frame of candles + controller features; `simulate_execution()` iterates rows, calls `controller.determine_executor_actions()`, and for each `CreateExecutorAction` calls `simulate_executor(config, df.loc[i:max_ts], trade_cost)` which dispatches to a **separate vectorized reimplementation** in `backtesting/executors_simulator/` (`PositionExecutorSimulator`, `DCAExecutorSimulator`, `GridExecutorSimulator`, `OrderExecutorSimulator`). `PositionExecutorSimulator.simulate()` computes `cumulative_returns = ((1+close.pct_change()).cumprod() − 1)·side − 2·trade_cost` and finds the first barrier crossing **on close prices only** — no intrabar high/low touch, no queue position, no partial fills, no maker/taker distinction beyond a flat `trade_cost=0.0002`. `BacktestingDataProvider` fakes time by setting `market_data_provider._time = row["timestamp"]`.

### 2.6 Perpetual support

`connector/perpetual_trading.py` (233 LOC) is a mixin holding `_account_positions: Dict[pos_key, Position]`, `_position_mode: PositionMode ∈ {ONEWAY, HEDGE}`, `_leverage: defaultdict(lambda: 1)` **per trading pair**, `_funding_info: Dict[pair, FundingInfo]`, `_funding_info_stream: asyncio.Queue`, `_funding_payment_span`. `position_key(trading_pair, side, mode)` returns `trading_pair` in ONEWAY and `f"{pair}{side.name}"` in HEDGE — the one line that makes hedge mode work everywhere else.

`FundingInfo{trading_pair, index_price, mark_price, next_funding_utc_timestamp, rate}` with an `update(FundingInfoUpdate)` that applies only non-None fields — the WS-delta pattern.

`PerpetualDerivativePyBase` (526 LOC) adds: `budget_checker → PerpetualBudgetChecker`, `supported_position_modes()`, `set_position_mode(mode)` + `_execute_set_position_mode` (retries, fires `PositionModeChangeSucceeded/Failed` events, refuses to switch with open positions), `_initialize_position_mode`, `_fetch_account_position_mode`, `get_leverage`/`set_leverage`/`_execute_set_leverage`/`_set_trading_pair_leverage` (per-pair, exchange-confirmed), `_update_positions()`, `_listen_for_funding_info()`, `_funding_payment_polling_loop()` + `_fetch_last_fee_payment()` → `FundingPaymentCompletedEvent`, and `get_buy_collateral_token`/`get_sell_collateral_token`. `_place_order` takes an explicit `position_action: PositionAction ∈ {OPEN, CLOSE, NIL}` — every executor passes it, and `PositionExecutor.close_position_action` picks `CLOSE` for perps and `NIL` for spot. That single enum is what lets one executor codebase serve spot and perp.

### 2.7 Hummingbot — what's weak

1. **Cython for no remaining benefit.** 60 `.pyx` / 65 `.pxd`, C++ language level, `-std=c++11`, plus a `core/cpp/` directory. The compiled types are `Clock`, `TimeIterator`, `PubSub`, `OrderBook`, `LimitOrder`, `TradingRule`, `ConnectorBase`, `ExchangeBase`, and the V1 strategies. New development is entirely pure Python. Cost: mandatory `python setup.py build_ext --inplace` before running, ~19 `dummy.pyx` stub files whose only purpose is to make a package compile, `.pxd` headers to keep in sync, and unreadable stack traces. Do not replicate.
2. **Two strategy frameworks in one repo.** `strategy/` (V1 Cython: pure_market_making, avellaneda, cross_exchange_market_making, amm_arb, hedge, liquidity_mining, perpetual_market_making, spot_perpetual_arbitrage, cross_exchange_mining) and `strategy_v2/`. V2's `StrategyV2Base` still inherits `StrategyPyBase → StrategyBase (.pyx)`, so the old Cython event plumbing is a permanent dependency of the new framework.
3. **Backtesting is a second, divergent implementation.** `PositionExecutorSimulator` and `PositionExecutor` share config classes and nothing else. Barriers fire on `close`, not `high`/`low`; fills are instantaneous at close; `trade_cost` is one flat number; there is no order book, no queue model, no latency. Anything you validate in Hummingbot's V2 backtester is only loosely related to what the live executor does. **This is the biggest single reason to build your own engine rather than adopt theirs.**
4. **Startup cost and dependency mass.** ~50 install requires including `injective-py`, `web3`, `solders`, `aptos-sdk`, `xrpl-py`, `bip-utils`, `scalecodec`, `safe-pysha3`, `TA-Lib` (C library), `numba`, `pandas-ta`, `lighter-sdk`, `decibel-python-sdk`. `AllConnectorSettings` reflects over every connector package at import; `MarketDataProvider._create_non_trading_connector()` instantiates whole connectors just to read prices. Boot is tens of seconds.
5. **Decimal everywhere.** Correct for order sizing, but it means no vectorization and no numpy/Polars path through the hot logic. Executors do `Decimal` arithmetic in a 0.5–1.0 s polling loop per executor; with a 20-level grid plus a market-making ladder you have dozens of concurrent `asyncio` loops each waking on its own timer.
6. **Polling, not event-driven, inside executors.** `control_task()` runs every `update_interval`; barrier checks are therefore quantized to that interval regardless of how fast fills arrive. Latency-sensitive logic can't live here.
7. **Config-as-prompt.** Controller configs embed CLI prompt strings in `json_schema_extra` (`"prompt"`, `"prompt_on_new"`, `"is_updatable"`). The domain model is coupled to the terminal UI.
8. **`is_perpetual_connector()` is `"perpetual" in connector_name.lower()`** (`executor_base.py:154`), and `StrategyV2Base.is_perpetual` is the same. Market type is inferred from a name substring, not from connector capabilities.
9. Global singletons (`MarketsRecorder.get_instance()`, `RateOracle.get_instance()`, `HummingbotApplication.main_application()`) reached from deep inside domain code — `StrategyV2Base.start()` imports `HummingbotApplication` just to check whether MQTT is on.
10. Executors that were only ever partially designed for spot (`PositionExecutor.close_position_action`, grid `keep_position`) accumulate spot/perp conditionals inline rather than behind a market-type strategy object.

---

## PART 3 — 12 THINGS TO STEAL

1. **Routes + data_routes declaration** *(Jesse, `jesse/routes/__init__.py`)*. Declaring trading routes and pure-data routes separately, deriving `considering_candles`/`considering_timeframes` from them, and always forcing `1m` into the set. Relax Jesse's restrictions: allow multiple strategies per market, allow mixed quote assets (use a rate oracle for portfolio valuation).

2. **The executor abstraction** *(Hummingbot, `strategy_v2/executors/`)*. `RunnableBase` (async status FSM) → `ExecutorBase` (event-wired, budget-aware, retry-bounded) → concrete executors, driven by immutable pydantic `ExecutorConfig`s with a `Literal` type discriminant and a deterministic hashed id. Controllers emit `CreateExecutorAction`/`StopExecutorAction`/`StoreExecutorAction`; an orchestrator owns instantiation and lifetime. This cleanly separates *what position* from *how to acquire/unwind it*, makes executors independently testable, restartable, and persistable, and is far more composable than one monolithic strategy class.

3. **`TripleBarrierConfig` + `CloseType`** *(Hummingbot, `executors/position_executor/data_types.py`, `models/executors.py`)*. `{stop_loss, take_profit, time_limit, trailing_stop{activation_price, trailing_delta}, + per-barrier order type}` as a reusable value object with `new_instance_with_adjusted_volatility(factor)`, plus a 10-member `CloseType` enum so every exit is attributable. Make barrier evaluation intrabar (Hummingbot's uses close-only PnL — fix that).

4. **`POSITION_HOLD` / durable position handoff** *(Hummingbot, `ExecutorBase.force_stop_with_position_hold`, `ExecutorOrchestrator.PositionHold`)*. When an executor must die with residual exposure, snapshot its fills, mark `POSITION_HOLD`, and persist it so the next process adopts the position rather than orphaning it. Include `PositionHold._process_order()`'s incremental avg-entry / realized-PnL / position-flip math.

5. **Order-type inference from price** *(Jesse, `Strategy._submit_buy_orders`)*. `price ≈ current → MARKET`, `price above → STOP`, `price below → LIMIT` (mirrored for sells). The user writes `self.buy = qty, price` and never names an order type. Combine with Jesse's `[[qty, price], ...]` ndarray form so scaled entries/exits are the default rather than a special case.

6. **Declarative order-set mutation detection** *(Jesse, `_detect_and_handle_entry_and_exit_modifications`)*. Keep shadow copies of `buy/sell/stop_loss/take_profit`; each cycle diff and reconcile (cancel changed, submit new). The strategy author expresses *desired state*; the framework computes the order deltas. Also copy the SL/TP sanity override in `_on_open_position` (a stop-loss on the wrong side of entry becomes an immediate market exit).

7. **`BudgetChecker` + `OrderCandidate`** *(Hummingbot, `connector/budget_checker.py`, `core/data_type/order_candidate.py`)*. Multi-token collateral resolution, percent+fixed fee accounting, `adjust_candidates(all_or_none)` with incremental `_locked_collateral` so a batch of proposals sizes correctly against one balance, and a perp subclass that skips reservation for closing orders. Far better than a scalar "enough margin?" check, and it's exactly what a spot+perp framework needs.

8. **Indicator signature convention** *(Jesse, `jesse/indicators/`)*. `f(candles, *params, source_type="close", sequential=False)`, scalar by default, full array on demand, `namedtuple` for multi-output, `@overload` stubs keyed on `Literal[True/False]`, and `slice_candles()` truncating non-sequential calls to a fixed warmup window so backtest and live produce identical values. Port to Polars, and ship both `f()` and `f_last()` kernels so the common case never allocates the full series.

9. **Warmup candles as a first-class engine input** *(Jesse, `backtest_mode.load_candles` / `_handle_warmup_candles` / `inject_warmup_candles_to_store`)*. Fetch `warmup_num × max_timeframe_minutes` extra bars, inject into the store without executing strategies, and raise a structured error naming the exact missing date range. This is what makes bar 0 of a backtest identical to bar N of a live session.

10. **Intra-bar fill via candle splitting** *(Jesse, `_simulate_price_change_effect` + `candle_service.split_candle`)*. When an order price falls inside a bar, split the bar at that price, write the earlier half into the candle store (so `position.current_price` and any indicator read during the fill callback see the intra-bar state), execute, then rescan the remainder for further fills. Combine with `_get_fixed_jumped_candle()` so gaps can't be jumped. Add per-order-book queue modeling that Jesse lacks.

11. **`ClientOrderTracker` + `InFlightOrder` state machine** *(Hummingbot, `connector/client_order_tracker.py`, `core/data_type/in_flight_order.py`)*. Idempotent `process_order_update` / `process_trade_update` keyed by `trade_id`; active/cached(TTL)/lost partitions; `lost_order_count_limit=3` promotion with continued polling of lost orders; `get_exchange_order_id()` as an awaitable event so cancel-before-ack works. Also copy `TradingRule`'s full field set and `ExchangePyBase`'s adaptive `SHORT_POLL_INTERVAL`/`LONG_POLL_INTERVAL` degradation when the user stream goes stale.

12. **Metrics + optimization fitness** *(Jesse, `services/metrics.py`, `optimize_mode/fitness.py`)*. The 44-key metrics dict (365-day annualization, `serenity_index`, `ulcer_index`, `max_underwater_period`, per-side win rates, `expected_net_profit_every_100_trades`, vectorized streaks, `safe_convert` → NaN), and the fitness function: normalize the chosen ratio into [0,1] with per-metric bounds, multiply by `min(log10(trades)/log10(target_trades), 1)`, hard-reject `< 5` trades and negative ratios, and always report train/test side by side. Also steal `_execute_for_signal_test()` — evaluating raw entry signals with position management switched off.

## PART 4 — 8 THINGS TO AVOID

1. **Compiled extensions in the core loop.** Hummingbot's Cython (`Clock`, `TimeIterator`, `ConnectorBase`, V1 strategies, 65 `.pxd`, `dummy.pyx` stubs, a mandatory `build_ext` step) buys nothing today and taxes every contributor. Jesse's opposite failure is `jesse_rust` — a pinned, out-of-tree binary wheel that makes all 175 indicators unreadable and unpatchable. Keep the engine pure Python/Polars; if you need speed, use Polars expressions and numpy, and put any native kernel behind an optional, in-repo, benchmark-gated boundary with a pure-Python reference implementation retained.

2. **A separate backtest implementation of your live logic.** Hummingbot's `strategy_v2/backtesting/executors_simulator/*` reimplements every executor vectorized on close prices only — it will drift from `PositionExecutor` and it silently already has (no intrabar touch, no partial fills, one flat `trade_cost`). Run the *same* executor/strategy objects against a simulated clock and a simulated exchange. One code path, two drivers.

3. **Global mutable singletons.** Jesse's `store`, `router`, `config` (and Hummingbot's `MarketsRecorder.get_instance()`, `RateOracle.get_instance()`, `HummingbotApplication.main_application()`). They make the engine non-reentrant, force `store.reset()` hacks, prevent running N backtests in one process, and force Jesse's optimizer to burn whole Ray workers per trial. Pass an explicit `EngineContext`/session object.

4. **A database as a hard dependency — especially at import time.** `jesse/models/Order.py` opens a Postgres connection and runs `create_table()` at module scope; the domain `Order` is a peewee `Model`. Persistence must be an optional adapter behind a repository interface; the core must run with zero external services (Jesse's own `research.backtest()` proves the value of that mode).

5. **Blocking `sleep()` and synchronous control flow in strategy code.** `Strategy._wait_until_executing_orders_are_fully_handled()` sleeps 3 s; `_check()` sleeps 0.1–0.2 s in cancel-confirmation loops; `PositionExecutor.control_shutdown_process` sleeps 5 s. Use `asyncio` primitives (`Event`, `wait_for`, `Condition`) so a stall in one route can't halt the others.

6. **Fixed-interval polling as the only executor cadence.** Hummingbot executors evaluate barriers every `update_interval` (0.5–1.0 s) regardless of market activity; dozens of executors means dozens of independent timers doing `Decimal` arithmetic. Make executors event-driven on fills/book updates with polling only as a safety net, and keep `Decimal` at the exchange boundary while the analytics layer stays float/Polars.

7. **Inferring behavior from strings.** `"perpetual" in connector_name.lower()` decides perp vs spot in Hummingbot (`executor_base.py:154`, `strategy_v2_base.py:744`); Jesse's route strategies are file paths resolved by name, its candle matrix uses `[ts, open, close, high, low, volume]`, and its exchange names are user-facing strings. Model market type, capabilities, and instrument metadata explicitly, and use standard OHLCV column order.

8. **Two frameworks living in one package, and one god-class.** Hummingbot ships V1 (Cython) and V2 simultaneously, with V2 still inheriting V1's base — nine legacy strategies to keep compiling forever. Jesse's inverse sin: `Strategy.py` is 1,874 LOC mixing lifecycle, order management, charting (~350 LOC of `add_line_to_candle_chart` variants), ML feature recording, and CSV export in one ABC. Pick one framework, version it, and keep charting/ML/reporting as observers subscribing to strategy events rather than methods on the base class.agentId: aefea197d86047329 (use SendMessage with to: 'aefea197d86047329', summary: '<5-10 word recap>' to continue this agent)
<usage>subagent_tokens: 255078
tool_uses: 74
duration_ms: 579199</usage>