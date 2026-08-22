"""Live executor. This one spends real money.

Every design choice here is biased toward *not* leaving an unhedged position
on a venue:

* **IOC limit orders, never market orders.** A market order on a thin book at
  3am is how you print a 15% slippage fill. Immediate-or-cancel at a limit
  either gets the price the edge was calculated on, or gets nothing -- and
  getting nothing is a perfectly good outcome for an arbitrage.
* **Post-submit verification.** The order response is not the truth; the
  filled amount fetched back from the venue is. Some venues report a resting
  order as "closed" the moment it is cancelled.
* **Unwind is a market order.** The one place a market order is correct: when
  you are already exposed, price certainty is worthless and flatness is
  everything.
* **No leverage, ever, from this path.** Perp legs are sent with
  ``reduceOnly=False`` but the risk engine sizes them at full notional, so the
  position is 1x. Changing that is a deliberate act, not a config typo.
"""

from __future__ import annotations

import logging
import time
from decimal import Decimal
from typing import Any, Optional

from ..config import Config, VenueConfig
from ..feeds.cex import build_exchange
from ..types import (
    Mode, Opportunity, Order, OrderState, Side, ZERO, new_id,
)
from .base import Executor

log = logging.getLogger(__name__)

#: How long to wait for a venue to report a terminal state before giving up
#: and treating the order as unknown (which triggers an unwind).
FILL_POLL_ATTEMPTS = 5
FILL_POLL_SLEEP_S = 0.4


