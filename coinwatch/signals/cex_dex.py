"""CEX <-> DEX price gap.

When a memecoin lists on a CEX, two order books exist for the same token: the
exchange's, and an AMM pool. They reprice at different speeds -- the pool lags
on the way up because arbitrageurs must pay gas and accept price impact, and
it lags on the way down because holders exit to the CEX first.

The gate here is much wider than for a CEX-CEX spread (default 60bps vs 8bps)
because a DEX leg carries costs a CEX leg does not:

* **Price impact** is not slippage against a book, it is the constant-product
  curve. A $10k trade against a $250k pool moves the price ~400bps by itself.
* **Gas is a fixed cost**, so the edge must be large in *dollars*, not just
  bps -- 60bps on $500 is $3 and Ethereum gas alone can exceed that.
* **Bridge/withdrawal latency.** Moving the token from the CEX to the chain
  (or back) takes minutes; the gap usually closes first. So this signal only
  treats the trade as instant when the token is already held on both sides.
* **MEV.** A profitable swap broadcast to a public mempool is a sandwich
  target. Anything emitted here assumes a private relay; if you route through
  a public RPC, subtract the sandwich.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Optional

from ..types import (
    AssetClass, CostBreakdown, MarketSnapshot, Opportunity, OrderBook,
    PoolSnapshot, Side, ZERO,
)
from .base import Signal, SignalContext, fee_cost, slippage_cost


class CexDexSignal(Signal):
    name = "cex_dex"

    def scan(self, snap: MarketSnapshot, ctx: SignalContext) -> list[Opportunity]:
        if not self.enabled:
            return []
        min_gross = self.params.dec("min_gross_bps", "60")
        max_impact = self.params.dec("max_price_impact_bps", "80")
        min_liq = self.params.dec("min_pool_liquidity_usd", "250000")
        out: list[Opportunity] = []

        for pool in snap.pools.values():
            if pool.liquidity_usd < min_liq:
                continue
            cex_book = self._best_cex_book(snap, pool.instrument.base)
            if cex_book is None:
                continue
            opp = self._price(snap, ctx, pool, cex_book, min_gross, max_impact)
            if opp is not None:
                out.append(opp)
        return out

    def _best_cex_book(self, snap: MarketSnapshot, base: str) -> Optional[OrderBook]:
        candidates = [
            b for b in snap.books.values()
            if b.instrument.base == base
            and b.instrument.quote in ("USDT", "USDC", "USD")
            and self.book_is_usable(b, snap.ts_ms)[0]
        ]
        if not candidates:
            return None
        # Deepest book wins: it is the side we can actually size into.
        return max(candidates, key=lambda b: b.depth_quote(Side.BUY, 10))

    def _price(
        self,
        snap: MarketSnapshot,
        ctx: SignalContext,
        pool: PoolSnapshot,
        cex_book: OrderBook,
        min_gross: Decimal,
        max_impact: Decimal,
    ) -> Optional[Opportunity]:
        cex_mid = cex_book.mid
        if not cex_mid or cex_mid <= 0 or pool.price_usd <= 0:
            return None

        gap_bps = (pool.price_usd - cex_mid) / cex_mid * 10_000
        key = f"cexdex:{pool.instrument.base}:{cex_book.instrument.venue}"
        streak = ctx.observe(key, abs(gap_bps))
        if abs(gap_bps) < min_gross:
            return None

        dex_is_rich = gap_bps > 0
        # Rich pool -> buy on the CEX, sell into the pool, and vice versa.
        cex_side = Side.BUY if dex_is_rich else Side.SELL

        # Size so that price impact stays inside the budget. Solving
        # impact = n/(L/2+n) for n gives n = (L/2) * i / (1 - i).
        impact_frac = max_impact / 10_000
        max_by_impact = (pool.liquidity_usd / 2) * impact_frac / (1 - impact_frac)
        notional = min(
            self.cfg.probe_notional_usd,
            self.cfg.risk.cap_for(pool.instrument.asset_class),
            max_by_impact,
            cex_book.depth_quote(
                Side.SELL if cex_side is Side.BUY else Side.BUY, 15
            ) * Decimal("0.25"),
        )
        if notional <= 0:
            return None

        cex_walk = cex_book.walk(cex_side, notional)
        if cex_walk.base <= 0:
            return None

        impact_bps = pool.price_impact_bps(notional)
        gas = self.cfg.gas_for(pool.instrument.chain)
        dex_fee_bps = self.cfg.venue("dexscreener").taker_fee_bps

        costs = CostBreakdown(
            taker_fees_usd=(
                fee_cost(notional, self.fee_bps(cex_book.instrument.venue))
                + fee_cost(notional, dex_fee_bps)
            ),
            slippage_usd=(
                slippage_cost(
                    cex_walk,
                    cex_book.best_ask if cex_side is Side.BUY else cex_book.best_bid,
                )
                # Impact is paid on the pool leg, on average half the quoted
                # figure across the fill.
                + notional * impact_bps / 2 / 10_000
            ),
            gas_usd=gas * 2,     # swap in, and the eventual rebalance out
        )
        gross_usd = notional * abs(gap_bps) / 10_000
        net_usd = gross_usd - costs.total_usd
        net_bps = net_usd / notional * 10_000 if notional else ZERO
        if net_usd <= 0:
            return None

        warnings = [
            "DEX leg is manual/router-executed; not sent by the auto executor",
            "route through a private relay -- a public mempool swap gets sandwiched",
        ]
        penalty = Decimal("0.2")     # inherent execution uncertainty on-chain
        if pool.turnover < Decimal("0.2"):
            warnings.append(f"pool turnover {pool.turnover:.2f}x -- little real flow")
            penalty += Decimal("0.15")
        if impact_bps > max_impact / 2:
            warnings.append(f"price impact {impact_bps:.0f}bps at this size")
            penalty += Decimal("0.1")

        confidence = self.confidence_from(
            streak, cex_walk.fill_ratio, snap.ts_ms - pool.ts_ms, penalty
        )

        return self.new_opportunity(
            kind="cex_dex_gap",
            symbol=f"{pool.instrument.base}/USD",
            asset_class=pool.instrument.asset_class,
            legs=[self.make_leg(cex_book, cex_side, notional, cex_walk)],
            gross_edge_bps=abs(gap_bps),
            net_edge_bps=net_bps,
            notional_usd=notional,
            expected_pnl_usd=net_usd,
            costs=costs,
            confidence=confidence,
            ttl_ms=8_000,
            horizon="instant",
            inventory_ready=False,
            rationale=(
                f"{pool.instrument.base} pool on {pool.instrument.chain} prints "
                f"{pool.price_usd:.8f} vs {cex_mid:.8f} on "
                f"{cex_book.instrument.venue} ({gap_bps:+.0f}bps). "
                f"{'Sell into the pool' if dex_is_rich else 'Buy the pool'}, "
                f"{cex_side.value} the CEX leg. Impact {impact_bps:.0f}bps, "
                f"gas ${gas * 2:.2f}"
            ),
            warnings=warnings,
            meta={
                "chain": pool.instrument.chain,
                "pool": pool.instrument.pool,
                "pool_liquidity_usd": float(pool.liquidity_usd),
                "gap_bps": float(gap_bps),
                "impact_bps": float(impact_bps),
                "cex_venue": cex_book.instrument.venue,
                "dex_side": "sell_pool" if dex_is_rich else "buy_pool",
                "streak": streak,
            },
        )
