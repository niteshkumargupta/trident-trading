"""Funding settlement.

Runs *before* fills in the engine loop: you pay funding on the position you held into the
settlement, not on the one you opened afterwards.

Two sources of rate, in order of preference:

1. A ``FundingRate`` event in the slice (real downloaded history). This is the only honest
   option and the engine warns when it falls back.
2. A configured constant, used only when the dataset is absent — and every fallback is
   counted and surfaced in ``RunResult``, because a backtest whose funding was invented is
   a different claim from one whose funding was measured.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from trident.core.events import Millis, Slice
from trident.core.instrument import InstrumentId
from trident.core.money import ZERO, dec
from trident.engine.context import EngineContext


@dataclass(slots=True)
class FundingPayment:
    ts: Millis
    instrument: InstrumentId
    rate: Decimal
    mark: Decimal
    amount: Decimal  # positive = paid out of the account
    estimated: bool = False


@dataclass(slots=True)
class FundingEngine:
    ctx: EngineContext
    #: used only when no FundingRate data exists for an instrument
    fallback_rate: Decimal = ZERO
    payments: list[FundingPayment] = field(default_factory=list)
    #: settlements processed while a position was open — the denominator that matters
    settlements: int = 0
    #: settlements where no FundingRate datum was available and the fallback was used
    estimated_count: int = 0
    _last_settled: dict[InstrumentId, Millis] = field(default_factory=dict)

    async def scan(self, ts: Millis, sl: Slice) -> list[FundingPayment]:
        """Settle funding for any perp position whose interval boundary has passed."""
        out: list[FundingPayment] = []
        pf = self.ctx.portfolio
        for iid, pos in pf.positions.items():
            if not pos.is_open:
                continue
            inst = self.ctx.instrument(iid)
            if not inst.is_contract:
                continue
            interval = self.ctx.rules_for_instrument(iid).funding_model.interval_ms(inst)

            # Anchor to the boundary at or before the CURRENT position's open. Re-anchoring
            # matters: without it, a position opened days after the last settlement walks
            # every boundary in between and gets charged funding for a period during which
            # the account was flat. `_last_settled` is per instrument, not per position, so
            # it must be advanced whenever a new position starts after it.
            anchor = pos.opened_ts - (pos.opened_ts % interval)
            last = self._last_settled.get(iid)
            if last is None or last < anchor:
                last = anchor
                self._last_settled[iid] = last

            boundary = last + interval
            while boundary <= ts:
                ev = sl.funding.get(iid)
                estimated = False
                if ev is not None and abs(ev.ts_event - boundary) <= interval // 2:
                    rate = dec(ev.rate)
                    mark = dec(ev.mark_price) if ev.mark_price else dec(sl.mark(iid))
                else:
                    rate = self.fallback_rate
                    mark = dec(sl.mark(iid))
                    estimated = True

                self.settlements += 1
                if estimated:
                    self.estimated_count += 1

                if mark > ZERO and rate != ZERO:
                    amount = pf.apply_funding(iid, rate, mark)
                    p = FundingPayment(boundary, iid, rate, mark, amount, estimated)
                    self.payments.append(p)
                    out.append(p)
                    self.ctx.stats.funding_events += 1
                self._last_settled[iid] = boundary
                boundary += interval
        return out

    @property
    def total_paid(self) -> Decimal:
        return sum((p.amount for p in self.payments), ZERO)

    def report(self) -> dict[str, object]:
        return {
            "settlements": self.settlements,
            "payments": len(self.payments),
            "total_paid": float(self.total_paid),
            "estimated_settlements": self.estimated_count,
            "estimated_fraction": (
                self.estimated_count / self.settlements if self.settlements else 0.0
            ),
        }
