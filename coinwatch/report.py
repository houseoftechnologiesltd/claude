"""Terminal + HTML reporting.

The terminal table is the operator's minute-to-minute view; the HTML dashboard
is the standing record (what fired, what was rejected and why, per-signal
P&L). Both read only from the Store, so they can run against a live DB from a
separate process without touching the engine.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Optional

from .store import Store


def _fmt_ts(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).strftime(
        "%m-%d %H:%M:%S"
    )


def print_status(store: Store, limit: int = 15) -> None:
    pnl = store.pnl_summary()
    print("\n=== CoinWatch status ===")
    print(
        f"executions: {pnl['executions']}  |  realized P&L: "
        f"${pnl['realized_pnl_usd']:,.2f}  |  fees paid: ${pnl['fees_usd']:,.2f}"
    )

    print("\n--- per-signal scoreboard ---")
    rows = store.signal_performance()
    if rows:
        print(f"{'signal':<16}{'seen':>7}{'approved':>10}{'avg net bps':>13}"
              f"{'expected $':>12}{'realized $':>12}")
        for r in rows:
            print(
                f"{r['signal']:<16}{r['seen']:>7}{r['approved'] or 0:>10}"
                f"{(r['avg_net_bps'] or 0):>13.1f}{(r['expected_usd'] or 0):>12.2f}"
                f"{(r['realized_usd'] or 0):>12.2f}"
            )
    else:
        print("(no opportunities recorded yet)")

    feeds = store.feed_health_summary()
    if feeds:
        print("\n--- feed health (websocket) ---")
        print(f"{'venue':<14}{'state':>10}{'lag p50':>10}{'lag p95':>10}"
              f"{'upd/s':>9}{'symbols':>10}{'reconn':>8}")
        for f in feeds:
            print(
                f"{f['venue']:<14}{f['state']:>10}{f['lag_p50_ms']:>9.0f}ms"
                f"{f['lag_p95_ms']:>9.0f}ms{f['updates_per_s']:>9.1f}"
                f"{f['symbols_live']:>6}/{f['symbols_expected']:<3}"
                f"{f['reconnects']:>8}"
            )

    print("\n--- open/recent positions ---")
    pos = store.positions_summary(8)
    if pos:
        for p in pos:
            state = "OPEN" if not p["closed"] else f"closed: {p['close_reason']}"
            print(
                f"  {p['symbol']:<18} {p['signal']:<14} ${p['notional_usd']:>8,.0f}  "
                f"accrued ${p['accrued_usd']:>7.2f}  mark ${p['mark_pnl_usd']:>7.2f}  "
                f"realized ${p['realized_pnl_usd']:>7.2f}  [{state}]"
            )
    else:
        print("(none)")

    print("\n--- top rejection reasons (recent) ---")
    for r in store.rejection_reasons(8):
        print(f"  {r['count']:>5}x  {r['reason']}")

    print(f"\n--- last {limit} opportunities ---")
    for o in store.recent_opportunities(limit):
        mark = "APPROVED" if o["decision"] == "approved" else "rejected"
        print(
            f"  {_fmt_ts(o['ts_ms'])}  {o['signal']:<14} {o['symbol']:<22} "
            f"net {o['net_edge_bps']:>7.1f}bps  ${o['expected_pnl_usd']:>8.2f}  "
            f"conf {o['confidence']:.2f}  [{mark}]"
        )
    print()


def render_dashboard(store: Store, path: str) -> str:
    """Static HTML dashboard written to ``path``. No external assets."""
    pnl = store.pnl_summary()
    signals = store.signal_performance()
    opportunities = store.recent_opportunities(80)
    rejections = store.rejection_reasons(12)
    positions = store.positions_summary(30)
    scans = store.scan_stats(120)
    feeds = store.feed_health_summary()

    def esc(text) -> str:
        return (
            str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        )

    sig_rows = "".join(
        f"<tr><td>{esc(r['signal'])}</td><td class='num'>{r['seen']}</td>"
        f"<td class='num'>{r['approved'] or 0}</td>"
        f"<td class='num'>{(r['avg_net_bps'] or 0):.1f}</td>"
        f"<td class='num'>{(r['expected_usd'] or 0):,.2f}</td>"
        f"<td class='num {'pos' if (r['realized_usd'] or 0) >= 0 else 'neg'}'>"
        f"{(r['realized_usd'] or 0):,.2f}</td></tr>"
        for r in signals
    )
    opp_rows = "".join(
        f"<tr class='{esc(o['decision'])}'><td>{_fmt_ts(o['ts_ms'])}</td>"
        f"<td>{esc(o['signal'])}</td><td>{esc(o['kind'])}</td>"
        f"<td>{esc(o['symbol'])}</td><td>{esc(o['asset_class'])}</td>"
        f"<td class='num'>{o['net_edge_bps']:.1f}</td>"
        f"<td class='num'>{o['notional_usd']:,.0f}</td>"
        f"<td class='num'>{o['expected_pnl_usd']:,.2f}</td>"
        f"<td class='num'>{o['confidence']:.2f}</td>"
        f"<td>{esc(o['decision'])}</td>"
        f"<td class='small'>{esc(o['rationale'] or '')}</td></tr>"
        for o in opportunities
    )
    rej_rows = "".join(
        f"<tr><td class='num'>{r['count']}</td><td>{esc(r['reason'])}</td></tr>"
        for r in rejections
    )
    pos_rows = "".join(
        f"<tr><td>{_fmt_ts(p['opened_ms'])}</td><td>{esc(p['symbol'])}</td>"
        f"<td>{esc(p['signal'])}</td><td class='num'>{p['notional_usd']:,.0f}</td>"
        f"<td class='num'>{p['accrued_usd']:,.2f}</td>"
        f"<td class='num'>{p['mark_pnl_usd']:,.2f}</td>"
        f"<td class='num {'pos' if p['realized_pnl_usd'] >= 0 else 'neg'}'>"
        f"{p['realized_pnl_usd']:,.2f}</td>"
        f"<td>{'open' if not p['closed'] else esc(p['close_reason'] or 'closed')}</td></tr>"
        for p in positions
    )
    feed_rows = "".join(
        f"<tr><td>{esc(f['venue'])}</td><td>{esc(f['state'])}</td>"
        f"<td class='num'>{f['lag_p50_ms']:.0f}</td>"
        f"<td class='num'>{f['lag_p95_ms']:.0f}</td>"
        f"<td class='num'>{f['updates_per_s']:.1f}</td>"
        f"<td class='num'>{f['symbols_live']}/{f['symbols_expected']}</td>"
        f"<td class='num'>{f['reconnects']}</td>"
        f"<td class='num'>{f['nonce_regressions']}</td></tr>"
        for f in feeds
    )
    feed_section = f"""<h2>Feed health</h2>
