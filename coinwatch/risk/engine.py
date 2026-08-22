"""Pre-trade risk. The only thing standing between a signal and your money.

Design rule: the risk engine is the *last* word. Signals propose, the engine
disposes, and nothing downstream can widen a limit the engine set. Every
check returns a reason string, and rejected opportunities are persisted with
their reason -- a rejection log is how you find out your limits are wrong
before your P&L does.

Checks run cheapest-first so an obvious reject costs nothing.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from ..config import Config
from ..types import (
    AssetClass, Mode, Opportunity, RiskDecision, ZERO, now_ms,
)
from .killswitch import KillSwitch

log = logging.getLogger(__name__)


@dataclass
class RiskState:
    """Mutable running state the engine reasons about."""

    day: str = ""
    realized_pnl_usd: Decimal = ZERO
    trades_today: int = 0
    consecutive_losses: int = 0
    open_notional_usd: Decimal = ZERO
    venue_notional_usd: dict[str, Decimal] = field(default_factory=dict)
    class_notional_usd: dict[str, Decimal] = field(default_factory=dict)
    halted: bool = False
    halt_reason: str = ""

    @staticmethod
    def today() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def roll_day_if_needed(self) -> bool:
        current = self.today()
        if self.day != current:
            self.day = current
            self.realized_pnl_usd = ZERO
            self.trades_today = 0
            self.consecutive_losses = 0
            return True
        return False

    def record_fill(self, opp: Opportunity, notional: Decimal) -> None:
        self.trades_today += 1
        self.open_notional_usd += notional
        for venue in opp.venues:
            self.venue_notional_usd[venue] = (
                self.venue_notional_usd.get(venue, ZERO) + notional
            )
        cls = opp.asset_class.value
        self.class_notional_usd[cls] = (
            self.class_notional_usd.get(cls, ZERO) + notional
        )

    def record_close(self, notional: Decimal, pnl_usd: Decimal) -> None:
        self.open_notional_usd = max(ZERO, self.open_notional_usd - notional)
        self.realized_pnl_usd += pnl_usd
        if pnl_usd < 0:
            self.consecutive_losses += 1
        else:
            self.consecutive_losses = 0


class RiskEngine:
    def __init__(self, cfg: Config, state: Optional[RiskState] = None):
        self.cfg = cfg
        self.limits = cfg.risk
        self.state = state or RiskState(day=RiskState.today())
        self.kill = KillSwitch(cfg.risk.killswitch_file)

    # -- gates ------------------------------------------------------------
    def check(self, opp: Opportunity, mode: Mode) -> RiskDecision:
        decision = RiskDecision(approved=True)
        self.state.roll_day_if_needed()

        # 1. Global stops -- these halt everything, not just this trade.
        if self.kill.engaged:
            return decision.reject(f"kill switch: {self.kill.reason()}")
        if self.state.halted:
            return decision.reject(f"engine halted: {self.state.halt_reason}")
        if self.state.realized_pnl_usd <= -self.limits.max_daily_loss_usd:
            self.halt(
                f"daily loss limit hit: {self.state.realized_pnl_usd:.2f} USD"
            )
            return decision.reject(self.state.halt_reason)
        if self.state.consecutive_losses >= self.limits.max_consecutive_losses:
            self.halt(
                f"{self.state.consecutive_losses} consecutive losses -- "
                "the model is wrong about something, stopping to find out"
            )
            return decision.reject(self.state.halt_reason)
        if self.state.trades_today >= self.limits.max_daily_trades:
            return decision.reject(
                f"daily trade cap {self.limits.max_daily_trades} reached"
            )

        # 2. Is this opportunity even a trade?
        if not opp.legs:
            return decision.reject("informational only: no executable legs")
        if opp.kind in ("filtered", "hard_depeg_alert"):
            return decision.reject(f"non-tradable kind: {opp.kind}")
        if opp.is_expired():
            return decision.reject(f"quote expired ({now_ms() - opp.ts_ms}ms old)")

        # 3. Edge quality.
        if opp.net_edge_bps < self.limits.min_net_edge_bps:
            return decision.reject(
                f"net edge {opp.net_edge_bps:.1f}bps below "
                f"{self.limits.min_net_edge_bps}bps floor"
            )
        if opp.expected_pnl_usd < self.limits.min_expected_pnl_usd:
            return decision.reject(
                f"expected ${opp.expected_pnl_usd:.2f} below "
                f"${self.limits.min_expected_pnl_usd} minimum -- not worth the risk"
            )
        if opp.confidence < self.limits.min_confidence:
            return decision.reject(
                f"confidence {opp.confidence:.2f} below "
                f"{self.limits.min_confidence}"
            )
        streak = int(opp.meta.get("streak", 0) or 0)
        if streak < self.limits.persistence_ticks:
            return decision.reject(
                f"edge seen {streak}x, needs {self.limits.persistence_ticks} "
                "consecutive scans (phantom-arb guard)"
            )

        # 4. Execution feasibility.
        if not opp.inventory_ready and opp.horizon == "instant":
            return decision.reject(
                "instant-horizon trade without pre-positioned inventory "
                "(would require a transfer mid-trade)"
            )
        for leg in opp.legs:
            venue_cfg = self.cfg.venue(leg.venue)
            if mode is Mode.LIVE and venue_cfg.kind in ("cex", "perp"):
                if not venue_cfg.has_credentials():
                    return decision.reject(
                        f"{leg.venue}: no API credentials for a live leg"
                    )
            if venue_cfg.kind == "dex":
                return decision.reject(
                    f"{leg.venue}: DEX legs are not auto-executed "
                    "(manual/router only)"
                )
            expected_slip = abs(
                leg.expected_price - leg.limit_price
            ) / leg.limit_price * 10_000 if leg.limit_price else ZERO
            if expected_slip > self.limits.max_slippage_bps:
                return decision.reject(
                    f"{leg.venue} {leg.instrument.symbol}: expected slippage "
                    f"{expected_slip:.0f}bps over limit"
                )

        # 5. Sizing. Everything above passed, so decide how much.
        sized = self._size(opp, decision)
        if not decision.approved:
            return decision
        decision.scaled_notional_usd = sized
        return decision

    def _size(self, opp: Opportunity, decision: RiskDecision) -> Decimal:
        limits = self.limits
        caps: list[tuple[str, Decimal]] = [
            ("signal size", opp.notional_usd),
            ("per-trade cap", limits.max_notional_per_trade_usd),
            (f"{opp.asset_class.value} class cap", limits.cap_for(opp.asset_class)),
        ]
        # Remaining headroom against open exposure.
        caps.append((
            "open notional headroom",
            limits.max_open_notional_usd - self.state.open_notional_usd,
        ))
        for venue in opp.venues:
            used = self.state.venue_notional_usd.get(venue, ZERO)
            caps.append((
                f"{venue} venue headroom",
                min(
                    limits.max_notional_per_venue_usd - used,
                    self.cfg.venue(venue).max_notional_usd,
                ),
            ))
        # Confidence scales size: a 0.6-confidence edge gets 60% of the cap.
        caps.append(("confidence scaling", limits.max_notional_per_trade_usd * opp.confidence))

        binding_name, sized = min(caps, key=lambda c: c[1])
        if sized <= 0:
            decision.reject(f"no headroom: {binding_name} exhausted")
            return ZERO

        # Venue minimums: a trade too small to clear the minimum is not a
        # trade, and slicing below it just pays fees.
        for leg in opp.legs:
            min_notional = self.cfg.venue(leg.venue).min_notional_usd
            if sized < min_notional:
                decision.reject(
                    f"sized ${sized:.2f} below {leg.venue} minimum "
                    f"${min_notional:.2f}"
                )
                return ZERO

        # Re-check the edge at the reduced size: fixed costs (gas, withdrawal)
        # do not shrink with notional, so a smaller trade can be unprofitable
        # even when the full-size version was not.
        if sized < opp.notional_usd and opp.notional_usd > 0:
            scale = sized / opp.notional_usd
            variable = (
                opp.costs.taker_fees_usd + opp.costs.slippage_usd
                + opp.costs.borrow_usd
            ) * scale
            fixed = opp.costs.withdrawal_usd + opp.costs.gas_usd
            gross_scaled = (
                opp.expected_pnl_usd + opp.costs.total_usd
            ) * scale
            net_scaled = gross_scaled - variable - fixed - opp.costs.funding_usd * scale
            if net_scaled < limits.min_expected_pnl_usd:
                decision.reject(
                    f"at risk-limited size ${sized:.0f} the edge collapses to "
                    f"${net_scaled:.2f} (fixed costs do not scale down)"
                )
                return ZERO
            decision.reasons.append(
                f"sized down to ${sized:.0f} by {binding_name}; "
                f"expected ${net_scaled:.2f}"
            )
        else:
            decision.reasons.append(f"full size ${sized:.0f} ({binding_name})")

        # Concentration: no single venue may dominate open risk.
        for venue in opp.venues:
            projected = self.state.venue_notional_usd.get(venue, ZERO) + sized
            total = self.state.open_notional_usd + sized
            if total > 0 and projected / total > limits.max_venue_concentration:
                if total > limits.max_notional_per_trade_usd:
                    decision.reject(
                        f"{venue} would hold "
                        f"{projected / total:.0%} of open risk "
                        f"(cap {limits.max_venue_concentration:.0%})"
                    )
                    return ZERO
        return sized

    # -- state transitions -------------------------------------------------
    def halt(self, reason: str) -> None:
        self.state.halted = True
        self.state.halt_reason = reason
        log.critical("RISK HALT: %s", reason)
        self.kill.engage(reason)

    def resume(self) -> None:
        self.state.halted = False
        self.state.halt_reason = ""
        self.kill.release()

    def on_execution(
        self, opp: Opportunity, notional: Decimal, realized_pnl: Decimal, closed: bool
    ) -> None:
        self.state.record_fill(opp, notional)
        if closed:
            self.state.record_close(notional, realized_pnl)
