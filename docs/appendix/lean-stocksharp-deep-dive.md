
Repos read at `/root/ref/lean` (3,512 non-test `.cs` files) and `/root/ref/stocksharp`.

---

# PART 1 — QuantConnect LEAN

## 1.1 Top-level architecture: the handler-swap pattern

**This is the single idea worth stealing.** The engine is a fixed orchestration loop; *everything environment-specific is a pluggable handler resolved by type name from config*.

`/root/ref/lean/Engine/LeanEngineAlgorithmHandlers.cs` is a pure DTO holding 11 handlers. The critical method is `FromConfiguration(Composer, bool researchMode)`:

```csharp
var setupHandlerTypeName       = Config.Get("setup-handler",       "ConsoleSetupHandler");
var transactionHandlerTypeName = Config.Get("transaction-handler", "BacktestingTransactionHandler");
var realTimeHandlerTypeName    = Config.Get("real-time-handler",   "BacktestingRealTimeHandler");
var dataFeedHandlerTypeName    = Config.Get("data-feed-handler",   "FileSystemDataFeed");
var resultHandlerTypeName      = Config.Get("result-handler",      "BacktestingResultHandler");
```

Flip five strings in `config.json` → `LiveTradingDataFeed`, `BrokerageTransactionHandler`, `LiveTradingRealTimeHandler`, `LiveTradingResultHandler`, `BrokerageSetupHandler` — **the exact same user algorithm now trades live**. There is no `if (live)` in user code, and only a handful in the engine (mostly time-rounding concessions in `AlgorithmManager`).

### Exact interfaces

**`IDataFeed`** — `/root/ref/lean/Engine/DataFeeds/IDataFeed.cs`
```csharp
bool IsActive { get; }
void Initialize(IAlgorithm, AlgorithmNodePacket job, IResultHandler, IMapFileProvider,
                IFactorFileProvider, IDataProvider, IDataFeedSubscriptionManager,
                IDataFeedTimeProvider, IDataChannelProvider);
Subscription CreateSubscription(SubscriptionRequest request);
void RemoveSubscription(Subscription subscription);
void Exit();
```
Impls: `FileSystemDataFeed` (307 lines), `LiveTradingDataFeed` (613 lines), `NullDataFeed`. Note how small these are — the feed only builds *enumerators*; all merge logic lives in the synchronizer.

**`ITransactionHandler : IOrderProcessor, IOrderEventProvider`** — `/root/ref/lean/Engine/TransactionHandlers/ITransactionHandler.cs`
```csharp
bool IsActive { get; }
ConcurrentDictionary<int, Order> Orders { get; }
IEnumerable<OrderEvent> OrderEvents { get; }
ConcurrentDictionary<int, OrderTicket> OrderTickets { get; }
void Initialize(IAlgorithm, IBrokerage, IResultHandler);
void ProcessSynchronousEvents();
void AddOpenOrder(Order order, IAlgorithm algorithm);
void Exit();
```

**`IResultHandler : IStatisticsService`** — `/root/ref/lean/Engine/Results/IResultHandler.cs`. Key methods: `Initialize(ResultHandlerInitializeParameters)`, `Sample(DateTime)`, `OrderEvent(OrderEvent)`, `ProcessSynchronousEvents(bool forceProcess=false)`, `RuntimeStatistic(key,value)`, `SendStatusUpdate(AlgorithmStatus,msg)`, `OnSecuritiesChanged(SecurityChanges)`, `OnWarmupFinished()`, `SaveResults(name, Result)`.

**`ISetupHandler : IDisposable`** — `/root/ref/lean/Engine/Setup/ISetupHandler.cs`
```csharp
IAlgorithm CreateAlgorithmInstance(AlgorithmNodePacket, string assemblyPath);
IBrokerage CreateBrokerage(AlgorithmNodePacket, IAlgorithm uninitialized, out IBrokerageFactory);
bool Setup(SetupHandlerParameters parameters);
TimeSpan MaximumRuntime { get; }  decimal StartingPortfolioValue { get; }
DateTime StartingDate { get; }    int MaxOrders { get; }  List<Exception> Errors { get; set; }
```
This is the seam that decides *where starting capital and holdings come from*: backtest = config; live = `brokerage.GetAccountHoldings()` + `GetCashBalance()`.

**`IRealTimeHandler : IEventSchedule`** — `/root/ref/lean/Engine/RealTime/IRealTimeHandler.cs`
```csharp
void Setup(IAlgorithm, AlgorithmNodePacket, IResultHandler, IApi, IIsolatorLimitResultProvider);
void SetTime(DateTime time);        // backtest: virtual clock; live: wall clock
void ScanPastEvents(DateTime time); // fires events skipped because no data arrived
void OnSecuritiesChanged(SecurityChanges);
void Exit();
```

**`IAlphaHandler` no longer exists.** It was removed; the only trace is a stack-trace string in `Tests/Common/Util/PythonUtilTests.cs:194`. Insight scoring now lives inline in `QCAlgorithm.Framework.cs` via `Insights.Step(UtcTime)` (an `InsightManager`). Do not replicate the old alpha-handler design — QC abandoned it.

Auxiliary swappable providers worth copying: `IDataProvider` (byte source), `IDataCacheProvider`, `IObjectStore` (arbitrary key/value persistence for the strategy), `IHistoryProvider`, `IDataQueueHandler` (live streaming source).

### The single main loop
`/root/ref/lean/Engine/AlgorithmManager.cs::Run()` (1,059 lines). Ordering matters — copy it verbatim:

```
foreach (var timeSlice in Stream(algorithm, synchronizer, results, token))
  1.  TimeLimit.StartNewTimeStep()
  2.  realtime.ScanPastEvents(time)                     // missed scheduled events
  3.  SubscriptionManager.ScanPastConsolidators(...)
  4.  algorithm.SetDateTime(time)                       // advance virtual clock
  5.  if (timeSlice.IsTimePulse) continue                // clock-only slice
  6.  algorithm.SetCurrentSlice(timeSlice.Slice)
  7.  ProcessSecurityChanges + notify realtime/results
  8.  foreach update in timeSlice.SecuritiesUpdateData: security.Update(...)
  9.  hourly: MarginInterestRateModel.ApplyMarginInterestRate(); SettlementModel.Scan()
  10. cash.Update(); Portfolio.InvalidateTotalPortfolioValue()
  11. transactions.ProcessSynchronousEvents()           // FILLS happen here, BEFORE user code
  12. realtime.SetTime(time)                            // scheduled events
  13. margin call check (every 5 min): MarginCallModel.GetMarginCallOrders/ExecuteMarginCall
  14. OnSecuritiesChanged / OnFrameworkSecuritiesChanged
  15. dividends/splits/consolidators
  16. algorithm.OnData(CurrentSlice)                    // <-- user code
  17. algorithm.OnFrameworkData(slice)                  // <-- framework pipeline
  18. transactions.ProcessSynchronousEvents()           // again, post-user-code
  19. results.ProcessSynchronousEvents()
  20. algorithm.OnEndOfTimeStep()
```

The key invariant: **fills for orders placed on bar N are computed at step 11 of bar N+1** — never within the same bar the order was placed. `BacktestingBrokerage.Scan()` enforces this explicitly (`/root/ref/lean/Brokerages/Backtesting/BacktestingBrokerage.cs:266`):
```csharp
if (order.Time == Algorithm.UtcTime && order.Type != OrderType.Market && ...) { stillNeedsScan = true; continue; }
```

## 1.2 Algorithm Framework — the 5-stage pipeline

`/root/ref/lean/Algorithm.Framework/` + interfaces in `/root/ref/lean/Algorithm/{Alphas,Portfolio,Risk,Execution,Selection}/`.

| Stage | Interface | Signature | Consumes → Emits |
|---|---|---|---|
| Universe | `IUniverseSelectionModel` | `DateTime GetNextRefreshTimeUtc();`<br>`IEnumerable<Universe> CreateUniverses(QCAlgorithm)` | clock → `Universe[]` |
| Alpha | `IAlphaModel : INotifiedSecurityChanges` | `IEnumerable<Insight> Update(QCAlgorithm, Slice)` | `Slice` → `Insight[]` |
| Portfolio | `IPortfolioConstructionModel` | `IEnumerable<IPortfolioTarget> CreateTargets(QCAlgorithm, Insight[])` | `Insight[]` → `IPortfolioTarget[]` |
| Risk | `IRiskManagementModel` | `IEnumerable<IPortfolioTarget> ManageRisk(QCAlgorithm, IPortfolioTarget[])` | targets → **override** targets |
| Execution | `IExecutionModel` | `void Execute(QCAlgorithm, IPortfolioTarget[]);`<br>`void OnOrderEvent(QCAlgorithm, OrderEvent)` | targets → orders |

Every one also implements `INotifiedSecurityChanges.OnSecuritiesChanged(algorithm, SecurityChanges)` so models can allocate/free per-symbol state (indicators, rolling windows) as the universe churns.

Wiring is in `/root/ref/lean/Algorithm/QCAlgorithm.Framework.cs::OnFrameworkData` (line 106) → `ProcessInsights` (line 176):

