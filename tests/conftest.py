import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from decimal import Decimal

import pytest

from coinwatch.config import load_config
from coinwatch.types import (
    AssetClass, Instrument, Level, OrderBook, VenueKind,
)


@pytest.fixture
def cfg(tmp_path):
    cfg = load_config()
    cfg.db_path = str(tmp_path / "test.db")
    cfg.risk.killswitch_file = str(tmp_path / ".kill")
    return cfg


def make_book(
    venue="binance",
    symbol="ETH/USDT",
    mid=4200,
    spread_bps=2,
    level_usd=50_000,
    levels=10,
    ts_ms=None,
    asset_class=AssetClass.MAJOR,
):
    from coinwatch.types import now_ms

    mid = Decimal(str(mid))
    half = mid * Decimal(str(spread_bps)) / 2 / 10_000
    bids, asks = [], []
    for i in range(levels):
        step = half * (1 + i)
        bid_px = mid - step
        ask_px = mid + step
        usd = Decimal(str(level_usd))
        bids.append(Level(bid_px, usd / bid_px))
        asks.append(Level(ask_px, usd / ask_px))
    base, quote = symbol.split("/")
    return OrderBook(
        instrument=Instrument(
            venue=venue, symbol=symbol, base=base, quote=quote,
            asset_class=asset_class, kind=VenueKind.CEX,
        ),
        bids=bids,
        asks=asks,
        ts_ms=ts_ms if ts_ms is not None else now_ms(),
    )
