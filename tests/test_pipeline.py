"""Whole-engine integration on the deterministic synthetic market."""
from decimal import Decimal

import pytest

from coinwatch.engine import Engine, build_feeds
from coinwatch.types import Mode


def run_engine(cfg, ticks=10, seed=42, stress=True, mode=Mode.PAPER):
    engine = Engine(
        cfg, mode=mode,
        feed=build_feeds(cfg, synthetic=True, seed=seed, stress=stress),
    )
    results = [engine.scan_once() for _ in range(ticks)]
    return engine, results


def test_deterministic_given_seed(cfg, tmp_path):
    counts = []
    for run in range(2):
        cfg.db_path = str(tmp_path / f"det{run}.db")
        engine, results = run_engine(cfg, ticks=5, seed=99)
        counts.append([len(r.opportunities) for r in results])
        engine.close()
    assert counts[0] == counts[1]


def test_scan_mode_never_executes(cfg):
    engine, results = run_engine(cfg, ticks=6, mode=Mode.SCAN)
    assert all(not r.executions for r in results)
    assert engine.store.pnl_summary()["executions"] == 0
    engine.close()


def test_paper_mode_trades_and_persists(cfg):
    engine, results = run_engine(cfg, ticks=25, seed=42)
    executed = sum(len(r.executions) for r in results)
    assert executed > 0
    summary = engine.store.pnl_summary()
    assert summary["executions"] == executed
    # Every execution has orders on record.
    for e in engine.store.recent_executions(50):
        assert engine.store.orders_for(e["opportunity_id"])
    engine.close()


def test_positions_resume_after_restart(cfg):
    engine, _ = run_engine(cfg, ticks=25, seed=42)
    open_before = set(engine.positions.open)
    engine.close()
    engine2 = Engine(
        cfg, mode=Mode.PAPER,
        feed=build_feeds(cfg, synthetic=True, seed=42),
    )
    assert set(engine2.positions.open) == open_before
    engine2.close()


def test_no_duplicate_positions_per_signal_symbol(cfg):
    engine, _ = run_engine(cfg, ticks=30, seed=42)
    keys = [(p.signal, p.symbol) for p in engine.positions.open.values()]
    assert len(keys) == len(set(keys))
    engine.close()


def test_risk_state_survives_restart(cfg):
    engine, _ = run_engine(cfg, ticks=25, seed=42)
    pnl_before = engine.risk.state.realized_pnl_usd
    trades_before = engine.risk.state.trades_today
    engine.close()
    engine2 = Engine(
        cfg, mode=Mode.PAPER,
        feed=build_feeds(cfg, synthetic=True, seed=1),
    )
    assert abs(engine2.risk.state.realized_pnl_usd - pnl_before) < Decimal("0.01")
    assert engine2.risk.state.trades_today == trades_before
    engine2.close()


def test_stress_market_never_crashes_the_loop(cfg):
    engine, results = run_engine(cfg, ticks=15, seed=13, stress=True)
    assert len(results) == 15         # every tick completed
    engine.close()
