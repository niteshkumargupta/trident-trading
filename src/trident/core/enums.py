"""Enumerations for the Trident domain model.

Design notes
------------
* ``StrEnum`` throughout so values serialize to readable JSON/Parquet without a codec.
* Every terminal state has a *name*. Hummingbot's 10-member ``CloseType`` is the reason
  you can attribute PnL by exit reason for free; we extend it with perp-specific reasons.
* Rejection reasons are a closed vocabulary (VectorBT's ``OrderStatusInfo`` is the right
  idea, extended with the margin/perp cases it lacks).
"""

from __future__ import annotations

from enum import IntEnum, StrEnum, auto


class InstrumentKind(StrEnum):
    SPOT = "spot"
    PERP = "perp"          # USDT-M / USDC-M linear perpetual
    FUTURE = "future"      # dated
    INVERSE_PERP = "inverse_perp"

    @property
    def is_contract(self) -> bool:
        return self in (InstrumentKind.PERP, InstrumentKind.FUTURE, InstrumentKind.INVERSE_PERP)

    @property
    def is_linear(self) -> bool:
        return self in (InstrumentKind.PERP, InstrumentKind.FUTURE)


class Side(StrEnum):
    BUY = "buy"
    SELL = "sell"

    @property
    def sign(self) -> int:
        return 1 if self is Side.BUY else -1

    def opposite(self) -> Side:
        return Side.SELL if self is Side.BUY else Side.BUY


class PositionSide(StrEnum):
    LONG = "long"
    SHORT = "short"
    FLAT = "flat"


class PositionMode(StrEnum):
    ONE_WAY = "one_way"
    HEDGE = "hedge"


class MarginMode(StrEnum):
    NONE = "none"          # spot
    ISOLATED = "isolated"
    CROSS = "cross"


class OrderType(StrEnum):
    MARKET = "market"
    LIMIT = "limit"
    STOP_MARKET = "stop_market"
    STOP_LIMIT = "stop_limit"
    TAKE_PROFIT_MARKET = "take_profit_market"
    TAKE_PROFIT_LIMIT = "take_profit_limit"
    TRAILING_STOP = "trailing_stop"

    @property
    def is_trigger(self) -> bool:
        return self in (
            OrderType.STOP_MARKET,
            OrderType.STOP_LIMIT,
            OrderType.TAKE_PROFIT_MARKET,
            OrderType.TAKE_PROFIT_LIMIT,
            OrderType.TRAILING_STOP,
        )

    @property
    def has_limit_price(self) -> bool:
        return self in (OrderType.LIMIT, OrderType.STOP_LIMIT, OrderType.TAKE_PROFIT_LIMIT)


class TimeInForce(StrEnum):
    GTC = "gtc"
    IOC = "ioc"
    FOK = "fok"
    GTD = "gtd"
    POST_ONLY = "post_only"   # a.k.a. ALO/GTX; reject if it would cross


class TriggerPriceType(StrEnum):
    MARK = "mark"
    LAST = "last"
    INDEX = "index"


class OrderStatus(StrEnum):
    #: created locally, not yet acknowledged by the venue
    PENDING = "pending"
    OPEN = "open"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELED = "canceled"
    REJECTED = "rejected"
    EXPIRED = "expired"
    #: submit request failed in a way that does not tell us whether it landed.
    #: The reconciler MUST resolve this by client_order_id before anything else happens.
    UNKNOWN = "unknown"

    @property
    def is_terminal(self) -> bool:
        return self in (
            OrderStatus.FILLED,
            OrderStatus.CANCELED,
            OrderStatus.REJECTED,
            OrderStatus.EXPIRED,
        )

    @property
    def is_live(self) -> bool:
        return self in (OrderStatus.PENDING, OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED)


