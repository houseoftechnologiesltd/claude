"""Deterministic market simulator.

Purpose: run the *entire* pipeline -- feeds, signals, risk, execution,
reporting -- without touching an exchange. Given the same seed it produces the
same market, so a signal change that alters the P&L is a real change and not
market noise. Used by the test suite, by ``coinwatch demo``, and by anyone
validating a config before pointing it at real money.

The generator is not trying to be a faithful market model. It is trying to
produce books that are *hard*: venue-specific spreads, thin top levels,
occasional crossed/stale quotes, and dislocations that are mostly too small
to trade after costs.
"""

from __future__ import annotations

import math
import random
from decimal import Decimal
from typing import Optional

from ..config import Config, dex_tokens, perp_pairs, spot_pairs
from ..types import (
    AssetClass, FundingSnapshot, Instrument, Level, MarketSnapshot, OrderBook,
    PoolSnapshot, VenueKind, now_ms,
)
from .base import Feed

#: Reference prices, roughly mid-2026 orders of magnitude. Only relative
#: moves matter for the simulation.
BASE_PRICES: dict[str, float] = {
    "BTC": 95_000.0, "ETH": 4_200.0, "SOL": 205.0, "XRP": 2.35, "ADA": 0.92,
    "AVAX": 41.0, "LINK": 24.5, "MATIC": 0.58, "DOT": 7.4, "ARB": 1.12,
    "OP": 2.05, "SUI": 4.15, "APT": 12.4, "TIA": 6.8, "INJ": 28.0,
    "NEAR": 6.2, "LTC": 118.0,
    "USDT": 1.0, "USDC": 1.0, "DAI": 1.0, "FDUSD": 1.0, "PYUSD": 1.0,
    "TUSD": 1.0, "USDE": 1.0,
    "DOGE": 0.41, "SHIB": 0.0000268, "PEPE": 0.0000212, "WIF": 3.05,
    "BONK": 0.0000445, "FLOKI": 0.000212, "POPCAT": 1.42, "BRETT": 0.155,
}

#: Per-venue structural character: (spread multiplier, depth multiplier,
#: persistent basis in bps). Real venues genuinely differ like this, and the
#: persistent basis is what makes naive cross-venue scanners fire constantly.
VENUE_CHARACTER: dict[str, tuple[float, float, float]] = {
    "binance": (1.0, 1.00, 0.0),
    "okx": (1.15, 0.65, 3.0),
    "bybit": (1.20, 0.55, -4.0),
    "kraken": (1.9, 0.30, 7.0),
    "coinbase": (1.7, 0.40, 11.0),
}

CLASS_SPREAD_BPS: dict[AssetClass, float] = {
    AssetClass.MAJOR: 1.2,
    AssetClass.ALT: 5.0,
    AssetClass.STABLE: 1.0,
    AssetClass.MEME: 14.0,
    AssetClass.DERIVATIVE: 2.0,
}

CLASS_DEPTH_USD: dict[AssetClass, float] = {
    AssetClass.MAJOR: 260_000.0,
    AssetClass.ALT: 45_000.0,
    AssetClass.STABLE: 900_000.0,
    AssetClass.MEME: 12_000.0,
    AssetClass.DERIVATIVE: 120_000.0,
}


