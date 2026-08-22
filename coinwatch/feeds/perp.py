"""Perpetual-futures feed: funding rate, mark, index and open interest.

Funding is the most durable, least contested edge in crypto -- it is a
scheduled cash flow, not a race. The carry signal needs three numbers per
instrument: the current funding rate, the interval it pays over, and the
mark/index gap that tells you what you pay to get into the position.
"""

from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation
from typing import Optional

from ..config import Config, VenueConfig
from ..types import (
    AssetClass, FundingSnapshot, Instrument, MarketSnapshot, VenueKind, now_ms,
)
from .base import Feed
from .cex import RateLimiter, build_exchange

log = logging.getLogger(__name__)


def _dec(value, default: str = "0") -> Decimal:
    try:
        if value is None:
            return Decimal(default)
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal(default)


class CcxtPerpFeed(Feed):
    def __init__(
        self,
        cfg: Config,
        venue: VenueConfig,
        symbols: list[str],
        client=None,
    ):
        self.cfg = cfg
        self.venue = venue
        self.symbols = symbols
        self.name = f"perp:{venue.name}"
        self.limiter = RateLimiter(venue.rate_limit_ms)
        self._client = client
        self._unsupported: set[str] = set()

    @property
    def client(self):
        if self._client is None:
            self._client = build_exchange(self.venue, private=False)
            self._client.options = {**getattr(self._client, "options", {}),
                                    "defaultType": "swap"}
        return self._client

    def _instrument(self, symbol: str) -> Instrument:
        base = symbol.split("/")[0]
        return Instrument(
            venue=self.venue.name,
            symbol=symbol,
            base=base,
            quote="USDT",
            asset_class=AssetClass.DERIVATIVE,
            kind=VenueKind.PERP,
        )

    @staticmethod
    def _interval_hours(raw: dict) -> Decimal:
        """Infer the funding interval; venues differ (1h, 4h, 8h)."""
        info = raw.get("info") or {}
        for key in ("fundingIntervalHours", "funding_interval_hours", "interval"):
            if key in info:
                val = _dec(info[key])
                if val > 0:
                    return val
        prev_ms = raw.get("previousFundingTimestamp")
        next_ms = raw.get("fundingTimestamp") or raw.get("nextFundingTimestamp")
        if prev_ms and next_ms and next_ms > prev_ms:
            hours = Decimal(int(next_ms) - int(prev_ms)) / Decimal(3_600_000)
            # Snap to a sane grid; some venues report drifting timestamps.
            for candidate in (Decimal("1"), Decimal("2"), Decimal("4"), Decimal("8")):
                if abs(hours - candidate) < Decimal("0.5"):
                    return candidate
        return Decimal("8")

    def _open_interest_usd(self, symbol: str, mark: Decimal) -> Decimal:
        try:
            if not self.client.has.get("fetchOpenInterest"):
                return Decimal("0")
            self.limiter.wait()
            oi = self.client.fetch_open_interest(symbol)
            value = _dec(oi.get("openInterestValue"))
            if value > 0:
                return value
            amount = _dec(oi.get("openInterestAmount"))
            return amount * mark
        except Exception:  # noqa: BLE001
            return Decimal("0")

    def poll(self, snapshot: MarketSnapshot) -> None:
        ok = 0
        for symbol in self.symbols:
            if symbol in self._unsupported:
                continue
            try:
                self.limiter.wait()
                raw = self.client.fetch_funding_rate(symbol)
                mark = _dec(raw.get("markPrice"))
                index = _dec(raw.get("indexPrice")) or mark
                rate = _dec(raw.get("fundingRate"))
                if mark <= 0:
                    continue
                snap = FundingSnapshot(
                    instrument=self._instrument(symbol),
                    mark=mark,
                    index=index,
                    funding_rate=rate,
                    interval_hours=self._interval_hours(raw),
                    next_funding_ms=int(raw.get("fundingTimestamp") or 0),
                    open_interest_usd=self._open_interest_usd(symbol, mark),
                    ts_ms=int(raw.get("timestamp") or now_ms()),
                )
                snapshot.funding[snap.instrument.key] = snap
                ok += 1
            except Exception as exc:  # noqa: BLE001
                if "BadSymbol" in type(exc).__name__:
                    self._unsupported.add(symbol)
                    continue
                log.debug("%s %s funding failed: %s", self.venue.name, symbol, exc)
                snapshot.errors[f"{self.name}:{symbol}"] = str(exc)[:200]
        if ok == 0 and self.symbols:
            snapshot.errors[self.name] = "no funding data returned"
