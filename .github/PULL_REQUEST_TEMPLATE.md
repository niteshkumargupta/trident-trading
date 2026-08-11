## What and why

<!-- What does this change, and why is it the right change? If a reference framework does
     it differently, say which and what their approach breaks. -->

## Engine semantics

- [ ] This PR does **not** change engine semantics
- [ ] This PR **does** change engine semantics — before/after numbers from
      `python examples/quickstart.py` are below

<!--
before:  equity 10,000.00 -> 10,606.41  Sharpe 0.38  trades 66
after:   ...
-->

## Checklist

- [ ] `pytest -q` passes
- [ ] `ruff check . && ruff format --check .` passes
- [ ] New numerical code has a test that pins the **number**, not just the shape
- [ ] No lookahead introduced (decisions at close of bar N fill on bar N+1)
- [ ] No new global mutable state; everything hangs off `EngineContext`
- [ ] Any new optimism (touch fills, same-bar close, out-of-bar slippage) defaults **off**
      and downgrades the `Fidelity` tag
- [ ] Any new rejection path has a named `RejectReason`
- [ ] Docs updated if behaviour changed
