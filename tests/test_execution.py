"""Execution orchestration: fills, aborts, unwinds, cash accounting."""
from decimal import Decimal

import pytest

from coinwatch.execution.paper import PaperExecutor
from coinwatch.types import (
    AssetClass, CostBreakdown, Instrument, Leg, MarketSnapshot, Mode,
    Opportunity, OrderState, Side, new_id, now_ms,
)
from conftest import make_book


def snap_of(*books):
    snap = MarketSnapshot(ts_ms=now_ms())
    for b in books:
        snap.books[b.instrument.key] = b
    return snap


def two_leg_opp(buy_book, sell_book, notional="1000"):
    n = Decimal(notional)
    buy_walk = buy_book.walk(Side.BUY, n)
    sell_n = buy_walk.base * sell_book.walk(Side.SELL, n).vwap
    legs = []
    for book, side, leg_n in (
        (buy_book, Side.BUY, n), (sell_book, Side.SELL, sell_n)
    ):
        walk = book.walk(side, leg_n)
        buffer = walk.vwap * Decimal("5") / 10_000
        limit = walk.vwap + buffer if side is Side.BUY else walk.vwap - buffer
        legs.append(Leg(
            instrument=book.instrument, side=side, quote_notional=leg_n,
            limit_price=limit, expected_price=walk.vwap,
            expected_base=walk.base,
        ))
    return Opportunity(
        id=new_id("opp"), signal="cross_venue", kind="spot_spread",
        symbol=buy_book.instrument.symbol, asset_class=AssetClass.MAJOR,
        legs=legs, gross_edge_bps=Decimal("50"), net_edge_bps=Decimal("30"),
        notional_usd=n, expected_pnl_usd=Decimal("3"),
        costs=CostBreakdown(),
    )


def test_paper_round_trip_profits_on_real_spread(cfg):
    buy_book = make_book(venue="binance", mid=4200)
    sell_book = make_book(venue="okx", mid=4200 * 1.01)   # 100bps apart
    snap = snap_of(buy_book, sell_book)
    ex = PaperExecutor(cfg, snapshot_provider=lambda: snap, seed=1)
    result = ex.execute(two_leg_opp(buy_book, sell_book), Decimal("1000"))
    assert result.success
    assert not result.position_open        # spot round trip ends flat
    assert result.realized_pnl_usd > 0     # 100bps covers fees + slippage
    assert all(o.state is OrderState.FILLED for o in result.orders)


def test_paper_aborts_and_unwinds_when_book_moves(cfg):
    buy_book = make_book(venue="binance", mid=4200)
    sell_book = make_book(venue="okx", mid=4200 * 1.01)
    opp = two_leg_opp(buy_book, sell_book)
    # The market snapshot used at fill time has moved 100bps against the buy
    # leg: its limit must reject, and the already-filled sell leg must unwind.
    moved = snap_of(
        make_book(venue="binance", mid=4200 * 1.01),
        make_book(venue="okx", mid=4200 * 1.01),
    )
    ex = PaperExecutor(cfg, snapshot_provider=lambda: moved, seed=1)
    result = ex.execute(opp, Decimal("1000"))
    assert not result.success
    assert result.unwound
    # The unwind pays the spread: a small loss, never a large one.
    assert Decimal("-25") < result.realized_pnl_usd < Decimal("1")


def test_no_book_falls_back_to_expected_price(cfg):
    buy_book = make_book(venue="binance", mid=4200)
    sell_book = make_book(venue="okx", mid=4200 * 1.01)
    ex = PaperExecutor(cfg, snapshot_provider=lambda: None, seed=1)
    result = ex.execute(two_leg_opp(buy_book, sell_book), Decimal("1000"))
    assert result.success                  # adverse drift, but inside limits


def test_perp_leg_moves_no_cash(cfg):
    spot = make_book(venue="binance", symbol="BTC/USDT", mid=95_000)
    perp_inst = Instrument(
        venue="binance_perp", symbol="BTC/USDT:USDT", base="BTC", quote="USDT",
        asset_class=AssetClass.DERIVATIVE,
    )
    n = Decimal("1000")
    walk = spot.walk(Side.BUY, n)
    opp = Opportunity(
        id=new_id("opp"), signal="funding_basis", kind="carry",
        symbol="BTC/USDT:USDT", asset_class=AssetClass.DERIVATIVE,
        legs=[
            Leg(instrument=spot.instrument, side=Side.BUY, quote_notional=n,
                limit_price=walk.vwap * Decimal("1.001"),
                expected_price=walk.vwap, expected_base=walk.base),
            Leg(instrument=perp_inst, side=Side.SELL, quote_notional=n,
                limit_price=Decimal("94900"), expected_price=Decimal("95000"),
                expected_base=n / Decimal("95000")),
        ],
        gross_edge_bps=Decimal("100"), net_edge_bps=Decimal("60"),
        notional_usd=n, expected_pnl_usd=Decimal("10"),
        costs=CostBreakdown(), horizon="days",
    )
    snap = snap_of(spot)
    ex = PaperExecutor(cfg, snapshot_provider=lambda: snap, seed=1)
    result = ex.execute(opp, n)
    assert result.success
    assert result.position_open            # carry stays open
    assert result.realized_pnl_usd == 0    # nothing realized yet
    # Cash flow is roughly -notional (bought spot) minus fees; the perp short
    # must NOT have credited ~$1000 of phantom cash.
    assert result.cash_flow_usd < Decimal("-990")


def test_hardest_leg_goes_first(cfg):
    spot = make_book(venue="binance", symbol="BTC/USDT", mid=95_000)
    perp_inst = Instrument(
        venue="binance_perp", symbol="BTC/USDT:USDT", base="BTC", quote="USDT",
        asset_class=AssetClass.DERIVATIVE,
    )
    n = Decimal("1000")
    walk = spot.walk(Side.BUY, n)
    legs = [
        Leg(instrument=spot.instrument, side=Side.BUY, quote_notional=n,
            limit_price=walk.vwap, expected_price=walk.vwap,
            expected_base=walk.base),
        Leg(instrument=perp_inst, side=Side.SELL, quote_notional=n,
            limit_price=Decimal("94900"), expected_price=Decimal("95000"),
            expected_base=n / Decimal("95000")),
    ]
    opp = Opportunity(
        id=new_id("opp"), signal="funding_basis", kind="carry",
        symbol="x", asset_class=AssetClass.DERIVATIVE, legs=legs,
        gross_edge_bps=Decimal("1"), net_edge_bps=Decimal("1"),
        notional_usd=n, expected_pnl_usd=Decimal("1"), costs=CostBreakdown(),
    )
    ex = PaperExecutor(cfg, snapshot_provider=lambda: None, seed=1)
    ordered = ex._ordered_legs(opp)
    assert ordered[0].instrument.venue == "binance_perp"
