"""Built-in reference strategies.

These exist to exercise the engine and to give new users a readable starting point. They
are **not** edges. `EmaCrossTrend` on the synthetic demo data loses money after funding and
fees, which is the honest result and a useful one: it shows that the cost model is doing
something.
"""

from __future__ import annotations

from decimal import Decimal

from trident.core.enums import SizeType
from trident.core.events import Slice
from trident.core.instrument import InstrumentId
from trident.strategy.base import DataView, Strategy
from trident.strategy.indicators.core import atr, crossed_above, crossed_below, ema


class EmaCrossTrend(Strategy):
    """Long/short EMA cross with an ATR stop and ATR-derived position size.

    Position size comes from ``SizeType.RISK_FRACTION``: risk ``risk_per_trade`` of equity
    between entry and stop, so size scales inversely with volatility instead of being a
    fixed fraction of the account. That single change is the difference between a strategy
    whose drawdowns are bounded and one whose are not.
    """

    warmup_bars = 60
    fast = 20
    slow = 60
    atr_period = 14
    atr_stop_mult = 2.5
    risk_per_trade = Decimal("0.01")

    async def on_bar(self, iid: InstrumentId, view: DataView, sl: Slice) -> None:
        if not view.ready(self.slow + 2) or not self.is_warmed_up:
            return

        fast = ema(view, self.fast, sequential=True)
        slow = ema(view, self.slow, sequential=True)
        a = atr(view, self.atr_period)
        if a != a or a <= 0:  # NaN or degenerate
            return

        px = self.price(iid)
        pos = self.position(iid)
        long_signal = crossed_above(fast, slow)
        short_signal = crossed_below(fast, slow)

        if pos.is_open:
            # exit on the opposite cross; the ATR stop handles the bad case
            if (pos.qty > 0 and short_signal) or (pos.qty < 0 and long_signal):
                await self.close(iid, tag="signal_exit")
            return

        if long_signal:
            stop = px - Decimal(str(a * self.atr_stop_mult))
            qty = self.size_for(
                iid, self.risk_per_trade, SizeType.RISK_FRACTION, price=px, stop_price=stop
            )
            if qty > 0:
                await self.buy(iid, qty=qty, stop_loss=stop, tag="trend_long")
        elif short_signal:
            stop = px + Decimal(str(a * self.atr_stop_mult))
            qty = self.size_for(
                iid, self.risk_per_trade, SizeType.RISK_FRACTION, price=px, stop_price=stop
            )
            if qty > 0:
                await self.sell(iid, qty=qty, stop_loss=stop, tag="trend_short")