```csharp
var targets = PortfolioConstruction.CreateTargets(this, insights).ToArray();
foreach (var t in targets) Securities[t.Symbol].Holdings.Target = t;
var riskOverrides = RiskManagement.ManageRisk(this, targets).ToArray();
foreach (var t in riskOverrides) Securities[t.Symbol].Holdings.Target = t;
var riskAdjusted = riskOverrides.Concat(targets).DistinctBy(pt => pt.Symbol).ToArray();
Execution.Execute(this, riskAdjusted);
```

Two subtleties to steal:
- **Risk overrides win by `DistinctBy(Symbol)` with risk placed first** — an elegant, allocation-cheap merge.
- Universe refresh is *pull-based* (`GetNextRefreshTimeUtc()` polled every slice), not scheduled — no separate scheduler needed.

### `Insight` (`/root/ref/lean/Common/Algorithm/Framework/Alphas/Insight.cs`)
`Id, GroupId, SourceModel, GeneratedTimeUtc, CloseTimeUtc, Symbol, Type (Price|Volatility), Direction (Up|Flat|Down), Period, Magnitude (double?), Confidence (double?), Weight (double?), ReferenceValue, ReferenceValueFinal, Score, EstimatedValue, Tag`. Factories: `Insight.Price(symbol, resolution, barCount, direction, magnitude, confidence, sourceModel, weight, tag)` and expiry-func overloads.

### `IPortfolioTarget` (`/root/ref/lean/Common/Algorithm/Framework/Portfolio/IPortfolioTarget.cs`)
Deliberately minimal: `Symbol Symbol; decimal Quantity; string Tag;` — **an absolute target quantity, not a delta**. The delta is computed at execution time by `OrderSizing.GetUnorderedQuantity(algorithm, target, security, true)` (see `ImmediateExecutionModel`), which subtracts current holdings *and* open orders. This makes the pipeline idempotent and crash-safe: re-running produces no duplicate orders.

`PortfolioTarget.Percent(algorithm, symbol, percent, returnDeltaQuantity, tag)` divides by `BuyingPowerModel.GetLeverage(security)` and scales by `TotalPortfolioValueLessFreeBuffer`, and rejects targets below `Settings.MinimumOrderMarginPortfolioPercentage`.

## 1.3 Data architecture

**`BaseData`** (`/root/ref/lean/Common/Data/BaseData.cs`) — abstract root of *all* data. `DataType, IsFillForward, Time, virtual EndTime, Symbol, virtual Value/Price`, plus the extension points `Reader(config, line, date, isLiveMode)`, `GetSource(config, date, isLiveMode)`, `DataTimeZone()`, `DefaultResolution()`, `SupportedResolutions()`, `RequiresMapping()`, `IsSparseData()`, `Clone(fillForward)`.

**`SubscriptionDataConfig`** (`/root/ref/lean/Common/Data/SubscriptionDataConfig.cs`) — the subscription identity, hash key, and the carrier of every per-stream policy:
`Type, Symbol, TickType, Resolution, Increment, FillDataForward, ExtendedMarketHours, IsInternalFeed, IsCustomData, DataNormalizationMode, DataMappingMode, ContractDepthOffset, PriceScaleFactor, SumOfDividends, DataTimeZone, ExchangeTimeZone, Consolidators, IsFilteredSubscription`.

**Two time zones per config is the anti-lookahead cornerstone.** `DataTimeZone` = the zone the file's timestamps are written in; `ExchangeTimeZone` = the venue's zone. Everything internal converts to UTC.

**`Slice`** (`/root/ref/lean/Common/Data/Slice.cs`) — the per-timestep bundle handed to user code: `Time, UtcTime, HasData, Bars (TradeBars), QuoteBars, Ticks, OptionChains, FuturesChains, Splits, Dividends, Delistings, SymbolChangedEvents, MarginInterestRates, AllData`.

**`TimeSlice`** (`/root/ref/lean/Engine/DataFeeds/TimeSlice.cs`) is the richer engine-internal envelope: `Time, DataPointCount, Slice, SecuritiesUpdateData, ConsolidatorUpdateData, CustomData, SecurityChanges, UniverseData, IsTimePulse`.

### No-lookahead mechanism
`/root/ref/lean/Engine/DataFeeds/SubscriptionData.cs::Create()` — every data point gets an `EmitTimeUtc`:
```csharp
var emitTimeUtc = offsetProvider.ConvertToUtc(data.EndTime);
```
**Emit time = bar END time, converted to UTC via a `TimeZoneOffsetProvider`.** A 1-hour bar starting 09:00 is not visible until 10:00. The comment is explicit: *"The time delta ensures that the time collected from EndTime has no look-ahead bias, and is point-in-time."*

`/root/ref/lean/Engine/DataFeeds/SubscriptionSynchronizer.cs::Sync()` is the merge:
```csharp
var frontierUtc = _timeProvider.GetUtcNow();
_frontierTimeProvider.SetCurrentTimeUtc(frontierUtc);
foreach (var subscription in subscriptions)
    while (subscription.Current != null && subscription.Current.EmitTimeUtc <= frontierUtc)
        packet.Add(subscription.Current.Data);
```
One monotone UTC frontier drains every subscription up to it, regardless of resolution or venue timezone. `Synchronizer` (backtest) drives the frontier from the *minimum next emit time* across subscriptions (`SubscriptionFrontierTimeProvider`); `LiveSynchronizer` drives it from wall-clock. Same code path, swapped `ITimeProvider`. `ISynchronizer` is trivially `IEnumerable<TimeSlice> StreamData(CancellationToken)`; `IDataFeedTimeProvider` exposes `{ TimeProvider, FrontierTimeProvider }`.

There is also DST handling in `SubscriptionData.Create`: when `barSpan != configuration.Increment`, it re-derives the span via NodaTime `ConvertToUtc` on both ends rather than assuming a fixed offset.

**Fill-forward**: `/root/ref/lean/Engine/DataFeeds/Enumerators/FillForwardEnumerator.cs` is a *decorator enumerator* wrapping the raw one. It synthesizes bars only on tradable exchange time, marks `IsFillForward=true`, and stops permanently at `_delistedTime`. `LiveFillForwardEnumerator` subclasses it. Crypto is 24/7 so this matters less, but the *decorator-enumerator stack* pattern is worth stealing wholesale: `Concat(warmup, normal) → FillForward → FastForward → Filter → FrontierAware` (see `FileSystemDataFeed.CreateSubscription`, line 115, which even splits warm-up into a lower-resolution enumerator concatenated with the live-resolution one).

**`DataNormalizationMode`** (`/root/ref/lean/Common/Global.cs:924`): `Raw, Adjusted, SplitAdjusted, TotalReturn, ForwardPanamaCanal, BackwardsPanamaCanal, BackwardsRatio, ScaledRaw`. The last three exist for **continuous futures contract stitching** and are directly reusable for crypto quarterly-futures rolls; `DataMappingMode` (`LastTradingDay, FirstDayMonth, OpenInterest, VolumeAndOpenInterest`) picks *when* to roll. Normalization is applied lazily via `PrecalculatedSubscriptionData` so the raw and normalized values both survive — raw for order pricing, normalized for indicators.

## 1.4 Brokerage model abstraction

**`IBrokerageModel`** (`/root/ref/lean/Common/Brokerages/IBrokerageModel.cs`) is a *model factory + rule validator*, not a connection:
```csharp
AccountType AccountType { get; }
decimal RequiredFreeBuyingPowerPercent { get; }
IReadOnlyDictionary<SecurityType, string> DefaultMarkets { get; }
bool CanSubmitOrder(Security, Order, out BrokerageMessageEvent);
bool CanUpdateOrder(Security, Order, UpdateOrderRequest, out BrokerageMessageEvent);
bool CanExecuteOrder(Security, Order);
decimal GetLeverage(Security);
IFillModel               GetFillModel(Security);
IFeeModel                GetFeeModel(Security);
ISlippageModel           GetSlippageModel(Security);
ISettlementModel         GetSettlementModel(Security);
IMarginInterestRateModel GetMarginInterestRateModel(Security);
IBuyingPowerModel        GetBuyingPowerModel(Security);
IShortableProvider       GetShortableProvider(Security);
```
Separately, **`IBrokerage`** (`/root/ref/lean/Common/Interfaces/IBrokerage.cs`) is the *connection*: `PlaceOrder/UpdateOrder/CancelOrder`, `GetOpenOrders/GetAccountHoldings/GetCashBalance`, `Connect/Disconnect`, `GetHistory(HistoryRequest)`, and events `OrdersStatusChanged (List<OrderEvent>)`, `OrderIdChanged`, `OrderUpdated`, `AccountChanged`, `Message`.

**Splitting "venue rules/costs" from "venue connection" is the correct decomposition** — the model applies identically in backtest (where there is no connection) and live (where it validates before the wire).

### Fill models
`IFillModel { Fill(FillModelParameters) → Fill }`. `FillModelParameters` = `{ Security, Order, ConfigProvider, StalePriceTimeSpan, SecuritiesForOrders, OnOrderUpdated }`. `Fill` wraps `List<OrderEvent>`.

