"""The scan loop.

    feeds -> snapshot -> signals -> rank -> risk -> execute -> persist

Ordering matters. Ranking happens before risk so the best opportunity gets
first claim on limited headroom; risk runs per-opportunity so an early trade
consuming the venue budget correctly blocks a later one.
"""

from __future__ import annotations

import logging
import signal as os_signal
import time
from decimal import Decimal
from typing import Callable, Optional

from .config import Config, dex_tokens, perp_pairs, spot_pairs
from .feeds import CcxtPerpFeed, CcxtSpotFeed, CompositeFeed, DexScreenerFeed, SyntheticFeed
from .feeds.base import Feed, fresh_snapshot
from .execution.router import ExecutionRouter
from .positions import PositionManager
from .risk import RiskEngine, RiskState
from .signals import SignalContext, build_signals
from .store import Store
from .types import (
    ExecutionResult, MarketSnapshot, Mode, Opportunity, RiskDecision, ZERO,
    now_ms,
)

log = logging.getLogger(__name__)


def build_feeds(cfg: Config, synthetic: bool = False, seed: int = 7,
                stress: bool = False) -> Feed:
    if synthetic:
        return SyntheticFeed(cfg, seed=seed, stress=stress)
    feeds: list[Feed] = []
    spot = spot_pairs(cfg)
    for venue in cfg.enabled_venues("cex"):
        feeds.append(CcxtSpotFeed(cfg, venue, spot))
    perps = perp_pairs(cfg)
    for venue in cfg.enabled_venues("perp"):
        feeds.append(CcxtPerpFeed(cfg, venue, perps))
    tokens = dex_tokens(cfg)
    if tokens and any(v.name == "dexscreener" for v in cfg.enabled_venues("dex")):
        feeds.append(DexScreenerFeed(cfg, tokens))
    return CompositeFeed(feeds, timeout_s=min(10.0, cfg.scan_interval_s * 0.8))


class ScanResult:
    def __init__(self, snapshot: MarketSnapshot):
        self.snapshot = snapshot
        self.opportunities: list[Opportunity] = []
        self.decisions: dict[str, RiskDecision] = {}
        self.executions: list[ExecutionResult] = []
        self.duration_ms: int = 0

    @property
    def approved(self) -> list[Opportunity]:
        return [
            o for o in self.opportunities
            if self.decisions.get(o.id) and self.decisions[o.id].approved
        ]


