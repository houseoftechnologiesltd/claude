"""SQLite persistence.

Everything is recorded: opportunities that fired, opportunities that were
rejected and why, every order, every fill, and the running risk state. Two
reasons this matters more than it looks:

* **Rejections are the dataset.** After a week you can ask "how much money did
  the confidence floor cost me?" and answer it from the table instead of
  guessing.
* **Crash recovery.** Risk state (daily P&L, consecutive losses, open
  notional) lives here, so a restart does not hand the bot a fresh daily loss
  budget it has already spent.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator, Optional

from .risk.engine import RiskState
from .types import (
    ExecutionResult, Mode, Opportunity, Order, RiskDecision, ZERO, now_ms,
)

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS opportunities (
    id TEXT PRIMARY KEY,
    ts_ms INTEGER NOT NULL,
    signal TEXT NOT NULL,
    kind TEXT NOT NULL,
    symbol TEXT NOT NULL,
    asset_class TEXT NOT NULL,
    venues TEXT NOT NULL,
    gross_edge_bps REAL NOT NULL,
    net_edge_bps REAL NOT NULL,
    notional_usd REAL NOT NULL,
    expected_pnl_usd REAL NOT NULL,
    confidence REAL NOT NULL,
    horizon TEXT NOT NULL,
    inventory_ready INTEGER NOT NULL,
    costs_json TEXT NOT NULL,
    rationale TEXT,
    warnings_json TEXT,
    meta_json TEXT,
    decision TEXT NOT NULL,          -- approved | rejected
    decision_reasons TEXT,
    sized_notional_usd REAL
);
CREATE INDEX IF NOT EXISTS idx_opp_ts ON opportunities(ts_ms);
CREATE INDEX IF NOT EXISTS idx_opp_signal ON opportunities(signal, decision);

CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    opportunity_id TEXT NOT NULL,
    ts_ms INTEGER NOT NULL,
    mode TEXT NOT NULL,
    venue TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    quote_notional REAL NOT NULL,
    limit_price REAL NOT NULL,
    expected_price REAL NOT NULL DEFAULT 0,
    slippage_bps REAL NOT NULL DEFAULT 0,
    state TEXT NOT NULL,
    venue_order_id TEXT,
    filled_base REAL NOT NULL,
    filled_quote REAL NOT NULL,
    fee_usd REAL NOT NULL,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_orders_opp ON orders(opportunity_id);

CREATE TABLE IF NOT EXISTS executions (
    id TEXT PRIMARY KEY,
    opportunity_id TEXT NOT NULL,
    ts_ms INTEGER NOT NULL,
    mode TEXT NOT NULL,
    success INTEGER NOT NULL,
    unwound INTEGER NOT NULL,
    realized_pnl_usd REAL NOT NULL,
    fees_usd REAL NOT NULL,
    message TEXT
);
CREATE INDEX IF NOT EXISTS idx_exec_ts ON executions(ts_ms);
CREATE INDEX IF NOT EXISTS idx_exec_opp ON executions(opportunity_id);

CREATE TABLE IF NOT EXISTS risk_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    day TEXT NOT NULL,
    realized_pnl_usd REAL NOT NULL,
    trades_today INTEGER NOT NULL,
    consecutive_losses INTEGER NOT NULL,
    open_notional_usd REAL NOT NULL,
    venue_notional_json TEXT NOT NULL,
    class_notional_json TEXT NOT NULL,
    halted INTEGER NOT NULL,
    halt_reason TEXT,
    updated_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS positions (
    id TEXT PRIMARY KEY,
    opportunity_id TEXT NOT NULL,
    signal TEXT NOT NULL,
    kind TEXT NOT NULL,
    symbol TEXT NOT NULL,
    asset_class TEXT NOT NULL,
    legs_json TEXT NOT NULL,
    notional_usd REAL NOT NULL,
    entry_cost_usd REAL NOT NULL,
    opened_ms INTEGER NOT NULL,
    accrued_usd REAL NOT NULL,
    mark_pnl_usd REAL NOT NULL,
    exit_rule_json TEXT NOT NULL,
    meta_json TEXT,
    closed INTEGER NOT NULL,
    close_reason TEXT,
    realized_pnl_usd REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pos_open ON positions(closed);

CREATE TABLE IF NOT EXISTS feed_health (
    ts_ms INTEGER NOT NULL,
    venue TEXT NOT NULL,
    state TEXT NOT NULL,
    updates INTEGER NOT NULL,
    updates_per_s REAL NOT NULL,
    lag_p50_ms REAL NOT NULL,
    lag_p95_ms REAL NOT NULL,
    reconnects INTEGER NOT NULL,
    nonce_regressions INTEGER NOT NULL,
    resyncs INTEGER NOT NULL,
    symbols_live INTEGER NOT NULL,
    symbols_expected INTEGER NOT NULL,
    last_error TEXT,
    PRIMARY KEY (ts_ms, venue)
);
CREATE INDEX IF NOT EXISTS idx_fh_ts ON feed_health(ts_ms);

CREATE TABLE IF NOT EXISTS scans (
    ts_ms INTEGER PRIMARY KEY,
    books INTEGER NOT NULL,
    pools INTEGER NOT NULL,
    funding INTEGER NOT NULL,
    opportunities INTEGER NOT NULL,
    approved INTEGER NOT NULL,
    errors_json TEXT,
    duration_ms INTEGER NOT NULL
);
"""


