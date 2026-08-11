"""Instrument identity and venue metadata.

``InstrumentId`` is four fields, not a bit-packed universal identifier. LEAN's
``SecurityIdentifier`` packs market/type/expiry/strike into 12 bytes because equity options
demanded it; crypto needs ``(exchange, base, quote, kind)`` and nothing more.

``Instrument`` carries the venue constraints that must be **stored with the trade**, not
looked up live. When Binance changes a tick size, historical reprocessing has to stay
correct — that is why Freqtrade persists ``amount_precision``/``price_precision`` on the
trade row, and it is the right call.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Self

from trident.core.enums import InstrumentKind
from trident.core.money import ONE, ZERO, Rounding, dec, price_to_tick, qty_to_step


@dataclass(frozen=True, slots=True, order=True)
class InstrumentId:
    exchange: str
    base: str
    quote: str
    kind: InstrumentKind = InstrumentKind.SPOT

    def __post_init__(self) -> None:
        object.__setattr__(self, "exchange", self.exchange.lower())
        object.__setattr__(self, "base", self.base.upper())
        object.__setattr__(self, "quote", self.quote.upper())

    @property
    def pair(self) -> str:
        return f"{self.base}/{self.quote}"

    @property
    def ccxt_symbol(self) -> str:
        """CCXT's unified symbol. Perps are ``BASE/QUOTE:SETTLE``."""
        if self.kind is InstrumentKind.SPOT:
            return self.pair
        if self.kind is InstrumentKind.INVERSE_PERP:
            return f"{self.pair}:{self.base}"
        return f"{self.pair}:{self.quote}"

    @property
    def key(self) -> str:
        """Filesystem/wire-safe primary key."""
        return f"{self.exchange}:{self.base}-{self.quote}:{self.kind.value}"

    def __str__(self) -> str:
        return self.key

    @classmethod
    def parse(cls, s: str) -> Self:
        """Accept ``binance:BTC-USDT:perp`` or the friendlier ``binance:BTC/USDT:perp``."""
        parts = s.split(":")
        if len(parts) != 3:
            raise ValueError(f"cannot parse InstrumentId from {s!r}")
        exch, pair, kind = parts
        pair = pair.replace("/", "-")
        base, quote = pair.split("-", 1)
        return cls(exch, base, quote, InstrumentKind(kind))


@dataclass(frozen=True, slots=True)
class LeverageTier:
    """One maintenance-margin bracket.

    Fetched from the venue and versioned into the data store. Freqtrade ships a
    checked-in ``binance_leverage_tiers.json`` snapshot; that goes stale silently.
    """

    tier: int
    min_notional: Decimal
    max_notional: Decimal
    maintenance_margin_rate: Decimal
    maintenance_amount: Decimal
    max_leverage: Decimal


