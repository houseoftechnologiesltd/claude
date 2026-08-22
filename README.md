# CoinWatch

An arbitrage scanner and executor for crypto — altcoins, stablecoins,
memecoins, perpetual funding — built around one principle: **the scanner must
be more pessimistic than the market.** Every edge is priced at depth, after
fees, slippage, transfers, gas, and transit risk, and everything that survives
still has to pass a risk engine that assumes the signal is wrong.

```
feeds  ─►  snapshot  ─►  signals  ─►  rank  ─►  risk  ─►  execute  ─►  persist
(ccxt,      (books,      (price      (best     (hard      (paper /     (SQLite:
 dexscreener, funding,    edges,      first)    limits,     live IOC     every opp,
 synthetic)   pools)      flagged)              sizing)     legs)        order, fill,
                                                                         rejection)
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

## Quickstart

```bash
pip install -r requirements.txt

# Full pipeline on a deterministic synthetic market — no network needed:
python -m coinwatch demo --stress --ticks 30 --interval 1

# Live market data, detection only (no orders of any kind):
python -m coinwatch scan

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

42 tests cover the book-walking arithmetic, each signal against hand-built
books with known answers, every risk gate, the four-condition live gate, the
abort/unwind path, position lifecycle, and full-pipeline determinism.

## Honest limitations

- REST polling, not websockets: scan latency is seconds. This wins on carry,
  stablecoin reversion, and persistence-confirmed dislocations — not on
  latency races against colocated HFT. The persistence gate exists precisely
  because sub-second edges seen over REST are already gone.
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