`FillModel.Fill` (`/root/ref/lean/Common/Orders/Fills/FillModel.cs:59`) is a dispatch table over `OrderType` to overridable per-type methods: `MarketFill, LimitFill, LimitIfTouchedFill, StopMarketFill, TrailingStopFill, StopLimitFill, MarketOnOpenFill, MarketOnCloseFill, ComboMarketFill, ComboLimitFill, ComboLegLimitFill`.

Fill model types: `FillModel` (base), `ImmediateFillModel`, `EquityFillModel`, `FutureFillModel`, `FutureOptionFillModel`, `LatestPriceFillModel`.

The price-source cascade — `FillModel.GetPrices(asset, direction)` at line 1150 — is the reusable bit:
1. `Tick` → `BidPrice` if selling, `AskPrice` if buying; fall back to `tick.Price`
2. `QuoteBar` → `quoteBar.Bid` / `quoteBar.Ask` bar
3. `TradeBar` → OHLC
4. fallback to cached `Security` OHLC

and critically it filters by `GetSubscribedTypes(asset)` — **it will not fill against a data type you didn't subscribe to**. That closes a whole class of backtest self-deception.

`ISlippageModel { decimal GetSlippageApproximation(Security, Order) }`. Impls: `ConstantSlippageModel`, `VolumeShareSlippageModel`, `MarketImpactSlippageModel` (Almgren-Chriss style), `AlphaStreamsSlippageModel`, `NullSlippageModel`.

`IFeeModel { OrderFee GetOrderFee(OrderFeeParameters) }` returning `OrderFee(CashAmount)` — **fees are currency-tagged**, essential for crypto where fees can be paid in BNB/base/quote. `BinanceFuturesFeeModel`, `BinanceCoinFuturesFeeModel`, `BybitFuturesFeeModel`, `dYdXFeeModel` all exist and encode maker/taker tiers.

### Buying power / margin
**`IBuyingPowerModel`** (`/root/ref/lean/Common/Securities/IBuyingPowerModel.cs`):
```csharp
decimal GetLeverage(Security);  void SetLeverage(Security, decimal);
MaintenanceMargin GetMaintenanceMargin(MaintenanceMarginParameters);
InitialMargin     GetInitialMarginRequirement(InitialMarginParameters);
InitialMargin     GetInitialMarginRequiredForOrder(InitialMarginRequiredForOrderParameters);
HasSufficientBuyingPowerForOrderResult HasSufficientBuyingPowerForOrder(...);
GetMaximumOrderQuantityResult GetMaximumOrderQuantityForTargetBuyingPower(...);
GetMaximumOrderQuantityResult GetMaximumOrderQuantityForDeltaBuyingPower(...);
ReservedBuyingPowerForPosition GetReservedBuyingPowerForPosition(...);
BuyingPower GetBuyingPower(BuyingPowerParameters);
```
Impls: `BuyingPowerModel`, `SecurityMarginModel`, `CashBuyingPowerModel` (spot, no leverage), `PatternDayTradingMarginModel`, `CryptoFutureMarginModel`, `BinanceCryptoFutureMarginModel`, `ConstantBuyingPowerModel`, `NullBuyingPowerModel`.

**Every method takes a parameters object, not positional args.** With ~9 methods across ~10 implementations, this is what keeps the interface stable across 12 years. Steal this.

`ISettlementModel { ApplyFunds(ApplyFundsSettlementModelParameters); Scan(ScanSettlementModelParameters); CashAmount GetUnsettledCash(); }`. Impls: `ImmediateSettlementModel`, `DelayedSettlementModel` (T+N), `AccountCurrencyImmediateSettlementModel`. `Scan()` is polled hourly from `AlgorithmManager`.

`IMarginCallModel { List<SubmitOrderRequest> GetMarginCallOrders(out bool warning); List<OrderTicket> ExecuteMarginCall(...) }` — `DefaultMarginCallModel`.

## 1.5 Order / transaction lifecycle

Request → ticket → order → events:

`OrderTicket` (`/root/ref/lean/Common/Orders/OrderTicket.cs`) is the **user-facing handle returned synchronously before the order exists**: `OrderId, Status, Symbol, Quantity, AverageFillPrice, QuantityFilled, QuantityRemaining, OrderType, SubmitRequest, IReadOnlyList<UpdateOrderRequest> UpdateRequests, CancelRequest, IReadOnlyList<OrderEvent> OrderEvents`, plus `WaitHandle OrderClosed`, `WaitHandle OrderSet`. Mutators return `OrderResponse`: `Update(UpdateOrderFields)`, `UpdateQuantity`, `UpdateLimitPrice`, `UpdateStopPrice`, `UpdateTriggerPrice`, `UpdateStopTrailingAmount`, `UpdateTag`, `Cancel(tag)`. Internal `FillState` is an immutable record swapped atomically so readers never see a torn `(avgPrice, qtyFilled)` pair.

`OrderEvent`: `OrderId, Id, Symbol, UtcTime, Status, OrderFee (OrderFee), FillPrice, FillPriceCurrency, FillQuantity, Direction, Message, IsAssignment, Quantity, LimitPrice/StopPrice/TriggerPrice, Ticket`. **Note `Id` — order events are individually sequenced per order.**

Processing (`/root/ref/lean/Engine/TransactionHandlers/BrokerageTransactionHandler.cs:266`):
```csharp
Action<OrderRequest> processRequest = request => { HandleOrderRequest(request); ProcessAsynchronousEvents(); };
_threadPool = SynchronousProcessing
    ? OrderRequestProcessingPool.Synchronous(processRequest, onError)
    : new OrderRequestProcessingPool(ConcurrencyEnabled, MinimumTransactionThreads, MaximumTransactionThreads, processRequest, onError);
```
**Same queue-and-handler code; backtest drains it synchronously on the algorithm thread, live drains it on a growing worker pool.** `BacktestingTransactionHandler.WaitForOrderSubmission` just calls `ProcessPendingRequests()` inline. This is exactly the trick to reproduce in async Python (a queue whose consumer is either `await`ed inline or run as a background task).

## 1.6 Reality modeling for futures / perps

`CryptoFutureMarginModel` (`/root/ref/lean/Common/Securities/CryptoFuture/CryptoFutureMarginModel.cs`), default leverage 25:
```csharp
var positionValue = security.Holdings.GetQuantityValue(quantity, security.Price);
var marginRequirementInCollateral = Math.Abs(positionValue.Amount) / GetLeverage(security);
return new InitialMargin(marginRequirementInCollateral * positionValue.Cash.ConversionRate);
```
`GetMarginRemaining` walks *all other* `CryptoFuture` holdings and subtracts their maintenance margin **iff `SharesCollateral(...)`** — i.e. cross-margin is modelled as "same collateral currency ⇒ shared pool". Simple, and correct for Binance USDT-M.

Linear vs inverse is one branch in `CryptoFutureHolding.GetQuantityValue` (`/root/ref/lean/Common/Securities/CryptoFuture/CryptoFutureHolding.cs:41`):
```csharp
if (!cryptoFuture.IsCryptoCoinFuture()) {          // USDT-M (linear)
    notionalPositionValue = price * quantity * SymbolProperties.ContractMultiplier;
    cash = cryptoFuture.QuoteCurrency;             // USDT
} else {                                           // COIN-M (inverse)
    notionalPositionValue = quantity * SymbolProperties.ContractMultiplier / price;
    cash = cryptoFuture.BaseCurrency;              // BTC
}
```
with `IsCryptoCoinFuture()` = `quoteCurrency is not ("USDT" or "BUSD" or "USDC")`.

**Funding rate is modelled as `IMarginInterestRateModel`** — `BinanceFutureMarginInterestRateModel` (`/root/ref/lean/Common/Securities/CryptoFuture/BinanceFutureMarginInterestRateModel.cs`), only attached when `symbol.ID.Date == SecurityIdentifier.DefaultDate` (perpetual):
```csharp
var funding = marginInterest.InterestRate * positionValue.Amount;
funding *= -1;
positionValue.Cash.AddAmount(funding);
_nextFundingRateApplication = GetNextFundingRateApplication(_nextFundingRateApplication); // 00:00/08:00/16:00 UTC
```
It reads a `MarginInterestRate` data point from the security cache — **funding rate is a first-class market data type flowing through `Slice.MarginInterestRates`**, not a hardcoded constant. Steal this exactly.

`BinanceFuturesBrokerageModel` throws in its constructor if `accountType == AccountType.Cash`, and returns `BinanceCryptoFutureMarginModel(GetLeverage(security))`.

## 1.7 What's heavy/bad in LEAN — avoid