def _f(value: Any) -> float:
    if value is None:
        return 0.0
    return float(value)


class Store:
    def __init__(self, path: str = "coinwatch.db"):
        self.path = path
        self._lock = threading.Lock()
        Path(path).parent.mkdir(parents=True, exist_ok=True) if "/" in path else None
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    @contextmanager
    def _cursor(self) -> Iterator[sqlite3.Cursor]:
        with self._lock:
            cur = self._conn.cursor()
            try:
                yield cur
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            finally:
                cur.close()

    # -- writes -----------------------------------------------------------
    def record_opportunity(
        self, opp: Opportunity, decision: Optional[RiskDecision] = None
    ) -> None:
        approved = bool(decision and decision.approved)
        with self._cursor() as cur:
            cur.execute(
                """INSERT OR REPLACE INTO opportunities VALUES
                   (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    opp.id, opp.ts_ms, opp.signal, opp.kind, opp.symbol,
                    opp.asset_class.value, json.dumps(opp.venues),
                    _f(opp.gross_edge_bps), _f(opp.net_edge_bps),
                    _f(opp.notional_usd), _f(opp.expected_pnl_usd),
                    _f(opp.confidence), opp.horizon, int(opp.inventory_ready),
                    json.dumps(opp.costs.as_dict()), opp.rationale,
                    json.dumps(opp.warnings), json.dumps(opp.meta, default=str),
                    "approved" if approved else "rejected",
                    json.dumps(decision.reasons if decision else []),
                    _f(decision.scaled_notional_usd) if decision else 0.0,
                ),
            )

    def record_order(self, order: Order, mode: Mode) -> None:
        with self._cursor() as cur:
            cur.execute(
                """INSERT OR REPLACE INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    order.id, order.opportunity_id, order.ts_ms, mode.value,
                    order.instrument.venue, order.instrument.symbol,
                    order.side.value, _f(order.quote_notional),
                    _f(order.limit_price), _f(order.expected_price),
                    _f(order.slippage_bps), order.state.value,
                    order.venue_order_id, _f(order.filled_base),
                    _f(order.filled_quote), _f(order.fee_usd), order.error,
                ),
            )

    def record_execution(self, result: ExecutionResult) -> None:
        for order in result.orders:
            self.record_order(order, result.mode)
        with self._cursor() as cur:
            cur.execute(
                """INSERT OR REPLACE INTO executions VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    result.id, result.opportunity_id, result.ts_ms, result.mode.value,
                    int(result.success), int(result.unwound),
                    _f(result.realized_pnl_usd), _f(result.total_fees_usd),
                    result.message,
                ),
            )

    def record_scan(
        self,
        ts_ms: int,
        books: int,
        pools: int,
        funding: int,
        opportunities: int,
        approved: int,
        errors: dict[str, str],
        duration_ms: int,
    ) -> None:
        with self._cursor() as cur:
            cur.execute(
                "INSERT OR REPLACE INTO scans VALUES (?,?,?,?,?,?,?,?)",
                (
                    ts_ms, books, pools, funding, opportunities, approved,
                    json.dumps(errors), duration_ms,
                ),
            )

    def record_feed_health(self, ts_ms: int, reports: list[dict]) -> None:
        if not reports:
            return
        with self._cursor() as cur:
            cur.executemany(
                "INSERT OR REPLACE INTO feed_health VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        ts_ms, r["venue"], r["state"], r["updates"],
                        r["updates_per_s"], r["lag_p50_ms"], r["lag_p95_ms"],
                        r["reconnects"], r["nonce_regressions"], r["resyncs"],
                        r["symbols_live"], r["symbols_expected"],
                        r.get("last_error", ""),
                    )
                    for r in reports
                ],
            )

    def feed_health_summary(self) -> list[dict]:
        """Latest health row per venue, plus the worst lag seen."""
        with self._cursor() as cur:
            rows = cur.execute(
                """
                SELECT f.*, m.worst_p95
                FROM feed_health f
                JOIN (
                    SELECT venue, MAX(ts_ms) AS ts_ms, MAX(lag_p95_ms) AS worst_p95
                    FROM feed_health GROUP BY venue
                ) m ON m.venue = f.venue AND m.ts_ms = f.ts_ms
                ORDER BY f.venue
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def save_risk_state(self, state: RiskState) -> None:
        with self._cursor() as cur:
            cur.execute(
                """INSERT OR REPLACE INTO risk_state VALUES (1,?,?,?,?,?,?,?,?,?,?)""",
                (
                    state.day, _f(state.realized_pnl_usd), state.trades_today,
                    state.consecutive_losses, _f(state.open_notional_usd),
                    json.dumps({k: _f(v) for k, v in state.venue_notional_usd.items()}),
                    json.dumps({k: _f(v) for k, v in state.class_notional_usd.items()}),
                    int(state.halted), state.halt_reason, now_ms(),
                ),
            )

    def load_risk_state(self) -> Optional[RiskState]:
        with self._cursor() as cur:
            row = cur.execute("SELECT * FROM risk_state WHERE id = 1").fetchone()
        if row is None:
            return None
        state = RiskState(
            day=row["day"],
            realized_pnl_usd=Decimal(str(row["realized_pnl_usd"])),
            trades_today=row["trades_today"],
            consecutive_losses=row["consecutive_losses"],
            open_notional_usd=Decimal(str(row["open_notional_usd"])),
            venue_notional_usd={
                k: Decimal(str(v))
                for k, v in json.loads(row["venue_notional_json"]).items()
            },
            class_notional_usd={
                k: Decimal(str(v))
                for k, v in json.loads(row["class_notional_json"]).items()
            },
            halted=bool(row["halted"]),
            halt_reason=row["halt_reason"] or "",
        )
        # A restart on a new UTC day resets the daily counters, exactly as the
        # engine would have done in-process.
        state.roll_day_if_needed()
        return state

    def save_position(self, pos) -> None:
        from .types import Position  # local import to avoid cycle at load
        legs = [
            {
                "venue": l.instrument.venue,
                "symbol": l.instrument.symbol,
                "base": l.instrument.base,
                "quote": l.instrument.quote,
                "asset_class": l.instrument.asset_class.value,
                "kind": l.instrument.kind.value,
                "side": l.side.value,
                "base_qty": _f(l.base_qty),
                "entry_price": _f(l.entry_price),
                "entry_notional": _f(l.entry_notional),
            }
            for l in pos.legs
        ]
        with self._cursor() as cur:
            cur.execute(
                """INSERT OR REPLACE INTO positions VALUES
                   (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    pos.id, pos.opportunity_id, pos.signal, pos.kind,
                    pos.symbol, pos.asset_class.value, json.dumps(legs),
                    _f(pos.notional_usd), _f(pos.entry_cost_usd),
                    pos.opened_ms, _f(pos.accrued_usd), _f(pos.mark_pnl_usd),
                    json.dumps(pos.exit_rule), json.dumps(pos.meta, default=str),
                    int(pos.closed), pos.close_reason, _f(pos.realized_pnl_usd),
                ),
            )

    def load_open_positions(self) -> list:
        from .types import (
            AssetClass, Instrument, Position, PositionLeg, Side, VenueKind,
        )
        with self._cursor() as cur:
            rows = cur.execute(
                "SELECT * FROM positions WHERE closed = 0"
            ).fetchall()
        out = []
        for row in rows:
            legs = [
                PositionLeg(
                    instrument=Instrument(
                        venue=l["venue"], symbol=l["symbol"], base=l["base"],
                        quote=l["quote"],
                        asset_class=AssetClass(l["asset_class"]),
                        kind=VenueKind(l["kind"]),
                    ),
                    side=Side(l["side"]),
                    base_qty=Decimal(str(l["base_qty"])),
                    entry_price=Decimal(str(l["entry_price"])),
                    entry_notional=Decimal(str(l["entry_notional"])),
                )
                for l in json.loads(row["legs_json"])
            ]
            out.append(Position(
                id=row["id"], opportunity_id=row["opportunity_id"],
                signal=row["signal"], kind=row["kind"], symbol=row["symbol"],
                asset_class=AssetClass(row["asset_class"]), legs=legs,
                notional_usd=Decimal(str(row["notional_usd"])),
                entry_cost_usd=Decimal(str(row["entry_cost_usd"])),
                opened_ms=row["opened_ms"],
                accrued_usd=Decimal(str(row["accrued_usd"])),
                mark_pnl_usd=Decimal(str(row["mark_pnl_usd"])),
                exit_rule=json.loads(row["exit_rule_json"]),
                meta=json.loads(row["meta_json"] or "{}"),
            ))
        return out

    def positions_summary(self, limit: int = 50) -> list[dict]:
        with self._cursor() as cur:
            rows = cur.execute(
                "SELECT * FROM positions ORDER BY opened_ms DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    # -- reads ------------------------------------------------------------
    def recent_opportunities(self, limit: int = 100, approved_only: bool = False) -> list[dict]:
        query = "SELECT * FROM opportunities"
        if approved_only:
            query += " WHERE decision = 'approved'"
        query += " ORDER BY ts_ms DESC LIMIT ?"
        with self._cursor() as cur:
            rows = cur.execute(query, (limit,)).fetchall()
        return [dict(r) for r in rows]

    def recent_executions(self, limit: int = 100) -> list[dict]:
        with self._cursor() as cur:
            rows = cur.execute(
                "SELECT * FROM executions ORDER BY ts_ms DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def orders_for(self, opportunity_id: str) -> list[dict]:
        with self._cursor() as cur:
            rows = cur.execute(
                "SELECT * FROM orders WHERE opportunity_id = ? ORDER BY ts_ms",
                (opportunity_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def signal_performance(self) -> list[dict]:
        """Per-signal scoreboard: what fired, what passed risk, what it made."""
        with self._cursor() as cur:
            rows = cur.execute(
                """
                SELECT
                    o.signal,
                    COUNT(*)                                       AS seen,
                    SUM(o.decision = 'approved')                   AS approved,
                    AVG(o.net_edge_bps)                            AS avg_net_bps,
                    SUM(CASE WHEN o.decision = 'approved'
                             THEN o.expected_pnl_usd ELSE 0 END)   AS expected_usd,
                    COALESCE(SUM(e.realized_pnl_usd), 0)           AS realized_usd,
                    COALESCE(SUM(e.success), 0)                    AS filled
                FROM opportunities o
                LEFT JOIN executions e ON e.opportunity_id = o.id
                GROUP BY o.signal
                ORDER BY realized_usd DESC, expected_usd DESC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def rejection_reasons(self, limit: int = 20) -> list[dict]:
        """Why opportunities were turned down, most common first."""
        with self._cursor() as cur:
            rows = cur.execute(
                """SELECT decision_reasons FROM opportunities
                   WHERE decision = 'rejected' ORDER BY ts_ms DESC LIMIT 2000"""
            ).fetchall()
        counts: dict[str, int] = {}
        for row in rows:
            for reason in json.loads(row["decision_reasons"] or "[]"):
                # Normalise numbers out of the reason so they group.
                key = _normalise_reason(reason)
                counts[key] = counts.get(key, 0) + 1
        ordered = sorted(counts.items(), key=lambda kv: -kv[1])[:limit]
        return [{"reason": r, "count": c} for r, c in ordered]

    def pnl_summary(self) -> dict[str, float]:
        with self._cursor() as cur:
            row = cur.execute(
                """SELECT COUNT(*) AS n,
                          COALESCE(SUM(realized_pnl_usd), 0) AS pnl,
                          COALESCE(SUM(fees_usd), 0) AS fees,
                          COALESCE(SUM(success), 0) AS wins
                   FROM executions"""
            ).fetchone()
        return {
            "executions": row["n"],
            "realized_pnl_usd": row["pnl"],
            "fees_usd": row["fees"],
            "successful": row["wins"],
        }

    def scan_stats(self, limit: int = 200) -> list[dict]:
        with self._cursor() as cur:
            rows = cur.execute(
                "SELECT * FROM scans ORDER BY ts_ms DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def _normalise_reason(reason: str) -> str:
    """Strip digits so 'net edge 12.3bps below 15bps' groups with its siblings."""
    out: list[str] = []
    in_number = False
    for ch in reason:
        if ch.isdigit() or ch == ".":
            if not in_number:
                out.append("N")
                in_number = True
        else:
            out.append(ch)
            in_number = False
    return "".join(out)