<div class="wrap"><table>
<tr><th>venue</th><th>state</th><th class="num">lag p50 ms</th>
<th class="num">lag p95 ms</th><th class="num">upd/s</th><th class="num">symbols</th>
<th class="num">reconnects</th><th class="num">seq regressions</th></tr>
{feed_rows}</table></div>""" if feeds else ""

    scan_ok = sum(1 for s in scans if not json.loads(s["errors_json"] or "{}"))
    avg_ms = sum(s["duration_ms"] for s in scans) / len(scans) if scans else 0

    html = f"""<title>CoinWatch</title>
<style>
:root {{
  --bg: #f7f8fa; --panel: #ffffff; --ink: #17202a; --muted: #6b7686;
  --line: #e3e7ee; --accent: #0a5bd3; --pos: #0b7a3e; --neg: #b3261e;
  --rejected: #9aa4b2;
}}
:root:not([data-theme="light"]) {{}}
@media (prefers-color-scheme: dark) {{
  :root:not([data-theme="light"]) {{
    --bg: #10151c; --panel: #171e28; --ink: #e8edf4; --muted: #8b97a7;
    --line: #263140; --accent: #5c9bff; --pos: #4cc38a; --neg: #ff7a70;
    --rejected: #5c6675;
  }}
}}
:root[data-theme="dark"] {{
  --bg: #10151c; --panel: #171e28; --ink: #e8edf4; --muted: #8b97a7;
  --line: #263140; --accent: #5c9bff; --pos: #4cc38a; --neg: #ff7a70;
  --rejected: #5c6675;
}}
body {{ background: var(--bg); color: var(--ink);
  font: 14px/1.5 ui-sans-serif, system-ui, sans-serif; margin: 0; padding: 24px; }}
