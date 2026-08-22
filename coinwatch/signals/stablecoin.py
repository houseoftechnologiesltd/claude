"""Stablecoin dislocation.

Three distinct trades live here and conflating them is expensive:

**Depeg mean-reversion.** USDC at 0.9970 on one venue while every other venue
prints 0.9998 is a venue-local dislocation: buy it, sell it back at par. This
is the highest hit-rate trade in crypto and it is why the size cap for
stablecoins is the largest in the config.

**Redemption arbitrage.** If USDC trades at 0.9950 *everywhere*, the market,
not a venue, is repricing it. The trade is to buy in the secondary market and
redeem at 1.0000 with the issuer -- but that takes T+1, needs a Circle/Tether
account, and has a six-figure minimum. It is surfaced as a manual,
hours-to-days-horizon opportunity, never auto-executed.

**Do not touch.** Below a hard threshold (default 200bps) the depeg is news,
not noise -- a reserve scare, a chain halt, a redemption freeze. The
historically correct action is to stand down; SVB weekend took USDC to 0.87
and everyone who "bought the dip at 0.98" was underwater for two days.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Optional

from ..types import (
    AssetClass, CostBreakdown, MarketSnapshot, Opportunity, OrderBook, Side,
    ZERO, mean,
)
from .base import Signal, SignalContext, fee_cost, slippage_cost

PAR = Decimal("1")


class StablecoinSignal(Signal):
    name = "stablecoin"

    def scan(self, snap: MarketSnapshot, ctx: SignalContext) -> list[Opportunity]:
        if not self.enabled:
            return []
        depeg_bps = self.params.dec("depeg_bps", "25")
        hard_bps = self.params.dec("hard_depeg_bps", "200")
        out: list[Opportunity] = []

        stable_symbols = [
            s for s in snap.symbols()
            if self._is_stable_pair(s)
        ]
        for symbol in sorted(stable_symbols):
            books = [
                b for b in snap.books_for(symbol)
                if self.book_is_usable(b, snap.ts_ms)[0]
            ]
            if not books:
                continue
            consensus = mean([b.mid for b in books if b.mid])
            if consensus <= 0:
                continue

            deviation_bps = (consensus - PAR) / PAR * 10_000

            if abs(deviation_bps) >= hard_bps:
                out.append(self._standdown(symbol, consensus, deviation_bps, books))
                continue

            # Per-venue dislocation against the cross-venue consensus.
            for book in books:
                opp = self._venue_dislocation(
                    snap, ctx, symbol, book, consensus, depeg_bps
                )
                if opp is not None:
                    out.append(opp)

            # Market-wide depeg -> redemption route.
            if abs(deviation_bps) >= depeg_bps:
                redemption = self._redemption(
                    snap, ctx, symbol, books, consensus, deviation_bps
                )
                if redemption is not None:
                    out.append(redemption)
        return out

    def _is_stable_pair(self, symbol: str) -> bool:
        base, _, quote = symbol.partition("/")
        stables = {s.upper() for s in self.cfg.universe.get("stable", [])}
        return base.upper() in stables and quote.upper() in stables

    def _venue_dislocation(
        self,
        snap: MarketSnapshot,
        ctx: SignalContext,
        symbol: str,
        book: OrderBook,
        consensus: Decimal,
        depeg_bps: Decimal,
    ) -> Optional[Opportunity]:
        venue = book.instrument.venue
        key = f"stable:{symbol}:{venue}"
        gap_bps = (book.mid - consensus) / consensus * 10_000
        ctx.observe(key, abs(gap_bps))
        if abs(gap_bps) < depeg_bps:
            return None

        # Cheap here -> buy here and sell at the richest other venue.
        others = [b for b in snap.books_for(symbol) if b.instrument.venue != venue]
        if not others:
            return None

        if gap_bps < 0:
            buy_book, sell_book = book, max(others, key=lambda b: b.best_bid)
        else:
            buy_book, sell_book = min(others, key=lambda b: b.best_ask), book
        if buy_book.best_ask >= sell_book.best_bid:
            return None

        capacity = min(
            buy_book.depth_quote(Side.SELL, 20),
            sell_book.depth_quote(Side.BUY, 20),
        )
        notional = min(
            self.cfg.probe_notional_usd * 2,     # stables carry more size
            capacity * Decimal("0.3"),
            self.cfg.risk.cap_for(AssetClass.STABLE),
        )
        if notional <= 0:
            return None

        buy_walk = buy_book.walk(Side.BUY, notional)
        sell_walk = sell_book.walk(Side.SELL, notional)
        matched = min(buy_walk.base, sell_walk.base)
        if matched <= 0:
            return None
        effective = matched * buy_walk.vwap

        costs = CostBreakdown(
            taker_fees_usd=(
                fee_cost(effective, self.fee_bps(buy_book.instrument.venue))
                + fee_cost(effective, self.fee_bps(sell_book.instrument.venue))
            ),
            slippage_usd=(
                slippage_cost(buy_walk, buy_book.best_ask)
                + slippage_cost(sell_walk, sell_book.best_bid)
            ),
        )
        gross_usd = (sell_walk.vwap - buy_walk.vwap) * matched
        net_usd = gross_usd - costs.total_usd
        net_bps = net_usd / effective * 10_000 if effective else ZERO
        streak = ctx.observe(f"{key}:net", net_bps)
        if net_bps <= 0:
            return None

        quote_age = max(snap.ts_ms - buy_book.ts_ms, snap.ts_ms - sell_book.ts_ms)
        confidence = self.confidence_from(
            streak, min(buy_walk.fill_ratio, sell_walk.fill_ratio), quote_age
        )
        # Par is a hard anchor, so a stablecoin dislocation deserves a
        # confidence premium a volatile alt never gets.
        confidence = min(Decimal("1"), confidence + Decimal("0.1"))

        return self.new_opportunity(
            kind="depeg_reversion",
            symbol=symbol,
            asset_class=AssetClass.STABLE,
            legs=[
                self.make_leg(buy_book, Side.BUY, matched * buy_walk.vwap, buy_walk),
                self.make_leg(sell_book, Side.SELL, matched * sell_walk.vwap, sell_walk),
            ],
            gross_edge_bps=gross_usd / effective * 10_000 if effective else ZERO,
            net_edge_bps=net_bps,
            notional_usd=effective,
            expected_pnl_usd=net_usd,
            costs=costs,
            confidence=confidence,
            ttl_ms=4_000,
            horizon="instant",
            rationale=(
                f"{symbol} is {gap_bps:+.1f}bps off the {consensus:.5f} cross-venue "
                f"consensus on {venue}; buy {buy_book.instrument.venue} / "
                f"sell {sell_book.instrument.venue} for {net_bps:.1f}bps net"
            ),
            meta={
                "consensus": float(consensus),
                "gap_bps": float(gap_bps),
                "buy_venue": buy_book.instrument.venue,
                "sell_venue": sell_book.instrument.venue,
                "streak": streak,
            },
        )

    def _redemption(
        self,
        snap: MarketSnapshot,
        ctx: SignalContext,
        symbol: str,
        books: list[OrderBook],
        consensus: Decimal,
        deviation_bps: Decimal,
    ) -> Optional[Opportunity]:
        """Primary-market redemption when the whole market is off par."""
        base = symbol.split("/")[0]
        if base.upper() not in ("USDC", "USDT", "PYUSD"):
            return None          # only these have a practical redemption desk
        if deviation_bps >= 0:
            return None          # trading above par is a mint, not a redeem

        min_usd = self.params.dec("redemption_min_usd", "100000")
        days = self.params.dec("redemption_days", "1")
        cheapest = min(books, key=lambda b: b.best_ask)
        walk = cheapest.walk(Side.BUY, min_usd)
        if walk.base <= 0:
            return None

        # Redeem at exactly 1.0000; the edge is par minus what we paid.
        gross_usd = (PAR - walk.vwap) * walk.base
        costs = CostBreakdown(
            taker_fees_usd=fee_cost(
                walk.quote, self.fee_bps(cheapest.instrument.venue)
            ),
            withdrawal_usd=self.cfg.venue(
                cheapest.instrument.venue
            ).withdrawal_fee(base),
            # Capital is locked through settlement; charge it at ~5%/yr.
            borrow_usd=walk.quote * Decimal("0.05") * days / Decimal("365"),
        )
        net_usd = gross_usd - costs.total_usd
        net_bps = net_usd / walk.quote * 10_000 if walk.quote else ZERO
        if net_bps <= 0:
            return None

        return self.new_opportunity(
            kind="redemption",
            symbol=symbol,
            asset_class=AssetClass.STABLE,
            legs=[self.make_leg(cheapest, Side.BUY, walk.quote, walk)],
            gross_edge_bps=gross_usd / walk.quote * 10_000,
            net_edge_bps=net_bps,
            notional_usd=walk.quote,
            expected_pnl_usd=net_usd,
            costs=costs,
            confidence=Decimal("0.5"),
            ttl_ms=120_000,
            horizon="days",
            inventory_ready=False,
            rationale=(
                f"{base} trades {deviation_bps:.0f}bps below par market-wide; "
                f"buy on {cheapest.instrument.venue} and redeem with the issuer "
                f"at 1.0000 (T+{days:.0f})"
            ),
            warnings=[
                "MANUAL: requires an issuer redemption account and KYC",
                f"capital locked ~{days:.0f} day(s); peg can move further first",
            ],
            meta={
                "venue": cheapest.instrument.venue,
                "deviation_bps": float(deviation_bps),
            },
        )

    def _standdown(
        self,
        symbol: str,
        consensus: Decimal,
        deviation_bps: Decimal,
        books: list[OrderBook],
    ) -> Opportunity:
        """A hard depeg is an alert, not a trade. Zero size, loud rationale."""
        return self.new_opportunity(
            kind="hard_depeg_alert",
            symbol=symbol,
            asset_class=AssetClass.STABLE,
            legs=[],
            gross_edge_bps=abs(deviation_bps),
            net_edge_bps=ZERO,
            notional_usd=ZERO,
            expected_pnl_usd=ZERO,
            costs=CostBreakdown(),
            confidence=ZERO,
            ttl_ms=60_000,
            horizon="hours",
            inventory_ready=False,
            rationale=(
                f"{symbol} is {deviation_bps:+.0f}bps from par across "
                f"{len(books)} venues -- this is a credit event, not a spread"
            ),
            warnings=[
                "STAND DOWN: hard depeg threshold breached, no auto-execution",
                "check issuer attestations and redemption status before acting",
            ],
            meta={"consensus": float(consensus), "deviation_bps": float(deviation_bps)},
        )
