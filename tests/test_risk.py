"""Risk engine: every gate must actually gate."""
from decimal import Decimal

import pytest

from coinwatch.risk import RiskEngine
from coinwatch.types import (
    AssetClass, CostBreakdown, Instrument, Leg, Mode, Opportunity, Side,
    VenueKind, new_id,
)


def make_opp(**overrides):
    inst_buy = Instrument(venue="binance", symbol="ETH/USDT", base="ETH",
                          quote="USDT", asset_class=AssetClass.MAJOR)
    inst_sell = Instrument(venue="okx", symbol="ETH/USDT", base="ETH",
                           quote="USDT", asset_class=AssetClass.MAJOR)
    legs = [
        Leg(instrument=inst_buy, side=Side.BUY, quote_notional=Decimal("1000"),
            limit_price=Decimal("4201"), expected_price=Decimal("4200"),
            expected_base=Decimal("0.238")),
        Leg(instrument=inst_sell, side=Side.SELL, quote_notional=Decimal("1000"),
            limit_price=Decimal("4219"), expected_price=Decimal("4220"),
            expected_base=Decimal("0.238")),
    ]
    defaults = dict(
        id=new_id("opp"), signal="cross_venue", kind="spot_spread",
        symbol="ETH/USDT", asset_class=AssetClass.MAJOR, legs=legs,
        gross_edge_bps=Decimal("48"), net_edge_bps=Decimal("25"),
        notional_usd=Decimal("1000"), expected_pnl_usd=Decimal("25"),
        costs=CostBreakdown(taker_fees_usd=Decimal("2")),
        confidence=Decimal("0.8"), inventory_ready=True,
        meta={"streak": 3},
    )
    defaults.update(overrides)
    return Opportunity(**defaults)


def test_good_opportunity_approved(cfg):
    decision = RiskEngine(cfg).check(make_opp(), Mode.PAPER)
    assert decision.approved
    assert decision.scaled_notional_usd > 0


def test_edge_floor(cfg):
    decision = RiskEngine(cfg).check(
        make_opp(net_edge_bps=Decimal("5")), Mode.PAPER
    )
    assert not decision.approved
    assert any("net edge" in r for r in decision.reasons)


def test_min_pnl_floor(cfg):
    decision = RiskEngine(cfg).check(
        make_opp(expected_pnl_usd=Decimal("1")), Mode.PAPER
    )
    assert not decision.approved


def test_confidence_floor(cfg):
    decision = RiskEngine(cfg).check(
        make_opp(confidence=Decimal("0.3")), Mode.PAPER
    )
    assert not decision.approved


def test_persistence_gate(cfg):
    decision = RiskEngine(cfg).check(make_opp(meta={"streak": 1}), Mode.PAPER)
    assert not decision.approved
    assert any("phantom-arb" in r for r in decision.reasons)


def test_inventory_gate(cfg):
    decision = RiskEngine(cfg).check(
        make_opp(inventory_ready=False), Mode.PAPER
    )
    assert not decision.approved


def test_kill_switch_blocks_everything(cfg, tmp_path):
    engine = RiskEngine(cfg)
    engine.kill.engage("test stop")
    decision = engine.check(make_opp(), Mode.PAPER)
    assert not decision.approved
    assert any("kill switch" in r for r in decision.reasons)


def test_daily_loss_halts_and_engages_kill(cfg):
    engine = RiskEngine(cfg)
    engine.state.realized_pnl_usd = -cfg.risk.max_daily_loss_usd
    decision = engine.check(make_opp(), Mode.PAPER)
    assert not decision.approved
    assert engine.state.halted
    assert engine.kill.engaged        # halt writes the file too


def test_consecutive_losses_halt(cfg):
    engine = RiskEngine(cfg)
    engine.state.consecutive_losses = cfg.risk.max_consecutive_losses
    decision = engine.check(make_opp(), Mode.PAPER)
    assert not decision.approved
    assert engine.state.halted


def test_meme_class_cap_binds(cfg):
    opp = make_opp(
        asset_class=AssetClass.MEME, notional_usd=Decimal("1000"),
        expected_pnl_usd=Decimal("30"), net_edge_bps=Decimal("300"),
    )
    decision = RiskEngine(cfg).check(opp, Mode.PAPER)
    assert decision.approved
    assert decision.scaled_notional_usd <= cfg.risk.cap_for(AssetClass.MEME)


def test_size_down_kills_fixed_cost_trades(cfg):
    # $6 expected on $1000 with a $5 fixed withdrawal: at meme cap $250 the
    # variable edge scales to ~$1.50 minus $5 fixed = negative -> reject.
    opp = make_opp(
        asset_class=AssetClass.MEME,
        expected_pnl_usd=Decimal("6"),
        costs=CostBreakdown(withdrawal_usd=Decimal("5"),
                            taker_fees_usd=Decimal("2")),
        net_edge_bps=Decimal("60"),
    )
    decision = RiskEngine(cfg).check(opp, Mode.PAPER)
    assert not decision.approved
    assert any("fixed costs" in r or "collapses" in r for r in decision.reasons)


def test_live_requires_credentials(cfg, monkeypatch):
    monkeypatch.delenv("COINWATCH_BINANCE_KEY", raising=False)
    decision = RiskEngine(cfg).check(make_opp(), Mode.LIVE)
    assert not decision.approved
    assert any("credentials" in r for r in decision.reasons)


def test_daily_counters_roll_on_new_day(cfg):
    engine = RiskEngine(cfg)
    engine.state.day = "2020-01-01"
    engine.state.realized_pnl_usd = Decimal("-999")
    engine.state.trades_today = 99
    decision = engine.check(make_opp(), Mode.PAPER)
    assert decision.approved      # new day, fresh budget
    assert engine.state.trades_today == 0
