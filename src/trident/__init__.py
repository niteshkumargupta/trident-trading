"""Trident — a crypto trading framework for spot and USDT-M perpetual futures.

One engine loop; backtest, paper and live are the same code path with different handlers.

    from trident import (
        InstrumentId, InstrumentKind, Strategy, run_backtest,
        MemoryFeed, InstrumentRegistry, synthetic_instrument,
    )
"""

from __future__ import annotations

__version__ = "0.1.0"

from trident.core.clock import LiveClock, SimClock, timeframe_ms
from trident.core.enums import (
    CloseType,
    Fidelity,
    InstrumentKind,
    MarginMode,
    OrderType,
    PositionSide,
    RunMode,
    Side,
    SizeType,
    TimeInForce,
    TradingMode,
)
from trident.core.events import Bar, FundingRate, MarkPrice, OrderBook, Slice, Trade
from trident.core.instrument import (
    Instrument,
    InstrumentId,
    InstrumentRegistry,
    LeverageTier,
    synthetic_instrument,
)
from trident.core.orders import Order, OrderRequest
from trident.core.position import ClosedTrade, Portfolio, Position
from trident.engine.feed import MemoryFeed, Synchronizer, bars_from_arrays
from trident.engine.fills import BarFillModel, BookWalkFillModel, FillConfig, LatencyFillModel
from trident.engine.loop import EngineHandlers, run_backtest, run_engine
from trident.engine.results import RunResult
from trident.strategy.base import DataView, Strategy

__all__ = [
    "Bar",
    "BarFillModel",
    "BookWalkFillModel",
    "ClosedTrade",
    "CloseType",
    "DataView",
    "EngineHandlers",
    "Fidelity",
    "FillConfig",
    "FundingRate",
    "Instrument",
    "InstrumentId",
    "InstrumentKind",
    "InstrumentRegistry",
    "LatencyFillModel",
    "LeverageTier",
    "LiveClock",
    "MarginMode",
    "MarkPrice",
    "MemoryFeed",
    "Order",
    "OrderBook",
    "OrderRequest",
    "OrderType",
    "Portfolio",
    "Position",
    "PositionSide",
    "RunMode",
    "RunResult",
    "Side",
    "SimClock",
    "SizeType",
    "Slice",
    "Strategy",
    "Synchronizer",
    "TimeInForce",
    "Trade",
    "TradingMode",
    "bars_from_arrays",
    "run_backtest",
    "run_engine",
    "synthetic_instrument",
    "timeframe_ms",
]
