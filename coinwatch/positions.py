"""Open-position lifecycle.

Instant arbitrage rounds trip inside one execution; everything else -- carry
trades above all -- leaves a position that must be *managed*. This module owns
that lifecycle:

* **accrue** funding on every scan from the live funding snapshot, because the
  rate you opened at is not the rate you are earning now;
* **mark** the hedge: spot leg against the current book, perp leg against the
  current mark, so basis drift shows up as unrealized P&L instead of a
  surprise at close;
* **close** when the exit rule fires. For carry that is funding decaying below
  the exit threshold, funding flipping sign (you are now the one paying), or a
  stop on the position's total P&L (a hedge that is bleeding basis faster than
  it collects funding is a bad trade regardless of the thesis).

Positions are persisted, so a restart resumes managing what it was holding
rather than forgetting it -- forgetting an open short perp is how a "bug" turns
into a margin call.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Optional

from .config import Config
from .execution.base import Executor
from .types import (
    ExecutionResult, MarketSnapshot, Mode, Opportunity, Order, Position,
    PositionLeg, Side, ZERO, new_id, now_ms,
)

log = logging.getLogger(__name__)

HOURS_PER_YEAR = Decimal("8760")


class PositionManager:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.open: dict[str, Position] = {}

    # -- opening -----------------------------------------------------------
    def open_from(self, opp: Opportunity, result: ExecutionResult) -> Optional[Position]:
        """Create a Position from a successful execution that stays open."""
        if not (result.success and result.position_open):
            return None
        legs = [
            PositionLeg(
                instrument=o.instrument,
                side=o.side,
                base_qty=o.filled_base,
                entry_price=o.avg_price,
                entry_notional=o.filled_quote,
            )
            for o in result.orders
            if o.filled_base > 0
        ]
        if not legs:
            return None
        entry_cost = result.total_fees_usd + sum(
            (abs(o.slippage_bps) / 10_000 * o.filled_quote for o in result.orders),
            ZERO,
        )
        pos = Position(
            id=new_id("pos"),
            opportunity_id=opp.id,
            signal=opp.signal,
            kind=opp.kind,
            symbol=opp.symbol,
            asset_class=opp.asset_class,
            legs=legs,
            notional_usd=sum((l.entry_notional for l in legs), ZERO) / max(len(legs), 1),
            entry_cost_usd=entry_cost,
            exit_rule={
                "exit_annualized_pct": opp.meta.get("exit_below_annual_pct", 2.0),
                "max_loss_usd": float(
                    min(opp.expected_pnl_usd, Decimal("50"))
                ),
                "max_age_days": 14,
            },
            meta=dict(opp.meta),
        )
        self.open[pos.id] = pos
        log.info(
            "position opened %s %s/%s ~$%.0f entry cost $%.2f",
            pos.id, pos.signal, pos.symbol, pos.notional_usd, pos.entry_cost_usd,
        )
        return pos

    # -- marking -----------------------------------------------------------
    def mark_all(self, snap: MarketSnapshot, interval_s: float) -> list[tuple[Position, str]]:
        """Accrue and mark every open position; return those due to close."""
        due: list[tuple[Position, str]] = []
        for pos in list(self.open.values()):
            reason = self._mark_one(pos, snap, interval_s)
            if reason:
                due.append((pos, reason))
        return due

    def _mark_one(
        self, pos: Position, snap: MarketSnapshot, interval_s: float
    ) -> str:
        """Update accrual and mark P&L; return a close reason or ''."""
        perp_leg = next(
            (l for l in pos.legs
             if self.cfg.venue(l.instrument.venue).kind == "perp"),
            None,
        )
        annual_pct: Optional[Decimal] = None
        if perp_leg is not None:
            fund = snap.funding.get(perp_leg.instrument.key)
            if fund is not None:
                # Accrue continuously at the *current* rate: rate per interval
                # scaled by the fraction of an interval this scan covers.
                interval_frac = (
                    Decimal(str(interval_s)) /
                    (fund.interval_hours * Decimal("3600"))
                )
                direction = Decimal("1") if perp_leg.side is Side.SELL else Decimal("-1")
                pos.accrued_usd += (
                    perp_leg.entry_notional * fund.funding_rate
                    * interval_frac * direction
                )
                annual_pct = fund.annualized_funding * 100 * direction

                # Mark the perp leg against current mark price.
                perp_mark = (
                    (perp_leg.entry_price - fund.mark) * perp_leg.base_qty
                    if perp_leg.side is Side.SELL
                    else (fund.mark - perp_leg.entry_price) * perp_leg.base_qty
                )
            else:
                perp_mark = ZERO
        else:
            perp_mark = ZERO

        spot_mark = ZERO
        for leg in pos.legs:
            if leg is perp_leg:
                continue
            book = snap.books.get(leg.instrument.key)
            price = book.mid if book and book.mid else None
            if price is None:
                continue
            if leg.side is Side.BUY:
                spot_mark += (price - leg.entry_price) * leg.base_qty
            else:
                spot_mark += (leg.entry_price - price) * leg.base_qty
        pos.mark_pnl_usd = spot_mark + perp_mark

        # -- exit rules ----------------------------------------------------
        rule = pos.exit_rule
        if annual_pct is not None:
            floor = Decimal(str(rule.get("exit_annualized_pct", 2.0)))
            if annual_pct < 0:
                return f"funding flipped against us ({annual_pct:.1f}% annualized)"
            if annual_pct < floor:
                return (
                    f"carry decayed to {annual_pct:.1f}% annualized "
                    f"(exit floor {floor}%)"
                )
        max_loss = Decimal(str(rule.get("max_loss_usd", 50)))
        if pos.total_pnl_usd < -max_loss:
            return (
                f"position stop: total P&L ${pos.total_pnl_usd:.2f} "
                f"breached -${max_loss:.2f}"
            )
        max_age = Decimal(str(rule.get("max_age_days", 14)))
        if pos.age_hours > max_age * 24:
            return f"max age {max_age}d reached"
        return ""

    # -- closing -----------------------------------------------------------
    def close(
        self, pos: Position, reason: str, executor: Executor
    ) -> ExecutionResult:
        """Flatten every leg at market via the executor's unwind path."""
        result = ExecutionResult(
            opportunity_id=pos.opportunity_id, mode=executor.mode, orders=[]
        )
        for leg in pos.legs:
            pseudo = Order(
                id=new_id("ord"),
                opportunity_id=pos.opportunity_id,
                instrument=leg.instrument,
                side=leg.side,
                quote_notional=leg.entry_notional,
                limit_price=leg.entry_price,
                expected_price=leg.entry_price,
            )
            pseudo.filled_base = leg.base_qty
            pseudo.filled_quote = leg.entry_notional
            try:
                undo = executor.unwind(pseudo, None)  # type: ignore[arg-type]
                result.orders.append(undo)
            except Exception as exc:  # noqa: BLE001
                log.critical(
                    "close failed on %s %s: %s -- leg remains open",
                    leg.instrument.venue, leg.instrument.symbol, exc,
                )
                result.message += f" | close failed on {leg.instrument.venue}"

        # Realized = everything the position earned and paid over its life.
        close_fees = sum((o.fee_usd for o in result.orders), ZERO)
        pos.realized_pnl_usd = (
            pos.accrued_usd + pos.mark_pnl_usd - pos.entry_cost_usd - close_fees
        )
        pos.closed = True
        pos.close_reason = reason
        result.success = all(o.filled_base > 0 for o in result.orders) if result.orders else False
        result.realized_pnl_usd = pos.realized_pnl_usd
        result.message = (result.message or f"closed: {reason}").strip(" |")
        self.open.pop(pos.id, None)
        log.warning(
            "position closed %s (%s): realized $%.2f over %.1fh "
            "(accrued %.2f, mark %.2f, costs %.2f)",
            pos.id, reason, pos.realized_pnl_usd, pos.age_hours,
            pos.accrued_usd, pos.mark_pnl_usd, pos.entry_cost_usd + close_fees,
        )
        return result

    @property
    def open_notional_usd(self) -> Decimal:
        return sum((p.notional_usd for p in self.open.values()), ZERO)
