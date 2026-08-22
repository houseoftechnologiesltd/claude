"""Chooses an executor and enforces the mode gate.

The router is the single place where "should we actually send this?" is
answered. Nothing else in the codebase constructs a LiveExecutor.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Optional

from ..config import Config, LiveGateError, check_live_gate
from ..types import ExecutionResult, Mode, Opportunity, ZERO
from .base import Executor
from .live import LiveExecutor
from .paper import PaperExecutor

log = logging.getLogger(__name__)

#: Kinds the router will never auto-execute regardless of mode. Each is either
#: informational or requires a human step (an issuer account, an on-chain
#: router, a directional view).
MANUAL_ONLY_KINDS = {
    "redemption",         # needs an issuer redemption account
    "cex_dex_gap",        # needs an on-chain swap through a private relay
    "momentum",           # directional, no hedge
    "filtered",
    "hard_depeg_alert",
}


class ExecutionRouter:
    def __init__(
        self,
        cfg: Config,
        mode: Mode,
        snapshot_provider=None,
        confirm_token: str = "",
        allow_directional: bool = False,
    ):
        self.cfg = cfg
        self.mode = mode
        self.allow_directional = allow_directional
        self._paper = PaperExecutor(cfg, snapshot_provider=snapshot_provider)
        self._live: Optional[LiveExecutor] = None

        if mode is Mode.LIVE:
            # Raises if any gate condition is unmet. Deliberately fails at
            # construction, not at the first order.
            check_live_gate(cfg, confirm_token)
            self._live = LiveExecutor(cfg)
            log.critical(
                "LIVE MODE ARMED -- orders will be placed with real funds. "
                "Kill switch: touch %s", cfg.risk.killswitch_file,
            )

    @property
    def executor(self) -> Executor:
        if self.mode is Mode.LIVE and self._live is not None:
            return self._live
        return self._paper

    def can_execute(self, opp: Opportunity) -> tuple[bool, str]:
        if self.mode is Mode.SCAN:
            return False, "scan mode: detection only"
        if opp.kind in MANUAL_ONLY_KINDS:
            if opp.kind == "momentum" and self.allow_directional:
                return True, ""
            return False, f"{opp.kind} is manual-only (see rationale)"
        if not opp.legs:
            return False, "no executable legs"
        return True, ""

    def execute(
        self, opp: Opportunity, notional_usd: Decimal
    ) -> Optional[ExecutionResult]:
        ok, reason = self.can_execute(opp)
        if not ok:
            log.info("not executing %s: %s", opp.id, reason)
            return None
        result = self.executor.execute(opp, notional_usd)
        log.info(
            "%s %s: %s (pnl %.2f)",
            result.mode.value, opp.id, result.message, result.realized_pnl_usd,
        )
        return result

    def close(self) -> None:
        self._paper.close()
        if self._live is not None:
            self._live.close()