1. **`Composer` + MEF reflection loading.** `/root/ref/lean/Common/Util/Composer.cs` uses `Assembly.LoadFrom`, `DirectoryCatalog`, `[InheritedExport]` attributes, and `GetExportedValueByTypeName<T>(string)`. Handlers are resolved by *string type name* from JSON. Type errors surface at runtime, mid-backtest. In Python: use explicit factory registries / entrypoints with typed `Protocol`s, never `importlib` on a config string without validation.
2. **God objects.** `QCAlgorithm.cs` is 3,841 lines across 8 partial files; `Extensions.cs` is 4,696 lines; `BrokerageTransactionHandler.cs` is 1,944 lines; `Global.cs` holds ~15 unrelated enums. `QCAlgorithm` is simultaneously the user API, the DI container, the security manager, and the framework host.
3. **`decimal` everywhere.** Correct for equities, ~20× slower than `double`, and awkward for crypto's 8-decimal quantities. In Python use `Decimal` **only** at the order/accounting boundary and `float`/NumPy inside indicators.
4. **Everything is a `Symbol` with a `SecurityIdentifier`** — a bit-packed 12-byte struct encoding market/type/date/strike. Enormous complexity to serve equity option chains. Crypto needs `(exchange, base, quote, instrument_type)`; do not build a bit-packed universal ID.
5. **Reflection-based `OnData(T)` dispatch.** `AlgorithmManager` line 150: `algorithm.GetType().GetMethod("OnData", new[]{ config.Type })` cached into `MethodInvoker`. Use explicit typed callbacks or registration instead.
6. **Python support is a wrapper layer.** `AlphaModelPythonWrapper`, `PortfolioConstructionModelPythonWrapper`, `BrokerageModelPythonWrapper`, and `if (PythonWrapper != null)` branches inside `FillModel.Fill`. Native Python avoids all of it — don't recreate a plugin-wrapper indirection.
7. **Data locked to a zipped-CSV-on-disk layout** with map files / factor files, plus an `Isolator`/`WorkerThread`/`AlgorithmTimeLimitManager` sandbox that exists only because LEAN is a multi-tenant SaaS. You don't need memory/CPU token-bucket policing.
8. **Config is one flat global `config.json`** consulted from static `Config.Get` deep inside library code (e.g. `algorithm-manager-time-loop-maximum`). Hidden global state; hostile to testing.

---

# PART 2 — StockSharp

## 2.1 Architecture: `Connector` over a nested `MessageAdapter` chain

`Connector` (`/root/ref/stocksharp/Algo/Connector.cs`, split into `Connector_ProcessMessage.cs`, `Connector_Raise.cs`, `Connector_SubscriptionManager.cs`) is the domain-object facade: it maintains `Security`, `Order`, `MyTrade`, `Portfolio`, `Position` entities in an `EntityCache` and raises .NET events. Underneath it, **everything is a `Message` moving through a chain of adapters.**

**`IMessageTransport`** (`/root/ref/stocksharp/Messages/IMessageTransport.cs`) — the entire contract, two members:
```csharp
ValueTask SendInMessageAsync(Message message, CancellationToken cancellationToken);
event Func<Message, CancellationToken, ValueTask> NewOutMessageAsync;
```
**`IMessageAdapterWrapper : IMessageAdapter { IMessageAdapter InnerAdapter { get; set; } }`** — adapters are *Russian dolls*, each holding the next, each free to transform, swallow, synthesize, or delay in either direction.

`MessageAdapterWrapper` base (`/root/ref/stocksharp/Messages/IMessageAdapterWrapper.cs`) implements defaults for ~60 capability properties by delegating to `InnerAdapter` — so a wrapper overrides only what it changes. It also handles the **"back message"** protocol: `message.IsBack()` lets an inner adapter inject a message *back up* the inbound path (used for loopback/synthesis), and `OwnInnerAdapter` controls disposal ownership.

### The composition — the key file
`/root/ref/stocksharp/Algo/Basket/AdapterWrapperPipelineBuilder.cs::BuildAsync(adapter, config, ct)`. Read outward-in (last-wrapped = outermost = sees messages first on the way in):

```
HeartbeatMessageAdapter          (if IsHeartbeatOn)      – ping/reconnect state machine
OfflineMessageAdapter            (if SupportOffline)     – queue orders while disconnected
[early return if IgnoreExtraAdapters]
ChannelMessageAdapter            (if UseChannels)        – AsyncMessageChannel in / InMemoryMessageChannel out
LatencyMessageAdapter            (if LatencyManager)     – measures order round-trip
SlippageMessageAdapter           (if SlippageManager)    – computes realized slippage
SecurityNativeIdMessageAdapter   (if IsNativeIdentifiers)– exchange id <-> canonical id
SecurityMappingMessageAdapter    (if MappingProvider)
LookupTrackingMessageAdapter     (if SupportLookupTracking) – synthesizes lookup-finished
TransactionOrderingMessageAdapter(if IsSupportTransactionLog)
PositionMessageAdapter           (if IsPositionsEmulationRequired) – derive positions from fills
SubscriptionOnlineMessageAdapter (if IsSupportSubscriptions)       – dedupes N subs -> 1 upstream
SubscriptionSecurityAllMessageAdapter (if SupportSecurityAll)
Level1DepthBuilderAdapter        (if L1 supported but depth is NOT) – synthesize a book from L1
Level1ExtendBuilderAdapter       (if L1 NOT supported)              – synthesize L1
PnLMessageAdapter                (if PnLManager && !IsSupportExecutionsPnL)
CommissionMessageAdapter         (if CommissionManager)
SubscriptionMessageAdapter       (if IsSupportSubscriptions)        – restore subs on reconnect
CandleHolderMessageAdapter       (if IsFullCandlesOnly)
StorageMessageAdapter            (if SupportStorage)                – serve history from disk
OrderLogMessageAdapter           (if SupportBuildingFromOrderLog)
OrderBookIncrementMessageAdapter (if increments)                    – apply deltas to snapshot
OrderBookTruncateMessageAdapter  (if SupportOrderBookTruncate)      – clamp depth
CandleBuilderMessageAdapter      (if SupportCandlesCompression)     – build 5m from 1m/ticks
ExtendedInfoStorageMessageAdapter
FillGapsMessageAdapter           (if FillGapsBehaviour)
```

**The profound consequence: every venue capability gap is filled by a *conditionally inserted* adapter.** Exchange has no L2? Insert `Level1DepthBuilderAdapter`. No 5-minute candles? Insert `CandleBuilderMessageAdapter`. No PnL in fills? Insert `PnLMessageAdapter`. Sends increments only? Insert `OrderBookIncrementMessageAdapter`. The venue driver stays tiny and honest; normalization is composable, testable, and reusable across all venues. For crypto — where Binance, Bybit, OKX and Hyperliquid differ in exactly these ways — this is the highest-value idea in either repo.

`BasketMessageAdapter` (`/root/ref/stocksharp/Algo/BasketMessageAdapter.cs`) sits above N venue adapters, holds `_adapterWrappers: Dictionary<IMessageAdapter, IMessageAdapter>` (raw → wrapped), and routes each message to the right venue via a `_routingManager`. `IAdapterWrapperPipelineBuilder` is injectable, so the chain itself is testable (`Tests/AdapterWrapperPipelineBuilderTests.cs`).

## 2.2 Message-based design

`MessageTypes` enum (`/root/ref/stocksharp/Messages/MessageTypes.cs`) — ~85 members. The ones that matter:

- **Market data**: `Level1Change`, `QuoteChange` (order book), `Execution` (ticks *and* order log *and* own trades *and* order state, discriminated by `DataTypeEx`), `CandleTimeFrame/Tick/Volume/Range/Renko/PnF/HeikinAshi`, `News`
- **Transactions**: `OrderRegister`, `OrderReplace`, `OrderPairReplace`, `OrderCancel`, `OrderGroupCancel`, `OrderStatus`, `OrderError`
- **Account**: `Portfolio`, `PortfolioChange`, `Position`, `PositionChange`
- **Connection**: `Connect`, `Disconnect`, `ConnectionLost`, `ConnectionRestored`, `Reset`, `Time`, `Error`, `ProcessSuspended`, `ClearQueue`
- **Subscription lifecycle**: `MarketData`, `SubscriptionResponse`, `SubscriptionOnline`, `SubscriptionFinished`, `SubscriptionListRequest/Finished`
- **Reference**: `Security`, `SecurityLookup(+Result)`, `Board`, `BoardState`, `DataTypeLookup`, `DataTypeInfo`, `SecurityMapping`, `SecurityLegs*`
- **Meta**: `EmulationState`, `ChangeTimeInterval`, `StrategyState`, `StrategyInfo`, `Command`

`ExecutionMessage` (`/root/ref/stocksharp/Messages/ExecutionMessage.cs`) is the workhorse — one type covering tick / order-log / order-state / own-trade, with `TransactionId, OrderId, OrderStringId, OrderPrice, OrderVolume, Balance, Side, OrderType, OrderState, TradeId, TradePrice, TradeVolume, Commission, CommissionCurrency, Latency, Slippage, PnL, Position, AveragePrice, PostOnly, MinVolume, PositionEffect, MarginMode, Leverage, TimeInForce, IsMarketMaker, SeqNum, BuildFrom, ServerTime, LocalTime, Error`.

Note `PostOnly`, `MarginMode`, `Leverage`, `PositionEffect`, `SeqNum` — StockSharp has already retrofitted crypto-derivative semantics onto its universal message. And `ServerTime` vs `LocalTime` on every message is exactly the pair you need for latency modelling and for deterministic replay.