class LiveExecutor(Executor):
    mode = Mode.LIVE

    def __init__(self, cfg: Config, clients: Optional[dict[str, Any]] = None):
        super().__init__(cfg)
        self._clients: dict[str, Any] = clients or {}

    def client(self, venue: str):
        if venue not in self._clients:
            venue_cfg = self.cfg.venue(venue)
            client = build_exchange(venue_cfg, private=True)
            if venue_cfg.kind == "perp":
                client.options = {
                    **getattr(client, "options", {}), "defaultType": "swap",
                }
            self._clients[venue] = client
        return self._clients[venue]

    # -- order placement ---------------------------------------------------
    def place(self, order: Order, opp: Opportunity) -> Order:
        venue = order.instrument.venue
        client = self.client(venue)
        symbol = order.instrument.native()

        amount = self._base_amount(order)
        if amount <= 0:
            order.state = OrderState.REJECTED
            order.error = "computed zero base amount"
            return order

        params = {"timeInForce": "IOC"}
        if self.cfg.venue(venue).kind == "perp":
            # Explicit: this is a hedge leg on an existing spot position, not
            # a levered directional bet.
            params["reduceOnly"] = False

        log.warning(
            "LIVE ORDER %s %s %s amount=%s limit=%s",
            venue, symbol, order.side.value, amount, order.limit_price,
        )
        try:
            raw = client.create_order(
                symbol,
                "limit",
                order.side.value,
                float(amount),
                float(order.limit_price),
                params,
            )
        except Exception as exc:  # noqa: BLE001
            order.state = OrderState.REJECTED
            order.error = f"{type(exc).__name__}: {exc}"
            log.error("live order rejected on %s: %s", venue, exc)
            return order

        order.venue_order_id = str(raw.get("id") or "")
        order.state = OrderState.SUBMITTED
        return self._settle(client, order, symbol)

    def _settle(self, client, order: Order, symbol: str) -> Order:
        """Poll the venue until the order reaches a terminal state."""
        last: dict = {}
        for attempt in range(FILL_POLL_ATTEMPTS):
            try:
                last = client.fetch_order(order.venue_order_id, symbol) or {}
            except Exception as exc:  # noqa: BLE001
                log.warning(
                    "fetch_order failed (%d/%d) on %s: %s",
                    attempt + 1, FILL_POLL_ATTEMPTS, order.instrument.venue, exc,
                )
                time.sleep(FILL_POLL_SLEEP_S)
                continue
            status = (last.get("status") or "").lower()
            if status in ("closed", "canceled", "cancelled", "expired", "rejected"):
                break
            time.sleep(FILL_POLL_SLEEP_S)

        filled_base = Decimal(str(last.get("filled") or 0))
        avg = last.get("average") or last.get("price") or 0
        avg_price = Decimal(str(avg or 0))
        order.filled_base = filled_base
        order.filled_quote = (
            Decimal(str(last.get("cost")))
            if last.get("cost") is not None
            else filled_base * avg_price
        )
        order.fee_usd = self._fee_from(last, order)

        status = (last.get("status") or "").lower()
        if filled_base <= 0:
            order.state = (
                OrderState.CANCELLED if status in ("canceled", "cancelled", "expired")
                else OrderState.REJECTED
            )
            order.error = order.error or f"no fill (status={status or 'unknown'})"
        elif status == "closed":
            order.state = OrderState.FILLED
        else:
            order.state = OrderState.PARTIAL
            order.error = f"partial fill, status={status or 'unknown'}"
            # An IOC that is still open should not exist; cancel defensively.
            self._cancel(client, order, symbol)
        return order

    def _cancel(self, client, order: Order, symbol: str) -> None:
        try:
            client.cancel_order(order.venue_order_id, symbol)
        except Exception as exc:  # noqa: BLE001
            log.warning("cancel failed on %s: %s", order.instrument.venue, exc)

    # -- unwinding ---------------------------------------------------------
    def unwind(self, order: Order, opp: Opportunity) -> Order:
        venue = order.instrument.venue
        symbol = order.instrument.native()
        reverse = Order(
            id=new_id("ord"),
            opportunity_id=order.opportunity_id,
            instrument=order.instrument,
            side=Side.SELL if order.side is Side.BUY else Side.BUY,
            quote_notional=order.filled_quote,
            limit_price=ZERO,
        )
        if order.filled_base <= 0:
            reverse.state = OrderState.CANCELLED
            reverse.error = "nothing to unwind"
            return reverse

        log.critical(
            "UNWINDING %s %s %s %s at market",
            venue, symbol, reverse.side.value, order.filled_base,
        )
        try:
            client = self.client(venue)
            params = {}
            if self.cfg.venue(venue).kind == "perp":
                params["reduceOnly"] = True
            raw = client.create_order(
                symbol, "market", reverse.side.value,
                float(order.filled_base), None, params,
            )
            reverse.venue_order_id = str(raw.get("id") or "")
            reverse.filled_base = Decimal(str(raw.get("filled") or order.filled_base))
            cost = raw.get("cost")
            reverse.filled_quote = (
                Decimal(str(cost)) if cost is not None
                else reverse.filled_base * Decimal(str(raw.get("average") or 0))
            )
            reverse.fee_usd = self._fee_from(raw, reverse)
            reverse.state = OrderState.FILLED
            reverse.error = "unwind"
        except Exception as exc:  # noqa: BLE001
            reverse.state = OrderState.FAILED
            reverse.error = f"UNWIND FAILED: {type(exc).__name__}: {exc}"
            log.critical(
                "UNWIND FAILED on %s %s -- MANUAL INTERVENTION REQUIRED: %s",
                venue, symbol, exc,
            )
        return reverse

    # -- helpers -----------------------------------------------------------
    def _base_amount(self, order: Order) -> Decimal:
        """Convert a quote notional into a base amount at the limit price.

        Uses the limit, not the expected price: at the limit we can afford at
        most this much base, and overshooting the notional is how an account
        ends up short of quote currency mid-cycle.
        """
        if order.limit_price <= 0:
            return ZERO
        amount = order.quote_notional / order.limit_price
        try:
            client = self.client(order.instrument.venue)
            precise = client.amount_to_precision(
                order.instrument.native(), float(amount)
            )
            return Decimal(str(precise))
        except Exception:  # noqa: BLE001 - precision is best effort
            return amount

    def _fee_from(self, raw: dict, order: Order) -> Decimal:
        fee = raw.get("fee") or {}
        cost = fee.get("cost")
        if cost is not None:
            return Decimal(str(cost))
        fees = raw.get("fees") or []
        if fees:
            return sum(
                (Decimal(str(f.get("cost") or 0)) for f in fees), ZERO
            )
        # Fall back to the configured taker rate rather than reporting zero,
        # which would overstate P&L.
        return order.filled_quote * self.cfg.venue(
            order.instrument.venue
        ).taker_fee_bps / 10_000

    def close(self) -> None:
        for client in self._clients.values():
            try:
                if hasattr(client, "close"):
                    client.close()
            except Exception:  # noqa: BLE001
                pass
