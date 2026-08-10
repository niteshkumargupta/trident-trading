"""The engine context — an explicit object passed down, never a global.

Freqtrade keeps backtest state in ``LocalTrade`` class variables; Jesse has a module-level
``store``/``router``/``config``; Hummingbot reaches ``MarketsRecorder.get_instance()`` from
inside domain code. All three are non-reentrant as a result: you cannot run two backtests
in one process, and ``reset()`` hacks proliferate. ``EngineContext`` is the fix.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from trident.core.clock import Clock, Scheduler, SimClock
from trident.core.enums import Fidelity, MarginMode, RunMode, TradingMode
from trident.core.events import Millis, Slice
from trident.core.instrument import Instrument, InstrumentId, InstrumentRegistry
from trident.core.money import ONE
from trident.core.position import Portfolio
from trident.engine.fills import FillConfig
from trident.engine.reality import VenueRules, rules_for


@dataclass(slots=True)
class RunStats:
    slices: int = 0
    orders_submitted: int = 0
    orders_rejected: int = 0
    fills: int = 0
    funding_events: int = 0
    liquidations: int = 0
    risk_vetoes: int = 0
    strategy_errors: int = 0


@dataclass(slots=True)
class EngineContext:
    mode: RunMode
    registry: InstrumentRegistry
    portfolio: Portfolio
    clock: Clock = field(default_factory=SimClock)
    scheduler: Scheduler = field(default_factory=Scheduler)
    fill_config: FillConfig = field(default_factory=FillConfig)
    trading_mode: TradingMode = TradingMode.FULL
    fidelity: Fidelity = Fidelity.BAR_APPROX
    stats: RunStats = field(default_factory=RunStats)
    #: per-venue rule bundles, resolved lazily
    _rules: dict[str, VenueRules] = field(default_factory=dict)
    #: default leverage and margin mode per instrument, set by the strategy or config
    leverage: dict[InstrumentId, Decimal] = field(default_factory=dict)
    margin_mode: dict[InstrumentId, MarginMode] = field(default_factory=dict)
    #: latest slice, for models that need context outside the fill path
    last_slice: Slice | None = None
    warmed_up: bool = False
    extras: dict[str, Any] = field(default_factory=dict)

    # ------------------------------------------------------------------ accessors

    @property
    def now(self) -> Millis:
        return self.clock.now()

    def rules(self, exchange: str) -> VenueRules:
        r = self._rules.get(exchange)
        if r is None:
            r = rules_for(exchange)
            self._rules[exchange] = r
        return r

    def rules_for_instrument(self, iid: InstrumentId) -> VenueRules:
        return self.rules(iid.exchange)

    def instrument(self, iid: InstrumentId) -> Instrument:
        return self.registry.get(iid)

    def leverage_for(self, iid: InstrumentId) -> Decimal:
        return self.leverage.get(iid, self.portfolio.position(iid).leverage or ONE)

    def margin_mode_for(self, iid: InstrumentId) -> MarginMode:
        if not self.registry.get(iid).is_contract:
            return MarginMode.NONE
        return self.margin_mode.get(iid, MarginMode.ISOLATED)

    def set_leverage(self, iid: InstrumentId, lev: Decimal) -> None:
        inst = self.registry.get(iid)
        lev = min(Decimal(lev), inst.max_leverage)
        self.leverage[iid] = lev
        self.portfolio.position(iid).leverage = lev

    def set_margin_mode(self, iid: InstrumentId, mode: MarginMode) -> None:
        self.margin_mode[iid] = mode
        self.portfolio.position(iid).margin_mode = mode

    def downgrade_fidelity(self, f: Fidelity) -> None:
        """Fidelity is the minimum across everything that contributed to the run."""
        if f < self.fidelity:
            self.fidelity = f