### Why message-passing beats method calls here
- **Uniform interception.** Every cross-cutting concern (heartbeat, reconnect, storage, throttling, PnL, commission, latency) becomes a wrapper. With direct method calls each would be a mixin or a scattered `if`.
- **Recordability / determinism.** A message stream is trivially serializable. `StorageMessageAdapter` persists it; `HistoryMessageAdapter` replays it. Backtest and live differ only in *who produces the messages* — you get replay debugging for free.
- **Uniform capability negotiation.** `SupportedInMessages`, `NotSupportedResultMessages`, `GetSupportedMarketDataTypesAsync()` let the pipeline builder *decide at composition time* which gap-fillers to insert.
- **Async-natural.** `ValueTask SendInMessageAsync(msg, ct)` + `event Func<Message, CancellationToken, ValueTask>` maps 1:1 to Python `async def send(msg)` / `AsyncIterator[Message]`.
- **Back-pressure is a first-class object.** `IMessageChannel { State; Open/Close/Suspend/Resume/Clear }` with `InMemoryMessageChannel(MessageByOrderQueue, name, errHandler)` and `PassThroughMessageChannel`. Backtest uses `PassThrough` (synchronous, deterministic); live uses a real queue. Same code.

## 2.3 Strategy

`IStrategy` (`/root/ref/stocksharp/Algo.Strategies/IStrategy.cs`) composes 11 provider interfaces: `IMarketRuleContainer, IMarketDataProvider, ISubscriptionProvider, ISecurityProvider, ITransactionProvider, IPortfolioProvider, IPositionProvider, ITimeProvider, IReportSource, INotifyPropertyChangedEx`. Surface: `Security, Portfolio, Start(), Stop(), LastError, ErrorState`, events `ProcessStateChanged, Error, PnLChanged, OrderRegistered`.

Lifecycle is an explicit FSM, `ProcessStates { Stopped, Stopping, Started }`, driven by `StrategyEngine` (`/root/ref/stocksharp/Algo.Strategies/StrategyEngine.cs`). Transitions are **sent as `StrategyStateMessage` through the message pipeline**, not set directly — so state changes are ordered with respect to data and fills. `Stopping → Stopped` is gated (`TryFinalStopAsync`) on outstanding market rules and open-order cancellation (`CancelOrdersWhenStopping`). `Stopped → Stopping` throws.

Overridables (`Strategy.cs`): `OnStateChangedAsync(ProcessStates, ct)`, `OnStarted2(DateTime)`, `OnStopping()`, `OnStopped()`, `OnReseted()`, `OnOrderRegistering/Registered/Changed/Received/RegisterFailed`, `OnOwnTradeReceived(MyTrade)`, `OnNewPosition/OnPositionChanged`, `OnCurrentPriceUpdated(secId, price, serverTime, localTime)`, `OnError`.

Two guards on every order path (`Strategy.cs:1669`): `ProcessState != Started` and `!IsFormed`. `IsFormed => _indicators.All(i => i.IsFormed)` — **the framework refuses to trade until every registered indicator is warmed up.** That's a bug class eliminated by construction; steal it.

`StrategyTradingModes { Full, Disabled, CancelOrdersOnly, ReducePositionOnly, LongOnly }` is a runtime kill-switch dial — invaluable for live crypto ops.

**Child strategies: don't.** `Strategy_HighLevelMisc.cs:51`:
```csharp
[Obsolete("Child strategies no longer supported.")]
public INotifyList<Strategy> ChildStrategies { get; } = new SynchronizedList<Strategy>();
```
StockSharp shipped hierarchical strategy composition and then deprecated it. Composition is now via `ChildStrategies`-free `StrategyContext` + separate `Strategy` instances sharing a `Connector`. Take the hint: don't build a strategy tree with propagated lifecycles and aggregated PnL — the ordering and ownership semantics are miserable.

## 2.4 Storage / market data

`IMarketDataStorage` (`/root/ref/stocksharp/Algo/Storages/IMarketDataStorage.cs`) — fully async, day-partitioned:
```csharp
IAsyncEnumerable<DateTime> GetDatesAsync();
DataType DataType { get; }  SecurityId SecurityId { get; }  IMarketDataStorageDrive Drive { get; }
bool AppendOnlyNew { get; set; }
ValueTask<int> SaveAsync(IEnumerable<Message>, CancellationToken);
ValueTask DeleteAsync(IEnumerable<Message>|DateTime, CancellationToken);
IAsyncEnumerable<Message> LoadAsync(DateTime date);
ValueTask<IMarketDataMetaInfo> GetMetaInfoAsync(DateTime date, CancellationToken);
IMarketDataSerializer Serializer { get; }
```
plus generic `IMarketDataStorage<TMessage>`.

Three orthogonal axes — steal this factoring:
- **`IMarketDataDrive`** — *where* bytes live. `GetStorageDrive(securityId, dataType, format) → IMarketDataStorageDrive { LoadStreamAsync(date, readOnly, ct); SaveStreamAsync(date, stream, ct); GetDatesAsync(); DeleteAsync(date) }`. Impls: `LocalMarketDataDrive`, `RemoteMarketDataDrive`.
- **`IMarketDataSerializer`** — *how* bytes are encoded. `{ StorageFormats Format; TimeSpan TimePrecision; CreateMetaInfo(date); SerializeAsync(stream, data, metaInfo, ct); DeserializeAsync(stream, metaInfo) }`.
- **`IMarketDataStorage`** — the message-typed facade over the two.

`StorageFormats`: `Binary` and `Csv`. Binary (`/root/ref/stocksharp/Algo/Storages/Binary/`) uses `BitArrayWriter`/`BitArrayReader` with a per-day `BinaryMetaInfo` header carrying `Date, Count, PriceStep, FirstPrice, LastPrice, ServerOffset, Version` — then stores **bit-packed deltas against the running previous value**, in chunks (`_partSize += Reader.ReadInt()`), byte-aligning at chunk end. Prices are stored as integer multiples of `PriceStep`. Per-type serializers: `TickBinarySerializer, QuoteBinarySerializer, CandleBinarySerializer, Level1BinarySerializer, OrderLogBinarySerializer, TransactionBinarySerializer, PositionBinarySerializer`. CSV mirrors the same set for human inspection/interchange (`TickCsvSerializer` writes `ServerTime, TradeId, TradePrice, TradeVolume, OriginSide, OpenInterest, IsSystem, IsUpTick, TradeStringId, Currency, BuildFrom, SeqNum, OrderBuyId, OrderSellId, Yield`).

`BasketMarketDataStorage<TMessage>` (`/root/ref/stocksharp/Algo/Storages/BasketMarketDataStorage.cs:52`) is the **N-way time merge**, StockSharp's answer to LEAN's `SubscriptionSynchronizer`:
```csharp
private readonly PriorityQueue<long, (IAsyncEnumerator<Message> enu, IMarketDataStorage storage, long transId)>
    _enumerators = new((p1, p2) => (p1 - p2).Abs());
...
_enumerators.Enqueue(enumerator.Current.GetServerTime().Ticks, element);
```
A priority queue keyed on `ServerTime.Ticks`, plus dynamic add/remove of streams mid-replay (`AddAction`) so subscriptions can start and stop during a backtest. It also guards against out-of-order data: `if (msg.GetServerTime() >= lastTime)`.

Also present: `ISnapshotStorage` / `ISnapshotSerializer` / `SnapshotRegistry` for point-in-time order-book and position snapshots (so replay can seek without replaying from t0), `MarketDataStorageCache`, `CacheableMarketDataStorage`, `DriveCache`, `StorageBuffer` (write-behind for live capture).

## 2.5 Backtesting

`HistoryEmulationConnector : BaseEmulationConnector : Connector` (`/root/ref/stocksharp/Algo.Testing/HistoryEmulationConnector.cs`). Its constructor is the whole story:
```csharp
: this(new HistoryMessageAdapter(new IncrementalIdGenerator(), securityProvider,
         new HistoryMarketDataManager(new TradingTimeLineGenerator()) { StorageRegistry = storageRegistry }),
       true, new PassThroughMessageChannel(), securityProvider, portfolioProvider, exchangeInfoProvider)
```
**Backtesting is not a separate engine — it is `EmulationMessageAdapter` wrapping `HistoryMessageAdapter`, plugged into the exact same `Connector` and the exact same `Strategy`.** `PassThroughMessageChannel` makes it synchronous and deterministic; live uses `AsyncMessageChannel`. `RealTimeEmulationTrader` gives the third mode — live market data, emulated fills (paper trading) — with zero strategy changes.

- `HistoryMessageAdapter` pulls from `IStorageRegistry` via `BasketMarketDataStorage` (the priority-queue merge above) and emits `TimeMessage` heartbeats from `TradingTimeLineGenerator` so time advances even in data gaps — the direct analogue of LEAN's `IsTimePulse`.
- `EmulationMessageAdapter` / `MarketEmulatorAdapter` intercept `OrderRegister/Cancel/Replace` on the way in and inject `ExecutionMessage` fills on the way out.

