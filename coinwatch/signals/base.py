"""Signal interface and the shared cost model.

Every signal answers one question: *after everything is paid, is there money
left?* The cost model here is deliberately pessimistic. A scanner that
overstates edge is worse than no scanner, because it spends real money to
discover its own optimism.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections import defaultdict, deque
from decimal import Decimal
from typing import Deque, Iterable, Optional

from ..config import Config
from ..types import (
    AssetClass, CostBreakdown, Instrument, Leg, MarketSnapshot, Opportunity,
    OrderBook, Side, Walk, ZERO, new_id, now_ms,
)

log = logging.getLogger(__name__)


class SignalContext:
    """Carries state that must survive across scan ticks.

    The important piece is ``persistence``: an edge that appears on one tick
    and vanishes on the next was almost always a stale quote, an API cache, or
    someone else's fill you were never going to get. Requiring an edge to
    survive N consecutive ticks removes most phantom arbitrage.
    """

    def __init__(self, cfg: Config, history_len: int = 240):
        self.cfg = cfg
        self.history_len = history_len
        self._edge_history: dict[str, Deque[Decimal]] = defaultdict(
            lambda: deque(maxlen=history_len)
        )
        self._streak: dict[str, int] = defaultdict(int)
        self._last_seen: dict[str, int] = {}

    def observe(self, key: str, net_edge_bps: Decimal) -> int:
        """Record an edge observation, return the current positive streak."""
        self._edge_history[key].append(net_edge_bps)
        self._last_seen[key] = now_ms()
        if net_edge_bps > 0:
            self._streak[key] += 1
        else:
            self._streak[key] = 0
        return self._streak[key]

    def streak(self, key: str) -> int:
        return self._streak.get(key, 0)

    def history(self, key: str) -> list[Decimal]:
        return list(self._edge_history.get(key, ()))

    def zscore(self, key: str, value: Decimal, min_samples: int = 20) -> Optional[Decimal]:
        """How unusual is this observation against its own recent history?

        Used to separate 'wide because the market is dislocated' from 'wide
        because this pair is always wide'.
        """
        hist = self.history(key)
        if len(hist) < min_samples:
            return None
        mean = sum(hist, ZERO) / Decimal(len(hist))
        var = sum(((h - mean) ** 2 for h in hist), ZERO) / Decimal(len(hist))
        if var <= 0:
            return None
        std = var.sqrt()
        return (value - mean) / std

    def decay(self, max_age_ms: int = 900_000) -> None:
        """Forget keys we have not seen recently so memory stays bounded."""
        cutoff = now_ms() - max_age_ms
        stale = [k for k, ts in self._last_seen.items() if ts < cutoff]
        for key in stale:
            self._edge_history.pop(key, None)
            self._streak.pop(key, None)
            self._last_seen.pop(key, None)


class Signal(ABC):
    """Base class. ``scan`` returns priced opportunities, never orders."""

    name: str = "signal"

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.params = cfg.signal(self.name)

    @property
    def enabled(self) -> bool:
        return self.params.enabled

    @abstractmethod
    def scan(self, snap: MarketSnapshot, ctx: SignalContext) -> list[Opportunity]:
        ...

    # -- shared helpers ---------------------------------------------------
    def fee_bps(self, venue: str) -> Decimal:
        return self.cfg.venue(venue).taker_fee_bps

    def book_is_usable(self, book: OrderBook, ref_ts: int) -> tuple[bool, str]:
        if book.is_crossed():
            return False, "crossed book"
        if not book.bids or not book.asks:
            return False, "empty side"
        age = ref_ts - book.ts_ms
        if age > self.cfg.risk.max_quote_age_ms:
            return False, f"stale quote {age}ms"
        return True, ""

    def make_leg(
        self,
        book: OrderBook,
        side: Side,
        notional: Decimal,
        walk: Walk,
        limit_buffer_bps: Decimal = Decimal("5"),
    ) -> Leg:
        """Build a leg with a limit price that will not chase the market.

        The limit sits ``limit_buffer_bps`` beyond the VWAP we expect, so a
        small adverse move still fills but a real move leaves us unfilled --
        which is the correct outcome, because the edge is gone.
        """
        buffer = walk.vwap * limit_buffer_bps / 10_000
        limit = walk.vwap + buffer if side is Side.BUY else walk.vwap - buffer
        return Leg(
            instrument=book.instrument,
            side=side,
            quote_notional=notional,
            limit_price=limit,
            expected_price=walk.vwap,
            expected_base=walk.base,
            fee_bps=self.fee_bps(book.instrument.venue),
        )

    def confidence_from(
        self,
        streak: int,
        fill_ratio: Decimal,
        quote_age_ms: int,
        extra_penalty: Decimal = ZERO,
    ) -> Decimal:
        """Blend the things that make an edge trustworthy into one 0..1 number.

        Persistence is weighted highest because it is the only one of these
        that cannot be faked by a single stale API response.
        """
        need = max(1, self.cfg.risk.persistence_ticks)
        persistence = min(Decimal(streak) / Decimal(need), Decimal("1"))
        depth = min(fill_ratio, Decimal("1"))
        max_age = Decimal(max(1, self.cfg.risk.max_quote_age_ms))
        freshness = max(ZERO, Decimal("1") - Decimal(max(0, quote_age_ms)) / max_age)
        score = (
            persistence * Decimal("0.5")
            + depth * Decimal("0.3")
            + freshness * Decimal("0.2")
        ) - extra_penalty
        return max(ZERO, min(Decimal("1"), score))

    def new_opportunity(self, **kwargs) -> Opportunity:
        kwargs.setdefault("id", new_id("opp"))
        kwargs.setdefault("signal", self.name)
        return Opportunity(**kwargs)


def slippage_cost(walk: Walk, reference: Decimal) -> Decimal:
    """USD cost of executing at VWAP instead of the reference (top) price."""
    if reference <= 0 or walk.base <= 0:
        return ZERO
    return abs(walk.vwap - reference) * walk.base


def fee_cost(notional: Decimal, fee_bps: Decimal) -> Decimal:
    return notional * fee_bps / 10_000
