"""Websocket spot feed — the same Feed interface, three orders of magnitude faster.

REST polling at a 15s interval does not make you *slow*, it makes you *blind*:
an edge that lives for two seconds is never observed at all. This feed keeps a
locally replicated L2 book per symbol, updated as the venue pushes diffs, so
`poll()` becomes a memory read instead of a network round trip.

Design decisions worth knowing about:

**Why ccxt.pro does the diff application, not us.** Every venue has its own
snapshot-plus-diff protocol and its own resync rule, and a hand-rolled replica
that silently drifts is strictly worse than REST — you would be trading off a
book that does not exist. ccxt.pro ships per-venue implementations that handle
the sequencing; this module layers *verification* on top (nonce regression
detection, staleness expiry, reconnect accounting) rather than reimplementing
the protocol.

**Why a thread, not async all the way up.** ccxt.pro is asyncio; the engine is
synchronous and its risk/execution path is much easier to reason about that way.
So the socket loop runs on its own event loop in a daemon thread and publishes
immutable OrderBook objects into a dict. `poll()` takes the lock only long
enough to copy references.

**Why perps and DEX stay on REST.** Funding is an 8-hour scheduled cash flow and
pool state is bounded by block time. Neither gets better with a socket, so
neither gets the complexity.

Clock note: lag is measured as local-receive minus exchange-timestamp, so a host
without NTP will report nonsense. Check `health.lag_p50_ms` against a known-good
clock before trusting it.
"""

from __future__ import annotations

import asyncio
import logging
import statistics
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Deque, Optional

from ..config import Config, VenueConfig
from ..types import (
    AssetClass, Instrument, Level, MarketSnapshot, OrderBook, VenueKind, now_ms,
)
from .base import Feed

log = logging.getLogger(__name__)

try:
    import ccxt.pro as ccxtpro  # type: ignore
except ImportError:  # pragma: no cover
    ccxtpro = None  # type: ignore

#: A replicated book older than this is withheld from the snapshot entirely.
#: It is not "slightly stale" data, it is a book we have stopped hearing about.
DEFAULT_MAX_BOOK_AGE_MS = 5_000

#: Reconnect backoff, seconds. Capped so a venue outage does not become an
#: unbounded silence.
BACKOFF_START_S = 1.0
BACKOFF_MAX_S = 30.0


@dataclass
class FeedHealth:
    """What the socket is actually doing, so the upgrade can be measured."""

    venue: str
    state: str = "warming"          # warming | live | degraded | down
    updates: int = 0
    reconnects: int = 0
    nonce_regressions: int = 0
    resyncs: int = 0
    symbols_live: int = 0
    symbols_expected: int = 0
    last_error: str = ""
    started_ms: int = field(default_factory=now_ms)
    _lags: Deque[float] = field(default_factory=lambda: deque(maxlen=512))

    def record_lag(self, lag_ms: float) -> None:
        # Negative lag means the venue clock is ahead of ours; keep it out of
        # the distribution rather than letting it flatter the numbers.
        if 0 <= lag_ms < 60_000:
            self._lags.append(lag_ms)

    @property
    def lag_p50_ms(self) -> float:
        return statistics.median(self._lags) if self._lags else 0.0

    @property
    def lag_p95_ms(self) -> float:
        if not self._lags:
            return 0.0
        ordered = sorted(self._lags)
        idx = min(len(ordered) - 1, int(len(ordered) * 0.95))
        return ordered[idx]

    @property
    def updates_per_s(self) -> float:
        elapsed = max(1, now_ms() - self.started_ms) / 1000
        return self.updates / elapsed

    def as_dict(self) -> dict[str, Any]:
        return {
            "venue": self.venue,
            "state": self.state,
            "updates": self.updates,
            "updates_per_s": round(self.updates_per_s, 2),
            "lag_p50_ms": round(self.lag_p50_ms, 1),
            "lag_p95_ms": round(self.lag_p95_ms, 1),
            "reconnects": self.reconnects,
            "nonce_regressions": self.nonce_regressions,
            "resyncs": self.resyncs,
            "symbols_live": self.symbols_live,
            "symbols_expected": self.symbols_expected,
            "last_error": self.last_error[:200],
        }

    def summary(self) -> str:
        return (
            f"{self.venue}: {self.state} | {self.symbols_live}/"
            f"{self.symbols_expected} symbols | lag p50 {self.lag_p50_ms:.0f}ms "
            f"p95 {self.lag_p95_ms:.0f}ms | {self.updates_per_s:.1f} upd/s | "
            f"{self.reconnects} reconnects"
        )