### Matching
`MarketEmulator` (`/root/ref/stocksharp/Algo.Testing/Emulation/MarketEmulator.cs`, 1,263 lines) holds a `SecurityEmulator` per instrument. `ProcessMessage` dispatches by input data type:

- **`QuoteChangeMessage` (real L2)** → `SecurityState.ProcessQuoteChange` sets the book snapshot; user orders match against **real depth**. Best case.
- **`ExecutionMessage` tick** → `ProcessTick` (line 998). Since there's no book, it **synthesizes** one: clears the previously synthesized levels, then places the traded side at `tradePrice` and the opposite side `PriceStep * Settings.SpreadSize` away, using `tick.OriginSide?.Invert()` to decide which. The code comment documents the bug they fixed: accumulating synthetic levels made best bid/ask drift to historical extremes so market orders filled far from market.
- **Order log** → `ProcessOrderLog` reconstructs the book by applying add/cancel at price levels.
- **`CandleMessage`** → `ProcessCandle` with `IsCandleMatchingMode = true` and `MatchingSettings.UseOrderPriceForLimitTrades` — limit orders fill at *their own limit price*, not the book price, since intrabar sequence is unknown.

The matcher is a clean separate project, `/root/ref/stocksharp/MatchingEngine/`:
```csharp
public interface IOrderMatcher {
    MatchResult Match(EmulatorOrder order, IOrderBook book, MatchingSettings settings);
    bool WouldCross(EmulatorOrder order, IOrderBook book);
    decimal? GetMarketPrice(Sides side, IOrderBook book);
}
```
`OrderMatcher.Match` (`/root/ref/stocksharp/MatchingEngine/OrderMatcher.cs:9`) handles, in order: **post-only rejection** (`if (order.PostOnly && WouldCross(order, book))` → `IsRejected` with reason), market orders (`ConsumeVolume(oppositeSide, null, remaining)`, never rests in book), FOK (`TimeInForce.MatchOrCancel` → `MatchFOK`), then price-limited limit orders (`ConsumeVolume(oppositeSide, limitPrice, remaining)`). It returns `MatchResult { Trades: IReadOnlyList<MatchTrade>, RemainingVolume, ShouldPlaceInBook, IsRejected, RejectionReason, FinalState, MatchedOrders }` — **matching is a pure function producing a result object; it mutates nothing.** Highly testable.

Supporting interfaces, all crypto-relevant: `IOrderBook` (level ops, `TrimToDepth`, `SetSnapshot`, `ToMessage`), `IOrderLifecycleManager` (active orders, expiry via `ProcessTime(currentTime)`), `IStopOrderManager` (`StopOrderInfo` with `IsTrailing, TrailingOffset, BestSeenPrice, InvertTrigger, IsLimitPricePercent` and `CheckPrice(securityId, price, time) → IReadOnlyList<StopOrderTrigger>`), `IMarginController`:
```csharp
decimal GetRequiredMargin(decimal price, decimal volume, PositionInfo position);
InvalidOperationException ValidateOrder(IPortfolio, decimal price, decimal volume, PositionInfo);
decimal CheckMarginLevel(IPortfolio, decimal unrealizedPnL);
bool IsMarginCall(IPortfolio, decimal unrealizedPnL);
bool IsStopOut(IPortfolio, decimal unrealizedPnL);
```
and `IPortfolio { BeginMoney, CurrentMoney, AvailableMoney, BlockedMoney, RealizedPnL, TotalPnL, Commission, MarginCallLevel, StopOutLevel, EnableStopOut, ProcessTrade(...) → TradeProcessingResult, ProcessOrderRegistration/Cancellation, CalculateUnrealizedPnL(Func<SecurityId,decimal?>) }`. **`BlockedMoney` and `EnableStopOut`/`StopOutLevel` are exactly the liquidation model USDT-M perps need.**

`EmulatorOrder` carries `PostOnly, TimeInForce, ExpiryDate, MarginPrice, ServerTime, LocalTime, Balance` — everything for realistic crypto matching.

## 2.6 What to avoid in StockSharp

1. **`IMessageAdapter` has ~60 members.** Read `/root/ref/stocksharp/Messages/IMessageAdapter.cs`: `IsNativeIdentifiersPersistable`, `IsSecurityNewsOnly`, `IsReplaceCommandEditCurrent`, `CheckTimeFrameByRequest`, `HeartbeatBeforeConnect`, `ExtraSetup`, `Icon`(!)… Capability discovery is right; a single fat interface is not. Use small capability protocols + a `Capabilities` dataclass.
2. **Every wrapper must forward ~60 properties.** `MessageAdapterWrapper` is >300 lines of pure delegation. In Python: `__getattr__` delegation or an explicit `capabilities` object.
3. **`ExecutionMessage` is a 60-field mutable bag** serving four unrelated roles discriminated by `DataTypeEx`. Use separate frozen types (`Trade`, `OrderUpdate`, `Fill`, `OrderLogEntry`) with a tagged union.
4. **Localization/UI attributes bleed into core domain types.** `[Display(ResourceType = typeof(LocalizedStrings), Name = ...)]`, `[Browsable(false)]`, `XamlIconAttribute` on enums in `Messages/`. Keep presentation out of the trading core.
5. **Obsolete code left in-tree**: `Algo.Strategies/Legacy/StrategyOld_Obsolete.cs`, `Algo.Testing/Legacy/MarketEmulatorOld.cs`, `StorageHelper_Obsolete.cs`, deprecated `ChildStrategies`. Delete, don't deprecate-and-keep.
6. **`AsyncHelper.Run(() => StartAsync())`** (`Strategy.cs:763`) — sync-over-async bridging for API compatibility. In Python this is `asyncio.run_coroutine_threadsafe` deadlock territory. Be async all the way down.
7. **Emulator realism silently degrades with input quality** with no signal to the user. Tick-mode synthesizes a fake spread from `Settings.SpreadSize`; candle-mode fills limits at your own price. Emit an explicit fidelity level in results.
8. `OrderLifecycleManager.GetActiveOrders(SecurityId)` returns *all* orders with the comment `// Note: Orders don't store SecurityId in current design`. A real correctness bug from a data model that omitted the instrument on the order.

---

# PART 3 — Proposed Python interface set

Design principles: async-native, `Protocol`-based structural typing, frozen dataclasses for messages, `Decimal` only at the accounting boundary, one engine loop with swappable ports, and **LEAN's handler-swap × StockSharp's adapter chain**.

