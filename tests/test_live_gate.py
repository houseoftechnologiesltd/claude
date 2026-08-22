"""The four-condition gate in front of real money."""
import pytest

from coinwatch.config import (
    LIVE_CONFIRM_TOKEN, LiveGateError, check_live_gate,
)
from coinwatch.types import Mode


def test_gate_refuses_by_default(cfg):
    with pytest.raises(LiveGateError) as err:
        check_live_gate(cfg, "")
    msg = str(err.value)
    assert "mode is not 'live'" in msg
    assert "COINWATCH_MODE" in msg
    assert "--confirm" in msg


def test_gate_refuses_wrong_token(cfg, monkeypatch):
    cfg.mode = Mode.LIVE
    monkeypatch.setenv("COINWATCH_MODE", "live")
    monkeypatch.setenv("COINWATCH_BINANCE_KEY", "k")
    monkeypatch.setenv("COINWATCH_BINANCE_SECRET", "s")
    with pytest.raises(LiveGateError):
        check_live_gate(cfg, "trade-real-money")    # wrong case = wrong token


def test_gate_refuses_when_killswitch_present(cfg, monkeypatch, tmp_path):
    cfg.mode = Mode.LIVE
    monkeypatch.setenv("COINWATCH_MODE", "live")
    monkeypatch.setenv("COINWATCH_BINANCE_KEY", "k")
    monkeypatch.setenv("COINWATCH_BINANCE_SECRET", "s")
    (tmp_path / ".kill").write_text("stop")
    with pytest.raises(LiveGateError) as err:
        check_live_gate(cfg, LIVE_CONFIRM_TOKEN)
    assert "kill switch" in str(err.value)


def test_gate_opens_when_all_conditions_met(cfg, monkeypatch):
    cfg.mode = Mode.LIVE
    monkeypatch.setenv("COINWATCH_MODE", "live")
    monkeypatch.setenv("COINWATCH_BINANCE_KEY", "k")
    monkeypatch.setenv("COINWATCH_BINANCE_SECRET", "s")
    check_live_gate(cfg, LIVE_CONFIRM_TOKEN)        # must not raise
