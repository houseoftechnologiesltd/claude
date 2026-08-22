"""Signals against hand-crafted books where the right answer is known."""
from decimal import Decimal

import pytest

from coinwatch.signals import SignalContext
from coinwatch.signals.cross_venue import CrossVenueSignal
from coinwatch.signals.stablecoin import StablecoinSignal
from coinwatch.types import AssetClass, MarketSnapshot, now_ms
from conftest import make_book


def snap_with(*books):
    snap = MarketSnapshot(ts_ms=now_ms())
    for book in books:
        snap.books[book.instrument.key] = book
    return snap


def test_cross_venue_finds_real_spread(cfg):
    # 60bps dislocation between two deep books: clearly tradable gross.
    cheap = make_book(venue="binance", mid=4200)
    rich = make_book(venue="okx", mid=4200 * 1.006)
    snap = snap_with(cheap, rich)
    ctx = SignalContext(cfg)
    opps = CrossVenueSignal(cfg).scan(snap, ctx)
    assert len(opps) == 1
    opp = opps[0]
    assert opp.meta["buy_venue"] == "binance"
    assert opp.meta["sell_venue"] == "okx"
    assert opp.net_edge_bps > 0
    # Net must be strictly below gross: fees and slippage were charged.
    assert opp.net_edge_bps < opp.gross_edge_bps


def test_cross_venue_ignores_sub_fee_spread(cfg):
    # 5bps apart with 10+15bps of fees: must not fire.
    cheap = make_book(venue="binance", mid=4200)
    rich = make_book(venue="okx", mid=4200 * 1.0005)
    opps = CrossVenueSignal(cfg).scan(snap_with(cheap, rich), SignalContext(cfg))
    assert opps == []


def test_cross_venue_rejects_stale_book(cfg):
    cheap = make_book(venue="binance", mid=4200, ts_ms=now_ms() - 60_000)
    rich = make_book(venue="okx", mid=4200 * 1.01)
    opps = CrossVenueSignal(cfg).scan(snap_with(cheap, rich), SignalContext(cfg))
    assert opps == []


def test_cross_venue_flags_missing_inventory(cfg):
    cheap = make_book(venue="binance", mid=4200)
    rich = make_book(venue="okx", mid=4200 * 1.01)
    opps = CrossVenueSignal(cfg).scan(snap_with(cheap, rich), SignalContext(cfg))
    assert len(opps) == 1
    assert not opps[0].inventory_ready       # no balances configured
    # With inventory on both sides it flips.
    cfg.venues["binance"].inventory = {"USDT": Decimal("100000")}
    cfg.venues["okx"].inventory = {"ETH": Decimal("50")}
    opps = CrossVenueSignal(cfg).scan(snap_with(cheap, rich), SignalContext(cfg))
    assert opps[0].inventory_ready


def test_stablecoin_venue_dislocation(cfg):
    par_books = [
        make_book(venue=v, symbol="USDC/USDT", mid=1.0000, spread_bps=1,
                  level_usd=500_000, asset_class=AssetClass.STABLE)
        for v in ("binance", "okx", "bybit")
    ]
    cheap = make_book(venue="kraken", symbol="USDC/USDT", mid=0.9950,
                      spread_bps=1, level_usd=500_000,
                      asset_class=AssetClass.STABLE)
    snap = snap_with(*par_books, cheap)
    opps = StablecoinSignal(cfg).scan(snap, SignalContext(cfg))
    depegs = [o for o in opps if o.kind == "depeg_reversion"]
    assert depegs
    assert depegs[0].meta["buy_venue"] == "kraken"


def test_stablecoin_hard_depeg_stands_down(cfg):
    books = [
        make_book(venue=v, symbol="USDC/USDT", mid=0.94, spread_bps=2,
                  level_usd=500_000, asset_class=AssetClass.STABLE)
        for v in ("binance", "okx", "kraken")
    ]
    opps = StablecoinSignal(cfg).scan(snap_with(*books), SignalContext(cfg))
    kinds = {o.kind for o in opps}
    assert kinds == {"hard_depeg_alert"}
    assert all(o.notional_usd == 0 for o in opps)


def test_persistence_streak(cfg):
    ctx = SignalContext(cfg)
    assert ctx.observe("k", Decimal("5")) == 1
    assert ctx.observe("k", Decimal("6")) == 2
    assert ctx.observe("k", Decimal("-1")) == 0     # resets on a bad tick
    assert ctx.observe("k", Decimal("4")) == 1