def build_async_exchange(venue: VenueConfig, private: bool = False):
    """Instantiate a ccxt.pro client. Read-only unless explicitly asked."""
    if ccxtpro is None:
        raise RuntimeError(
            "ccxt.pro is unavailable; it ships inside ccxt >= 4 "
            "(pip install -U ccxt)"
        )
    exchange_id = venue.ccxt_id or venue.name
    if not hasattr(ccxtpro, exchange_id):
        raise RuntimeError(f"ccxt.pro has no exchange '{exchange_id}'")
    params: dict[str, Any] = {"enableRateLimit": True, "newUpdates": True}
    if private:
        params.update(venue.credentials())
    return getattr(ccxtpro, exchange_id)(params)


class WebsocketSpotFeed(Feed):
    """Locally replicated L2 books for one venue, maintained over a socket."""

    def __init__(
        self,
        cfg: Config,
        venue: VenueConfig,
        symbols: list[str],
        depth: int = 25,
        max_book_age_ms: int = DEFAULT_MAX_BOOK_AGE_MS,
        warmup_timeout_s: float = 10.0,
        exchange_factory=None,
    ):
        self.cfg = cfg
        self.venue = venue
        self.symbols = symbols
        self.depth = depth
        self.max_book_age_ms = max_book_age_ms
        self.warmup_timeout_s = warmup_timeout_s
        self.name = f"ws:{venue.name}"
        self.health = FeedHealth(
            venue=venue.name, symbols_expected=len(symbols)
        )

        self._exchange_factory = exchange_factory or (
            lambda: build_async_exchange(venue, private=False)
        )
        self._books: dict[str, OrderBook] = {}
        self._nonces: dict[str, int] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._warm = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._exchange = None
        self._unsupported: set[str] = set()

    # -- lifecycle ---------------------------------------------------------
    def start(self, block_until_warm: bool = True) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._thread_main, name=f"coinwatch-{self.name}", daemon=True
        )
        self._thread.start()
        if block_until_warm:
            if self._warm.wait(timeout=self.warmup_timeout_s):
                log.info("%s warm: %s", self.name, self.health.summary())
            else:
                log.warning(
                    "%s did not warm up within %.0fs; scanning will start with "
                    "whatever books have arrived",
                    self.name, self.warmup_timeout_s,
                )

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._supervise())
        except Exception as exc:  # noqa: BLE001 - the thread must not die loud
            log.exception("%s socket thread crashed: %s", self.name, exc)
            self.health.state = "down"
            self.health.last_error = str(exc)
        finally:
            try:
                if self._exchange is not None:
                    loop.run_until_complete(self._exchange.close())
            except Exception:  # noqa: BLE001
                pass
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True)
                    )
            except Exception:  # noqa: BLE001
                pass
            loop.close()
            self._loop = None
            self.health.state = "down"
            # Never leave a caller blocked on warmup after the thread exits.
            self._warm.set()

    async def _supervise(self) -> None:
        """Own the connection: reconnect with backoff until told to stop."""
        backoff = BACKOFF_START_S
        while not self._stop.is_set():
            try:
                self._exchange = self._exchange_factory()
                await self._consume()
                backoff = BACKOFF_START_S
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                if self._stop.is_set():
                    break
                self.health.reconnects += 1
                self.health.state = "degraded"
                self.health.last_error = f"{type(exc).__name__}: {exc}"
                log.warning(
                    "%s socket error (reconnect %d in %.1fs): %s",
                    self.name, self.health.reconnects, backoff, exc,
                )
                try:
                    if self._exchange is not None:
                        await self._exchange.close()
                except Exception:  # noqa: BLE001
                    pass
                self._exchange = None
                try:
                    await asyncio.sleep(backoff)
                except asyncio.CancelledError:
                    break
                backoff = min(backoff * 2, BACKOFF_MAX_S)

    async def _consume(self) -> None:
        """Multiplex if the venue supports it, otherwise one task per symbol."""
        exchange = self._exchange
        has = getattr(exchange, "has", {}) or {}
        wanted = [s for s in self.symbols if s not in self._unsupported]
        if not wanted:
            raise RuntimeError("no supported symbols left to watch")

        if has.get("watchOrderBookForSymbols"):
            while not self._stop.is_set():
                book = await exchange.watch_order_book_for_symbols(
                    wanted, limit=self.depth
                )
                self._ingest(book)
        else:
            # Fan out: each symbol gets its own watch loop on the same socket
            # multiplexer inside ccxt.pro.
            await asyncio.gather(
                *(self._watch_one(symbol) for symbol in wanted)
            )

    async def _watch_one(self, symbol: str) -> None:
        exchange = self._exchange
        while not self._stop.is_set():
            try:
                book = await exchange.watch_order_book(symbol, limit=self.depth)
                self._ingest(book)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                if "BadSymbol" in type(exc).__name__ or "does not have market" in str(exc):
                    log.info("%s: %s not listed, dropping", self.name, symbol)
                    self._unsupported.add(symbol)
                    return
                raise

    # -- ingestion ---------------------------------------------------------
    def _ingest(self, raw: dict) -> None:
        """Verify and publish one book update.

        Publishes a brand-new OrderBook rather than mutating the stored one, so
        readers holding a reference always see a coherent book and `poll()`
        needs the lock only to copy pointers.
        """
        symbol = raw.get("symbol")
        if not symbol:
            return
        received_ms = now_ms()
        venue_ts = raw.get("timestamp")

        # Sequence check. ccxt.pro applies the venue's diffs and resyncs on a
        # gap; a nonce that goes backwards means the replica we were handed is
        # not the one we last saw, so we treat the previous state as void.
        nonce = raw.get("nonce")
        if isinstance(nonce, (int, float)):
            nonce = int(nonce)
            previous = self._nonces.get(symbol)
            if previous is not None and nonce < previous:
                self.health.nonce_regressions += 1
                log.debug(
                    "%s %s nonce went backwards (%s -> %s); accepting the new "
                    "replica and discarding the old",
                    self.name, symbol, previous, nonce,
                )
            self._nonces[symbol] = nonce

        bids = self._levels(raw.get("bids"))
        asks = self._levels(raw.get("asks"))
        if not bids or not asks:
            return

        instrument = self._instrument(symbol)
        book = OrderBook(
            instrument=instrument,
            bids=bids[: self.depth],
            asks=asks[: self.depth],
            ts_ms=int(venue_ts) if venue_ts else received_ms,
        )
        if book.is_crossed():
            # A crossed replica is corrupt. Drop the symbol until the next
            # clean update rather than letting a signal price off it.
            self.health.resyncs += 1
            with self._lock:
                self._books.pop(instrument.key, None)
            log.warning("%s %s crossed replica discarded", self.name, symbol)
            return

        if venue_ts:
            self.health.record_lag(received_ms - int(venue_ts))
        self.health.updates += 1

        with self._lock:
            self._books[instrument.key] = book
            self.health.symbols_live = len(self._books)

        if not self._warm.is_set() and len(self._books) >= max(
            1, min(len(self.symbols), 3)
        ):
            self.health.state = "live"
            self._warm.set()

    @staticmethod
    def _levels(raw_levels) -> list[Level]:
        out: list[Level] = []
        for entry in raw_levels or []:
            try:
                price, size = entry[0], entry[1]
                if price is None or size is None:
                    continue
                p, s = Decimal(str(price)), Decimal(str(size))
                if p > 0 and s > 0:
                    out.append(Level(p, s))
            except (TypeError, ValueError, IndexError):
                continue
        return out

    def _instrument(self, symbol: str) -> Instrument:
        base, _, quote = symbol.partition("/")
        # Strip any settlement suffix ccxt appends to contract symbols.
        quote = quote.split(":")[0]
        return Instrument(
            venue=self.venue.name,
            symbol=f"{base}/{quote}",
            base=base,
            quote=quote,
            asset_class=self.cfg.asset_class(base),
            venue_symbol=symbol,
            kind=VenueKind.CEX,
        )

    # -- Feed interface ----------------------------------------------------
    def poll(self, snapshot: MarketSnapshot) -> None:
        """Copy the replicated books into the snapshot. No I/O happens here."""
        if self._thread is None:
            self.start()

        cutoff = snapshot.ts_ms - self.max_book_age_ms
        with self._lock:
            books = dict(self._books)

        fresh = 0
        stale = 0
        for key, book in books.items():
            if book.ts_ms < cutoff:
                stale += 1
                continue
            snapshot.books[key] = book
            fresh += 1

        if fresh == 0:
            self.health.state = "down" if self.health.updates else "warming"
            snapshot.errors[self.name] = (
                f"no fresh books ({stale} stale, state={self.health.state}, "
                f"{self.health.reconnects} reconnects)"
            )
        elif stale:
            self.health.state = "degraded"
            snapshot.errors[self.name] = f"{stale} symbol(s) went quiet"
        else:
            self.health.state = "live"

    def close(self) -> None:
        self._stop.set()
        loop = self._loop
        if loop is not None and loop.is_running():
            def _cancel() -> None:
                for task in asyncio.all_tasks(loop):
                    task.cancel()
            try:
                loop.call_soon_threadsafe(_cancel)
            except RuntimeError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=6)
            if self._thread.is_alive():
                log.warning("%s socket thread did not stop cleanly", self.name)
            self._thread = None
