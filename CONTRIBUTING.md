# Contributing to Trident

Thanks for looking. Trident is early — milestone 1 of 10 — so there is a lot of surface
area and the design decisions are all written down, which makes it unusually easy to
contribute without guessing.

Start with [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md). It explains not just what the
code does but *which framework each idea came from and why the alternative was rejected*.
If you disagree with a decision, that document is the thing to argue with.

## Setup

```bash
git clone https://github.com/<owner>/trident.git
cd trident
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest -q
python examples/quickstart.py
```

Python 3.11+. No compilation step, ever — Numba is optional and every accelerated kernel
must keep a readable pure-NumPy fallback. (Hummingbot's mandatory `build_ext` and Jesse's
pinned out-of-tree Rust wheel are both explicitly things this project will not do.)

## The rules that actually matter

These are not style preferences. A PR that violates one of them will be asked to change
regardless of how good the feature is.

1. **No second implementation of live logic.** If you write a fast path, it must be
   cross-validated against the event engine by a golden-file test. Hummingbot's
   `PositionExecutorSimulator` is the cautionary tale: same configs, different semantics,
   silent drift.
2. **No lookahead.** A decision made at the close of bar *N* fills on bar *N+1*. Data is
   emitted at interval close. If you add a data type, `emit_ts` must be the end of its
   interval. Tests in `tests/test_engine.py` enforce this; add one for anything new.
3. **No global mutable state.** Everything hangs off `EngineContext`. Two backtests must
   be able to run in the same process, concurrently, without interfering.
4. **`Decimal` at the order and ledger boundary, `float`/NumPy everywhere else.** Not
   `Decimal` everywhere (LEAN's mistake, ~20x slower), not float everywhere (VectorBT's
   documented unsolved accumulation hazard).
5. **Optimism must be opt-in and loud.** Touch-fills, same-bar close execution and
   out-of-bar slippage are all flags that default to off. If you add a shortcut that makes
   results look better, it defaults off and it downgrades the `Fidelity` tag.
6. **Every rejection has a named reason.** Add to `RejectReason` rather than returning a
   bare `False`. "Why did this not fill?" must be answerable from `order.explain()`.
7. **Venue quirks are data, not subclasses.** Extend the capability dataclass. Subclass
   only when the *math* genuinely differs (liquidation formulas, inverse contracts).
8. **No behaviour inferred from strings.** `"perpetual" in connector_name.lower()` is how
   Hummingbot decides perp vs spot. Model it explicitly.

## Tests

```bash
pytest -q                     # all
pytest tests/test_engine.py   # engine invariants
ruff check . && ruff format --check .
mypy src/trident
```

New numerical code needs a test that pins the *number*, not just the shape. New fill
logic needs a test that would fail under the naive implementation — see
`test_limit_touch_does_not_fill_by_default` and
`test_market_order_cannot_fill_inside_the_decision_bar` for the pattern. That second test
exists because the first working version of this engine reported +23.78% and Sharpe 1.87;
after fixing the fill timing, the same strategy on the same data returned +6.06% and
Sharpe 0.38. Tests like that are the point of the project.

## Good first contributions

- An indicator, following the `f(view, *params, source=..., sequential=False)` convention
  in `strategy/indicators/core.py`, with a test pinning values against a known reference.
- A venue capability profile in `engine/reality.py` (fee tiers, funding interval,
  liquidation fee, leverage tiers) with a source link for each number.
- A `RejectReason` case that is currently silent.
- Anything in [`ROADMAP.md`](ROADMAP.md) marked `help wanted`.

## Commits and PRs

Conventional-ish commit subjects (`feat:`, `fix:`, `perf:`, `docs:`, `test:`, `refactor:`)
in the imperative mood. Explain *why* in the body, especially when the why is "framework X
does it the other way and here is what that breaks".

PRs should be focused. If you are changing engine semantics, say so explicitly in the
description and show the before/after on `examples/quickstart.py` — semantic changes move
those numbers, and reviewers need to see by how much.

## Reporting a suspected simulation bug

The most valuable issue you can file is "the backtest and reality disagree". Include the
instrument, the fidelity tag, the `order.explain()` output for the order in question, and
the real fill if you have it. `shadow` mode exists to generate exactly this evidence.

## Code of conduct

By participating you agree to the [Code of Conduct](CODE_OF_CONDUCT.md).
