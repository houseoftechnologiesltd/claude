"""Preview the websocket upgrade: what changes, and by how much.

Two parts, because they answer different questions.

PART A -- Observability (pure simulation, no async, deterministic)
    Sampling theory applied to dislocation lifetimes. A market dislocation that
    lives for 1.8 seconds cannot be traded by a scanner that looks every 15
    seconds -- not because the scanner is slow, but because it never sees it.
    This counts how many events each sampling cadence observes, and how many
    survive the persistence gate.

    The mechanism here is exact. The *input* -- how long dislocations live --
    is an assumption, stated explicitly below and easy to change. Everything
    downstream follows from it arithmetically.

PART B -- Live operation (drives the real WebsocketSpotFeed + real Engine)
    A synthetic push driver shaped like a ccxt.pro exchange, streaming book
    updates at a realistic rate with realistic network lag. The engine, feed,
    signals, risk and store are all the production classes -- only the socket
    on the far end is fake.

Usage:
    python tools/ws_preview.py            # both parts
    python tools/ws_preview.py --part a   # observability only
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import math
import random
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from coinwatch.config import load_config
from coinwatch.engine import Engine
from coinwatch.feeds.base import CompositeFeed
from coinwatch.feeds.ws import WebsocketSpotFeed
from coinwatch.types import Mode, now_ms

# ---------------------------------------------------------------------------
# PART A -- observability
# ---------------------------------------------------------------------------

#: Assumed lifetime distribution for a tradable cross-venue dislocation, in
#: seconds. Log-normal: most close fast, a few persist. Median ~2.2s reflects
#: liquid majors; long-tail alts sit further right, which is exactly why they
#: are the better hunting ground. Change MU/SIGMA to match your own tape.
LIFETIME_MU = math.log(2.2)
LIFETIME_SIGMA = 1.15

HORIZON_S = 3600.0          # one hour of simulated market
EVENT_RATE_PER_MIN = 4.0    # dislocations arriving per minute


def simulate_events(seed: int = 11) -> list[tuple[float, float]]:
    """Poisson arrivals with log-normal lifetimes -> [(start_s, duration_s)]."""
    rng = random.Random(seed)
    events: list[tuple[float, float]] = []
    t = 0.0
    mean_gap = 60.0 / EVENT_RATE_PER_MIN
    while t < HORIZON_S:
        t += rng.expovariate(1.0 / mean_gap)
        if t >= HORIZON_S:
            break
        duration = rng.lognormvariate(LIFETIME_MU, LIFETIME_SIGMA)
        events.append((t, min(duration, 600.0)))
    return events


def samples_within(start: float, duration: float, period: float) -> int:
    """How many ticks of a `period`-second sampler land inside the event."""
    first = math.ceil(start / period) * period
    if first >= start + duration:
        return 0
    return int((start + duration - first) / period) + 1


def part_a(persistence_ticks: int = 2) -> None:
    events = simulate_events()
    cadences = [
        ("REST  @ 15s", 15.0),
        ("REST  @ 10s", 10.0),
        ("WS    @ 1s", 1.0),
        ("WS    @ 0.5s", 0.5),
        ("WS    @ 0.25s", 0.25),
    ]

    print("\n" + "=" * 78)
    print("PART A  ·  OBSERVABILITY — can the scanner even see the edge?")
    print("=" * 78)
    print(f"simulated {HORIZON_S/60:.0f} min · {len(events)} dislocations · "
          f"median life {statistics.median(d for _, d in events):.1f}s")
    print(f"assumption: lognormal(mu=ln(2.2), sigma={LIFETIME_SIGMA}) lifetimes\n")

    print(f"{'cadence':<15}{'seen':>8}{'% seen':>9}{'tradable':>10}"
          f"{'% tradable':>12}   (tradable = >= "
          f"{persistence_ticks} ticks inside the event)")
    print("-" * 78)
    for label, period in cadences:
        seen = sum(1 for s, d in events if samples_within(s, d, period) >= 1)
        tradable = sum(
            1 for s, d in events
            if samples_within(s, d, period) >= persistence_ticks
        )
        n = len(events)
        print(f"{label:<15}{seen:>8}{seen/n*100:>8.0f}%{tradable:>10}"
              f"{tradable/n*100:>11.0f}%")

    # Where the gains actually come from.
    print("\nby event lifetime — % of events that become TRADABLE:")
    buckets = [(0, 1), (1, 3), (3, 10), (10, 30), (30, 10_000)]
    header = f"{'lifetime':<14}{'count':>7}"
    for label, _ in cadences:
        header += f"{label.split('@')[1].strip():>9}"
    print(header)
    print("-" * 78)
    for lo, hi in buckets:
        subset = [(s, d) for s, d in events if lo <= d < hi]
        if not subset:
            continue
        name = f"{lo}–{hi}s" if hi < 10_000 else f"{lo}s+"
        row = f"{name:<14}{len(subset):>7}"
        for _, period in cadences:
            hit = sum(
                1 for s, d in subset
                if samples_within(s, d, period) >= persistence_ticks
            )
            row += f"{hit/len(subset)*100:>8.0f}%"
        print(row)

    print("\nRead this as: REST at 15s is not slow, it is blind. Sub-3-second")
    print("dislocations are the bulk of the population and it never sees them.")
    print("Note also that persistence_ticks=2 costs almost nothing at 0.5s but")
    print("is nearly disqualifying at 15s — the gate must be retuned with the feed.")


# ---------------------------------------------------------------------------
# PART B -- live operation against the real feed + engine
# ---------------------------------------------------------------------------

BASE = {"BTC/USDT": 95_000.0, "ETH/USDT": 4_200.0, "SOL/USDT": 205.0,
        "DOGE/USDT": 0.41, "WIF/USDT": 3.05}


class Market:
    """One consensus price per symbol, shared by every venue driver.

    Venues must agree to within a few basis points or the "spreads" are just
    two independent random walks drifting apart -- which produces enormous fake
    edges and tells you nothing. Dislocations are injected deliberately, with a
    lifetime, so what the scanner catches is a real measurement.
    """

    #: Market time advances on the wall clock, not on driver calls -- with
    #: five drivers each calling step() the market used to evolve five times
    #: too fast and dislocations expired before any scan could see them.
    STEP_S = 0.05

    def __init__(self, symbols: list[str], seed: int = 3):
        self._rng = random.Random(seed)
        self.px = {s: BASE[s] for s in symbols}
        self.symbols = symbols
        #: symbol -> (venue, offset_bps, expires_at)
        self.dislocation: dict[str, tuple[str, float, float]] = {}
        self._last_step = time.time()
        self.events = 0

    def step(self) -> None:
        now = time.time()
        steps = int((now - self._last_step) / self.STEP_S)
        if steps <= 0:
            return
        self._last_step = now
        for s in self.symbols:
            self.px[s] *= math.exp(self._rng.gauss(0, 0.00012 * steps ** 0.5))
        for s in list(self.dislocation):
            if self.dislocation[s][2] < now:
                del self.dislocation[s]
        # A dislocation every couple of seconds, living 0.8-5s: the population
        # REST at 15s cannot see and a 0.5s scan mostly can.
        for _ in range(steps):
            if len(self.dislocation) < 2 and self._rng.random() < 0.025:
                symbol = self._rng.choice(self.symbols)
                venue = self._rng.choice(
                    ["binance", "okx", "bybit", "kraken", "coinbase"]
                )
                offset = self._rng.choice([-1, 1]) * self._rng.uniform(45, 110)
                self.dislocation[symbol] = (
                    venue, offset, now + self._rng.uniform(0.8, 5.0)
                )
                self.events += 1

    def price_for(self, symbol: str, venue: str, basis_bps: float) -> float:
        px = self.px[symbol] * (1 + basis_bps / 10_000)
        hit = self.dislocation.get(symbol)
        if hit and hit[0] == venue:
            px *= 1 + hit[1] / 10_000
        return px


class PushDriver:
    """A ccxt.pro-shaped exchange streaming one venue's view of the market.

    Only the socket is synthetic; WebsocketSpotFeed does its real replication,
    verification and health accounting against whatever this pushes.
    """

    def __init__(self, venue: str, symbols: list[str], market: Market,
                 seed: int = 7, lag_ms: float = 6.0, basis_bps: float = 0.0,
                 depth_usd: float = 60_000.0):
        self.symbols = symbols
        self.venue = venue
        self.market = market
        self.has = {"watchOrderBookForSymbols": True}
        self.closed = False
        self._rng = random.Random(seed)
        self._lag_ms = lag_ms
        self._basis = basis_bps
        self._depth = depth_usd
        self._nonce = 1_000
        self._i = 0

    async def watch_order_book_for_symbols(self, symbols, limit=None):
        # Real sockets deliver a burst per symbol; ~3ms between updates gives
        # a few hundred updates/sec across the set, which is realistic.
        await asyncio.sleep(0.003)
        symbol = symbols[self._i % len(symbols)]
        self._i += 1
        self._nonce += 1
        if self._i % len(symbols) == 0:
            self.market.step()

        mid = self.market.price_for(symbol, self.venue, self._basis)
        half = mid * 1.2 / 2 / 10_000
        bids = [[mid - half * (1 + i * 1.3), self._depth / mid] for i in range(12)]
        asks = [[mid + half * (1 + i * 1.3), self._depth / mid] for i in range(12)]
        lag = max(0.0, self._rng.gauss(self._lag_ms, self._lag_ms * 0.35))
        return {
            "symbol": symbol,
            "timestamp": now_ms() - int(lag),
            "nonce": self._nonce,
            "bids": bids,
            "asks": asks,
        }

    async def close(self):
        self.closed = True


class FundingInjector:
    """Perp funding on the side, so the preview shows a full deployment.

    Mirrors what production does: spot books arrive over the socket, funding
    stays on REST. Here both are synthetic, but they enter the snapshot through
    exactly the same paths.
    """

    name = "perp:preview"

    def __init__(self, cfg, symbols: list[str], seed: int = 5):
        from coinwatch.types import AssetClass, Instrument, VenueKind
        self.cfg = cfg
        self._rng = random.Random(seed)
        self._inst = [
            Instrument(venue=v, symbol=f"{s.split('/')[0]}/USDT:USDT",
                       base=s.split("/")[0], quote="USDT",
                       asset_class=AssetClass.DERIVATIVE, kind=VenueKind.PERP)
            for s in symbols for v in ("binance_perp", "bybit_perp")
        ]
        self._market: Market | None = None
        # Funding is a slowly-varying rate, not white noise. Re-drawing it on
        # every 0.5s poll made carry positions churn and tripped the
        # consecutive-loss halt -- an artifact of the harness, but a real
        # reminder that signal cadence should not be feed cadence.
        self._rate = {
            inst.key: self._rng.gauss(0.00016, 0.00020) for inst in self._inst
        }

    def bind(self, market: "Market") -> None:
        self._market = market

    def poll(self, snapshot) -> None:
        from decimal import Decimal
        from coinwatch.types import FundingSnapshot
        for inst in self._inst:
            index = (self._market.px.get(f"{inst.base}/USDT", 100.0)
                     if self._market else 100.0)
            # Mean-reverting drift: tiny step per poll toward a slow anchor.
            prev = self._rate[inst.key]
            rate = prev + (0.00012 - prev) * 0.004 + self._rng.gauss(0, 6e-7)
            self._rate[inst.key] = rate
            mark = index * (1 + rate * 3 + self._rng.gauss(0, 0.0002))
            snapshot.funding[inst.key] = FundingSnapshot(
                instrument=inst,
                mark=Decimal(f"{mark:.10g}"),
                index=Decimal(f"{index:.10g}"),
                funding_rate=Decimal(f"{rate:.10g}"),
                interval_hours=Decimal("8"),
                next_funding_ms=now_ms() + 3_600_000,
                open_interest_usd=Decimal(str(int(self._rng.uniform(6e7, 8e8)))),
                ts_ms=now_ms(),
            )

    def close(self) -> None:
        return None


def part_b(seconds: float = 12.0, interval: float = 0.5, db: str = "") -> None:
    print("\n" + "=" * 78)
    print("PART B  ·  LIVE OPERATION — real Engine, real feed, synthetic socket")
    print("=" * 78)

    cfg = load_config()
    cfg.feed = "websocket"
    cfg.scan_interval_s = interval
    if db:
        cfg.db_path = db
    cfg.risk.killswitch_file = str(Path(cfg.db_path).with_suffix(".kill"))

    symbols = list(BASE)
    # Cross-venue arb only executes with inventory already on both sides --
    # the risk engine refuses it otherwise, and a preview without inventory
    # would just be a wall of correct rejections. This is what the README's
    # pre-positioning checklist item actually looks like in config.
    from decimal import Decimal
    for venue_name in ("binance", "okx", "bybit", "kraken", "coinbase"):
        cfg.venues[venue_name].inventory = {
            "USDT": Decimal("150000"), "USDC": Decimal("50000"),
            "BTC": Decimal("2"), "ETH": Decimal("40"), "SOL": Decimal("800"),
            "DOGE": Decimal("400000"), "WIF": Decimal("50000"),
        }

    market = Market(symbols)
    # Each venue carries a small persistent basis, as real venues do.
    venues = [("binance", 0.0), ("okx", 3.0), ("bybit", -4.0),
              ("kraken", 7.0), ("coinbase", 11.0)]
    feeds = []
    for i, (venue_name, bias) in enumerate(venues):
        driver = PushDriver(venue_name, symbols, market, seed=20 + i,
                            lag_ms=4 + i * 2.5, basis_bps=bias)
        feeds.append(WebsocketSpotFeed(
            cfg, cfg.venues[venue_name], symbols,
            exchange_factory=lambda d=driver: d,
        ))
    funding = FundingInjector(cfg, symbols)
    funding.bind(market)
    feeds.append(funding)
    feed = CompositeFeed(feeds, timeout_s=3.0)

    logging.basicConfig(level=logging.INFO, format="  %(message)s",
                        datefmt="%H:%M:%S", force=True)
    logging.getLogger("coinwatch.positions").setLevel(logging.WARNING)

    engine = Engine(cfg, mode=Mode.PAPER, feed=feed)
    print(f"  feed={cfg.feed}  interval={interval}s  venues={len(venues)}  "
          f"symbols={len(symbols)}\n")
    try:
        deadline = time.time() + seconds
        tick = 0
        durations = []
        while time.time() < deadline:
            tick += 1
            t0 = time.time()
            result = engine.scan_once()
            durations.append(result.duration_ms)
            worst = max((h["lag_p95_ms"] for h in result.feed_health), default=0)
            rate = sum(h["updates_per_s"] for h in result.feed_health)
            print(f"  tick {tick:>3}  books {len(result.snapshot.books):>3}  "
                  f"opps {len(result.opportunities):>3}  "
                  f"approved {len(result.approved):>2}  "
                  f"exec {len(result.executions):>2}  "
                  f"scan {result.duration_ms:>3}ms  "
                  f"feed p95 {worst:>4.0f}ms  {rate:>5.0f} upd/s")
            time.sleep(max(0.0, interval - (time.time() - t0)))

        print(f"\n  scan cost: median {statistics.median(durations):.0f}ms "
              f"(a websocket tick does no network I/O at all)")
        print(f"  market injected {market.events} dislocations over "
              f"{seconds:.0f}s")
        perf = engine.store.signal_performance()
        pnl = engine.store.pnl_summary()
        print(f"\n  {sum(p['seen'] for p in perf)} candidates priced · "
              f"{sum(p['approved'] or 0 for p in perf)} approved · "
              f"{pnl['executions']} executed · "
              f"realized ${pnl['realized_pnl_usd']:,.2f} "
              f"(fees ${pnl['fees_usd']:,.2f})")
        for p in perf:
            if p["seen"]:
                print(f"    {p['signal']:<16}{p['seen']:>5} seen"
                      f"{p['approved'] or 0:>5} approved"
                      f"{(p['avg_net_bps'] or 0):>9.1f} avg net bps")
        print("\n  feed health")
        print("  " + "-" * 74)
        print(f"  {'venue':<12}{'state':>9}{'p50':>8}{'p95':>8}{'upd/s':>9}"
              f"{'symbols':>10}{'reconn':>8}{'seq regr':>10}")
        for h in sorted(engine.store.feed_health_summary(), key=lambda r: r["venue"]):
            print(f"  {h['venue']:<12}{h['state']:>9}{h['lag_p50_ms']:>7.0f}ms"
                  f"{h['lag_p95_ms']:>7.0f}ms{h['updates_per_s']:>9.1f}"
                  f"{h['symbols_live']:>7}/{h['symbols_expected']:<2}"
                  f"{h['reconnects']:>8}{h['nonce_regressions']:>10}")
    finally:
        engine.close()

    print(f"\n  ledger: {cfg.db_path}")
    print(f"  render: python -m coinwatch --db {cfg.db_path} report")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--part", choices=["a", "b", "both"], default="both")
    ap.add_argument("--seconds", type=float, default=12.0)
    ap.add_argument("--interval", type=float, default=0.5)
    ap.add_argument("--db", default="ws_preview.db")
    args = ap.parse_args()
    if args.part in ("a", "both"):
        part_a()
    if args.part in ("b", "both"):
        part_b(args.seconds, args.interval, args.db)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