class Engine:
    def __init__(
        self,
        cfg: Config,
        mode: Optional[Mode] = None,
        feed: Optional[Feed] = None,
        store: Optional[Store] = None,
        confirm_token: str = "",
        allow_directional: bool = False,
    ):
        self.cfg = cfg
        self.mode = mode or cfg.mode
        self.store = store or Store(cfg.db_path)
        self.feed = feed or build_feeds(cfg)
        self.signals = build_signals(cfg)
        self.ctx = SignalContext(cfg)
        self.risk = RiskEngine(cfg, state=self.store.load_risk_state())
        self._latest: Optional[MarketSnapshot] = None
        self.positions = PositionManager(cfg)
        for pos in self.store.load_open_positions():
            self.positions.open[pos.id] = pos
        if self.positions.open:
            log.warning(
                "resumed %d open position(s) from a previous run",
                len(self.positions.open),
            )
        self.router = ExecutionRouter(
            cfg,
            self.mode,
            snapshot_provider=lambda: self._latest,
            confirm_token=confirm_token,
            allow_directional=allow_directional,
        )
        self._stop = False
        self.on_scan: Optional[Callable[[ScanResult], None]] = None

    # -- one tick -----------------------------------------------------------
    def scan_once(self) -> ScanResult:
        started = time.time()
        snapshot = fresh_snapshot()
        self.feed.poll(snapshot)
        self._latest = snapshot

        result = ScanResult(snapshot)

        # Manage what we already hold before looking for anything new: an
        # exit that is due outranks any entry.
        for pos, reason in self.positions.mark_all(
            snapshot, self.cfg.scan_interval_s
        ):
            if self.mode is Mode.SCAN:
                log.warning(
                    "scan mode: position %s due to close (%s) but no executor",
                    pos.id, reason,
                )
                self.store.save_position(pos)
                continue
            closed = self.positions.close(pos, reason, self.router.executor)
            self.store.record_execution(closed)
            self.store.save_position(pos)
            self.risk.state.record_close(pos.notional_usd, pos.realized_pnl_usd)
            result.executions.append(closed)
        for pos in self.positions.open.values():
            self.store.save_position(pos)

        for sig in self.signals:
            try:
                result.opportunities.extend(sig.scan(snapshot, self.ctx))
            except Exception as exc:  # noqa: BLE001 - one bad signal must not
                log.exception("signal %s failed: %s", sig.name, exc)  # kill the loop
                snapshot.errors[f"signal:{sig.name}"] = str(exc)[:200]

        # Best first: limited risk headroom should go to the best edge.
        result.opportunities.sort(key=lambda o: -o.score)

        held = {
            (p.signal, p.symbol) for p in self.positions.open.values()
        }
        for opp in result.opportunities:
            # One position per signal+symbol: without this, a persistent carry
            # signal stacks a fresh position every scan until the caps choke.
            if (opp.signal, opp.symbol) in held:
                decision = RiskDecision(approved=False)
                decision.reject("already holding a position from this signal+symbol")
                result.decisions[opp.id] = decision
                self.store.record_opportunity(opp, decision)
                continue
            decision = self.risk.check(opp, self.mode)
            result.decisions[opp.id] = decision
            self.store.record_opportunity(opp, decision)
            if not decision.approved:
                continue
            notional = decision.scaled_notional_usd or ZERO
            execution = self.router.execute(opp, notional)
            if execution is None:
                continue
            result.executions.append(execution)
            self.store.record_execution(execution)
            pos = self.positions.open_from(opp, execution)
            if pos is not None:
                self.store.save_position(pos)
                held.add((opp.signal, opp.symbol))
            # Only a trade that ended flat has realized anything; an opened
            # position realizes at close, via the position manager.
            self.risk.on_execution(
                opp, notional, execution.realized_pnl_usd,
                closed=execution.success and not execution.position_open,
            )
            if execution.unwound:
                log.warning(
                    "unwound %s -- treating as a loss for the streak counter",
                    opp.id,
                )

        self.ctx.decay()
        self.store.save_risk_state(self.risk.state)
        result.duration_ms = int((time.time() - started) * 1000)
        self.store.record_scan(
            ts_ms=snapshot.ts_ms,
            books=len(snapshot.books),
            pools=len(snapshot.pools),
            funding=len(snapshot.funding),
            opportunities=len(result.opportunities),
            approved=len(result.approved),
            errors=snapshot.errors,
            duration_ms=result.duration_ms,
        )
        if self.on_scan:
            self.on_scan(result)
        return result

    # -- loop ----------------------------------------------------------------
    def run(self, max_ticks: Optional[int] = None) -> None:
        self._install_signal_handlers()
        tick = 0
        log.info(
            "coinwatch starting in %s mode | %d signals | interval %ds",
            self.mode.value, len(self.signals), self.cfg.scan_interval_s,
        )
        while not self._stop:
            tick += 1
            try:
                result = self.scan_once()
                log.info(
                    "tick %d: %d books, %d opportunities, %d approved, "
                    "%d executed in %dms",
                    tick, len(result.snapshot.books), len(result.opportunities),
                    len(result.approved), len(result.executions),
                    result.duration_ms,
                )
            except Exception as exc:  # noqa: BLE001
                log.exception("scan failed: %s", exc)
            if self.risk.state.halted:
                log.critical(
                    "engine halted (%s) -- stopping loop", self.risk.state.halt_reason
                )
                break
            if max_ticks is not None and tick >= max_ticks:
                break
            self._sleep(self.cfg.scan_interval_s)
        self.close()

    def _sleep(self, seconds: float) -> None:
        """Interruptible sleep so ctrl-C stops within a second."""
        deadline = time.time() + seconds
        while time.time() < deadline and not self._stop:
            time.sleep(min(0.5, max(0.0, deadline - time.time())))

    def _install_signal_handlers(self) -> None:
        def handler(signum, _frame):
            log.warning("signal %s received -- finishing tick and stopping", signum)
            self._stop = True

        try:
            os_signal.signal(os_signal.SIGINT, handler)
            os_signal.signal(os_signal.SIGTERM, handler)
        except ValueError:  # not on the main thread (tests)
            pass

    def stop(self) -> None:
        self._stop = True

    def close(self) -> None:
        self.feed.close()
        self.router.close()
        self.store.save_risk_state(self.risk.state)
        self.store.close()
