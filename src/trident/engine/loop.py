"""The engine loop. There is exactly one.

Backtest, paper, live, replay and shadow differ only in which handlers are constructed —
LEAN's handler-swap, with explicit typed factories instead of string→type reflection.

The step ordering is not arbitrary. It is LEAN's ordering with two perp-specific
insertions:

    1. mark to market            equity must reflect this slice before anything reads it
    2. funding settlement        you pay on the position you held INTO the settlement
    3. process fills             before user code, so the strategy sees reality
    4. liquidation check         after fills; a fill can push you under maintenance
    5. scheduled callbacks
    6. strategy.on_slice         user code
    7. framework pipeline        alpha -> portfolio -> risk -> execution
    8. process fills again       so orders submitted this slice can fill this slice
    9. sample equity
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from decimal import Decimal

from trident.core.clock import SimClock
from trident.core.enums import Fidelity, MarginMode, RunMode, TradingMode
from trident.core.errors import StrategyError
from trident.core.instrument import InstrumentRegistry
from trident.core.money import dec
from trident.core.position import Portfolio
from trident.engine.context import EngineContext
from trident.engine.execution import SimulatedExecution
from trident.engine.feed import MemoryFeed, Synchronizer
from trident.engine.fills import BarFillModel, BookWalkFillModel, FillConfig
from trident.engine.funding import FundingEngine
from trident.engine.liquidation import LiquidationEngine
from trident.engine.results import ResultCollector, RunResult
from trident.strategy.base import Strategy


@dataclass(slots=True)
class EngineHandlers:
    """The swappable bundle. Built by explicit factories, never by name lookup."""

    ctx: EngineContext
    synchronizer: Synchronizer
    execution: object
    results: ResultCollector
    funding: FundingEngine
    liquidation: LiquidationEngine
    risk: object | None = None

    @staticmethod
    def backtest(
        feed: MemoryFeed,
        registry: InstrumentRegistry,
        *,
        initial_cash: Decimal | float = 10_000,
        base_currency: str = "USDT",
        fill_config: FillConfig | None = None,
        leverage: Decimal | float = 1,
        margin_mode: MarginMode = MarginMode.ISOLATED,
        pulse_ms: int | None = None,
        fallback_funding_rate: Decimal | float = 0,
        slippage_bps: float = 1.0,
        sample_every_ms: int = 0,
    ) -> EngineHandlers:
        feed.finalize()
        pf = Portfolio(registry=registry, base_currency=base_currency)
        pf.fund(base_currency, dec(initial_cash))
        ctx = EngineContext(
            mode=RunMode.BACKTEST,
            registry=registry,
            portfolio=pf,
            clock=SimClock(),
            fill_config=fill_config or FillConfig(),
            fidelity=Fidelity.LIVE,  # downgraded by whatever actually fills
        )
        for iid in registry.ids():
            inst = registry.get(iid)
            if inst.is_contract:
                ctx.set_leverage(iid, dec(leverage))
                ctx.set_margin_mode(iid, margin_mode)

        execution = SimulatedExecution(
            ctx=ctx,
            bar_model=BarFillModel(slippage_bps=slippage_bps),
            book_model=BookWalkFillModel(),
        )
        results = ResultCollector(mode=RunMode.BACKTEST, sample_every_ms=sample_every_ms)
        execution.on_fill = results.record_fill
        execution.on_reject = results.record_order

        funding = FundingEngine(ctx=ctx, fallback_rate=dec(fallback_funding_rate))
        liquidation = LiquidationEngine(ctx=ctx, execution=execution)

        return EngineHandlers(
            ctx=ctx,
            synchronizer=Synchronizer(feed=feed, pulse_ms=pulse_ms),
            execution=execution,
            results=results,
            funding=funding,
            liquidation=liquidation,
        )


async def _dispatch_fills(fills, h: EngineHandlers, strategy: Strategy) -> None:
    """Fills reach the strategy through one path in every mode."""
    for f in fills:
        order = h.execution.order_by_id(f.order_id)
        await strategy.on_fill(f, order)
        if order is not None and order.is_done:
            await strategy.on_order_event(order)


async def run_engine(h: EngineHandlers, strategy: Strategy) -> RunResult:
    ctx = h.ctx
    strategy.ctx = ctx
    strategy.execution = h.execution

    if isinstance(ctx.clock, SimClock):
        pass  # advanced by the frontier below

    await strategy.on_start()

    n_trades_seen = 0
    for sl in h.synchronizer.stream():
        if isinstance(ctx.clock, SimClock):
            ctx.clock.set(sl.ts)
        ctx.last_slice = sl
        ctx.stats.slices += 1

        # 1. mark to market
        if sl.marks:
            ctx.portfolio.set_marks(sl.marks)

        # 2. funding
        await h.funding.scan(sl.ts, sl)

        # 3. fills, before user code
        await _dispatch_fills(await h.execution.process_pending(sl), h, strategy)

        # 4. liquidation
        await h.liquidation.check(sl)

        # 5. scheduled work
        await ctx.scheduler.set_time(sl.ts)

        if sl.has_data:
            touched = strategy._ingest(sl)
            ctx.warmed_up = strategy.is_warmed_up

            # 6. user code
            try:
                await strategy.on_slice(sl)
                for iid in touched:
                    await strategy.on_bar(iid, strategy.view(iid), sl)
            except StrategyError:
                ctx.stats.strategy_errors += 1
                if ctx.mode is RunMode.LIVE:
                    ctx.trading_mode = TradingMode.REDUCE_ONLY
                    h.results.warn("strategy raised in live mode -> switched to reduce_only")
                else:
                    raise

            # 8. fills again, so this slice's orders can fill this slice
            await _dispatch_fills(await h.execution.process_pending(sl), h, strategy)

        # notify closed trades
        trades = ctx.portfolio.closed_trades
        while n_trades_seen < len(trades):
            await strategy.on_trade_closed(trades[n_trades_seen])
            n_trades_seen += 1

        # 9. sample
        h.results.sample(
            sl.ts,
            float(ctx.portfolio.equity),
            float(ctx.portfolio.leverage_used()),
            float(ctx.portfolio.gross_exposure()),
        )

    await strategy.on_stop()
    # The result carries EVERY order, not just the rejected ones. "Why did this not fill?"
    # is unanswerable from a log that only kept the failures.
    h.results.orders = list(h.execution.all_orders)
    return h.results.finalize(ctx, funding=h.funding, liquidation=h.liquidation)


def run_backtest(
    strategy: Strategy,
    feed: MemoryFeed,
    registry: InstrumentRegistry,
    **kwargs,
) -> RunResult:
    """Synchronous convenience wrapper."""
    h = EngineHandlers.backtest(feed, registry, **kwargs)
    return asyncio.run(run_engine(h, strategy))