class SyntheticFeed(Feed):
    """A reproducible fake market.

    Parameters
    ----------
    seed:
        Fixes the entire path. Same seed, same market, forever.
    dislocation:
        Probability per symbol per tick that one venue is pushed off the
        consensus price far enough to be interesting.
    stress:
        When true, injects the failure modes that break naive scanners:
        stale books, one venue going dark, a stablecoin depeg, and a funding
        spike.
    """

    name = "synthetic"

    def __init__(
        self,
        cfg: Config,
        seed: int = 7,
        dislocation: float = 0.18,
        stress: bool = False,
        venues: Optional[list[str]] = None,
    ):
        self.cfg = cfg
        self.seed = seed
        self.dislocation = dislocation
        self.stress = stress
        self.tick = 0
        self.venues = venues or [
            v.name for v in cfg.enabled_venues("cex")
        ] or list(VENUE_CHARACTER)
        self.perp_venues = [v.name for v in cfg.enabled_venues("perp")]
        self._rng = random.Random(seed)
        #: Slow-moving consensus price per asset, walked each tick.
        self._drift: dict[str, float] = {}

    # -- price model ------------------------------------------------------
    def _consensus(self, base: str) -> float:
        ref = BASE_PRICES.get(base, 1.0)
        if base not in self._drift:
            self._drift[base] = ref
        # Random walk with volatility scaled by asset class.
        cls = self.cfg.asset_class(base)
        vol = {
            AssetClass.MAJOR: 0.0009, AssetClass.ALT: 0.0022,
            AssetClass.STABLE: 0.00005, AssetClass.MEME: 0.0065,
        }.get(cls, 0.002)
        self._drift[base] *= math.exp(self._rng.gauss(0, vol))
        # Stablecoins are mean-reverting to par, hard.
        if cls is AssetClass.STABLE:
            self._drift[base] += (ref - self._drift[base]) * 0.35
        return self._drift[base]

    def _make_book(
        self, venue: str, symbol: str, mid: float, cls: AssetClass, ts_ms: int
    ) -> OrderBook:
        spread_mult, depth_mult, basis_bps = VENUE_CHARACTER.get(
            venue, (1.3, 0.5, 0.0)
        )
        mid *= 1 + basis_bps / 10_000
        half_spread = mid * (CLASS_SPREAD_BPS[cls] * spread_mult / 2) / 10_000
        depth_usd = CLASS_DEPTH_USD[cls] * depth_mult

        bids: list[Level] = []
        asks: list[Level] = []
        # Level sizes decay geometrically -- the top of book is always thinner
        # than the eye expects, which is exactly what kills untested arb.
        for i in range(20):
            step = half_spread * (1 + i * 1.35)
            level_usd = depth_usd * (0.09 * (0.86 ** i)) * self._rng.uniform(0.6, 1.4)
            bid_px = mid - step
            ask_px = mid + step
            if bid_px <= 0:
                break
            bids.append(Level(_d(bid_px), _d(level_usd / bid_px)))
            asks.append(Level(_d(ask_px), _d(level_usd / ask_px)))

        base, quote = symbol.split("/")
        instrument = Instrument(
            venue=venue, symbol=symbol, base=base, quote=quote,
            asset_class=cls, kind=VenueKind.CEX,
        )
        return OrderBook(instrument=instrument, bids=bids, asks=asks, ts_ms=ts_ms)

    # -- feed interface ---------------------------------------------------
    def poll(self, snapshot: MarketSnapshot) -> None:
        self.tick += 1
        ts = snapshot.ts_ms or now_ms()
        symbols = spot_pairs(self.cfg)

        dark_venue = ""
        if self.stress and self.tick % 7 == 0:
            dark_venue = self._rng.choice(self.venues)
            snapshot.errors[f"cex:{dark_venue}"] = "simulated outage"

        for symbol in symbols:
            base, quote = symbol.split("/")
            cls = self.cfg.asset_class(base)
            # Price the pair in its own quote currency.
            consensus = self._consensus(base)
            if quote not in ("USDT", "USDC", "USD"):
                consensus /= max(self._consensus(quote), 1e-12)
            elif quote in ("USDT", "USDC") and cls is not AssetClass.STABLE:
                consensus /= max(self._consensus(quote), 1e-12)

            # Occasionally push one venue off consensus.
            offsets = {v: 1.0 for v in self.venues}
            if self._rng.random() < self.dislocation:
                victim = self._rng.choice(self.venues)
                size_bps = self._rng.choice([6, 9, 14, 22, 35, 60])
                sign = self._rng.choice([-1, 1])
                offsets[victim] = 1 + sign * size_bps / 10_000

            for venue in self.venues:
                if venue == dark_venue:
                    continue
                book_ts = ts
                if self.stress and self._rng.random() < 0.05:
                    book_ts = ts - self._rng.randint(3_000, 15_000)  # stale
                book = self._make_book(
                    venue, symbol, consensus * offsets[venue], cls, book_ts
                )
                snapshot.books[book.instrument.key] = book

        self._add_funding(snapshot, ts)
        self._add_pools(snapshot, ts)

    def _add_funding(self, snapshot: MarketSnapshot, ts: int) -> None:
        for symbol in perp_pairs(self.cfg):
            base = symbol.split("/")[0]
            index = self._consensus(base)
            for venue in self.perp_venues or ["binance_perp"]:
                # Funding clusters near zero with fat tails; a spike is the
                # tradable state.
                rate = self._rng.gauss(0.00012, 0.00018)
                if self.stress and self._rng.random() < 0.12:
                    rate = self._rng.choice([0.0012, 0.0018, -0.0011])
                mark = index * (1 + rate * 3.2 + self._rng.gauss(0, 0.0002))
                instrument = Instrument(
                    venue=venue, symbol=symbol, base=base, quote="USDT",
                    asset_class=AssetClass.DERIVATIVE, kind=VenueKind.PERP,
                )
                snapshot.funding[instrument.key] = FundingSnapshot(
                    instrument=instrument,
                    mark=_d(mark),
                    index=_d(index),
                    funding_rate=_d(rate),
                    interval_hours=Decimal("8"),
                    next_funding_ms=ts + 3_600_000,
                    open_interest_usd=_d(self._rng.uniform(5e7, 9e8)),
                    ts_ms=ts,
                )

    def _add_pools(self, snapshot: MarketSnapshot, ts: int) -> None:
        for spec in dex_tokens(self.cfg):
            symbol = spec.get("symbol", "?/USD")
            base = symbol.split("/")[0]
            cex_price = self._consensus(base)
            # DEX price lags CEX; that lag is the cex_dex signal.
            lag_bps = self._rng.gauss(0, 45)
            if self.stress and self._rng.random() < 0.15:
                lag_bps = self._rng.choice([-180, 140, 220])
            liquidity = self._rng.uniform(80_000, 3_500_000)
            instrument = Instrument(
                venue="dexscreener", symbol=symbol, base=base, quote="USD",
                asset_class=self.cfg.asset_class(base),
                kind=VenueKind.DEX,
                chain=spec.get("chain", ""), token_address=spec.get("address", ""),
            )
            buys = self._rng.randint(20, 400)
            snapshot.pools[instrument.key] = PoolSnapshot(
                instrument=instrument,
                price_usd=_d(cex_price * (1 + lag_bps / 10_000)),
                liquidity_usd=_d(liquidity),
                volume_24h_usd=_d(liquidity * self._rng.uniform(0.3, 9.0)),
                price_change_5m=_d(self._rng.gauss(0, 3.5)),
                price_change_1h=_d(self._rng.gauss(0, 7)),
                price_change_24h=_d(self._rng.gauss(2, 22)),
                buys_5m=buys,
                sells_5m=int(buys * self._rng.uniform(0.4, 1.8)),
                pair_created_ms=ts - self._rng.randint(3_600_000, 400 * 86_400_000),
                fdv_usd=_d(liquidity * self._rng.uniform(5, 120)),
                ts_ms=ts,
            )


def _d(value: float) -> Decimal:
    """Float -> Decimal with enough precision for sub-cent memecoins."""
    return Decimal(f"{value:.12g}")
