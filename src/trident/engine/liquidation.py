"""Forced liquidation.

Checked against the **mark** price every slice, never the close. Using the close is a
common shortcut and it is wrong: venues liquidate on mark, and mark deviates from last
exactly when it matters (wicks, thin books, funding spikes).

On trigger the whole position is force-closed at the liquidation price with the taker fee
plus the venue's liquidation clearance fee, the event is recorded with
``CloseType.LIQUIDATED``, and all resting orders for that instrument are cancelled — which
is what the venue actually does.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from trident.core.enums import CloseType, Liquidity, Side
from trident.core.events import Millis, Slice
from trident.core.instrument import InstrumentId
from trident.core.money import ZERO, dec
from trident.core.orders import Fill
from trident.engine.context import EngineContext


@dataclass(slots=True)
class LiquidationRecord:
    ts: Millis
    instrument: InstrumentId
    side: str
    qty: Decimal
    liq_price: Decimal
    mark: Decimal
    equity_before: Decimal
    equity_after: Decimal
    fee: Decimal


@dataclass(slots=True)
class LiquidationEngine:
    ctx: EngineContext
    records: list[LiquidationRecord] = field(default_factory=list)
    #: cancel resting orders on the liquidated instrument, as venues do
    cancel_orders_on_liquidation: bool = True
    execution: object | None = None

    async def check(self, sl: Slice) -> list[LiquidationRecord]:
        out: list[LiquidationRecord] = []
        ctx = self.ctx
        pf = ctx.portfolio

        for iid in list(pf.positions):
            pos = pf.positions[iid]
            if not pos.is_open:
                continue
            inst = ctx.instrument(iid)
            if not inst.is_contract:
                continue

            mark = dec(sl.mark(iid))
            if mark <= ZERO:
                continue
            bar = sl.bars.get(iid)

            margin = ctx.rules_for_instrument(iid).margin_model(inst, ctx.margin_mode_for(iid))
            liq = margin.liquidation_price(pos, inst, pf)
            if liq is None or liq <= ZERO:
                continue

            # Intrabar: a long liquidates if the bar traded down to the liq price.
            if pos.qty > ZERO:
                low = dec(bar.low) if bar is not None else mark
                hit = min(low, mark) <= liq
            else:
                high = dec(bar.high) if bar is not None else mark
                hit = max(high, mark) >= liq
            if not hit:
                continue

            out.append(await self._liquidate(iid, pos, inst, liq, mark, sl.ts))
        return out

    async def _liquidate(self, iid, pos, inst, liq, mark, ts) -> LiquidationRecord:  # noqa: ANN001
        ctx = self.ctx
        pf = ctx.portfolio
        equity_before = pf.equity
        qty = pos.abs_qty
        side = Side.SELL if pos.qty > ZERO else Side.BUY

        rules = ctx.rules_for_instrument(iid)
        taker_fee, ccy = rules.fee_model.fee(inst, qty, liq, Liquidity.TAKER)
        clearance = inst.notional_of(qty, liq) * inst.liquidation_fee
        fee = taker_fee + clearance

        fill = Fill(
            order_id=f"LIQ-{iid.key}-{ts}",
            instrument=iid,
            side=side,
            qty=qty,
            price=liq,
            fee=fee,
            fee_ccy=ccy or inst.settle_ccy,
            liquidity=Liquidity.TAKER,
            ts=ts,
            slippage_bps=0.0,
        )
        pf.apply_fill(fill, close_type=CloseType.LIQUIDATED)
        ctx.stats.liquidations += 1

        if self.cancel_orders_on_liquidation and self.execution is not None:
            await self.execution.cancel_all(iid, reason="liquidated")

        rec = LiquidationRecord(
            ts=ts,
            instrument=iid,
            side="long" if side is Side.SELL else "short",
            qty=qty,
            liq_price=liq,
            mark=mark,
            equity_before=equity_before,
            equity_after=pf.equity,
            fee=fee,
        )
        self.records.append(rec)
        return rec

    def report(self) -> dict[str, object]:
        return {
            "count": len(self.records),
            "total_fees": float(sum((r.fee for r in self.records), ZERO)),
            "instruments": sorted({r.instrument.key for r in self.records}),
        }