```python
from __future__ import annotations
from typing import Protocol, AsyncIterator, Iterable, Sequence, Literal, runtime_checkable
from dataclasses import dataclass
from decimal import Decimal
from datetime import datetime, timedelta
import asyncio

# ─────────── Core identity & data ───────────
InstrumentType = Literal["spot", "perp"]

@dataclass(frozen=True, slots=True)
class InstrumentId:
    exchange: str; base: str; quote: str; kind: InstrumentType
    @property
    def symbol(self) -> str: return f"{self.base}{self.quote}"

@dataclass(frozen=True, slots=True)
class DataConfig:                    # <- LEAN SubscriptionDataConfig
    instrument: InstrumentId
    data_type: type                  # Bar | Trade | BookDelta | FundingRate | MarkPrice
    interval: timedelta | None
    fill_forward: bool = False
    exchange_tz: str = "UTC"
    data_tz: str = "UTC"
    internal: bool = False           # engine-created (e.g. FX conversion), hidden from user

@dataclass(frozen=True, slots=True)
class MarketEvent:                   # base for all inbound data
    instrument: InstrumentId
    ts_event: datetime               # exchange time  (StockSharp ServerTime)
    ts_recv: datetime                # local receipt  (StockSharp LocalTime)
    @property
    def emit_ts(self) -> datetime:   # LEAN EmitTimeUtc: END of the interval. NEVER start.
        raise NotImplementedError

@dataclass(frozen=True, slots=True)
class Slice:                         # <- LEAN Slice
    ts: datetime
    bars:    dict[InstrumentId, "Bar"]
    trades:  dict[InstrumentId, Sequence["Trade"]]
    books:   dict[InstrumentId, "OrderBook"]
    funding: dict[InstrumentId, "FundingRate"]
    marks:   dict[InstrumentId, Decimal]
    is_time_pulse: bool = False      # LEAN IsTimePulse / StockSharp TimeMessage
    @property
    def has_data(self) -> bool: ...

# ─────────── Clock: the single most important abstraction ───────────
class Clock(Protocol):
    def now(self) -> datetime: ...
class SimClock(Clock):    ...        # advanced by the synchronizer frontier
class LiveClock(Clock):   ...        # wall clock

# ─────────── LAYER 1: venue adapter chain (StockSharp) ───────────
Message = "MarketEvent | OrderCommand | OrderUpdate | Fill | AccountUpdate | ControlMessage"

@dataclass(frozen=True, slots=True)
class Capabilities:                  # replaces StockSharp's 60-member interface
    order_book_l2: bool = False
    order_book_increments: bool = False
    trades: bool = False
    native_intervals: frozenset[timedelta] = frozenset()
    post_only: bool = False
    reduce_only: bool = False
    server_side_stops: bool = False
    fills_include_fee: bool = False
    fills_include_pnl: bool = False
    max_subscriptions: int | None = None

@runtime_checkable
class MessageAdapter(Protocol):
    """StockSharp IMessageTransport. Two methods; everything composes from here."""
    capabilities: Capabilities
    async def send(self, msg: Message) -> None: ...
    def stream(self) -> AsyncIterator[Message]: ...
    async def start(self) -> None: ...
    async def stop(self)  -> None: ...

class AdapterWrapper(MessageAdapter, Protocol):
    """StockSharp IMessageAdapterWrapper — nested dolls."""
    inner: MessageAdapter

# Concrete wrappers, inserted conditionally (StockSharp AdapterWrapperPipelineBuilder):
#   HeartbeatAdapter, ReconnectAdapter, OfflineQueueAdapter, RateLimitAdapter,
#   SubscriptionRestoreAdapter, BookIncrementAdapter, BookSnapshotRepairAdapter,
#   BarBuilderAdapter, FeeAttributionAdapter, LatencyAdapter,
#   PositionDerivationAdapter, RecorderAdapter, SequenceGapAdapter
class AdapterPipelineBuilder(Protocol):
    def build(self, venue: MessageAdapter, cfg: "PipelineConfig") -> MessageAdapter: ...

# ─────────── LAYER 2: engine handlers (LEAN) ───────────
class DataFeed(Protocol):            # <- LEAN IDataFeed
    async def initialize(self, ctx: "EngineContext") -> None: ...
    async def create_subscription(self, req: "SubscriptionRequest") -> "Subscription": ...
    async def remove_subscription(self, sub: "Subscription") -> None: ...
    async def close(self) -> None: ...
# HistoricalDataFeed(storage) | LiveDataFeed(adapter_chain) | ReplayDataFeed(recorded)

class Synchronizer(Protocol):        # <- LEAN ISynchronizer
    """Merges N subscriptions into a monotone UTC-ordered Slice stream.
       Backtest: frontier = min(next emit_ts). Live: frontier = wall clock."""
    def stream(self) -> AsyncIterator[Slice]: ...

class ExecutionHandler(Protocol):    # <- LEAN ITransactionHandler
    async def submit(self, req: "SubmitOrder") -> "OrderTicket": ...
    async def cancel(self, ticket: "OrderTicket", reason: str = "") -> "OrderResponse": ...
    async def modify(self, ticket: "OrderTicket", **fields) -> "OrderResponse": ...
    async def process_pending(self) -> None:   # called twice per bar, as in LEAN
        ...
    @property
    def open_orders(self) -> dict[int, "Order"]: ...
    def order_events(self) -> AsyncIterator["OrderEvent"]: ...
# SimulatedExecutionHandler(matching_engine) | LiveExecutionHandler(adapter_chain)

class ResultHandler(Protocol):       # <- LEAN IResultHandler
    async def on_order_event(self, ev: "OrderEvent") -> None: ...
    async def sample(self, ts: datetime, equity: Decimal) -> None: ...
    async def on_log(self, level: str, msg: str) -> None: ...
    async def runtime_stat(self, key: str, value: str) -> None: ...
    async def flush(self, force: bool = False) -> None: ...
    async def finalize(self) -> "RunResult": ...

class SetupHandler(Protocol):        # <- LEAN ISetupHandler
    """Decides where starting capital/positions come from."""
    async def setup(self, strategy: "Strategy", ctx: "EngineContext") -> "SetupResult": ...
# BacktestSetup(config) | LiveSetup(fetches balances+positions from venue)

class ScheduleHandler(Protocol):     # <- LEAN IRealTimeHandler
    def schedule(self, name: str, when: "DateRule", at: "TimeRule", fn) -> None: ...
    async def set_time(self, ts: datetime) -> None: ...
    async def scan_past_events(self, ts: datetime) -> None: ...

class ObjectStore(Protocol):         # <- LEAN IObjectStore (strategy state persistence)
    async def get(self, key: str) -> bytes | None: ...
    async def put(self, key: str, val: bytes) -> None: ...
    async def delete(self, key: str) -> None: ...

@dataclass
class EngineHandlers:                # <- LEAN LeanEngineAlgorithmHandlers
    data_feed: DataFeed; synchronizer: Synchronizer; execution: ExecutionHandler
    results: ResultHandler; setup: SetupHandler; schedule: ScheduleHandler
    store: ObjectStore; clock: Clock
    @staticmethod
    def backtest(cfg) -> "EngineHandlers": ...   # explicit factories — NOT string lookup
    @staticmethod
    def live(cfg)     -> "EngineHandlers": ...
    @staticmethod
    def paper(cfg)    -> "EngineHandlers": ...   # live data + simulated fills

# ─────────── LAYER 3: reality models (LEAN brokerage models) ───────────
@dataclass(frozen=True, slots=True)
class FillContext:
    order: "Order"; book: "OrderBook | None"; last_trade: "Trade | None"
    bar: "Bar | None"; mark: Decimal; ts: datetime; subscribed_types: frozenset[type]

class FillModel(Protocol):
    def fill(self, ctx: FillContext) -> Sequence["OrderEvent"]: ...
# BookWalkFillModel (L2 available) | SpreadCrossFillModel (trades only)
# | BarFillModel (OHLC, limits fill at own price) | LatencyFillModel (wraps another)

class FeeModel(Protocol):
    def fee(self, order: "Order", fill_px: Decimal, fill_qty: Decimal) -> "CashAmount": ...
class SlippageModel(Protocol):
    def slippage(self, order: "Order", ctx: FillContext) -> Decimal: ...
class FundingModel(Protocol):                    # LEAN IMarginInterestRateModel
    def next_funding_time(self, after: datetime) -> datetime: ...
    def apply(self, pos: "Position", rate: Decimal, mark: Decimal) -> "CashAmount": ...

class MarginModel(Protocol):                     # LEAN IBuyingPowerModel
    def leverage(self, inst: InstrumentId) -> Decimal: ...
    def initial_margin(self, pos: "Position", px: Decimal) -> Decimal: ...
    def maintenance_margin(self, pos: "Position", mark: Decimal) -> Decimal: ...
    def has_buying_power(self, req: "SubmitOrder", pf: "Portfolio") -> "BuyingPowerResult": ...
    def max_qty_for_target(self, target: "PortfolioTarget", pf: "Portfolio") -> Decimal: ...
    def liquidation_price(self, pos: "Position", pf: "Portfolio") -> Decimal | None: ...
# SpotCashMarginModel | IsolatedPerpMarginModel | CrossPerpMarginModel(tiered)

class VenueRules(Protocol):                      # LEAN IBrokerageModel
    def fill_model(self, inst) -> FillModel: ...
    def fee_model(self, inst)  -> FeeModel: ...
    def slippage_model(self, inst) -> SlippageModel: ...
    def margin_model(self, inst)   -> MarginModel: ...
    def funding_model(self, inst)  -> FundingModel | None: ...
    def validate(self, req: "SubmitOrder") -> "ValidationResult": ...  # tick/lot/min-notional
    def round_order(self, req: "SubmitOrder") -> "SubmitOrder": ...

# ─────────── LAYER 4: strategy pipeline (LEAN Algorithm.Framework) ───────────
@dataclass(frozen=True, slots=True)
class Signal:                        # <- Insight
    instrument: InstrumentId; direction: Literal[-1, 0, 1]
    generated_ts: datetime; close_ts: datetime
    magnitude: float | None = None; confidence: float | None = None
    weight: float | None = None; source: str = ""; tag: str = ""

@dataclass(frozen=True, slots=True)
class PortfolioTarget:               # ABSOLUTE target, never a delta (LEAN)
    instrument: InstrumentId; quantity: Decimal; tag: str = ""
    @staticmethod
    def percent(pf: "Portfolio", inst: InstrumentId, pct: Decimal) -> "PortfolioTarget": ...

class UniverseModel(Protocol):
    def next_refresh(self) -> datetime: ...
    async def select(self, ctx: "StrategyContext") -> Sequence[InstrumentId]: ...
class AlphaModel(Protocol):
    async def update(self, ctx: "StrategyContext", slice_: Slice) -> Sequence[Signal]: ...
    def on_universe_changed(self, ctx, changes: "UniverseChanges") -> None: ...
class PortfolioModel(Protocol):
    async def targets(self, ctx, signals: Sequence[Signal]) -> Sequence[PortfolioTarget]: ...
    def on_universe_changed(self, ctx, changes) -> None: ...
class RiskModel(Protocol):
    async def manage(self, ctx, targets: Sequence[PortfolioTarget]) -> Sequence[PortfolioTarget]: ...
class ExecutionModel(Protocol):
    async def execute(self, ctx, targets: Sequence[PortfolioTarget]) -> None: ...
    async def on_order_event(self, ctx, ev: "OrderEvent") -> None: ...
# Immediate | TwapExecutionModel | PassiveMakerExecutionModel | IcebergExecutionModel

# ─────────── LAYER 5: strategy lifecycle (StockSharp) ───────────
class StrategyState:  # explicit FSM
    STOPPED = "stopped"; STARTING = "starting"; RUNNING = "running"
    STOPPING = "stopping"; ERROR = "error"
TradingMode = Literal["full", "reduce_only", "cancel_only", "long_only", "disabled"]

class Strategy(Protocol):
    state: str
    trading_mode: TradingMode
    @property
    def is_warmed_up(self) -> bool: ...     # StockSharp IsFormed: gate all orders on this
    async def on_start(self) -> None: ...
    async def on_slice(self, slice_: Slice) -> None: ...
    async def on_order_event(self, ev: "OrderEvent") -> None: ...
    async def on_position_changed(self, pos: "Position") -> None: ...
    async def on_stopping(self) -> None: ...
    async def on_stopped(self) -> None: ...
    async def on_error(self, exc: BaseException) -> None: ...

# ─────────── LAYER 6: storage (StockSharp) ───────────
class DataDrive(Protocol):                       # WHERE the bytes live
    async def dates(self, inst, dtype) -> AsyncIterator[datetime]: ...
    async def read(self, inst, dtype, date) -> bytes: ...
    async def write(self, inst, dtype, date, payload: bytes) -> None: ...
class DataCodec(Protocol):                       # HOW they're encoded
    fmt: Literal["parquet", "arrow", "csv"]
    def encode(self, events: Sequence[MarketEvent]) -> bytes: ...
    def decode(self, payload: bytes) -> Iterable[MarketEvent]: ...
class DataStore(Protocol):                       # the typed facade
    async def load(self, inst, dtype, start, end) -> AsyncIterator[MarketEvent]: ...
    async def save(self, inst, dtype, events: Iterable[MarketEvent]) -> int: ...
    async def coverage(self, inst, dtype) -> Sequence[tuple[datetime, datetime]]: ...
class SnapshotStore(Protocol):                   # seekable replay
    async def nearest_before(self, inst, ts) -> "OrderBook | None": ...

# ─────────── LAYER 7: matching engine (StockSharp MatchingEngine) ───────────
@dataclass(frozen=True, slots=True)
class MatchResult:                               # pure function output; mutates nothing
    trades: Sequence["MatchTrade"]; remaining: Decimal
    rests_in_book: bool; rejected: bool; reject_reason: str | None
class OrderMatcher(Protocol):
    def match(self, order: "SimOrder", book: "OrderBook", cfg: "MatchConfig") -> MatchResult: ...
    def would_cross(self, order: "SimOrder", book: "OrderBook") -> bool: ...
class LiquidationEngine(Protocol):               # perps: the thing LEAN lacks
    def check(self, pf: "Portfolio", marks: dict[InstrumentId, Decimal]) -> Sequence["SubmitOrder"]: ...
```

