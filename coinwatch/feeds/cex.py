"""CEX spot order-book feed built on ccxt.

Two things this does that a naive ticker poller does not:

* fetches L2 order books, not last-trade prices, because arbitrage is priced
  off depth and a last price is a historical artifact;
* stamps each book with the venue's own timestamp when it provides one, so
  the staleness guard measures real quote age rather than local clock drift.
"""

from __future__ import annotations

import logging
import threading
import time
from decimal import Decimal
from typing import Optional

from ..config import Config, VenueConfig
from ..types import (
    AssetClass, Instrument, Level, MarketSnapshot, OrderBook, VenueKind, now_ms,
)
from .base import Feed

log = logging.getLogger(__name__)

try:  # ccxt is required for live feeds but not for replay/tests
    import ccxt  # type: ignore
except ImportError:  # pragma: no cover
    ccxt = None  # type: ignore


class RateLimiter:
    """Simple per-venue minimum-interval limiter, thread safe."""

    def __init__(self, interval_ms: int):
        self.interval = interval_ms / 1000.0
        self._last = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            delta = time.time() - self._last
            if delta < self.interval:
                time.sleep(self.interval - delta)
            self._last = time.time()


def build_exchange(venue: VenueConfig, private: bool = False):
    """Instantiate a ccxt client for a venue.

    ``private=True`` attaches credentials; read-only polling never does, so a
    scanner run cannot accidentally authenticate.
    """
    if ccxt is None:
        raise RuntimeError("ccxt is not installed; run pip install ccxt")
    exchange_id = venue.ccxt_id or venue.name
    if not hasattr(ccxt, exchange_id):
        raise RuntimeError(f"unknown ccxt exchange id: {exchange_id}")
    params: dict = {"enableRateLimit": True, "timeout": 8000}
    if private:
        creds = venue.credentials()
        if not creds.get("apiKey"):
            raise RuntimeError(f"{venue.name}: no API credentials in environment")
        params.update(creds)
    return getattr(ccxt, exchange_id)(params)


class CcxtSpotFeed(Feed):
    """Polls L2 books for a fixed pair list on one venue."""

    def __init__(
        self,
        cfg: Config,
        venue: VenueConfig,
        symbols: list[str],
        depth: int = 25,
        client=None,
    ):
        self.cfg = cfg
        self.venue = venue
        self.symbols = symbols
        self.depth = depth
        self.name = f"cex:{venue.name}"
        self.limiter = RateLimiter(venue.rate_limit_ms)
        self._client = client
        self._unsupported: set[str] = set()

    @property
    def client(self):
        if self._client is None:
            self._client = build_exchange(self.venue, private=False)
        return self._client

    def _instrument(self, symbol: str) -> Instrument:
        base, quote = symbol.split("/")[0], symbol.split("/")[1]
        return Instrument(
            venue=self.venue.name,
            symbol=symbol,
            base=base,
            quote=quote,
            asset_class=self.cfg.asset_class(base),
            kind=VenueKind.CEX,
        )

    def _parse_book(self, symbol: str, raw: dict) -> Optional[OrderBook]:
        bids = [
            Level(Decimal(str(p)), Decimal(str(s)))
            for p, s, *_ in (raw.get("bids") or [])
            if Decimal(str(s)) > 0
        ]
        asks = [
            Level(Decimal(str(p)), Decimal(str(s)))
            for p, s, *_ in (raw.get("asks") or [])
            if Decimal(str(s)) > 0
        ]
        if not bids or not asks:
            return None
        ts = raw.get("timestamp") or now_ms()
        book = OrderBook(
            instrument=self._instrument(symbol),
            bids=bids,
            asks=asks,
            ts_ms=int(ts),
        )
        if book.is_crossed():
            log.warning("%s %s crossed book, discarding", self.venue.name, symbol)
            return None
        return book

    def poll(self, snapshot: MarketSnapshot) -> None:
        ok = 0
        for symbol in self.symbols:
            if symbol in self._unsupported:
                continue
            try:
                self.limiter.wait()
                raw = self.client.fetch_order_book(symbol, limit=self.depth)
                book = self._parse_book(symbol, raw)
                if book is not None:
                    snapshot.books[book.instrument.key] = book
                    ok += 1
            except Exception as exc:  # noqa: BLE001 - fail soft per symbol
                text = str(exc)
                if "does not have market symbol" in text or "BadSymbol" in type(exc).__name__:
                    # Permanently unlisted here: stop wasting calls on it.
                    self._unsupported.add(symbol)
                    continue
                log.debug("%s %s book failed: %s", self.venue.name, symbol, exc)
                snapshot.errors[f"{self.name}:{symbol}"] = text[:200]
        if ok == 0 and self.symbols:
            snapshot.errors[self.name] = "no books returned"

    def close(self) -> None:
        if self._client is not None and hasattr(self._client, "close"):
            try:
                self._client.close()
            except Exception:  # noqa: BLE001
                pass
