"""Memecoin flow and structure.

This is not an arbitrage signal and it is labelled as such: there is no
riskless leg, no par anchor, and no hedge. It is a *directional* momentum
signal with the survivability filters that matter for long-tail tokens,
because the way you lose money on memecoins is almost never a bad entry -- it
is discovering there was no exit.

Filters, in the order that kills the most candidates:

1. **Liquidity floor.** If you cannot exit your own position at less than a
   few percent impact, position size is a fiction. Every candidate is sized
   against the pool, not the account.
2. **Pair age.** Sub-24h pairs are where honeypots, mint-authority rugs, and
   LP pulls live. Age does not make a token safe; it makes it *survived*.
3. **FDV to liquidity.** A $400m FDV on $600k of liquidity means unlocked
   supply vastly exceeds the exit door. That ratio is the single best
   predictor of a token that only goes down.
4. **Volume against liquidity.** Turnover under ~0.3x is a dead pool; over
   ~20x with flat price is usually wash trading.
5. **Buy/sell imbalance.** Direction of flow over the last 5 minutes, used
   only after everything above passes.

Nothing here is auto-executed by default: the router treats ``momentum`` as a
directional kind and requires explicit opt-in.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Optional

from ..types import (
    AssetClass, CostBreakdown, MarketSnapshot, Opportunity, PoolSnapshot, Side,
    ZERO,
)
from .base import Signal, SignalContext


class MemecoinFlowSignal(Signal):
    name = "memecoin_flow"

    def scan(self, snap: MarketSnapshot, ctx: SignalContext) -> list[Opportunity]:
        if not self.enabled:
            return []
        out: list[Opportunity] = []
        for pool in snap.pools.values():
            opp = self._evaluate(snap, ctx, pool)
            if opp is not None:
                out.append(opp)
        return out

    def _evaluate(
        self, snap: MarketSnapshot, ctx: SignalContext, pool: PoolSnapshot
    ) -> Optional[Opportunity]:
        p = self.params
        min_liq = p.dec("min_liquidity_usd", "150000")
        min_vol = p.dec("min_volume_24h_usd", "500000")
        min_age = p.dec("min_pair_age_hours", "24")
        max_fdv_ratio = p.dec("max_fdv_to_liquidity", "60")
        momentum_pct = p.dec("momentum_5m_pct", "4")
        min_ratio = p.dec("min_buy_sell_ratio", "1.4")

        rejects: list[str] = []
        if pool.liquidity_usd < min_liq:
            rejects.append(
                f"liquidity ${pool.liquidity_usd:,.0f} < ${min_liq:,.0f} floor"
            )
        if pool.volume_24h_usd < min_vol:
            rejects.append(f"24h volume ${pool.volume_24h_usd:,.0f} too thin")
        if pool.age_hours < min_age:
            rejects.append(f"pair only {pool.age_hours:.1f}h old")
        fdv_ratio = (
            pool.fdv_usd / pool.liquidity_usd if pool.liquidity_usd else Decimal("9999")
        )
        if fdv_ratio > max_fdv_ratio:
            rejects.append(
                f"FDV/liquidity {fdv_ratio:.0f}x -- unlocked supply dwarfs the exit"
            )
        if pool.turnover > Decimal("25"):
            rejects.append(f"turnover {pool.turnover:.0f}x suggests wash volume")

        if rejects:
            # Rejections are recorded, not silently dropped: knowing *why* a
            # trending token was skipped is most of the value of the filter.
            return self._rejection(pool, rejects, fdv_ratio)

        buys, sells = pool.buys_5m, max(pool.sells_5m, 1)
        ratio = Decimal(buys) / Decimal(sells)
        key = f"meme:{pool.instrument.base}"
        streak = ctx.observe(key, pool.price_change_5m)

        if pool.price_change_5m < momentum_pct or ratio < min_ratio:
            return None

        # Size to a 1% self-impact ceiling, then cap by the meme class limit.
        max_by_impact = pool.liquidity_usd * Decimal("0.005")
        notional = min(self.cfg.risk.cap_for(AssetClass.MEME), max_by_impact)
        if notional <= 0:
            return None

        gas = self.cfg.gas_for(pool.instrument.chain)
        impact_bps = pool.price_impact_bps(notional)
        costs = CostBreakdown(
            taker_fees_usd=notional * self.cfg.venue("dexscreener").taker_fee_bps / 10_000,
            slippage_usd=notional * impact_bps / 10_000,
            gas_usd=gas * 2,
        )
        # Expected value, not a promise: momentum continuation is a
        # probability, so the target is deliberately modest relative to the
        # move that triggered it.
        target_pct = pool.price_change_5m / 2
        gross_usd = notional * target_pct / 100
        net_usd = gross_usd - costs.total_usd
        if net_usd <= 0:
            return None

        zscore = ctx.zscore(key, pool.price_change_5m)
        penalty = Decimal("0.25")     # directional trades never get high marks
        warnings = [
            "DIRECTIONAL: no hedge, no par anchor -- this can go to zero",
            f"exit budget: {impact_bps:.0f}bps impact to unwind ${notional:,.0f}",
        ]
        if pool.age_hours < 168:
            warnings.append(f"pair is {pool.age_hours / 24:.1f} days old")
            penalty += Decimal("0.1")
        if zscore is not None and zscore < Decimal("1"):
            warnings.append("move is unremarkable versus this token's own history")
            penalty += Decimal("0.15")

        confidence = self.confidence_from(
            streak, Decimal("1"), snap.ts_ms - pool.ts_ms, penalty
        )

        from ..types import Instrument, Leg
        leg = Leg(
            instrument=pool.instrument,
            side=Side.BUY,
            quote_notional=notional,
            limit_price=pool.price_usd * (1 + impact_bps / 10_000),
            expected_price=pool.price_usd,
            expected_base=notional / pool.price_usd if pool.price_usd else ZERO,
            fee_bps=self.cfg.venue("dexscreener").taker_fee_bps,
            note=f"router swap on {pool.instrument.chain}",
        )

        return self.new_opportunity(
            kind="momentum",
            symbol=pool.instrument.symbol,
            asset_class=AssetClass.MEME,
            legs=[leg],
            gross_edge_bps=target_pct * 100,
            net_edge_bps=net_usd / notional * 10_000,
            notional_usd=notional,
            expected_pnl_usd=net_usd,
            costs=costs,
            confidence=confidence,
            ttl_ms=30_000,
            horizon="instant",
            inventory_ready=False,
            rationale=(
                f"{pool.instrument.base} +{pool.price_change_5m:.1f}% in 5m on "
                f"{buys}/{sells} buy/sell ({ratio:.2f}x), "
                f"${pool.liquidity_usd:,.0f} liquidity, "
                f"{pool.turnover:.1f}x turnover, FDV/liq {fdv_ratio:.0f}x, "
                f"pair {pool.age_hours / 24:.0f}d old"
            ),
            warnings=warnings,
            meta={
                "chain": pool.instrument.chain,
                "liquidity_usd": float(pool.liquidity_usd),
                "volume_24h_usd": float(pool.volume_24h_usd),
                "fdv_to_liquidity": float(fdv_ratio),
                "turnover": float(pool.turnover),
                "buy_sell_ratio": float(ratio),
                "age_hours": float(pool.age_hours),
                "change_5m": float(pool.price_change_5m),
                "change_1h": float(pool.price_change_1h),
                "change_24h": float(pool.price_change_24h),
                "impact_bps": float(impact_bps),
                "zscore": float(zscore) if zscore is not None else None,
                "streak": streak,
            },
        )

    def _rejection(
        self, pool: PoolSnapshot, reasons: list[str], fdv_ratio: Decimal
    ) -> Opportunity:
        """A zero-size record explaining why a candidate was filtered out."""
        return self.new_opportunity(
            kind="filtered",
            symbol=pool.instrument.symbol,
            asset_class=AssetClass.MEME,
            legs=[],
            gross_edge_bps=ZERO,
            net_edge_bps=ZERO,
            notional_usd=ZERO,
            expected_pnl_usd=ZERO,
            costs=CostBreakdown(),
            confidence=ZERO,
            ttl_ms=60_000,
            horizon="instant",
            inventory_ready=False,
            rationale=f"{pool.instrument.base} filtered: " + "; ".join(reasons),
            warnings=reasons,
            meta={
                "liquidity_usd": float(pool.liquidity_usd),
                "fdv_to_liquidity": float(fdv_ratio),
                "age_hours": float(pool.age_hours),
                "filtered": True,
            },
        )