class RejectReason(StrEnum):
    """Closed vocabulary. Never reject without one."""

    NONE = "none"
    MIN_QTY = "min_qty"
    MAX_QTY = "max_qty"
    MIN_NOTIONAL = "min_notional"
    MAX_NOTIONAL = "max_notional"
    PRICE_OUT_OF_BOUNDS = "price_out_of_bounds"
    TICK_SIZE = "tick_size"
    SIZE_ZERO_AFTER_ROUNDING = "size_zero_after_rounding"
    INSUFFICIENT_CASH = "insufficient_cash"
    INSUFFICIENT_MARGIN = "insufficient_margin"
    REDUCE_ONLY_VIOLATION = "reduce_only_violation"
    POST_ONLY_WOULD_CROSS = "post_only_would_cross"
    MAX_LEVERAGE = "max_leverage"
    RISK_VETO = "risk_veto"
    NOT_WARMED_UP = "not_warmed_up"
    TRADING_MODE = "trading_mode"
    MARKET_CLOSED = "market_closed"
    LIQUIDATED = "liquidated"
    UNSUPPORTED = "unsupported"
    VENUE_REJECT = "venue_reject"
    SLIPPAGE_OUT_OF_BAR = "slippage_out_of_bar"


class Liquidity(StrEnum):
    """How a fill actually happened — this, not the order type, selects the fee."""

    MAKER = "maker"
    TAKER = "taker"


class CloseType(StrEnum):
    """Why a position/executor ended. Enables PnL attribution by exit reason."""

    TAKE_PROFIT = "take_profit"
    STOP_LOSS = "stop_loss"
    TRAILING_STOP = "trailing_stop"
    TIME_LIMIT = "time_limit"
    SIGNAL = "signal"
    ROI = "roi"
    EARLY_STOP = "early_stop"
    RISK_VETO = "risk_veto"
    LIQUIDATED = "liquidated"
    INSUFFICIENT_BALANCE = "insufficient_balance"
    EXPIRED = "expired"
    FAILED = "failed"
    COMPLETED = "completed"
    #: executor died with residual exposure; a durable store owns the position now
    POSITION_HOLD = "position_hold"
    END_OF_DATA = "end_of_data"


class SizeType(StrEnum):
    """VectorBT's cascade. Everything reduces to a signed base amount."""

    AMOUNT = "amount"                 # base units
    NOTIONAL = "notional"             # quote units
    PERCENT_EQUITY = "percent_equity"
    PERCENT_FREE = "percent_free"
    TARGET_AMOUNT = "target_amount"
    TARGET_NOTIONAL = "target_notional"
    TARGET_PERCENT = "target_percent"
    RISK_FRACTION = "risk_fraction"   # size from stop distance + risk budget


class RunMode(StrEnum):
    BACKTEST = "backtest"
    PAPER = "paper"
    LIVE = "live"
    REPLAY = "replay"
    SHADOW = "shadow"

    @property
    def is_simulated_execution(self) -> bool:
        return self in (RunMode.BACKTEST, RunMode.PAPER, RunMode.REPLAY)


class TradingMode(StrEnum):
    """Runtime kill-switch (StockSharp)."""

    FULL = "full"
    REDUCE_ONLY = "reduce_only"
    CANCEL_ONLY = "cancel_only"
    LONG_ONLY = "long_only"
    SHORT_ONLY = "short_only"
    DISABLED = "disabled"


class Fidelity(IntEnum):
    """How much the simulated fills can be trusted. Stamped on every RunResult.

    Higher is better. A result must never be reported without one.
    """

    BAR_APPROX = 10       # OHLC only
    BAR_DETAIL = 20       # OHLC + finer intrabar bars
    TAPE = 30             # trade prints
    L2_TOUCH = 40         # L2 book, fill on touch
    L2_QUEUE = 50         # L2 book + queue position estimate
    LIVE = 100            # real venue fills

    @property
    def label(self) -> str:
        return self.name


class DataKind(StrEnum):
    OHLCV = "ohlcv"
    TRADES = "trades"
    BOOK = "book"
    FUNDING_RATE = "funding_rate"
    MARK_PRICE = "mark_price"
    INDEX_PRICE = "index_price"
    OPEN_INTEREST = "open_interest"
    LIQUIDATIONS = "liquidations"


class EventPriority(IntEnum):
    """Intra-slice ordering. Lower runs first. Pessimistic by construction."""

    FUNDING = auto()
    LIQUIDATION = auto()
    STOP_LOSS = auto()
    TAKE_PROFIT = auto()
    RESTING_LIMIT = auto()
    NEW_ORDER = auto()
