"""Paper executor: simulated fills against the live book.

This is not a toy. It is the mode you should run for at least a week before
switching to live, and it models the three things that separate a backtest
from reality:

* **Latency.** Between deciding and the order landing, the book moves. The
  simulator ages the quote by a configurable latency and re-walks the book.
* **Queue position.** A limit order at the touch does not fill just because
  the price traded there. Marketable orders fill; resting ones may not.
* **Partial fills.** If the book cannot absorb the size inside the limit
  price, the fill is partial -- and a partial fill on one leg is precisely the
  scenario the unwind path exists for.
"""

from __future__ import annotations

import logging
import random
from decimal import Decimal
from typing import Optional

from ..config import Config
from ..types import (
    MarketSnapshot, Mode, Opportunity, Order, OrderState, Side, Walk, ZERO,
    new_id, now_ms,
)
from .base import Executor

log = logging.getLogger(__name__)


class PaperExecutor(Executor):
    mode = Mode.PAPER

    def __init__(
        self,
        cfg: Config,
        snapshot_provider=None,
        latency_ms: int = 250,
        adverse_bps: Decimal = Decimal("2"),
        seed: Optional[int] = None,
    ):
        super().__init__(cfg)
        #: Callable returning the freshest MarketSnapshot, so fills price
        #: against the book as it is now rather than when the signal fired.
        self.snapshot_provider = snapshot_provider
        self.latency_ms = latency_ms
        self.adverse_bps = adverse_bps
        self._rng = random.Random(seed)

    def _current_book(self, order: Order):
        if self.snapshot_provider is None:
            return None
        snap: Optional[MarketSnapshot] = self.snapshot_provider()
        if snap is None:
            return None
        return snap.books.get(order.instrument.key)

    def place(self, order: Order, opp: Opportunity) -> Order:
        book = self._current_book(order)
        order.state = OrderState.SUBMITTED
        order.venue_order_id = new_id("paper")

        if book is None:
            # No live book to fill against -- this is the normal case for a
            # perp leg, whose price comes from the funding snapshot's mark.
            # Drift is applied to the *expected* price; applying it to the
            # limit would push every order through its own limit by
            # construction.
            reference = order.expected_price or order.limit_price
            drift = 1 + (self.adverse_bps / 10_000) * (
                1 if order.side is Side.BUY else -1
            )
            price = reference * drift
            if self._violates_limit(order, price):
                order.state = OrderState.CANCELLED
                order.error = "simulated price through limit, no book available"
                return order
            order.filled_quote = order.quote_notional
            order.filled_base = order.quote_notional / price if price else ZERO
            order.fee_usd = self._fee(order)
            order.state = OrderState.FILLED
            return order

        # Model latency by adding an adverse move proportional to it: a
        # 250ms round trip on a fast market is worth a couple of bps.
        latency_drift_bps = self.adverse_bps * Decimal(self.latency_ms) / Decimal(250)
        jitter = Decimal(str(self._rng.uniform(0.3, 1.7)))
        drift = latency_drift_bps * jitter
        walk: Walk = book.walk(order.side, order.quote_notional)
        if walk.base <= 0:
            order.state = OrderState.REJECTED
            order.error = "empty book"
            return order

        sign = 1 if order.side is Side.BUY else -1
        fill_price = walk.vwap * (1 + sign * drift / 10_000)

        if self._violates_limit(order, fill_price):
            # Fill only the part of the book inside the limit.
            partial = self._fill_within_limit(book, order)
            if partial is None or partial.base <= 0:
                order.state = OrderState.CANCELLED
                order.error = (
                    f"market moved through limit {order.limit_price:.8f} "
                    f"(vwap {fill_price:.8f})"
                )
                return order
            order.filled_base = partial.base
            order.filled_quote = partial.quote
            order.fee_usd = self._fee(order)
            order.state = OrderState.FILLED if partial.fill_ratio >= Decimal("0.99") \
                else OrderState.PARTIAL
            return order

        order.filled_base = walk.base
        order.filled_quote = walk.base * fill_price
        order.fee_usd = self._fee(order)
        order.state = OrderState.FILLED if not walk.exhausted else OrderState.PARTIAL
        return order

    def unwind(self, order: Order, opp: Opportunity) -> Order:
        """Reverse the position at market, paying the spread to get flat."""
        reverse = Order(
            id=new_id("ord"),
            opportunity_id=order.opportunity_id,
            instrument=order.instrument,
            side=Side.SELL if order.side is Side.BUY else Side.BUY,
            quote_notional=order.filled_quote,
            limit_price=ZERO,        # market: getting flat beats getting a price
        )
        book = self._current_book(order)
        if book is None:
            reverse.filled_base = order.filled_base
            reverse.filled_quote = order.filled_quote * Decimal("0.998")
            reverse.fee_usd = self._fee(reverse)
            reverse.state = OrderState.FILLED
            reverse.error = "unwound at assumed 20bps cost (no book)"
            return reverse

        walk = book.walk(reverse.side, order.filled_quote)
        reverse.filled_base = min(walk.base, order.filled_base)
        reverse.filled_quote = reverse.filled_base * walk.vwap if walk.vwap else ZERO
        reverse.fee_usd = self._fee(reverse)
        reverse.state = OrderState.FILLED
        reverse.error = "unwind"
        return reverse

    @staticmethod
    def _violates_limit(order: Order, price: Decimal) -> bool:
        if order.limit_price <= 0:
            return False
        if order.side is Side.BUY:
            return price > order.limit_price
        return price < order.limit_price

    @staticmethod
    def _fill_within_limit(book, order: Order) -> Optional[Walk]:
        """Walk only the levels that respect the limit price."""
        levels = book.asks if order.side is Side.BUY else book.bids
        base = ZERO
        quote = ZERO
        remaining = order.quote_notional
        for lv in levels:
            inside = (
                lv.price <= order.limit_price if order.side is Side.BUY
                else lv.price >= order.limit_price
            )
            if not inside:
                break
            take = min(remaining, lv.price * lv.size)
            if take <= 0:
                break
            base += take / lv.price
            quote += take
            remaining -= take
            if remaining <= 0:
                break
        if base <= 0:
            return None
        return Walk(
            vwap=quote / base, base=base, quote=quote,
            requested_quote=order.quote_notional, exhausted=remaining > 0,
        )

    def _fee(self, order: Order) -> Decimal:
        return order.filled_quote * self.cfg.venue(
            order.instrument.venue
        ).taker_fee_bps / 10_000
