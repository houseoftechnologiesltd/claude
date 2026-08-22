"""Book walking is the arithmetic every signal depends on."""
from decimal import Decimal

from coinwatch.types import Side
from conftest import make_book


def test_walk_single_level():
    book = make_book(mid=100, spread_bps=10, level_usd=10_000)
    walk = book.walk(Side.BUY, Decimal("5000"))
    # Fits in the first ask level, so VWAP == best ask.
    assert walk.vwap == book.best_ask
    assert not walk.exhausted
    assert walk.fill_ratio == 1


def test_walk_multiple_levels_costs_more():
    book = make_book(mid=100, spread_bps=10, level_usd=10_000)
    small = book.walk(Side.BUY, Decimal("5000"))
    big = book.walk(Side.BUY, Decimal("45000"))
    assert big.vwap > small.vwap          # deeper = worse price
    assert big.slippage_bps(book.best_ask) > 0


def test_walk_exhaustion():
    book = make_book(mid=100, spread_bps=10, level_usd=1_000, levels=3)
    walk = book.walk(Side.BUY, Decimal("100000"))
    assert walk.exhausted
    assert walk.fill_ratio < 1


def test_sell_side_walk_gets_worse_downward():
    book = make_book(mid=100, spread_bps=10, level_usd=10_000)
    walk = book.walk(Side.SELL, Decimal("45000"))
    assert walk.vwap < book.best_bid


def test_crossed_book_detected():
    book = make_book(mid=100)
    book.bids[0] = type(book.bids[0])(book.asks[0].price + 1, Decimal("1"))
    assert book.is_crossed()


def test_pool_price_impact_monotonic():
    from coinwatch.types import Instrument, PoolSnapshot, VenueKind, AssetClass

    pool = PoolSnapshot(
        instrument=Instrument(
            venue="dexscreener", symbol="WIF/USD", base="WIF", quote="USD",
            asset_class=AssetClass.MEME, kind=VenueKind.DEX,
        ),
        price_usd=Decimal("3"),
        liquidity_usd=Decimal("500000"),
    )
    small = pool.price_impact_bps(Decimal("1000"))
    big = pool.price_impact_bps(Decimal("50000"))
    assert 0 < small < big
    # $50k against a $250k side: 50/(250+50) = 16.67% ~ 1667bps
    assert abs(big - Decimal("1666.67")) < 10
