# CoinWatch

An arbitrage scanner and executor for crypto — altcoins, stablecoins,
memecoins, perpetual funding — built around one principle: **the scanner must
be more pessimistic than the market.** Every edge is priced at depth, after
fees, slippage, transfers, gas, and transit risk, and everything that survives
still has to pass a risk engine that assumes the signal is wrong.

```
feeds  ─►  snapshot  ─►  signals  ─►  rank  ─►  risk  ─►  execute  ─►  persist
(REST or    (books,      (price      (best     (hard      (paper /     (SQLite:
 websocket,  funding,     edges,      first)    limits,     live IOC     every opp,
 dexscreener,pools)       flagged)              sizing)     legs)        order, fill,
 synthetic)                                                              rejection)
```

## The signals

| signal | what it hunts | horizon | auto-executed? |
|---|---|---|---|
| `cross_venue` | same pair priced apart on two CEXes, at depth, after both taker fees — flagged unless inventory is pre-positioned on both venues | instant | yes |
| `triangular` | a 3-pair cycle on one venue returning more than it consumes after 3× taker fees | instant | yes |
| `stablecoin` | venue-local depegs (buy at 0.997, sell at par elsewhere); market-wide depegs route to issuer redemption; hard depegs (>200bps) trigger a stand-down alert, not a trade | instant → days | depeg-reversion yes; redemption manual |
| `funding_basis` | perp funding harvest: long spot / short perp, delta-flat, collecting the funding print — entered only when annualized carry clears the bar *after* the entry basis, exited when carry decays, flips, or the position stop hits | days | yes (position-managed) |
| `cex_dex` | AMM pool lagging the CEX print on listed memecoins — gated at 60bps+ because gas, price impact, and MEV eat anything smaller | instant | **manual only** |
| `memecoin_flow` | directional memecoin momentum that survives the structure filters: liquidity floor, pair age, FDV/liquidity, turnover sanity, buy/sell imbalance | instant | **opt-in only** (`--allow-directional`) |

Signals don't just fire or stay silent — rejected memecoins and stood-down
depegs are recorded with reasons, because *why nothing traded* is most of what
you learn in the first weeks.

### The anti-phantom machinery

Public "arb scanners" mostly report edges that don't exist. The defenses here:

- **Depth pricing.** Every edge is a VWAP pair from walking both books for the
  same notional — never top-of-book.
- **Persistence gate.** An edge must survive N consecutive scans before it is
  tradable. One-tick edges are stale caches and already-taken fills.
- **Z-score vs. own history.** Coinbase persistently richer than Binance is a
  fee structure, not a trade. Dislocations are measured against each pair's
  own basis history.
- **Inventory realism.** Cross-venue arb is only "instant" if you already hold
  quote on the buy venue and base on the sell venue. Otherwise it's a transfer
  trade with minutes of price risk — priced with a penalty and blocked from
  auto-execution.
- **Fixed-cost re-check.** When risk sizing shrinks a trade, gas and
  withdrawal fees don't shrink with it. The edge is re-tested at the reduced
  size and rejected if it collapses.

## Feed modes: REST vs websocket

REST polling at a 15s interval does not make the scanner slow so much as
**blind** — an edge that lives for two seconds is never observed at all. The
websocket feed replicates each venue's L2 book locally from diff streams, so a
scan becomes a memory read instead of a network round trip.

```bash
python -m coinwatch --feed websocket --interval 0.5 paper
```

Both modes sit behind the same `Feed` interface, so nothing downstream knows
which is in use — the signals, cost model, risk engine and executor are
untouched by the swap. Set it per-run with `--feed`, or `feed: websocket` in
the config.

| | REST | websocket |
|---|---|---|
| book age at scan time | up to one full interval | milliseconds |
| cost of a scan tick | one HTTP call per pair per venue | a dict copy |
| sensible `scan_interval_s` | 10s+ (rate limits) | 0.25–1s |
| perp funding, DEX pools | REST | **still REST** |

Perps and pools deliberately stay on REST in both modes: funding is an 8-hour
scheduled cash flow and pool state is bounded by block time, so neither gains
anything from a socket except more moving parts.

