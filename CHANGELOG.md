# Changelog

All notable changes to this project are documented here.
Format based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
this project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Pre-1.0, minor versions may contain breaking changes. **Any change to engine semantics
that moves backtest results is called out explicitly**, because a silent semantic change
is indistinguishable from a strategy that stopped working.

## [Unreleased]

## [0.1.0] — 2026-08-10

First public release. Milestone 1 of 10: the engine spine, synthesized from a source-level
teardown of eleven existing frameworks (see [`docs/TEARDOWN.md`](docs/TEARDOWN.md)).

### Added

**Core**
- `InstrumentId` / `Instrument` with venue constraints stored alongside trades, so
  historical reprocessing stays correct when a venue changes its tick size
- Precision math with an explicit rounding mode at every call site; does not use ccxt's
  `decimal_to_precision`, which truncates amounts, rounds prices, lacks ROUND_UP, and
  mutates the global decimal context
- `Position.apply` with correct increase / reduce / reversal semantics — weighted-average
  entry on increase, entry untouched on reduce, split into closing and opening parts on a
  flip
- `Portfolio` where equity is a **pure function** of positions and marks, never accumulated
- Frozen event types carrying both exchange and local timestamps; `emit_ts` is the **end**
  of a bar's interval
- `SimClock` / `LiveClock` — nothing in the engine or in strategies reads the wall clock

**Engine**
- One loop for every mode; `EngineHandlers.backtest()` builds the bundle, `paper`/`live`
  swap handlers rather than branching
- Synchronizer merging N subscriptions into a monotone UTC slice stream, with time pulses
  so funding and expiries fire through data gaps
- `BarFillModel`, `BookWalkFillModel` (with queue-position modelling), `LatencyFillModel`
- Tiered maintenance margin, isolated **and** cross liquidation priced on the **mark**
- Funding settled at real venue timestamps from real rates; every fallback counted,
  reported and warned about
- `TieredFeeModel` (maker/taker selected by how the fill happened, not by order type) and
  a √-participation impact slippage model
- Named `RejectReason` on every rejection; a full state-transition log on every order via
  `order.explain()`

**Strategy and analysis**
- `Strategy` base with a NumPy-backed `DataView` that has no way to reach forward
- `SizeType` cascade including `RISK_FRACTION` (size from stop distance and risk budget)
- 20+ indicators using Wilder smoothing where the reference implementations do
- Performance metrics with 365-day annualization, true downside-deviation Sortino,
  `CAGR/MaxDD` Calmar, Ulcer, MAE/MFE, exit-reason attribution, and Deflated Sharpe

### Simulation honesty

These are the defaults, and each one makes reported results *worse* than the common
alternative:

- **Touch is not fill.** A resting limit requires strict penetration. Backtrader's
  `plimit >= plow` and VectorBT's `low <= stop <= high` both inflate mean-reversion
  results. `touch_fills=True` is an explicit opt-in.
- **Slippage is clamped into the bar and may cancel a fill** rather than filling you at a
  price that never traded.
- **Volume participation caps** produce partial fills; the remainder rests.
- **A decision at the close of bar N fills on bar N+1.** During development, the version
  that filled at the current bar's open reported +23.78% and Sharpe 1.87; after the fix,
  the identical strategy on identical data returned **+6.06% and Sharpe 0.38**. There is a
  regression test for this.
- **Funding is charged only for intervals the position was actually open.** The settlement
  cursor is re-anchored to each new position; keying it per instrument alone charges a
  fresh position for boundaries that elapsed while the account was flat.
- **Attached stop-loss / take-profit are placed when the entry fills**, not alongside it —
  submitted alongside, they are correctly rejected as reduce-only against a position that
  does not exist yet, and the strategy runs unprotected while appearing protected. The
  remaining leg is cancelled OCO-style when the position goes flat.
- **Every order is retained in the result**, not just rejections. "Why did this not fill?"
  is unanswerable from a log that only kept the failures.
- **Every result carries a `Fidelity` tag** (`BAR_APPROX` … `L2_QUEUE`) and a
  cost-provenance block stating which funding settlements were measured and which were
  estimated.
- **Same-bar close execution is off by default** and loud when enabled.

### Notes

- No code is vendored from any reference project. VectorBT is Apache-2.0 **with Commons
  Clause**; its ideas are used, its source is not.
- 29 tests covering core invariants and engine invariants, including lookahead,
  fill-rule, funding-accounting, attached-order and liquidation regression tests.

[Unreleased]: https://github.com/niteshkumargupta/trident-trading/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/niteshkumargupta/trident-trading/releases/tag/v0.1.0
