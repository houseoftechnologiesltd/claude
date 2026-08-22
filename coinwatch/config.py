"""Configuration loading and the live-trading safety gate.

Config comes from three places, in increasing priority:
  1. ``config/default.yaml`` shipped with the repo
  2. a user file passed with ``--config``
  3. environment variables (``COINWATCH_*``) and API keys from the environment

API secrets are *only* ever read from the environment. Nothing that looks like
a key is accepted from a YAML file, so a config can be committed safely.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

import yaml

from .types import AssetClass, Mode

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO_ROOT / "config" / "default.yaml"

#: Typing this exact string into --confirm is the last gate before real orders.
LIVE_CONFIRM_TOKEN = "TRADE-REAL-MONEY"


def _dec(value: Any, default: str = "0") -> Decimal:
    if value is None:
        return Decimal(default)
    return Decimal(str(value))


@dataclass
class VenueConfig:
    name: str
    kind: str = "cex"
    enabled: bool = True
    ccxt_id: str = ""
    taker_fee_bps: Decimal = Decimal("10")
    maker_fee_bps: Decimal = Decimal("2")
    withdrawal_fee_usd: dict[str, Decimal] = field(default_factory=dict)
    min_notional_usd: Decimal = Decimal("10")
    max_notional_usd: Decimal = Decimal("5000")
    rate_limit_ms: int = 250
    #: Assets we already hold here. Cross-venue arb is only *instant* when both
    #: legs can be filled from existing inventory.
    inventory: dict[str, Decimal] = field(default_factory=dict)

    @property
    def api_key_env(self) -> str:
        return f"COINWATCH_{self.name.upper()}_KEY"

    @property
    def api_secret_env(self) -> str:
        return f"COINWATCH_{self.name.upper()}_SECRET"

    @property
    def api_password_env(self) -> str:
        return f"COINWATCH_{self.name.upper()}_PASSWORD"

    def credentials(self) -> dict[str, str]:
        creds = {
            "apiKey": os.environ.get(self.api_key_env, ""),
            "secret": os.environ.get(self.api_secret_env, ""),
        }
        password = os.environ.get(self.api_password_env, "")
        if password:
            creds["password"] = password
        return creds

    def has_credentials(self) -> bool:
        c = self.credentials()
        return bool(c["apiKey"] and c["secret"])

    def withdrawal_fee(self, asset: str) -> Decimal:
        return self.withdrawal_fee_usd.get(asset, self.withdrawal_fee_usd.get("*", Decimal("0")))


@dataclass
class RiskConfig:
    """Hard limits. Every one of these is checked before an order is sent."""

    max_notional_per_trade_usd: Decimal = Decimal("1000")
    max_notional_per_venue_usd: Decimal = Decimal("5000")
    max_open_notional_usd: Decimal = Decimal("10000")
    max_daily_loss_usd: Decimal = Decimal("250")
    max_daily_trades: int = 50
    max_consecutive_losses: int = 3
    #: Per-asset-class notional caps. Memecoins get a fraction of a major.
    class_caps_usd: dict[str, Decimal] = field(default_factory=dict)
    min_net_edge_bps: Decimal = Decimal("15")
    min_expected_pnl_usd: Decimal = Decimal("5")
    min_confidence: Decimal = Decimal("0.55")
    max_quote_age_ms: int = 2_500
    max_slippage_bps: Decimal = Decimal("50")
    #: An edge must survive this many consecutive scans before it is tradable.
    persistence_ticks: int = 2
    #: Reject if a single venue supplies more than this share of open risk.
    max_venue_concentration: Decimal = Decimal("0.6")
    killswitch_file: str = ".coinwatch_kill"

    def cap_for(self, asset_class: AssetClass) -> Decimal:
        return self.class_caps_usd.get(
            asset_class.value, self.max_notional_per_trade_usd
        )


@dataclass
class SignalConfig:
    enabled: bool = True
    params: dict[str, Any] = field(default_factory=dict)

    def get(self, key: str, default: Any = None) -> Any:
        return self.params.get(key, default)

    def dec(self, key: str, default: str) -> Decimal:
        return _dec(self.params.get(key), default)


@dataclass
class Config:
    mode: Mode = Mode.SCAN
    #: 'rest' polls order books each tick; 'websocket' replicates them
    #: locally and makes each tick a memory read. See feeds/ws.py.
    feed: str = "rest"
    #: Float so a websocket setup can scan sub-second, which is the whole
    #: point of running one.
    scan_interval_s: float = 15.0
    ws_depth: int = 25
    ws_max_book_age_ms: int = 5000
    ws_warmup_timeout_s: float = 10.0
    probe_notional_usd: Decimal = Decimal("1000")
    universe: dict[str, list[str]] = field(default_factory=dict)
    pairs: dict[str, Any] = field(default_factory=dict)
    venues: dict[str, VenueConfig] = field(default_factory=dict)
    signals: dict[str, SignalConfig] = field(default_factory=dict)
    risk: RiskConfig = field(default_factory=RiskConfig)
    db_path: str = "coinwatch.db"
    report_path: str = "docs/dashboard.html"
    log_level: str = "INFO"
    gas_usd: dict[str, Decimal] = field(default_factory=dict)

    # ---- venue helpers -------------------------------------------------
    def enabled_venues(self, kind: Optional[str] = None) -> list[VenueConfig]:
        out = [v for v in self.venues.values() if v.enabled]
        if kind:
            out = [v for v in out if v.kind == kind]
        return sorted(out, key=lambda v: v.name)

    def venue(self, name: str) -> VenueConfig:
        if name not in self.venues:
            # Unknown venue: fall back to conservative defaults rather than
            # crashing a live scan.
            return VenueConfig(name=name, taker_fee_bps=Decimal("20"))
        return self.venues[name]

    def signal(self, name: str) -> SignalConfig:
        return self.signals.get(name, SignalConfig(enabled=False))

    def gas_for(self, chain: str) -> Decimal:
        return self.gas_usd.get(chain, self.gas_usd.get("*", Decimal("2")))

    def asset_class(self, base: str) -> AssetClass:
        base = base.upper()
        for cls_name, members in self.universe.items():
            if base in {m.split("/")[0].upper() for m in members}:
                try:
                    return AssetClass(cls_name)
                except ValueError:
                    continue
        return AssetClass.ALT


def _parse_venues(raw: dict[str, Any]) -> dict[str, VenueConfig]:
    venues: dict[str, VenueConfig] = {}
    for name, spec in (raw or {}).items():
        spec = spec or {}
        venues[name] = VenueConfig(
            name=name,
            kind=spec.get("kind", "cex"),
            enabled=bool(spec.get("enabled", True)),
            ccxt_id=spec.get("ccxt_id", name),
            taker_fee_bps=_dec(spec.get("taker_fee_bps"), "10"),
            maker_fee_bps=_dec(spec.get("maker_fee_bps"), "2"),
            withdrawal_fee_usd={
                k: _dec(v) for k, v in (spec.get("withdrawal_fee_usd") or {}).items()
            },
            min_notional_usd=_dec(spec.get("min_notional_usd"), "10"),
            max_notional_usd=_dec(spec.get("max_notional_usd"), "5000"),
            rate_limit_ms=int(spec.get("rate_limit_ms", 250)),
            inventory={
                k: _dec(v) for k, v in (spec.get("inventory") or {}).items()
            },
        )
    return venues


def _parse_risk(raw: dict[str, Any]) -> RiskConfig:
    raw = raw or {}
    return RiskConfig(
        max_notional_per_trade_usd=_dec(raw.get("max_notional_per_trade_usd"), "1000"),
        max_notional_per_venue_usd=_dec(raw.get("max_notional_per_venue_usd"), "5000"),
        max_open_notional_usd=_dec(raw.get("max_open_notional_usd"), "10000"),
        max_daily_loss_usd=_dec(raw.get("max_daily_loss_usd"), "250"),
        max_daily_trades=int(raw.get("max_daily_trades", 50)),
        max_consecutive_losses=int(raw.get("max_consecutive_losses", 3)),
        class_caps_usd={
            k: _dec(v) for k, v in (raw.get("class_caps_usd") or {}).items()
        },
        min_net_edge_bps=_dec(raw.get("min_net_edge_bps"), "15"),
        min_expected_pnl_usd=_dec(raw.get("min_expected_pnl_usd"), "5"),
        min_confidence=_dec(raw.get("min_confidence"), "0.55"),
        max_quote_age_ms=int(raw.get("max_quote_age_ms", 2500)),
        max_slippage_bps=_dec(raw.get("max_slippage_bps"), "50"),
        persistence_ticks=int(raw.get("persistence_ticks", 2)),
        max_venue_concentration=_dec(raw.get("max_venue_concentration"), "0.6"),
        killswitch_file=raw.get("killswitch_file", ".coinwatch_kill"),
    )


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(path: Optional[str] = None) -> Config:
    raw: dict[str, Any] = {}
    if DEFAULT_CONFIG.exists():
        raw = yaml.safe_load(DEFAULT_CONFIG.read_text()) or {}
    if path:
        user = yaml.safe_load(Path(path).read_text()) or {}
        raw = _deep_merge(raw, user)

    cfg = Config(
        mode=Mode(raw.get("mode", "scan")),
        feed=str(raw.get("feed", "rest")).lower(),
        scan_interval_s=float(raw.get("scan_interval_s", 15)),
        ws_depth=int(raw.get("ws_depth", 25)),
        ws_max_book_age_ms=int(raw.get("ws_max_book_age_ms", 5000)),
        ws_warmup_timeout_s=float(raw.get("ws_warmup_timeout_s", 10)),
        probe_notional_usd=_dec(raw.get("probe_notional_usd"), "1000"),
        universe={k: list(v or []) for k, v in (raw.get("universe") or {}).items()},
        pairs=raw.get("pairs") or {},
        venues=_parse_venues(raw.get("venues", {})),
        signals={
            name: SignalConfig(
                enabled=bool((spec or {}).get("enabled", True)),
                params={k: v for k, v in (spec or {}).items() if k != "enabled"},
            )
            for name, spec in (raw.get("signals") or {}).items()
        },
        risk=_parse_risk(raw.get("risk", {})),
        db_path=raw.get("db_path", "coinwatch.db"),
        report_path=raw.get("report_path", "docs/dashboard.html"),
        log_level=raw.get("log_level", "INFO"),
        gas_usd={k: _dec(v) for k, v in (raw.get("gas_usd") or {}).items()},
    )

    # Environment overrides -- these win over any file.
    if os.environ.get("COINWATCH_MODE"):
        cfg.mode = Mode(os.environ["COINWATCH_MODE"].lower())
    if os.environ.get("COINWATCH_FEED"):
        cfg.feed = os.environ["COINWATCH_FEED"].lower()
    if os.environ.get("COINWATCH_DB"):
        cfg.db_path = os.environ["COINWATCH_DB"]
    if os.environ.get("COINWATCH_MAX_TRADE_USD"):
        cfg.risk.max_notional_per_trade_usd = _dec(
            os.environ["COINWATCH_MAX_TRADE_USD"]
        )
    if os.environ.get("COINWATCH_LOG_LEVEL"):
        cfg.log_level = os.environ["COINWATCH_LOG_LEVEL"]
    return cfg


class LiveGateError(RuntimeError):
    """Raised when live trading is requested but the gate is not satisfied."""


def check_live_gate(cfg: Config, confirm_token: str = "") -> None:
    """Four independent conditions must hold before a real order is sent.

    Any one of them missing keeps the process in paper mode. This is
    deliberately annoying: it is the difference between a bug and a loss.
    """

    problems: list[str] = []

    if cfg.mode is not Mode.LIVE:
        problems.append("config mode is not 'live'")
    if os.environ.get("COINWATCH_MODE", "").lower() != "live":
        problems.append("env COINWATCH_MODE must be set to 'live'")
    if confirm_token != LIVE_CONFIRM_TOKEN:
        problems.append(f"--confirm must be exactly '{LIVE_CONFIRM_TOKEN}'")

    tradable = [v for v in cfg.enabled_venues() if v.kind in ("cex", "perp")]
    without_creds = [v.name for v in tradable if not v.has_credentials()]
    if len(without_creds) == len(tradable):
        problems.append("no venue has API credentials in the environment")

    kill = Path(cfg.risk.killswitch_file)
    if kill.exists():
        problems.append(f"kill switch file present: {kill}")

    if problems:
        raise LiveGateError(
            "live trading refused:\n  - " + "\n  - ".join(problems)
        )


def spot_pairs(cfg: Config) -> list[str]:
    return list(cfg.pairs.get("spot", []))


def perp_pairs(cfg: Config) -> list[str]:
    return list(cfg.pairs.get("perp", []))


def triangles(cfg: Config) -> list[list[str]]:
    return [list(t) for t in cfg.pairs.get("triangles", [])]


def dex_tokens(cfg: Config) -> list[dict[str, str]]:
    return list(cfg.pairs.get("dex_tokens", []))
