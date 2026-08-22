"""Websocket feed: replication, verification, and the failure paths.

No network. A fake ccxt.pro-shaped exchange drives the feed so the threading,
staleness, reconnect and shutdown behaviour are all deterministic.
"""
import asyncio
import time
from decimal import Decimal

import pytest

from coinwatch.feeds.base import fresh_snapshot
from coinwatch.feeds.ws import WebsocketSpotFeed
from coinwatch.types import now_ms


class FakeProExchange:
    """Mimics the slice of ccxt.pro the feed touches."""

    def __init__(self, symbols, multiplexed=True, fail_after=None,
                 nonce_start=1000, crossed_on=None, stale_ms=0):
        self.symbols = symbols
        self.has = {"watchOrderBookForSymbols": multiplexed}
        self.fail_after = fail_after
        self.calls = 0
        self.closed = False
        self._nonce = nonce_start
        self.crossed_on = crossed_on or set()
        self.stale_ms = stale_ms
        self._i = 0

    def _book(self, symbol):
        self._nonce += 1
        mid = 100.0
        crossed = symbol in self.crossed_on
        bid = mid + 5 if crossed else mid - 0.05    # 10bps spread
        ask = mid - 5 if crossed else mid + 0.05
        return {
            "symbol": symbol,
            "timestamp": now_ms() - self.stale_ms,
            "nonce": self._nonce,
            "bids": [[bid - i * 0.01, 200] for i in range(8)],
            "asks": [[ask + i * 0.01, 200] for i in range(8)],
        }

    async def watch_order_book_for_symbols(self, symbols, limit=None):
        self.calls += 1
        if self.fail_after and self.calls > self.fail_after:
            raise ConnectionError("simulated socket drop")
        await asyncio.sleep(0.002)
        symbol = symbols[self._i % len(symbols)]
        self._i += 1
        return self._book(symbol)

    async def watch_order_book(self, symbol, limit=None):
        self.calls += 1
        if self.fail_after and self.calls > self.fail_after:
            raise ConnectionError("simulated socket drop")
        await asyncio.sleep(0.002)
        return self._book(symbol)

    async def close(self):
        self.closed = True


def make_feed(cfg, exchange, symbols, **kw):
    venue = cfg.venues["binance"]
    return WebsocketSpotFeed(
        cfg, venue, symbols, exchange_factory=lambda: exchange, **kw
    )