**Replication is verified, not assumed.** `ccxt.pro` owns the per-venue
snapshot-and-diff protocol — hand-rolling that is how a replica silently drifts
and you end up trading off a book that does not exist. On top of it this feed
adds sequence-regression detection, staleness expiry (a book nobody has updated
in `ws_max_book_age_ms` is withheld from the snapshot, not traded), crossed-book
rejection, and reconnect-with-backoff. Feed health — lag p50/p95, updates/sec,
reconnects, sequence regressions — is recorded every tick and shown by
`status` and `report`, so the upgrade is measurable rather than assumed.

> **The bigger latency win is not code.** A VPS in the venue's own cloud region
> takes order round-trip from ~200ms to single digits, and costs no engineering
> time at all. Note the physics this exposes: you cannot be co-located with both
> Tokyo and Virginia, so cross-venue arb between distant venues has an
> irreducible floor — which is exactly why pre-positioned inventory (the
> `inventory:` config block) matters more than raw speed.

## Quickstart

```bash
pip install -r requirements.txt

# Full pipeline on a deterministic synthetic market — no network needed:
python -m coinwatch demo --stress --ticks 30 --interval 1

# Live market data, detection only (no orders of any kind):
python -m coinwatch scan

# Same, but on replicated websocket books at 2 scans/second:
python -m coinwatch --feed websocket --interval 0.5 scan

# Simulated fills against live books (run this for at least a week):
python -m coinwatch paper

# Scoreboard + HTML dashboard from the DB:
python -m coinwatch status
python -m coinwatch report
```

`demo --stress` injects venue outages, stale books, crossed quotes, a
stablecoin depeg, and funding spikes — the failure modes that break naive
scanners. The same seed always produces the same market, so a strategy change
that moves P&L is a real change.

## Going live (real money)

Live mode is deliberately annoying to arm. **All four** must hold:

1. `mode: live` in the config file
2. `COINWATCH_MODE=live` in the environment
3. `--confirm TRADE-REAL-MONEY` on the command line, exactly
4. at least one venue's API keys in the environment, and no kill-switch file

```bash
export COINWATCH_BINANCE_KEY=...      COINWATCH_BINANCE_SECRET=...
export COINWATCH_OKX_KEY=...          COINWATCH_OKX_SECRET=...   COINWATCH_OKX_PASSWORD=...
export COINWATCH_MODE=live

python -m coinwatch -c config/local.yaml live --confirm TRADE-REAL-MONEY
```

Secrets are **only** read from the environment (`COINWATCH_<VENUE>_KEY` /
`_SECRET` / `_PASSWORD`) — a YAML config can never contain a key, so configs
are safe to commit.

### Before the first live run — the checklist

- [ ] Run `paper` for at least a week; compare its fills against `status`.
- [ ] Set `taker_fee_bps` per venue to **your** fee tier, not the rack rate.
      Wrong fees are the #1 source of phantom edge.
- [ ] Pre-position inventory (quote on buy venues, base on sell venues) and
      declare it under each venue's `inventory:` in the config — cross-venue
      arb won't auto-execute without it.
- [ ] Use API keys with **trade-only** permission. No withdrawal permission,
      ever. The executor never withdraws; a key that can't withdraw caps the
      blast radius of any bug or leak.
- [ ] Start with the default limits (max $1,000/trade, $250/day loss) and
      earn your way up.
- [ ] Know the kill switch: `touch .coinwatch_kill` (or
      `python -m coinwatch kill "reason"`) stops all new orders instantly,
      from any shell, without touching the process.

### What live mode does and refuses to do

- Orders are **IOC limit**, never market — a missed fill is a good outcome
  when the edge is gone. The only market orders are **unwinds**, where being
  flat beats any price.
- Multi-leg trades send the hardest leg first; any leg filling <90% aborts
  and unwinds everything already filled, immediately, accepting the spread
  as the cost of a mistake.
- Carry positions are persisted and re-adopted on restart; funding accrues at
  the *current* rate each scan, and positions close on carry decay, funding
  flip, position stop, or max age.
