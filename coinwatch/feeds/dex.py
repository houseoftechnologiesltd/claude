"""DEX / long-tail feed via DexScreener's public API.

This is where memecoins actually trade. The fields that matter are not price
history but *structure*: pool liquidity (can you get out), 24h volume against
that liquidity (is it real flow or wash), buy/sell counts (which way flow is
leaning), pair age and FDV-to-liquidity (how much unpriced supply is waiting
above you).
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from ..config import Config
from ..types import (
    AssetClass, Instrument, MarketSnapshot, PoolSnapshot, VenueKind, now_ms,
)
from .base import Feed
from .cex import RateLimiter

log = logging.getLogger(__name__)

DEXSCREENER_TOKEN_URL = "https://api.dexscreener.com/latest/dex/tokens/{address}"
USER_AGENT = "coinwatch/1.0 (+arbitrage scanner)"


def _dec(value: Any, default: str = "0") -> Decimal:
    try:
        if value is None or value == "":
            return Decimal(default)
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal(default)


def http_get_json(url: str, timeout: float = 8.0) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return json.loads(resp.read().decode("utf-8"))


class DexScreenerFeed(Feed):
    name = "dex:dexscreener"

    def __init__(self, cfg: Config, tokens: list[dict], fetcher=None):
        self.cfg = cfg
        self.tokens = tokens
        self.limiter = RateLimiter(220)
        self._fetch = fetcher or http_get_json

    @staticmethod
    def _best_pair(pairs: list[dict], chain: str) -> Optional[dict]:
        """Pick the deepest pool on the requested chain.

        Depth, not volume: the deepest pool is the one whose quote you can
        actually hit at size, and it is the pool a CEX<->DEX arb must route to.
        """
        candidates = [
            p for p in pairs
            if not chain or (p.get("chainId") or "").lower() == chain.lower()
        ]
        if not candidates:
            candidates = pairs
        if not candidates:
            return None
        return max(
            candidates,
            key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0),
        )

    def _to_snapshot(self, spec: dict, pair: dict) -> Optional[PoolSnapshot]:
        price = _dec(pair.get("priceUsd"))
        if price <= 0:
            return None
        symbol = spec.get("symbol") or (
            f"{(pair.get('baseToken') or {}).get('symbol', '?')}/USD"
        )
        base = symbol.split("/")[0]
        txns5 = (pair.get("txns") or {}).get("m5") or {}
        change = pair.get("priceChange") or {}
        instrument = Instrument(
            venue="dexscreener",
            symbol=symbol,
            base=base,
            quote="USD",
            asset_class=self.cfg.asset_class(base) or AssetClass.MEME,
            kind=VenueKind.DEX,
            chain=spec.get("chain", pair.get("chainId", "")),
            pool=pair.get("pairAddress", ""),
            token_address=spec.get("address", ""),
        )
        return PoolSnapshot(
            instrument=instrument,
            price_usd=price,
            liquidity_usd=_dec((pair.get("liquidity") or {}).get("usd")),
            volume_24h_usd=_dec((pair.get("volume") or {}).get("h24")),
            price_change_5m=_dec(change.get("m5")),
            price_change_1h=_dec(change.get("h1")),
            price_change_24h=_dec(change.get("h24")),
            buys_5m=int(txns5.get("buys") or 0),
            sells_5m=int(txns5.get("sells") or 0),
            pair_created_ms=int(pair.get("pairCreatedAt") or 0),
            fdv_usd=_dec(pair.get("fdv")),
            ts_ms=now_ms(),
        )

    def poll(self, snapshot: MarketSnapshot) -> None:
        ok = 0
        for spec in self.tokens:
            address = spec.get("address")
            if not address:
                continue
            try:
                self.limiter.wait()
                data = self._fetch(DEXSCREENER_TOKEN_URL.format(address=address))
                pairs = (data or {}).get("pairs") or []
                pair = self._best_pair(pairs, spec.get("chain", ""))
                if pair is None:
                    continue
                pool = self._to_snapshot(spec, pair)
                if pool is not None:
                    snapshot.pools[pool.instrument.key] = pool
                    ok += 1
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                log.debug("dexscreener %s failed: %s", address, exc)
                snapshot.errors[f"{self.name}:{address[:8]}"] = str(exc)[:200]
            except Exception as exc:  # noqa: BLE001
                snapshot.errors[f"{self.name}:{address[:8]}"] = str(exc)[:200]
        if ok == 0 and self.tokens:
            snapshot.errors[self.name] = "no pools returned"
