"""Result collection.

Every ``RunResult`` carries a **fidelity tag** and a **cost provenance** block. A backtest
whose funding was invented is a different claim from one whose funding was measured, and a
result produced by ``BAR_APPROX`` fills is a different claim from one produced by
``L2_QUEUE``. StockSharp's emulator silently synthesizes a spread from tick data; making
that visible is the point.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np

from trident.core.enums import Fidelity, RunMode
from trident.core.events import Millis, iso
from trident.core.orders import Fill, Order
from trident.core.position import ClosedTrade
from trident.metrics.performance import Metrics, compute_metrics


@dataclass(slots=True)
class RunResult:
    mode: RunMode
    fidelity: Fidelity
    start_ts: Millis
    end_ts: Millis
    initial_equity: float
    final_equity: float
    metrics: Metrics
    equity_ts: np.ndarray
    equity: np.ndarray
    trades: list[ClosedTrade]
    fills: list[Fill]
    orders: list[Order]
    funding_report: dict[str, Any] = field(default_factory=dict)
    liquidation_report: dict[str, Any] = field(default_factory=dict)
    stats: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    config_hash: str = ""

    # ------------------------------------------------------------------ reporting

    def summary(self) -> str:
        m = self.metrics
        w = "\n".join(f"  ! {x}" for x in self.warnings)
        lines = [
            f"─ Trident {self.mode.value} ─ fidelity={self.fidelity.label} "
            f"({iso(self.start_ts)} → {iso(self.end_ts)})",
            f"  equity      {self.initial_equity:,.2f} → {self.final_equity:,.2f}"
            f"   ({m.total_return:+.2%})",
            f"  CAGR        {m.cagr:+.2%}      max DD {m.max_drawdown:.2%}"
            f"      underwater {m.max_underwater_ms / 86_400_000:.1f}d",
            f"  Sharpe      {m.sharpe:.2f}        Sortino {m.sortino:.2f}"
            f"       Calmar {m.calmar:.2f}",
            f"  trades      {m.trades}  win {m.win_rate:.1%}  PF {m.profit_factor:.2f}"
            f"  expectancy {m.expectancy:+,.2f}",
            f"  costs       fees {m.total_fees:,.2f}  funding {m.total_funding:,.2f}"
            f"  ({m.fees_pct_of_gross:.1%} of gross)",
            f"  execution   avg slip {m.avg_slippage_bps:+.2f}bps"
            f"  maker {m.maker_fill_ratio:.0%}  liquidations {m.liquidations}",
            f"  exposure    max lev {m.max_leverage_used:.2f}x"
            f"  time in market {m.time_in_market:.0%}",
        ]
        if m.exit_reasons:
            reasons = "  ".join(f"{k}={v}" for k, v in m.exit_reasons.items())
            lines.append(f"  exits       {reasons}")
        if w:
            lines.append(w)
        return "\n".join(lines)

    def to_dict(self) -> dict:
        return {
            "mode": self.mode.value,
            "fidelity": self.fidelity.label,
            "start": iso(self.start_ts),
            "end": iso(self.end_ts),
            "initial_equity": self.initial_equity,
            "final_equity": self.final_equity,
            "metrics": self.metrics.to_dict(),
            "funding": self.funding_report,
            "liquidations": self.liquidation_report,
            "stats": self.stats,
            "warnings": self.warnings,
        }

    def to_json(self, path: str | None = None) -> str:
        s = json.dumps(self.to_dict(), indent=2, default=float)
        if path:
            with open(path, "w") as f:
                f.write(s)
        return s


@dataclass(slots=True)
class ResultCollector:
    """LEAN's ``IResultHandler``. Samples equity, buffers fills, builds the result."""

    mode: RunMode
    sample_every_ms: Millis = 0  # 0 = every slice
    _ts: list[int] = field(default_factory=list)
    _eq: list[float] = field(default_factory=list)
    _lev: list[float] = field(default_factory=list)
    _exp: list[float] = field(default_factory=list)
    _last_sample: int = -1
    fills: list[Fill] = field(default_factory=list)
    orders: list[Order] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def sample(
        self, ts: Millis, equity: float, leverage: float = 0.0, exposure: float = 0.0
    ) -> None:
        if (
            self.sample_every_ms
            and self._last_sample >= 0
            and ts - self._last_sample < self.sample_every_ms
        ):
            return
        self._ts.append(int(ts))
        self._eq.append(float(equity))
        self._lev.append(float(leverage))
        self._exp.append(float(exposure))
        self._last_sample = int(ts)

    def record_fill(self, fill: Fill, order: Order) -> None:
        self.fills.append(fill)

    def record_order(self, order: Order) -> None:
        self.orders.append(order)

    def warn(self, msg: str) -> None:
        if msg not in self.warnings:
            self.warnings.append(msg)

    def finalize(self, ctx, funding=None, liquidation=None) -> RunResult:
        ts = np.asarray(self._ts, dtype=np.float64)
        eq = np.asarray(self._eq, dtype=np.float64)
        pf = ctx.portfolio

        fr = funding.report() if funding is not None else {}
        lr = liquidation.report() if liquidation is not None else {}

        if fr.get("estimated_fraction", 0) > 0:
            self.warn(
                f"{fr['estimated_settlements']} of {fr['settlements']} funding settlements used a "
                "fallback rate — download funding_rate history for an honest result"
            )
        if ctx.fidelity <= Fidelity.BAR_APPROX:
            self.warn(
                "fills modelled from OHLC only (BAR_APPROX): no queue position, no book "
                "depth. Treat maker-heavy results with suspicion."
            )
        if lr.get("count", 0):
            self.warn(f"{lr['count']} position(s) were liquidated")

        metrics = compute_metrics(
            ts,
            eq,
            trades=pf.closed_trades,
            fees=float(pf.total_fees),
            funding=float(pf.total_funding),
            liquidations=int(lr.get("count", 0)),
            leverage_series=np.asarray(self._lev),
            exposure_series=np.asarray(self._exp),
            fills=self.fills,
        )

        return RunResult(
            mode=self.mode,
            fidelity=ctx.fidelity,
            start_ts=int(ts[0]) if ts.size else 0,
            end_ts=int(ts[-1]) if ts.size else 0,
            initial_equity=float(pf.initial_equity),
            final_equity=float(eq[-1]) if eq.size else float(pf.equity),
            metrics=metrics,
            equity_ts=ts,
            equity=eq,
            trades=list(pf.closed_trades),
            fills=self.fills,
            orders=self.orders,
            funding_report=fr,
            liquidation_report=lr,
            stats=asdict(ctx.stats),
            warnings=self.warnings,
        )
