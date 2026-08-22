"""Cross-venue spot arbitrage.

The classic: buy the asset where it is cheap, sell where it is dear. Almost
every public "arb scanner" gets this wrong in the same four ways, and this
implementation addresses each explicitly:

1. **Top-of-book pricing.** The advertised spread exists for a few hundred
   dollars. We walk both books for the *same* notional and use the VWAP pair.
2. **Ignoring fees.** Two taker fees plus, if the asset must move, a
   withdrawal fee. On a 26bps Kraken taker fee a 20bps "spread" is a loss.
3. **Assuming instant settlement.** You cannot buy on Kraken and sell on
   Binance in the same second unless you already hold inventory on both. If
   inventory is not there, this is a *transfer* trade with minutes of price
   risk, and it is priced with a penalty and flagged rather than treated as
   riskless.
4. **Chasing structural basis.** Coinbase persistently trades above Binance.
   That is not an opportunity, it is a fee/flow differential. The z-score
   against the pair's own history separates a dislocation from the norm.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Optional

from ..types import (
    AssetClass, CostBreakdown, MarketSnapshot, Opportunity, OrderBook, Side,
    ZERO,
)
from .base import Signal, SignalContext, fee_cost, slippage_cost


class CrossVenueSignal(Signal):
    name = "cross_venue"

    def scan(self, snap: MarketSnapshot, ctx: SignalContext) -> list[Opportunity]:
        if not self.enabled:
            return []
        out: list[Opportunity] = []
        min_gross = self.params.dec("min_gross_bps", "8")
        probe = self.cfg.probe_notional_usd
        require_inventory = bool(self.params.get("require_inventory", True))
        transfer_penalty = self.params.dec("transfer_penalty_bps", "12")

        for symbol in sorted(snap.symbols()):
            books = [b for b in snap.books_for(symbol)]
            if len(books) < 2:
                continue
            usable: list[OrderBook] = []
            for book in books:
                ok, _reason = self.book_is_usable(book, snap.ts_ms)
                if ok:
                    usable.append(book)
            if len(usable) < 2:
                continue

            # Cheapest ask vs richest bid, on top-of-book, to pick the pair to
            # price properly. Pricing every N^2 combination at depth is wasted
            # work when only the extremes can ever win.
            buy_book = min(usable, key=lambda b: b.best_ask)
            sell_book = max(usable, key=lambda b: b.best_bid)
            if buy_book.instrument.venue == sell_book.instrument.venue:
                continue

            opp = self._price_pair(
                snap, ctx, symbol, buy_book, sell_book, probe,
                min_gross, require_inventory, transfer_penalty,
            )
            if opp is not None:
                out.append(opp)
        return out

    def _price_pair(
        self,
        snap: MarketSnapshot,
        ctx: SignalContext,
        symbol: str,
        buy_book: OrderBook,
        sell_book: OrderBook,
        probe: Decimal,
        min_gross: Decimal,
        require_inventory: bool,
        transfer_penalty: Decimal,
    ) -> Optional[Opportunity]:
        gross_bps = (
            (sell_book.best_bid - buy_book.best_ask) / buy_book.best_ask * 10_000
        )
        if gross_bps < min_gross:
            # Still record the observation so the streak resets and the
            # z-score baseline stays honest.
            ctx.observe(self._key(symbol, buy_book, sell_book), gross_bps)
            return None

        # Size the probe to what both books can actually absorb.
        capacity = min(
            buy_book.depth_quote(Side.SELL, 20),   # asks we would lift
            sell_book.depth_quote(Side.BUY, 20),   # bids we would hit
        )
        venue_cap = min(
            self.cfg.venue(buy_book.instrument.venue).max_notional_usd,
            self.cfg.venue(sell_book.instrument.venue).max_notional_usd,
        )
        notional = min(probe, capacity * Decimal("0.25"), venue_cap)
        if notional <= 0:
            return None

        buy_walk = buy_book.walk(Side.BUY, notional)
        sell_walk = sell_book.walk(Side.SELL, notional)
        if buy_walk.base <= 0 or sell_walk.base <= 0:
            return None
        # Both legs must move the same base quantity, or one side is naked.
        matched_base = min(buy_walk.base, sell_walk.base)
        if matched_base <= 0:
            return None
        effective_notional = matched_base * buy_walk.vwap

        depth_gross_bps = (sell_walk.vwap - buy_walk.vwap) / buy_walk.vwap * 10_000

        buy_venue = self.cfg.venue(buy_book.instrument.venue)
        sell_venue = self.cfg.venue(sell_book.instrument.venue)

        inventory_ready = self._inventory_ready(
            buy_book, sell_book, matched_base, effective_notional
        )
        base_asset = buy_book.instrument.base

        costs = CostBreakdown(
            taker_fees_usd=(
                fee_cost(effective_notional, buy_venue.taker_fee_bps)
                + fee_cost(effective_notional, sell_venue.taker_fee_bps)
            ),
            slippage_usd=(
                slippage_cost(buy_walk, buy_book.best_ask)
                + slippage_cost(sell_walk, sell_book.best_bid)
            ),
            # A rebalancing transfer is only charged when inventory is absent.
            withdrawal_usd=(
                ZERO if inventory_ready else sell_venue.withdrawal_fee(base_asset)
            ),
        )

        gross_usd = (sell_walk.vwap - buy_walk.vwap) * matched_base
        net_usd = gross_usd - costs.total_usd
        net_bps = net_usd / effective_notional * 10_000 if effective_notional else ZERO

        if not inventory_ready:
            # Price risk while the coin is in transit. Charged as bps, not a
            # flat fee, because it scales with size.
            net_bps -= transfer_penalty
            net_usd -= effective_notional * transfer_penalty / 10_000

        key = self._key(symbol, buy_book, sell_book)
        streak = ctx.observe(key, net_bps)
        zscore = ctx.zscore(key, depth_gross_bps)

        warnings: list[str] = []
        penalty = ZERO
        if buy_walk.exhausted or sell_walk.exhausted:
            warnings.append("book exhausted at probe size")
            penalty += Decimal("0.15")
        if not inventory_ready:
            warnings.append(
                f"requires {base_asset} transfer to {buy_book.instrument.venue}"
                if require_inventory else "inventory not confirmed"
            )
            penalty += Decimal("0.25")
        if zscore is not None and zscore < Decimal("1.5"):
            warnings.append(f"within normal basis for this pair (z={zscore:.2f})")
            penalty += Decimal("0.2")

        quote_age = max(
            snap.ts_ms - buy_book.ts_ms, snap.ts_ms - sell_book.ts_ms
        )
        fill_ratio = min(buy_walk.fill_ratio, sell_walk.fill_ratio)
        confidence = self.confidence_from(streak, fill_ratio, quote_age, penalty)

        # Each leg's notional is expressed at ITS OWN price for the same
        # matched base quantity. Sizing the sell leg in buy-price dollars
        # would sell less base than was bought and strand the spread as
        # residual inventory.
        legs = [
            self.make_leg(
                buy_book, Side.BUY, matched_base * buy_walk.vwap, buy_walk
            ),
            self.make_leg(
                sell_book, Side.SELL, matched_base * sell_walk.vwap, sell_walk
            ),
        ]

        return self.new_opportunity(
            kind="spot_spread",
            symbol=symbol,
            asset_class=buy_book.instrument.asset_class,
            legs=legs,
            gross_edge_bps=depth_gross_bps,
            net_edge_bps=net_bps,
            notional_usd=effective_notional,
            expected_pnl_usd=net_usd,
            costs=costs,
            confidence=confidence,
            ttl_ms=3_000,
            horizon="instant",
            inventory_ready=inventory_ready,
            rationale=(
                f"buy {symbol} on {buy_book.instrument.venue} @ {buy_walk.vwap:.6f}, "
                f"sell on {sell_book.instrument.venue} @ {sell_walk.vwap:.6f}; "
                f"{depth_gross_bps:.1f}bps gross at depth, "
                f"{net_bps:.1f}bps after {costs.total_usd:.2f} of costs"
            ),
            warnings=warnings,
            meta={
                "buy_venue": buy_book.instrument.venue,
                "sell_venue": sell_book.instrument.venue,
                "top_gross_bps": float(gross_bps),
                "depth_gross_bps": float(depth_gross_bps),
                "zscore": float(zscore) if zscore is not None else None,
                "streak": streak,
                "matched_base": float(matched_base),
                "quote_age_ms": quote_age,
            },
        )

    def _inventory_ready(
        self,
        buy_book: OrderBook,
        sell_book: OrderBook,
        base_qty: Decimal,
        notional: Decimal,
    ) -> bool:
        """True only if both legs can be filled from balances we already hold.

        Buying needs quote currency on the buy venue; selling needs the base
        asset on the sell venue. Anything else is a two-step trade with
        transit risk, and calling that "riskless arbitrage" is how accounts
        get emptied.
        """
        buy_venue = self.cfg.venue(buy_book.instrument.venue)
        sell_venue = self.cfg.venue(sell_book.instrument.venue)
        quote_held = buy_venue.inventory.get(buy_book.instrument.quote, ZERO)
        base_held = sell_venue.inventory.get(sell_book.instrument.base, ZERO)
        return quote_held >= notional and base_held >= base_qty

    @staticmethod
    def _key(symbol: str, buy_book: OrderBook, sell_book: OrderBook) -> str:
        return (
            f"cv:{symbol}:{buy_book.instrument.venue}->"
            f"{sell_book.instrument.venue}"
        )