h1 {{ font-size: 20px; margin: 0 0 4px; }}
h2 {{ font-size: 15px; margin: 28px 0 8px; }}
.sub {{ color: var(--muted); margin-bottom: 20px; }}
.cards {{ display: flex; gap: 12px; flex-wrap: wrap; }}
.card {{ background: var(--panel); border: 1px solid var(--line);
  border-radius: 10px; padding: 14px 18px; min-width: 150px; }}
.card .v {{ font-size: 22px; font-weight: 650; }}
.card .k {{ color: var(--muted); font-size: 12px; }}
.wrap {{ overflow-x: auto; background: var(--panel); border: 1px solid var(--line);
  border-radius: 10px; }}
table {{ border-collapse: collapse; width: 100%; }}
th, td {{ text-align: left; padding: 7px 12px; border-bottom: 1px solid var(--line);
  white-space: nowrap; }}
th {{ color: var(--muted); font-weight: 600; font-size: 12px; }}
td.num, th.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
td.small {{ font-size: 12px; color: var(--muted); max-width: 480px;
  overflow: hidden; text-overflow: ellipsis; }}
tr.rejected td {{ color: var(--rejected); }}
tr.approved td {{ font-weight: 600; }}
.pos {{ color: var(--pos); }} .neg {{ color: var(--neg); }}
</style>
<h1>CoinWatch</h1>
<div class="sub">crypto arbitrage scanner &mdash; generated
{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC</div>
<div class="cards">
  <div class="card"><div class="v {'pos' if pnl['realized_pnl_usd'] >= 0 else 'neg'}">
    ${pnl['realized_pnl_usd']:,.2f}</div><div class="k">realized P&amp;L</div></div>
  <div class="card"><div class="v">{pnl['executions']}</div>
    <div class="k">executions</div></div>
  <div class="card"><div class="v">${pnl['fees_usd']:,.2f}</div>
    <div class="k">fees paid</div></div>
  <div class="card"><div class="v">{len(scans)}</div>
    <div class="k">scans ({scan_ok} clean, avg {avg_ms:.0f}ms)</div></div>
</div>
{feed_section}
<h2>Per-signal scoreboard</h2>
<div class="wrap"><table>
<tr><th>signal</th><th class="num">seen</th><th class="num">approved</th>
<th class="num">avg net bps</th><th class="num">expected $</th>
<th class="num">realized $</th></tr>{sig_rows}</table></div>
<h2>Positions</h2>
<div class="wrap"><table>
<tr><th>opened</th><th>symbol</th><th>signal</th><th class="num">notional</th>
<th class="num">accrued</th><th class="num">mark</th><th class="num">realized</th>
<th>state</th></tr>{pos_rows}</table></div>
<h2>Recent opportunities</h2>
<div class="wrap"><table>
<tr><th>time</th><th>signal</th><th>kind</th><th>symbol</th><th>class</th>
<th class="num">net bps</th><th class="num">notional</th><th class="num">exp $</th>
<th class="num">conf</th><th>decision</th><th>rationale</th></tr>{opp_rows}</table></div>
<h2>Why trades were rejected</h2>
<div class="wrap"><table>
<tr><th class="num">count</th><th>reason (numbers normalised to N)</th></tr>
{rej_rows}</table></div>
"""
    from pathlib import Path
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html)
    return str(out)