The engine loop, in one place, LEAN's ordering, ~80 lines:

```python
async def run(handlers: EngineHandlers, strategy: Strategy) -> RunResult:
    await handlers.setup.setup(strategy, ctx)
    async for sl in handlers.synchronizer.stream():
        ctx.clock.set(sl.ts)
        if sl.is_time_pulse: continue
        ctx.portfolio.apply_market_data(sl)            # marks, then invalidate equity
        await ctx.funding.scan(sl.ts)                  # perp funding at 00/08/16 UTC
        await handlers.execution.process_pending()     # FILLS — before user code
        await handlers.schedule.set_time(sl.ts)
        await ctx.risk.check_liquidation(sl)
        await strategy.on_slice(sl)                    # user code
        await ctx.framework.on_slice(sl)               # universe→alpha→pf→risk→exec
        await handlers.execution.process_pending()     # again, after user code
        await handlers.results.flush()
    return await handlers.results.finalize()
```

---

## 12 things to steal

1. **Handler-swap for backtest/live/paper** — *LEAN*, `Engine/LeanEngineAlgorithmHandlers.cs::FromConfiguration`. One engine loop, one strategy, N environments. Use explicit typed factories (`EngineHandlers.backtest/live/paper`), not string→type reflection.
2. **`emit_ts = interval END, in UTC** — *LEAN*, `Engine/DataFeeds/SubscriptionData.cs::Create`. Structurally eliminates lookahead. Enforce it in the base `MarketEvent` class so no data type can opt out.
3. **Single monotone UTC frontier merging N subscriptions** — *LEAN* `SubscriptionSynchronizer.Sync` + *StockSharp* `BasketMarketDataStorage`'s `PriorityQueue<ServerTime.Ticks>`. Backtest and live differ only in the `Clock` driving the frontier.
4. **The conditional adapter-wrapper pipeline** — *StockSharp*, `Algo/Basket/AdapterWrapperPipelineBuilder.cs`. Insert `BookIncrementAdapter` / `BarBuilderAdapter` / `PositionDerivationAdapter` only when `Capabilities` says the venue lacks it. Highest-value single idea for multi-exchange crypto.
5. **Alpha → Portfolio → Risk → Execution with absolute `PortfolioTarget`s** — *LEAN*, `Algorithm/QCAlgorithm.Framework.cs::ProcessInsights`. Idempotent and crash-safe because execution recomputes the delta from holdings *and* open orders (`OrderSizing.GetUnorderedQuantity`).
6. **Reality models as swappable per-instrument objects taking parameter objects** — *LEAN*, `IFillModel/IFeeModel/ISlippageModel/IBuyingPowerModel/ISettlementModel` behind `IBrokerageModel`. Never positional args across a 10-implementation interface.
7. **Funding rate as a market-data type + a model applied on a clock** — *LEAN*, `BinanceFutureMarginInterestRateModel` reading `MarginInterestRate` from the security cache at 00/08/16 UTC. Do not hardcode funding.
8. **Linear/inverse as a single branch in `quantity_value()`** — *LEAN*, `CryptoFutureHolding.GetQuantityValue`. `px*qty*mult` (USDT-M) vs `qty*mult/px` (COIN-M), with collateral currency selected alongside.
9. **Matching as a pure function** — *StockSharp*, `MatchingEngine/OrderMatcher.cs` returning `MatchResult` and mutating nothing. Handles post-only rejection, FOK, market vs limit. Trivially unit-testable; run it identically in sim and in a live shadow-check.
10. **Three-axis storage: Drive × Codec × Store, day-partitioned, async-iterated** — *StockSharp*, `Algo/Storages/`. Swap local/S3 and Parquet/Arrow independently. Add `SnapshotStore` so replay can seek.
11. **`is_warmed_up` gate + `TradingMode` kill-switch** — *StockSharp*, `Strategy.cs:1675` (`if (!IsFormed)`) and `StrategyTradingModes`. Refuse to trade before indicators are formed; support `reduce_only`/`cancel_only` at runtime.
12. **`ServerTime` + `LocalTime` on every message, and `IsTimePulse`/`TimeMessage`** — *both*. Enables latency modelling, deterministic replay, and time advancing through data gaps (funding, expiries, timeouts fire on schedule even with no ticks).

## 8 things to avoid

1. **String-keyed reflective plugin loading** (`Composer.GetExportedValueByTypeName`, `Assembly.LoadFrom`, `[InheritedExport]`) — *LEAN*. Typos become mid-backtest crashes. Explicit registries, validated at construction.
2. **God objects** — *LEAN*: `QCAlgorithm` 3,841 lines, `Extensions.cs` 4,696, `Global.cs` holding 15 unrelated enums. Do not let the strategy base class also be the DI container and the security manager.
3. **A 60-member adapter interface with 300 lines of pass-through in every wrapper** — *StockSharp* `IMessageAdapter` / `MessageAdapterWrapper`. Use a `Capabilities` dataclass + small optional protocols.
4. **One mutable mega-message discriminated by a type field** — *StockSharp* `ExecutionMessage` (60 fields, 4 roles). Frozen per-purpose types in a tagged union.
5. **A universal bit-packed instrument identifier** — *LEAN* `SecurityIdentifier` (market/type/expiry/strike packed into 12 bytes, driven by equity options). Crypto needs `(exchange, base, quote, kind)`.
6. **`Decimal` for every number** — *LEAN*. ~20× slower than float, and hostile to vectorized indicators. `Decimal` at the order/ledger boundary only.
7. **Sync-over-async bridges and reflection dispatch** — *StockSharp* `AsyncHelper.Run(() => StartAsync())`; *LEAN* `GetType().GetMethod("OnData", new[]{type})`. Async all the way down; explicit typed callbacks.
8. **Deprecated code kept in-tree, and silent fidelity degradation** — *StockSharp* `Legacy/StrategyOld_Obsolete.cs`, `MarketEmulatorOld.cs`, `[Obsolete] ChildStrategies`; plus an emulator that synthesizes a fake spread from tick data without telling you. Delete dead code; emit an explicit fidelity level (`L2_REPLAY` / `TRADE_SYNTHETIC` / `BAR_APPROX`) on every backtest result. And **do not build hierarchical child strategies** — StockSharp shipped and then abandoned them.agentId: af97e704ee87f169b (use SendMessage with to: 'af97e704ee87f169b', summary: '<5-10 word recap>' to continue this agent)
<usage>subagent_tokens: 199984
tool_uses: 90
duration_ms: 624648</usage>