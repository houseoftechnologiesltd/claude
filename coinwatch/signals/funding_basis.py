"""Perpetual funding harvest and cash-and-carry basis.

The trade: buy spot, short the perpetual of the same size. Delta is flat, so
the position does not care where the price goes; the return is the funding
payment collected every interval from the longs.

Why it is the most reliable crypto strategy: funding is a *scheduled* cash
flow, not a race against other bots. You are not competing for a millisecond
of latency, you are competing on cost of capital and the discipline to unwind
when the carry disappears.

What kills people:
* **Ignoring the entry basis.** If the perp trades 200bps above index, you pay
  that 200bps to get in and need many funding periods just to break even.
* **Funding is not a promise.** It resets each interval. An 80% annualized
  print can be 4% eight hours later, which is why ``exit_annualized_pct``
  exists and the position is marked against it every scan.
* **Liquidation on the short leg.** The short perp needs margin. A 40% rally
  liquidates a thinly-margined short while the spot leg is fine but unhelpful.
  Sizing here assumes the whole notional is margined; do not lever this.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Optional

from ..types import (
    AssetClass, CostBreakdown, FundingSnapshot, MarketSnapshot, Opportunity,
    OrderBook, Side, ZERO,
)
from .base import Signal, SignalContext, fee_cost, slippage_cost

HUNDRED = Decimal("100")


class FundingBasisSignal(Signal):
    name = "funding_basis"

    def scan(self, snap: MarketSnapshot, ctx: SignalContext) -> list[Opportunity]:
        if not self.enabled:
            return []
        min_annual = self.params.dec("min_annualized_pct", "8")
        max_basis = self.params.dec("max_basis_bps", "250")
        out: list[Opportunity] = []

        for fund in snap.funding.values():
            base = fund.instrument.base
            spot_book = self._best_spot(snap, base)
            if spot_book is None:
                continue
            opp = self._price(snap, ctx, fund, spot_book, min_annual, max_basis)
            if opp is not None:
                out.append(opp)
        return out

    def _best_spot(self, snap: MarketSnapshot, base: str) -> Optional[OrderBook]:
        """Cheapest usable spot ask for the base asset, any USD-quote pair."""
        candidates = [
            b for b in snap.books.values()
            if b.instrument.base == base
            and b.instrument.quote in ("USDT", "USDC", "USD")
            and self.book_is_usable(b, snap.ts_ms)[0]
        ]
        if not candidates:
            return None
        return min(candidates, key=lambda b: b.best_ask)

    def _price(
        self,
        snap: MarketSnapshot,
        ctx: SignalContext,
        fund: FundingSnapshot,
        spot_book: OrderBook,
        min_annual: Decimal,
        max_basis: Decimal,
    ) -> Optional[Opportunity]:
        annual_pct = fund.annualized_funding * HUNDRED
        key = f"carry:{fund.instrument.key}"
        streak = ctx.observe(key, annual_pct)

        # Positive funding: longs pay shorts -> long spot / short perp.
        # Negative funding: shorts pay longs -> the reverse, which needs
        # borrowing the spot asset, so it is reported but flagged.
        direction = "long_spot_short_perp" if fund.funding_rate > 0 else "short_spot_long_perp"
        if abs(annual_pct) < min_annual:
            return None

        notional = min(
            self.cfg.probe_notional_usd,
            self.cfg.risk.cap_for(AssetClass.DERIVATIVE),
            spot_book.depth_quote(Side.SELL, 20) * Decimal("0.25"),
        )
        if notional <= 0:
            return None

        spot_side = Side.BUY if fund.funding_rate > 0 else Side.SELL
        spot_walk = spot_book.walk(spot_side, notional)
        if spot_walk.base <= 0:
            return None

        perp_venue = self.cfg.venue(fund.instrument.venue)
        spot_venue = self.cfg.venue(spot_book.instrument.venue)

        # Entry cost: two taker fees plus whatever the basis charges us to
        # open. Shorting a perp that trades above index earns the basis back;
        # shorting one below index pays it.
        basis_cost_bps = fund.basis_bps if fund.funding_rate > 0 else -fund.basis_bps
        basis_cost_usd = -notional * basis_cost_bps / 10_000

        costs = CostBreakdown(
            taker_fees_usd=(
                fee_cost(notional, spot_venue.taker_fee_bps)
                + fee_cost(notional, perp_venue.taker_fee_bps)
            ),
            slippage_usd=slippage_cost(
                spot_walk,
                spot_book.best_ask if spot_side is Side.BUY else spot_book.best_bid,
            ),
            funding_usd=basis_cost_usd,
        )
        # Round trip: we pay fees again to close.
        round_trip_fees = costs.taker_fees_usd
        costs.taker_fees_usd += round_trip_fees

        # One interval of funding, and the holding period needed to clear costs.
        funding_per_interval = notional * abs(fund.funding_rate)
        if funding_per_interval <= 0:
            return None
        intervals_to_breakeven = costs.total_usd / funding_per_interval

        # Value the trade over a realistic 7-day hold, not to infinity.
        hold_days = Decimal("7")
        intervals = hold_days * Decimal("24") / fund.interval_hours
        gross_usd = funding_per_interval * intervals
        net_usd = gross_usd - costs.total_usd
        net_bps = net_usd / notional * 10_000 if notional else ZERO

        warnings: list[str] = []
        penalty = ZERO
        if abs(fund.basis_bps) > max_basis:
            warnings.append(
                f"basis {fund.basis_bps:.0f}bps exceeds {max_basis:.0f}bps -- "
                "this is a squeeze, entry cost eats the carry"
            )
            penalty += Decimal("0.35")
        if direction == "short_spot_long_perp":
            warnings.append(
                "negative funding: requires borrowing spot; borrow cost is not "
                "modelled here and is often larger than the carry"
            )
            penalty += Decimal("0.3")
        if intervals_to_breakeven > intervals / 2:
            warnings.append(
                f"needs {intervals_to_breakeven:.1f} funding periods just to "
                "cover entry+exit costs"
            )
            penalty += Decimal("0.2")
        if fund.open_interest_usd and fund.open_interest_usd < Decimal("2e7"):
            warnings.append("thin open interest; unwind may be costly")
            penalty += Decimal("0.1")

        confidence = self.confidence_from(
            streak, spot_walk.fill_ratio, snap.ts_ms - fund.ts_ms, penalty
        )
        if net_usd <= 0:
            return None

        legs = [
            self.make_leg(spot_book, spot_side, notional, spot_walk),
        ]
        # The perp leg has no book in the snapshot; construct it from mark.
        from ..types import Leg
        perp_side = Side.SELL if fund.funding_rate > 0 else Side.BUY
        legs.append(
            Leg(
                instrument=fund.instrument,
                side=perp_side,
                quote_notional=notional,
                limit_price=fund.mark * (
                    Decimal("0.999") if perp_side is Side.SELL else Decimal("1.001")
                ),
                expected_price=fund.mark,
                expected_base=notional / fund.mark if fund.mark else ZERO,
                fee_bps=perp_venue.taker_fee_bps,
                note="delta hedge leg -- must fill or the spot leg is naked",
            )
        )

        return self.new_opportunity(
            kind="carry",
            symbol=fund.instrument.symbol,
            asset_class=AssetClass.DERIVATIVE,
            legs=legs,
            gross_edge_bps=gross_usd / notional * 10_000,
            net_edge_bps=net_bps,
            notional_usd=notional,
            expected_pnl_usd=net_usd,
            costs=costs,
            confidence=confidence,
            ttl_ms=60_000,
            horizon="days",
            rationale=(
                f"{fund.instrument.base} funding {annual_pct:+.1f}% annualized on "
                f"{fund.instrument.venue}; {direction.replace('_', ' ')} holds delta "
                f"flat and collects ${funding_per_interval:.2f} every "
                f"{fund.interval_hours:.0f}h. Basis {fund.basis_bps:+.0f}bps, "
                f"breakeven in {intervals_to_breakeven:.1f} periods"
            ),
            warnings=warnings,
            meta={
                "direction": direction,
                "annualized_pct": float(annual_pct),
                "basis_bps": float(fund.basis_bps),
                "interval_hours": float(fund.interval_hours),
                "funding_per_interval_usd": float(funding_per_interval),
                "breakeven_intervals": float(intervals_to_breakeven),
                "open_interest_usd": float(fund.open_interest_usd),
                "exit_below_annual_pct": float(
                    self.params.dec("exit_annualized_pct", "2")
                ),
                "streak": streak,
            },
        )