@dataclass(frozen=True, slots=True)
class Instrument:
    """Frozen venue metadata for one tradable market."""

    id: InstrumentId

    price_tick: Decimal = Decimal("0.01")
    qty_step: Decimal = Decimal("0.00000001")
    min_qty: Decimal = ZERO
    max_qty: Decimal | None = None
    min_notional: Decimal = ZERO
    max_notional: Decimal | None = None
    min_price: Decimal | None = None
    max_price: Decimal | None = None

    contract_size: Decimal = ONE
    settle: str = ""
    margin_asset: str = ""

    maker_fee: Decimal = Decimal("0.0002")
    taker_fee: Decimal = Decimal("0.0005")

    max_leverage: Decimal = ONE
    tiers: tuple[LeverageTier, ...] = field(default_factory=tuple)
    funding_interval_hours: int = 8
    liquidation_fee: Decimal = Decimal("0.0125")

    active: bool = True
    listed_at: int | None = None  # ms
    meta: dict[str, str] = field(default_factory=dict)

    # ------------------------------------------------------------------ derived

    @property
    def kind(self) -> InstrumentKind:
        return self.id.kind

    @property
    def is_linear(self) -> bool:
        return self.id.kind.is_linear or self.id.kind is InstrumentKind.SPOT

    @property
    def is_contract(self) -> bool:
        return self.id.kind.is_contract

    @property
    def settle_ccy(self) -> str:
        return self.settle or (self.id.quote if self.is_linear else self.id.base)

    # ------------------------------------------------------------------ rounding

    def round_qty(self, qty: Decimal, rounding: Rounding = Rounding.DOWN) -> Decimal:
        return qty_to_step(dec(qty), self.qty_step, rounding)

    def round_price(self, price: Decimal, rounding: Rounding = Rounding.NEAREST) -> Decimal:
        return price_to_tick(dec(price), self.price_tick, rounding)

    def notional_of(self, qty: Decimal, price: Decimal) -> Decimal:
        from trident.core.money import notional as _notional

        return _notional(qty, price, self.contract_size, self.is_linear)

    # ------------------------------------------------------------------ margin

    def tier_for(self, notional_value: Decimal) -> LeverageTier:
        """Highest bracket whose ``min_notional`` the position exceeds.

        Scans in reverse like Binance's own reference implementation. Falls back to a
        synthetic single tier derived from ``max_leverage`` when the venue gave us none,
        so the margin model never has to branch on "do we have tiers?".
        """
        if not self.tiers:
            mmr = (
                Decimal("0.5") / self.max_leverage if self.max_leverage > ZERO else Decimal("0.005")
            )
            return LeverageTier(1, ZERO, Decimal("1e30"), mmr, ZERO, self.max_leverage)
        for t in reversed(self.tiers):
            if notional_value >= t.min_notional:
                return t
        return self.tiers[0]

    def maintenance_margin(self, notional_value: Decimal) -> Decimal:
        t = self.tier_for(notional_value)
        return notional_value * t.maintenance_margin_rate - t.maintenance_amount

    def with_fees(self, maker: Decimal, taker: Decimal) -> Instrument:
        return replace(self, maker_fee=dec(maker), taker_fee=dec(taker))


@dataclass(slots=True)
class InstrumentRegistry:
    """Explicit registry; no global singleton, no import-time side effects."""

    _by_id: dict[InstrumentId, Instrument] = field(default_factory=dict)

    def add(self, inst: Instrument) -> None:
        self._by_id[inst.id] = inst

    def extend(self, insts: list[Instrument]) -> None:
        for i in insts:
            self.add(i)

    def get(self, iid: InstrumentId) -> Instrument:
        try:
            return self._by_id[iid]
        except KeyError as e:
            raise KeyError(f"instrument not registered: {iid}") from e

    def maybe(self, iid: InstrumentId) -> Instrument | None:
        return self._by_id.get(iid)

    def __contains__(self, iid: object) -> bool:
        return iid in self._by_id

    def __len__(self) -> int:
        return len(self._by_id)

    def __iter__(self):
        return iter(self._by_id.values())

    def ids(self) -> list[InstrumentId]:
        return list(self._by_id)


def synthetic_instrument(
    iid: InstrumentId | str,
    *,
    price_tick: str = "0.01",
    qty_step: str = "0.001",
    min_notional: str = "5",
    max_leverage: str = "50",
    maker_fee: str = "0.0002",
    taker_fee: str = "0.0005",
) -> Instrument:
    """Reasonable Binance-like defaults, for tests and synthetic-data examples."""
    if isinstance(iid, str):
        iid = InstrumentId.parse(iid)
    return Instrument(
        id=iid,
        price_tick=Decimal(price_tick),
        qty_step=Decimal(qty_step),
        min_notional=Decimal(min_notional),
        max_leverage=Decimal(max_leverage),
        maker_fee=Decimal(maker_fee),
        taker_fee=Decimal(taker_fee),
        settle=iid.quote,
        margin_asset=iid.quote,
    )