- The risk engine halts the whole process (and writes the kill-switch file) on
  the daily loss limit or a consecutive-loss streak — a losing streak means
  the model is wrong about something, and the correct trade is to stop.
- DEX legs, issuer redemptions, and directional memecoin momentum are **never
  auto-executed** (momentum requires `--allow-directional`, and even then
  respects the meme class cap, default $250).

## Configuration

`config/default.yaml` documents every knob inline. Your overrides go in a
second file merged on top:

```bash
python -m coinwatch -c config/local.yaml paper
```

The knobs that matter most, in order: per-venue `taker_fee_bps`, the
`risk:` block (all hard limits), per-venue `inventory:`, and
`signals.<name>.min_*` gates.

## Previewing the websocket upgrade

```bash
python tools/ws_preview.py              # both parts
python tools/ws_preview.py --part a     # observability analysis only
```

**Part A** is a deterministic sampling analysis. Given a stated lifetime
distribution for dislocations (lognormal, median ~2.2s — a parameter at the top
of the file), it counts how many events each scan cadence can observe at all,
and how many survive the persistence gate:

| cadence | seen | tradable (≥2 ticks inside the event) |
|---|---|---|
| REST @ 15s | 25% | **3%** |
| REST @ 10s | 33% | 5% |
| WS @ 1s | 89% | 59% |
| WS @ 0.5s | 95% | **84%** |
| WS @ 0.25s | 99% | 94% |

The sampling arithmetic is exact; only the lifetime distribution is assumed.
The per-lifetime breakdown also shows `persistence_ticks: 2` is nearly
disqualifying at 15s and almost free at 0.5s — retune the gate with the feed.

**Part B** runs the real Engine, feed, signals, risk and store against a
synthetic push driver shaped like a ccxt.pro exchange. Only the socket is fake,
so it exercises the actual replication, verification and health paths.

## Operations

- `python -m coinwatch status` — P&L, per-signal scoreboard, open positions,
  top rejection reasons, recent opportunities.
- `python -m coinwatch report` — self-contained HTML dashboard
  (`docs/dashboard.html` by default), readable from a separate process while
  the engine runs.
- Everything lands in SQLite (`coinwatch.db`): every opportunity (approved
  *and* rejected, with reasons), every order, every fill, every position, and
  the risk state — which survives restarts, so a crash can't refresh a spent
  daily loss budget.

## Testing

```bash
pip install -r requirements-dev.txt
cd tests && python -m pytest -q
```

54 tests cover the book-walking arithmetic, each signal against hand-built
books with known answers, every risk gate, the four-condition live gate, the
abort/unwind path, position lifecycle, full-pipeline determinism, and the
websocket feed's replication, staleness, crossed-book, sequence-regression,
reconnect and shutdown paths (driven by a fake exchange, so no network).

## Honest limitations

- Even on websockets this is not an HFT system, and should not try to be.
  It reaches single-digit-millisecond book latency on a co-located host, which
  opens up long-tail alts where nobody is co-located — but it will not beat a
  colocated, kernel-bypass desk to a BTC/USDT spread, and the 491 cross-venue
  candidates averaging −53bps in testing are an accurate reading of that
  market, not a bug. The durable edges here are the latency-immune ones:
  funding carry, stablecoin reversion, and CEX↔DEX, where the clock is the
  block rather than the wire.
- The persistence gate is resolution-dependent, not obsolete: on REST it means
  "survived N ticks at 15s"; on websockets, lower `persistence_ticks` and lean
  on `ws_max_book_age_ms` instead. It still catches stale caches, corrupt
  books, and quotes whose resting order is already gone.
- The DEX side is read-only by design; on-chain execution (private relays,
  slippage-bounded router calls) is a deliberate manual step.
- Funding accrual between scans is linear-in-time at the current rate — a
  close approximation, not an exchange statement. Reconcile against venue
  statements before trusting P&L to the cent.
- Negative-funding carry (short spot / long perp) is reported but warned:
  spot borrow costs aren't modelled.

**This is trading software. It can lose money, and past the gates above it
will do so with real orders. Nothing here is financial advice; run it at
sizes you can afford to be wrong about.**
