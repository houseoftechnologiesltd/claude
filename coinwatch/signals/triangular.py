"""Triangular arbitrage inside a single venue.

A cycle like USDT -> BTC -> ETH -> USDT either returns more than it consumed
or it does not. Advantages over cross-venue: no transfers, no settlement risk,
one venue's fee schedule, and the legs can be sent in the same millisecond.
Disadvantage: it is the most crowded strategy in crypto, so the surviving
edges are small, brief, and usually only on the thinnest of the three books.

Implementation notes:
* the cycle is priced by walking each book for the *actual* amount produced by
  the previous leg, not a fixed notional -- otherwise leg three is priced for
  size that leg two never delivered;
* the third leg's fill is the binding constraint, so cycle size is derived
  backwards from the thinnest book.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Optional

from ..config import triangles
from ..types import (
    CostBreakdown, MarketSnapshot, Opportunity, OrderBook, Side, ZERO,
)
from .base import Signal, SignalContext, fee_cost


class TriangularSignal(Signal):
    name = "triangular"

    def scan(self, snap: MarketSnapshot, ctx: SignalContext) -> list[Opportunity]:
        if not self.enabled:
            return []
        out: list[Opportunity] = []
        min_gross = self.params.dec("min_gross_bps", "12")
        for venue_cfg in self.cfg.enabled_venues("cex"):
            for cycle in triangles(self.cfg):
                opp = self._price_cycle(
                    snap, ctx, venue_cfg.name, cycle, min_gross
                )
                if opp is not None:
                    out.append(opp)
        return out

    def _price_cycle(
        self,
        snap: MarketSnapshot,
        ctx: SignalContext,
        venue: str,
        cycle: list[str],
        min_gross: Decimal,
    ) -> Optional[Opportunity]:
        if len(cycle) != 3:
            return None
        books = [snap.book(venue, sym) for sym in cycle]
        if any(b is None for b in books):
            return None
        for book in books:
            ok, _ = self.book_is_usable(book, snap.ts_ms)
            if not ok:
                return None

        fee_bps = self.cfg.venue(venue).taker_fee_bps
        # Start from the quote currency of the first pair (e.g. USDT).
        start_ccy = books[0].instrument.quote
        capacity = min(b.depth_quote(Side.SELL, 15) for b in books)
        notional = min(
            self.cfg.probe_notional_usd,
            capacity * Decimal("0.2"),
            self.cfg.venue(venue).max_notional_usd,
        )
        if notional <= 0:
            return None

        route = self._route(books, start_ccy)
        if route is None:
            return None

        # Walk the cycle forward, carrying the real output of each leg.
        holding_ccy = start_ccy
        holding_amount = notional
        legs = []
        total_fees = ZERO
        for book, side in route:
            if side is Side.BUY:
                # Spend `holding_amount` of quote to receive base.
                walk = book.walk(Side.BUY, holding_amount)
                if walk.base <= 0:
                    return None
                fee = fee_cost(walk.quote, fee_bps)
                total_fees += fee
                received = walk.base * (1 - fee_bps / 10_000)
                next_ccy = book.instrument.base
                leg_notional = walk.quote
            else:
                # Sell `holding_amount` of base for quote. walk() takes quote
                # notional, so convert at top-of-book then re-walk for accuracy.
                approx_quote = holding_amount * book.best_bid
                walk = book.walk(Side.SELL, approx_quote)
                if walk.base <= 0:
                    return None
                # Scale to exactly the base we hold.
                scale = holding_amount / walk.base if walk.base else ZERO
                gross_quote = walk.quote * scale
                fee = fee_cost(gross_quote, fee_bps)
                total_fees += fee
                received = gross_quote - fee
                next_ccy = book.instrument.quote
                leg_notional = gross_quote
            legs.append((book, side, leg_notional, walk))
            holding_amount = received
            holding_ccy = next_ccy

        if holding_ccy != start_ccy:
            return None

        gross_return = holding_amount - notional
        # holding_amount is already net of fees; gross edge adds them back.
        gross_bps = (gross_return + total_fees) / notional * 10_000
        net_bps = gross_return / notional * 10_000

        key = f"tri:{venue}:{'-'.join(cycle)}"
        streak = ctx.observe(key, net_bps)

        if gross_bps < min_gross:
            return None

        costs = CostBreakdown(taker_fees_usd=total_fees)
        warnings: list[str] = []
        penalty = ZERO
        fill_ratio = min((w.fill_ratio for _, _, _, w in legs), default=ZERO)
        if any(w.exhausted for _, _, _, w in legs):
            warnings.append("a leg exhausts the book at this size")
            penalty += Decimal("0.2")
        # Three sequential taker fills means three chances to miss.
        penalty += Decimal("0.1")

        quote_age = max(snap.ts_ms - b.ts_ms for b in books)
        confidence = self.confidence_from(streak, fill_ratio, quote_age, penalty)

        built_legs = [
            self.make_leg(book, side, leg_notional, walk)
            for book, side, leg_notional, walk in legs
        ]

        return self.new_opportunity(
            kind="triangular",
            symbol=" -> ".join(cycle),
            asset_class=books[0].instrument.asset_class,
            legs=built_legs,
            gross_edge_bps=gross_bps,
            net_edge_bps=net_bps,
            notional_usd=notional,
            expected_pnl_usd=gross_return,
            costs=costs,
            confidence=confidence,
            ttl_ms=1_500,
            horizon="instant",
            inventory_ready=True,
            rationale=(
                f"{venue} cycle {' -> '.join(cycle)} returns "
                f"{net_bps:.1f}bps net of {fee_bps}bps x3 taker fees"
            ),
            warnings=warnings,
            meta={
                "venue": venue,
                "cycle": cycle,
                "streak": streak,
                "quote_age_ms": quote_age,
            },
        )

    @staticmethod
    def _route(books: list[OrderBook], start_ccy: str):
        """Work out buy/sell direction for each hop of the cycle.

        Returns ``[(book, side), ...]`` or None if the three pairs do not form
        a closed loop from ``start_ccy``.
        """
        route = []
        holding = start_ccy
        for book in books:
            inst = book.instrument
            if holding == inst.quote:
                route.append((book, Side.BUY))
                holding = inst.base
            elif holding == inst.base:
                route.append((book, Side.SELL))
                holding = inst.quote
            else:
                return None
        return route if holding == start_ccy else None
