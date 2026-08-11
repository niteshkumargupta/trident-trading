"""Exception hierarchy.

Split on the same axis ccxt uses, because that split is the whole point: transient
failures are retryable, semantic failures are not. Everything a venue adapter raises must
land in one of these two branches so the retry policy is a single ``except``.
"""

from __future__ import annotations


class TridentError(Exception):
    """Base."""


# ----------------------------------------------------------------- configuration / usage


class ConfigError(TridentError): ...


class DataError(TridentError): ...


class DataGapError(DataError):
    def __init__(self, instrument: str, start_ms: int, end_ms: int, dataset: str = "ohlcv"):
        from trident.core.events import iso

        self.instrument, self.start_ms, self.end_ms, self.dataset = (
            instrument,
            start_ms,
            end_ms,
            dataset,
        )
        super().__init__(
            f"missing {dataset} for {instrument} between {iso(start_ms)} and {iso(end_ms)}; "
            f"run: trident download --instrument {instrument} "
            f"--start {iso(start_ms)[:10]} --end {iso(end_ms)[:10]}"
        )


class LookaheadError(DataError):
    """Raised when a component observes data stamped after the current engine time.

    This is a bug in the framework or in a tool, never something to catch and continue.
    """


class InsufficientDataError(DataError): ...


# ----------------------------------------------------------------- engine / strategy


class EngineError(TridentError): ...


class StrategyError(TridentError):
    """Wraps any exception raised by user strategy code, with context attached."""

    def __init__(self, callback: str, original: BaseException, context: str = ""):
        self.callback, self.original, self.context = callback, original, context
        super().__init__(f"{callback} raised {type(original).__name__}: {original} {context}")


class RiskVeto(TridentError):
    def __init__(self, rule: str, detail: str = ""):
        self.rule, self.detail = rule, detail
        super().__init__(f"risk veto [{rule}] {detail}")


class LiquidationEvent(TridentError):
    """Not really an error — carried through the engine as a control signal."""


# ----------------------------------------------------------------- venue


class VenueError(TridentError):
    """Semantic failure. DO NOT retry."""


class AuthError(VenueError): ...


class NotSupported(VenueError): ...


class BadSymbol(VenueError): ...


class InvalidOrder(VenueError): ...


class InsufficientFunds(VenueError): ...


class OrderNotFound(VenueError):
    """Benign on cancel: treat as already gone."""


class TransientError(TridentError):
    """Transport failure. Retry with backoff."""


class NetworkError(TransientError): ...


class RateLimited(TransientError): ...


class VenueUnavailable(TransientError): ...


class RequestTimeoutError(TransientError):
    """Dangerous on submit: the order may have landed. Reconcile, never blind-retry."""


class ChecksumError(TransientError):
    """Order book desync. Resnapshot."""


RETRYABLE: tuple[type[BaseException], ...] = (TransientError,)
FATAL: tuple[type[BaseException], ...] = (VenueError, ConfigError)
