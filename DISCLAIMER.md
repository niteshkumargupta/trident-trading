# Disclaimer

**Trident is research software. It is not financial advice, and it is not a product that
makes money.**

Read this before you connect an API key.

## No warranty

Trident is provided "as is" under the MIT License, without warranty of any kind. The
authors and contributors accept **no liability** for any loss — financial or otherwise —
arising from the use of this software. See [`LICENSE`](LICENSE).

## Trading leveraged perpetual futures can lose you more than you deposit

This framework is built for USDT-M perpetual futures with leverage, cross margin and
liquidation. Those instruments are designed to be able to take your entire position, and
under cross margin your entire account. Funding costs accrue whether you are right or
wrong. Exchanges can and do halt trading, reject orders, deleverage positions
automatically (ADL), and go offline during exactly the volatility you were positioned for.

Never deploy capital you cannot afford to lose entirely.

## A backtest is not a prediction

Trident goes further than most frameworks to make simulated results honest — strict
penetration for limit fills, bar-clamped slippage, volume participation caps, real funding
rates settled at real timestamps, tiered maintenance margin, and liquidation marked on
mark price. **This still does not make a backtest predictive.** It makes it *less
dishonest*.

Every `RunResult` carries a **fidelity tag** (`BAR_APPROX`, `TAPE`, `L2_TOUCH`,
`L2_QUEUE`) and a cost-provenance block telling you which funding settlements were
measured and which were estimated. Those are there so you can calibrate your scepticism.
Use them. A result tagged `BAR_APPROX` has no queue model and no book depth; treat any
maker-heavy strategy validated only at that fidelity as unvalidated.

Known things a backtest cannot capture, no matter how good the simulator: exchange
downtime, API rate-limit bans, withdrawal freezes, order rejections under stress, adverse
selection against you as a maker, market impact beyond your calibration range, regime
change, and the fact that you selected this strategy *because* it looked good on this
data.

## Overfitting is the default outcome

If you optimize parameters over a dataset and report the best result, you have measured
the best of your noise. Trident ships purged walk-forward validation, Probability of
Backtest Overfitting and the Deflated Sharpe Ratio for this reason. Reporting a Sharpe
without reporting how many configurations you tried is not a claim about a strategy; it is
a claim about a search.

## Paper trade first, then trade small, then scale

The intended path is: backtest → walk-forward validate → paper trade on live data →
`shadow` mode (real fills alongside simulated fills, diffed in bps) → small live size →
scale. Skipping steps has one predictable outcome.

## Regulatory and exchange terms

You are responsible for complying with the laws of your jurisdiction and with the terms of
service of any exchange you connect to, including rules on automated trading, API usage,
market manipulation, wash trading, self-trade prevention, and tax reporting. Some
jurisdictions restrict or prohibit retail access to leveraged crypto derivatives entirely.

## Security

Never commit API keys. Use keys with **trading permission only** — never withdrawal
permission — and IP-allowlist them where the exchange supports it. See
[`SECURITY.md`](SECURITY.md).