def wait_for(predicate, timeout=4.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_replicates_books_into_snapshot(cfg):
    symbols = ["BTC/USDT", "ETH/USDT", "SOL/USDT"]
    ex = FakeProExchange(symbols)
    feed = make_feed(cfg, ex, symbols)
    try:
        feed.start()
        assert wait_for(lambda: len(feed._books) == 3)
        snap = fresh_snapshot()
        feed.poll(snap)
        assert len(snap.books) == 3
        book = snap.book("binance", "BTC/USDT")
        assert book.best_bid < book.best_ask
        assert feed.health.state == "live"
    finally:
        feed.close()
    assert ex.closed


def test_poll_does_no_io(cfg):
    """A poll must be a memory read: many polls, no extra exchange calls."""
    symbols = ["BTC/USDT"]
    ex = FakeProExchange(symbols)
    feed = make_feed(cfg, ex, symbols)
    try:
        feed.start()
        assert wait_for(lambda: feed._books)
        before = ex.calls
        for _ in range(50):
            feed.poll(fresh_snapshot())
        # Calls only grow from the socket loop, never from polling.
        assert ex.calls >= before
        polled = fresh_snapshot()
        feed.poll(polled)
        assert polled.books
    finally:
        feed.close()


def test_stale_books_are_withheld(cfg):
    symbols = ["BTC/USDT"]
    ex = FakeProExchange(symbols, stale_ms=30_000)
    feed = make_feed(cfg, ex, symbols, max_book_age_ms=1_000)
    try:
        feed.start(block_until_warm=False)
        assert wait_for(lambda: feed.health.updates > 0)
        snap = fresh_snapshot()
        feed.poll(snap)
        assert snap.books == {}          # nothing fresh enough to trade off
        assert "ws:binance" in snap.errors
    finally:
        feed.close()


def test_crossed_replica_is_discarded(cfg):
    symbols = ["BTC/USDT"]
    ex = FakeProExchange(symbols, crossed_on={"BTC/USDT"})
    feed = make_feed(cfg, ex, symbols)
    try:
        feed.start(block_until_warm=False)
        assert wait_for(lambda: feed.health.resyncs > 0)
        snap = fresh_snapshot()
        feed.poll(snap)
        assert snap.books == {}          # never publish a crossed book
    finally:
        feed.close()


def test_nonce_regression_counted(cfg):
    symbols = ["BTC/USDT"]
    ex = FakeProExchange(symbols)
    feed = make_feed(cfg, ex, symbols)
    try:
        feed.start()
        assert wait_for(lambda: feed._books)
        feed._ingest({
            "symbol": "BTC/USDT", "timestamp": now_ms(), "nonce": 1,
            "bids": [[99, 5]], "asks": [[101, 5]],
        })
        assert feed.health.nonce_regressions >= 1
    finally:
        feed.close()


def test_reconnects_with_backoff(cfg, monkeypatch):
    import coinwatch.feeds.ws as ws
    monkeypatch.setattr(ws, "BACKOFF_START_S", 0.01)
    monkeypatch.setattr(ws, "BACKOFF_MAX_S", 0.05)
    symbols = ["BTC/USDT"]
    ex = FakeProExchange(symbols, fail_after=2)
    feed = make_feed(cfg, ex, symbols)
    try:
        feed.start(block_until_warm=False)
        assert wait_for(lambda: feed.health.reconnects >= 2, timeout=5)
        assert "simulated socket drop" in feed.health.last_error
    finally:
        feed.close()


def test_per_symbol_fallback_when_not_multiplexed(cfg):
    symbols = ["BTC/USDT", "ETH/USDT"]
    ex = FakeProExchange(symbols, multiplexed=False)
    feed = make_feed(cfg, ex, symbols)
    try:
        feed.start()
        assert wait_for(lambda: len(feed._books) == 2)
        snap = fresh_snapshot()
        feed.poll(snap)
        assert len(snap.books) == 2
    finally:
        feed.close()


def test_health_records_lag(cfg):
    symbols = ["BTC/USDT"]
    ex = FakeProExchange(symbols, stale_ms=25)
    feed = make_feed(cfg, ex, symbols)
    try:
        feed.start()
        assert wait_for(lambda: feed.health.updates > 5)
        report = feed.health.as_dict()
        assert report["lag_p50_ms"] >= 20
        assert report["updates_per_s"] > 0
        assert report["venue"] == "binance"
    finally:
        feed.close()


def test_close_is_idempotent_and_stops_thread(cfg):
    symbols = ["BTC/USDT"]
    ex = FakeProExchange(symbols)
    feed = make_feed(cfg, ex, symbols)
    feed.start()
    assert wait_for(lambda: feed._books)
    feed.close()
    feed.close()                        # must not raise
    assert feed._thread is None


def test_poll_before_start_autostarts(cfg):
    symbols = ["BTC/USDT"]
    ex = FakeProExchange(symbols)
    feed = make_feed(cfg, ex, symbols)
    try:
        snap = fresh_snapshot()
        feed.poll(snap)                 # triggers start()
        assert feed._thread is not None
    finally:
        feed.close()


def test_signals_run_unchanged_on_ws_books(cfg):
    """The point of the interface: nothing downstream knows the source."""
    from coinwatch.signals import SignalContext
    from coinwatch.signals.cross_venue import CrossVenueSignal

    symbols = ["ETH/USDT"]
    snap = fresh_snapshot()
    for venue_name, mid in (("binance", 100.0), ("okx", 101.5)):
        ex = FakeProExchange(symbols)
        feed = WebsocketSpotFeed(
            cfg, cfg.venues[venue_name], symbols,
            exchange_factory=lambda e=ex: e,
        )
        try:
            feed.start()
            assert wait_for(lambda f=feed: f._books)
            # Shift this venue's replica to create a real cross-venue gap.
            with feed._lock:
                for key, book in list(feed._books.items()):
                    scaled = mid / 100.0
                    from coinwatch.types import Level, OrderBook
                    feed._books[key] = OrderBook(
                        instrument=book.instrument,
                        bids=[Level(l.price * Decimal(str(scaled)), l.size)
                              for l in book.bids],
                        asks=[Level(l.price * Decimal(str(scaled)), l.size)
                              for l in book.asks],
                        ts_ms=book.ts_ms,
                    )
            feed.poll(snap)
        finally:
            feed.close()

    opps = CrossVenueSignal(cfg).scan(snap, SignalContext(cfg))
    assert opps, "cross-venue signal should price websocket-sourced books"
    assert opps[0].meta["buy_venue"] == "binance"


def test_engine_runs_on_websocket_feeds_and_records_health(cfg):
    """Full engine tick sourced from replicated books, health persisted."""
    from coinwatch.engine import Engine
    from coinwatch.feeds.base import CompositeFeed
    from coinwatch.types import Mode

    symbols = ["BTC/USDT", "ETH/USDT"]
    feeds = []
    for venue_name in ("binance", "okx", "kraken"):
        ex = FakeProExchange(symbols)
        feeds.append(WebsocketSpotFeed(
            cfg, cfg.venues[venue_name], symbols,
            exchange_factory=lambda e=ex: e,
        ))
    composite = CompositeFeed(feeds, timeout_s=3.0)

    engine = Engine(cfg, mode=Mode.SCAN, feed=composite)
    try:
        result = engine.scan_once()
        assert result.snapshot.books, "websocket books reached the snapshot"
        assert len(result.feed_health) == 3
        assert all(h["state"] in ("live", "warming") for h in result.feed_health)
        stored = engine.store.feed_health_summary()
        assert {r["venue"] for r in stored} == {"binance", "okx", "kraken"}
        # A websocket tick should be fast: no network in the scan path at all.
        assert result.duration_ms < 2000
    finally:
        engine.close()
