"""Performance metrics.

Correctness notes, because most frameworks get at least one of these wrong:

* Crypto trades 365 days a year, not 252. Jesse gets this right; most equity-derived
  libraries do not.
* Annualization uses the **actual bar frequency**, derived from the equity curve
  timestamps, not an assumed daily sampling.
* Sortino uses true downside deviation (RMS of negative returns), not
  ``sum(r)/std(r<0)/sqrt(n)`` — TradeMaster's ``sor`` is not Sortino, and its ``cr`` is
  not Calmar.
* Calmar is ``CAGR / MaxDD``.
* Every ratio returns ``nan`` rather than a fabricated 0 when it is undefined.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field

import numpy as np

MS_PER_YEAR = 365 * 24 * 3_600_000


@dataclass(slots=True)
class Metrics:
    # returns
    total_return: float = float("nan")
    cagr: float = float("nan")
    #: geometric mean return per bar
    mean_return: float = float("nan")
    volatility: float = float("nan")

    # risk-adjusted
    sharpe: float = float("nan")
    sortino: float = float("nan")
    calmar: float = float("nan")
    omega: float = float("nan")
    tail_ratio: float = float("nan")
    ulcer_index: float = float("nan")
    serenity: float = float("nan")

    # drawdown
    max_drawdown: float = float("nan")
    max_drawdown_duration_ms: int = 0
    max_underwater_ms: int = 0
    avg_drawdown: float = float("nan")

    # trades
    trades: int = 0
    win_rate: float = float("nan")
    long_win_rate: float = float("nan")
    short_win_rate: float = float("nan")
    profit_factor: float = float("nan")
    expectancy: float = float("nan")
    avg_win: float = float("nan")
    avg_loss: float = float("nan")
    largest_win: float = float("nan")
    largest_loss: float = float("nan")
    max_win_streak: int = 0
    max_loss_streak: int = 0
    avg_trade_duration_ms: int = 0
    turnover: float = float("nan")

    # costs — the part that decides whether a strategy survives contact with reality
    total_fees: float = 0.0
    total_funding: float = 0.0
    fees_pct_of_gross: float = float("nan")
    avg_slippage_bps: float = float("nan")
    maker_fill_ratio: float = float("nan")

    # exposure
    max_leverage_used: float = float("nan")
    avg_leverage_used: float = float("nan")
    time_in_market: float = float("nan")
    liquidations: int = 0

    exit_reasons: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


def _returns(equity: np.ndarray) -> np.ndarray:
    if equity.size < 2:
        return np.empty(0)
    prev = equity[:-1]
    with np.errstate(divide="ignore", invalid="ignore"):
        r = np.where(prev > 0, equity[1:] / prev - 1.0, 0.0)
    return np.nan_to_num(r, nan=0.0, posinf=0.0, neginf=0.0)


def _bars_per_year(ts: np.ndarray) -> float:
    if ts.size < 2:
        return float("nan")
    dt = float(np.median(np.diff(ts)))
    return MS_PER_YEAR / dt if dt > 0 else float("nan")


def drawdown_series(equity: np.ndarray) -> np.ndarray:
    peak = np.maximum.accumulate(equity)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(peak > 0, (peak - equity) / peak, 0.0)


def compute_metrics(
    ts: np.ndarray,
    equity: np.ndarray,
    trades: list | None = None,
    *,
    fees: float = 0.0,
    funding: float = 0.0,
    liquidations: int = 0,
    leverage_series: np.ndarray | None = None,
    exposure_series: np.ndarray | None = None,
    fills: list | None = None,
    risk_free: float = 0.0,
) -> Metrics:
    m = Metrics()
    ts = np.asarray(ts, dtype=np.float64)
    equity = np.asarray(equity, dtype=np.float64)
    if equity.size < 2:
        return m

    r = _returns(equity)
    bpy = _bars_per_year(ts)
    span_ms = float(ts[-1] - ts[0])
    years = span_ms / MS_PER_YEAR if span_ms > 0 else float("nan")

    m.total_return = float(equity[-1] / equity[0] - 1.0) if equity[0] > 0 else float("nan")
    if years and years > 0 and equity[0] > 0 and equity[-1] > 0:
        m.cagr = float((equity[-1] / equity[0]) ** (1.0 / years) - 1.0)
    m.mean_return = float(np.mean(r))
    m.volatility = float(np.std(r, ddof=1)) if r.size > 1 else float("nan")

    if m.volatility and m.volatility > 0 and bpy == bpy:
        excess = m.mean_return - risk_free / bpy
        m.sharpe = float(excess / m.volatility * math.sqrt(bpy))
    downside = r[r < 0]
    if downside.size > 1:
        dd_dev = float(np.sqrt(np.mean(downside**2)))
        if dd_dev > 0 and bpy == bpy:
            m.sortino = float(m.mean_return / dd_dev * math.sqrt(bpy))

    dds = drawdown_series(equity)
    m.max_drawdown = float(np.max(dds)) if dds.size else float("nan")
    m.avg_drawdown = float(np.mean(dds[dds > 0])) if np.any(dds > 0) else 0.0
    m.ulcer_index = float(np.sqrt(np.mean(dds**2))) * 100.0
    if m.max_drawdown and m.max_drawdown > 0 and m.cagr == m.cagr:
        m.calmar = float(m.cagr / m.max_drawdown)
    if m.ulcer_index > 0 and m.cagr == m.cagr:
        m.serenity = float(m.cagr / (m.ulcer_index / 100.0))

    m.max_drawdown_duration_ms, m.max_underwater_ms = _drawdown_durations(ts, equity)

    gains, losses = r[r > 0], r[r < 0]
    if losses.size and gains.size:
        m.omega = float(gains.sum() / abs(losses.sum()))
    if r.size >= 20:
        hi, lo = np.percentile(r, 95), np.percentile(r, 5)
        if lo != 0:
            m.tail_ratio = float(abs(hi / lo))

    if trades:
        _trade_metrics(m, trades)
    if fills:
        _fill_metrics(m, fills)

    m.total_fees = float(fees)
    m.total_funding = float(funding)
    m.liquidations = int(liquidations)
    gross = abs(float(equity[-1] - equity[0])) + abs(fees) + abs(funding)
    if gross > 0:
        m.fees_pct_of_gross = float((abs(fees) + abs(funding)) / gross)

    if leverage_series is not None and len(leverage_series):
        lv = np.asarray(leverage_series, dtype=np.float64)
        m.max_leverage_used = float(np.nanmax(lv))
        m.avg_leverage_used = float(np.nanmean(lv))
    if exposure_series is not None and len(exposure_series):
        ex = np.asarray(exposure_series, dtype=np.float64)
        m.time_in_market = float(np.mean(ex > 0))
        if equity.size == ex.size and years and years > 0:
            m.turnover = float(np.sum(np.abs(np.diff(ex))) / np.mean(equity) / years)
    return m


def _drawdown_durations(ts: np.ndarray, equity: np.ndarray) -> tuple[int, int]:
    peak = equity[0]
    peak_ts = ts[0]
    longest_recovery = 0
    longest_underwater = 0
    underwater_start = None
    for t, e in zip(ts, equity, strict=True):
        if e >= peak:
            if underwater_start is not None:
                longest_recovery = max(longest_recovery, int(t - underwater_start))
                longest_underwater = max(longest_underwater, int(t - underwater_start))
                underwater_start = None
            peak, peak_ts = e, t
        elif underwater_start is None:
            underwater_start = peak_ts
    if underwater_start is not None:
        longest_underwater = max(longest_underwater, int(ts[-1] - underwater_start))
    return longest_recovery, longest_underwater


def _trade_metrics(m: Metrics, trades: list) -> None:
    pnls = np.array([float(t.net_pnl) for t in trades], dtype=np.float64)
    m.trades = len(trades)
    if not m.trades:
        return
    wins, losses = pnls[pnls > 0], pnls[pnls < 0]
    m.win_rate = float(wins.size / m.trades)
    m.avg_win = float(wins.mean()) if wins.size else 0.0
    m.avg_loss = float(losses.mean()) if losses.size else 0.0
    m.largest_win = float(pnls.max())
    m.largest_loss = float(pnls.min())
    m.expectancy = float(pnls.mean())
    if losses.size and abs(losses.sum()) > 0:
        m.profit_factor = float(wins.sum() / abs(losses.sum()))
    elif wins.size:
        m.profit_factor = float("inf")

    longs = [t for t in trades if getattr(t.side, "value", str(t.side)) == "long"]
    shorts = [t for t in trades if getattr(t.side, "value", str(t.side)) == "short"]
    if longs:
        m.long_win_rate = sum(1 for t in longs if t.net_pnl > 0) / len(longs)
    if shorts:
        m.short_win_rate = sum(1 for t in shorts if t.net_pnl > 0) / len(shorts)

    m.max_win_streak, m.max_loss_streak = _streaks(pnls)
    durations = np.array([t.duration_ms for t in trades], dtype=np.float64)
    m.avg_trade_duration_ms = int(durations.mean()) if durations.size else 0

    counts: dict[str, int] = {}
    for t in trades:
        k = getattr(t.close_type, "value", str(t.close_type))
        counts[k] = counts.get(k, 0) + 1
    m.exit_reasons = dict(sorted(counts.items(), key=lambda kv: -kv[1]))


def _streaks(pnls: np.ndarray) -> tuple[int, int]:
    best = worst = cur_w = cur_l = 0
    for p in pnls:
        if p > 0:
            cur_w, cur_l = cur_w + 1, 0
            best = max(best, cur_w)
        elif p < 0:
            cur_l, cur_w = cur_l + 1, 0
            worst = max(worst, cur_l)
        else:
            cur_w = cur_l = 0
    return best, worst


def _fill_metrics(m: Metrics, fills: list) -> None:
    if not fills:
        return
    slips = np.array([f.slippage_bps for f in fills], dtype=np.float64)
    m.avg_slippage_bps = float(np.nanmean(slips))
    maker = sum(1 for f in fills if getattr(f.liquidity, "value", "") == "maker")
    m.maker_fill_ratio = maker / len(fills)


def deflated_sharpe(sharpe: float, n_trials: int, n_obs: int,
                    skew: float = 0.0, kurtosis: float = 3.0) -> float:
    """Bailey & Lopez de Prado's Deflated Sharpe Ratio.

    A Sharpe of 2.0 found after 500 configurations is not a Sharpe of 2.0. Reported by
    default alongside every optimization result.
    """
    from statistics import NormalDist

    if n_trials < 2 or n_obs < 2:
        return float("nan")
    nd = NormalDist()
    euler = 0.5772156649
    e_max = (1 - euler) * nd.inv_cdf(1 - 1 / n_trials) + euler * nd.inv_cdf(
        1 - 1 / (n_trials * math.e)
    )
    denom = math.sqrt(
        max(1e-12, 1 - skew * sharpe + (kurtosis - 1) / 4 * sharpe**2)
    )
    z = (sharpe - e_max) * math.sqrt(n_obs - 1) / denom
    return nd.cdf(z)
