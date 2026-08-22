"""Executor interface and the multi-leg orchestration contract.

Multi-leg arbitrage has one hard problem: leg one fills, leg two does not, and
you are now holding a directional position you never wanted. Every executor
here must therefore answer three questions the same way:

* **Which leg goes first?** The least liquid one. If the hard leg fails you
  have risked nothing; if you fill the easy leg first and the hard leg fails
  you are long something you did not want.
* **What counts as failure?** Anything less than ``min_fill_ratio`` on a leg.
  A 40% fill on leg one against a 100% fill on leg two is a directional
  position wearing an arbitrage costume.
* **What happens on failure?** Immediate unwind of whatever filled, at market,
  accepting the loss. Unwinding costs the spread; not unwinding costs whatever
  the market decides.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from decimal import Decimal
from typing import Optional

from ..config import Config
from ..types import (
    ExecutionResult, Leg, Mode, Opportunity, Order, OrderState, Side, ZERO,
    new_id,
)

log = logging.getLogger(__name__)

#: A leg filled below this fraction is treated as a failed leg.
MIN_FILL_RATIO = Decimal("0.9")


class Executor(ABC):
    mode: Mode = Mode.PAPER

    def __init__(self, cfg: Config):
        self.cfg = cfg

    @abstractmethod
    def place(self, order: Order, opp: Opportunity) -> Order:
        """Send one order and return it updated with fill state."""

    @abstractmethod
    def unwind(self, order: Order, opp: Opportunity) -> Order:
        """Reverse a filled order at market. Best effort, never raises."""

    # -- shared orchestration ---------------------------------------------
    def execute(self, opp: Opportunity, notional_usd: Decimal) -> ExecutionResult:
        """Run every leg, aborting and unwinding on the first bad fill."""
        result = ExecutionResult(
            opportunity_id=opp.id, mode=self.mode, orders=[]
        )
        scale = (
            notional_usd / opp.notional_usd if opp.notional_usd > 0 else ZERO
        )
        if scale <= 0:
            result.message = "zero notional"
            return result

        filled: list[Order] = []
        for leg in self._ordered_legs(opp):
            order = self._order_from_leg(opp, leg, leg.quote_notional * scale)
            try:
                order = self.place(order, opp)
            except Exception as exc:  # noqa: BLE001 - a raising venue must not
                order.state = OrderState.FAILED  # take the whole process down
                order.error = f"{type(exc).__name__}: {exc}"
                log.error("order failed on %s: %s", order.instrument.venue, exc)
            result.orders.append(order)

            fill_ratio = (
                order.filled_quote / order.quote_notional
                if order.quote_notional > 0 else ZERO
            )
            if order.state is not OrderState.FILLED or fill_ratio < MIN_FILL_RATIO:
                result.message = (
                    f"leg {order.instrument.venue}:{order.instrument.symbol} "
                    f"filled {fill_ratio:.0%} ({order.state.value})"
                    + (f": {order.error}" if order.error else "")
                )
                # Partial fill on this leg still leaves exposure -- unwind it
                # along with every earlier leg.
                if order.filled_base > 0:
                    filled.append(order)
                self._unwind_all(filled, opp, result)
                return result
            filled.append(order)

        result.success = True
        result.cash_flow_usd = self._cash_flow(result.orders)
        result.position_open = self._leaves_position(opp)
        # A position that is still open has realized nothing; its cost of
        # entry is carried on the Position and settled when it closes.
        result.realized_pnl_usd = (
            ZERO if result.position_open else result.cash_flow_usd
        )
        result.message = f"all {len(result.orders)} legs filled"
        return result

    def _unwind_all(
        self, filled: list[Order], opp: Opportunity, result: ExecutionResult
    ) -> None:
        if not filled:
            return
        result.unwound = True
        log.warning(
            "unwinding %d filled leg(s) for %s: %s",
            len(filled), opp.id, result.message,
        )
        for order in filled:
            try:
                undo = self.unwind(order, opp)
                result.orders.append(undo)
            except Exception as exc:  # noqa: BLE001
                log.critical(
                    "UNWIND FAILED on %s %s -- position is open and unhedged: %s",
                    order.instrument.venue, order.instrument.symbol, exc,
                )
                result.message += f" | UNWIND FAILED on {order.instrument.venue}"
        # An unwind always ends flat, so whatever it cost is realized now.
        result.cash_flow_usd = self._cash_flow(result.orders)
        result.realized_pnl_usd = result.cash_flow_usd
        result.position_open = False

    def _ordered_legs(self, opp: Opportunity) -> list[Leg]:
        """Hardest leg first: least depth, most exotic venue, largest size.

        Proxy for difficulty: expected base quantity relative to notional is
        useless across assets, so rank by whether the venue is a perp (harder
        to reverse), then by notional descending.
        """
        def difficulty(leg: Leg) -> tuple[int, Decimal]:
            venue_cfg = self.cfg.venue(leg.venue)
            perp_penalty = 0 if venue_cfg.kind == "perp" else 1
            return (perp_penalty, -leg.quote_notional)

        return sorted(opp.legs, key=difficulty)

    def _order_from_leg(
        self, opp: Opportunity, leg: Leg, notional: Decimal
    ) -> Order:
        return Order(
            id=new_id("ord"),
            opportunity_id=opp.id,
            instrument=leg.instrument,
            side=leg.side,
            quote_notional=notional,
            limit_price=leg.limit_price,
            expected_price=leg.expected_price,
        )

    def _leaves_position(self, opp: Opportunity) -> bool:
        """Does this trade end flat, or does it leave something to manage?

        A cross-venue or triangular arb is a round trip: it opens and closes
        inside the same execution. A carry trade holds spot against a perp for
        days. Only the second kind creates a Position.
        """
        if opp.horizon != "instant":
            return True
        return any(
            self.cfg.venue(leg.venue).kind == "perp" for leg in opp.legs
        )

    def _cash_flow(self, orders: list[Order]) -> Decimal:
        """Net cash movement across the legs.

        Perp legs move margin, not cash: shorting a perp does not credit you
        the notional. Counting it as cash in would make every carry trade look
        instantly profitable, so derivative legs contribute fees only.
        """
        cash = ZERO
        for order in orders:
            is_perp = self.cfg.venue(order.instrument.venue).kind == "perp"
            if not is_perp:
                if order.side is Side.SELL:
                    cash += order.filled_quote
                else:
                    cash -= order.filled_quote
            cash -= order.fee_usd
        return cash

    def close(self) -> None:
        return None
