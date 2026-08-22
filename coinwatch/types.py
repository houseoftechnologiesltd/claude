"""Core domain types for CoinWatch.

Everything downstream (feeds, signals, risk, execution) speaks in these
structures.  Prices and sizes are ``Decimal`` throughout: float rounding on a
0.12% edge is the difference between a profit and a loss.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any, Iterable, Optional

D = Decimal
ZERO = Decimal("0")


def now_ms() -> int:
    return int(time.time() * 1000)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class AssetClass(str, Enum):
    """Which bucket an instrument belongs to.

    Drives risk sizing: a memecoin gets a fraction of the notional a major
    gets, and stablecoin legs are treated as near-cash.
    """

    MAJOR = "major"          # BTC, ETH
    ALT = "alt"              # liquid non-major L1/L2/DeFi tokens
    STABLE = "stable"        # USDT, USDC, DAI, PYUSD, FDUSD ...
    MEME = "meme"            # DOGE, WIF, PEPE, long-tail SPL/ERC20
    DERIVATIVE = "perp"      # perpetual futures


class VenueKind(str, Enum):
    CEX = "cex"
    DEX = "dex"
    PERP = "perp"
    ISSUER = "issuer"        # primary-market mint/redeem (Circle, Tether)


class Side(str, Enum):
    BUY = "buy"
    SELL = "sell"


class Mode(str, Enum):
    """Execution mode. ``LIVE`` is the only one that spends real money."""

    SCAN = "scan"            # detect + log only, no orders at all
    PAPER = "paper"          # simulated fills against the live book
    LIVE = "live"            # real orders on real venues


class OrderState(str, Enum):
    NEW = "new"
    SUBMITTED = "submitted"
    PARTIAL = "partial"
    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    FAILED = "failed"


@dataclass(frozen=True)
class Instrument:
    """A tradable symbol on a specific venue."""

    venue: str
    symbol: str                     # canonical "BASE/QUOTE"
    base: str
    quote: str
    asset_class: AssetClass = AssetClass.ALT
    venue_symbol: str = ""          # venue-native symbol if it differs
    kind: VenueKind = VenueKind.CEX
    # DEX-only metadata
    chain: str = ""
    pool: str = ""
    token_address: str = ""

    @property
    def key(self) -> str:
        return f"{self.venue}:{self.symbol}"

    def native(self) -> str:
        return self.venue_symbol or self.symbol


@dataclass(frozen=True)
class Level:
    price: Decimal
    size: Decimal               # size in base units


@dataclass
class OrderBook:
    """Top-N order book snapshot. ``bids`` descending, ``asks`` ascending."""

    instrument: Instrument
    bids: list[Level]
    asks: list[Level]
    ts_ms: int = field(default_factory=now_ms)

    @property
    def best_bid(self) -> Optional[Decimal]:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> Optional[Decimal]:
        return self.asks[0].price if self.asks else None

    @property
    def mid(self) -> Optional[Decimal]:
        if self.best_bid is None or self.best_ask is None:
            return None
        return (self.best_bid + self.best_ask) / 2

    @property
    def spread_bps(self) -> Optional[Decimal]:
        m = self.mid
        if m is None or m == 0:
            return None
        return (self.best_ask - self.best_bid) / m * 10000

    def age_ms(self, ref: Optional[int] = None) -> int:
        return (ref if ref is not None else now_ms()) - self.ts_ms

    def is_crossed(self) -> bool:
        """A book whose bid >= ask is corrupt; never trade off it."""
        return (
            self.best_bid is not None
            and self.best_ask is not None
            and self.best_bid >= self.best_ask
        )

    def depth_quote(self, side: Side, levels: int = 10) -> Decimal:
        """Total quote-currency depth on one side of the book."""
        book = self.bids if side is Side.BUY else self.asks
        return sum((lv.price * lv.size for lv in book[:levels]), ZERO)

    def walk(self, side: Side, quote_notional: Decimal) -> "Walk":
        """Consume the book to spend/receive ``quote_notional`` of quote ccy.

        ``side`` is the side *we* take: BUY lifts asks, SELL hits bids.
        Returns the volume-weighted average price actually achievable, which
        is the only price an arbitrage calculation may use.
        """
        book = self.asks if side is Side.BUY else self.bids
        remaining = quote_notional
        filled_base = ZERO
        filled_quote = ZERO
        for lv in book:
            lv_quote = lv.price * lv.size
            take_quote = min(remaining, lv_quote)
            if take_quote <= 0:
                break
            filled_base += take_quote / lv.price
            filled_quote += take_quote
            remaining -= take_quote
            if remaining <= 0:
                break
        if filled_base == 0:
            return Walk(vwap=ZERO, base=ZERO, quote=ZERO,
                        requested_quote=quote_notional, exhausted=True)
        vwap = filled_quote / filled_base
        return Walk(
            vwap=vwap,
            base=filled_base,
            quote=filled_quote,
            requested_quote=quote_notional,
            exhausted=remaining > 0,
        )


@dataclass(frozen=True)
class Walk:
    """Result of walking an order book for a target notional."""

    vwap: Decimal
    base: Decimal
    quote: Decimal
    requested_quote: Decimal
    exhausted: bool

    @property
    def fill_ratio(self) -> Decimal:
        if self.requested_quote == 0:
            return ZERO
        return self.quote / self.requested_quote

    def slippage_bps(self, reference: Decimal) -> Decimal:
        if reference == 0:
            return ZERO
        return abs(self.vwap - reference) / reference * 10000


@dataclass
class FundingSnapshot:
    """Perpetual funding + basis state for one perp instrument."""

    instrument: Instrument
    mark: Decimal
    index: Decimal
    funding_rate: Decimal            # per interval, e.g. 0.0001 = 1bp
    interval_hours: Decimal = Decimal("8")
    next_funding_ms: int = 0
    open_interest_usd: Decimal = ZERO
    ts_ms: int = field(default_factory=now_ms)

    @property
    def annualized_funding(self) -> Decimal:
        periods = Decimal("8760") / self.interval_hours
        return self.funding_rate * periods

    @property
    def basis_bps(self) -> Decimal:
        if self.index == 0:
            return ZERO
        return (self.mark - self.index) / self.index * 10000


@dataclass
class PoolSnapshot:
    """DEX pool state — the memecoin / long-tail side of the market."""

    instrument: Instrument
    price_usd: Decimal
    liquidity_usd: Decimal
    volume_24h_usd: Decimal = ZERO
    price_change_5m: Decimal = ZERO
    price_change_1h: Decimal = ZERO
    price_change_24h: Decimal = ZERO
    buys_5m: int = 0
    sells_5m: int = 0
    pair_created_ms: int = 0
    fdv_usd: Decimal = ZERO
    ts_ms: int = field(default_factory=now_ms)

    @property
    def age_hours(self) -> Decimal:
        if not self.pair_created_ms:
            return Decimal("99999")
        return Decimal(now_ms() - self.pair_created_ms) / Decimal(3_600_000)

    @property
    def turnover(self) -> Decimal:
        """24h volume / liquidity. High = churn, low = dead pool."""
        if self.liquidity_usd == 0:
            return ZERO
        return self.volume_24h_usd / self.liquidity_usd

    def price_impact_bps(self, notional_usd: Decimal) -> Decimal:
        """Constant-product price impact for a trade of ``notional_usd``.

        For an x*y=k pool, buying with ``dx`` of quote against reserve ``x``
        (= liquidity_usd / 2) moves the effective price by dx/(x+dx).
        """
        one_side = self.liquidity_usd / 2
        if one_side <= 0:
            return Decimal("10000")
        return notional_usd / (one_side + notional_usd) * 10000


@dataclass
class MarketSnapshot:
    """Everything the signal layer sees for one scan tick."""

    ts_ms: int = field(default_factory=now_ms)
    books: dict[str, OrderBook] = field(default_factory=dict)     # key -> book
    funding: dict[str, FundingSnapshot] = field(default_factory=dict)
    pools: dict[str, PoolSnapshot] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)          # venue -> msg

    def book(self, venue: str, symbol: str) -> Optional[OrderBook]:
        return self.books.get(f"{venue}:{symbol}")

    def books_for(self, symbol: str) -> list[OrderBook]:
        return [b for b in self.books.values() if b.instrument.symbol == symbol]

    def symbols(self) -> set[str]:
        return {b.instrument.symbol for b in self.books.values()}


@dataclass
class Leg:
    """One order in a multi-leg opportunity."""

    instrument: Instrument
    side: Side
    quote_notional: Decimal          # notional in quote currency
    limit_price: Decimal             # price we will not cross
    expected_price: Decimal          # depth-aware VWAP we expect
    expected_base: Decimal           # base units expected
    fee_bps: Decimal = ZERO
    note: str = ""

    @property
    def venue(self) -> str:
        return self.instrument.venue

    def describe(self) -> str:
        return (
            f"{self.side.value.upper()} {self.instrument.symbol} on "
            f"{self.venue} ${self.quote_notional:,.0f} @ ~{self.expected_price:,.6f}"
        )


@dataclass
class CostBreakdown:
    """Every cost between the quoted edge and the money that lands."""

    taker_fees_usd: Decimal = ZERO
    slippage_usd: Decimal = ZERO
    withdrawal_usd: Decimal = ZERO
    gas_usd: Decimal = ZERO
    borrow_usd: Decimal = ZERO
    funding_usd: Decimal = ZERO      # negative = funding received

    @property
    def total_usd(self) -> Decimal:
        return (
            self.taker_fees_usd + self.slippage_usd + self.withdrawal_usd
            + self.gas_usd + self.borrow_usd + self.funding_usd
        )

    def as_dict(self) -> dict[str, float]:
        return {
            "taker_fees": float(self.taker_fees_usd),
            "slippage": float(self.slippage_usd),
            "withdrawal": float(self.withdrawal_usd),
            "gas": float(self.gas_usd),
            "borrow": float(self.borrow_usd),
            "funding": float(self.funding_usd),
            "total": float(self.total_usd),
        }


@dataclass
class Opportunity:
    """A priced, executable (or rejected) trade idea."""

    id: str
    signal: str                      # signal name, e.g. "cross_venue"
    kind: str                        # sub-type, e.g. "spot_spread"
    symbol: str
    asset_class: AssetClass
    legs: list[Leg]
    gross_edge_bps: Decimal
    net_edge_bps: Decimal
    notional_usd: Decimal
    expected_pnl_usd: Decimal
    costs: CostBreakdown
    confidence: Decimal = Decimal("0.5")   # 0..1
    ttl_ms: int = 5_000                    # how long the quote is trusted
    horizon: str = "instant"               # instant | hours | days
    inventory_ready: bool = True           # false = needs a transfer first
    rationale: str = ""
    warnings: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    ts_ms: int = field(default_factory=now_ms)

    @property
    def venues(self) -> list[str]:
        seen: list[str] = []
        for leg in self.legs:
            if leg.venue not in seen:
                seen.append(leg.venue)
        return seen

    @property
    def score(self) -> Decimal:
        """Ranking score: expected pnl scaled by confidence and staleness."""
        return self.expected_pnl_usd * self.confidence

    def is_expired(self, ref: Optional[int] = None) -> bool:
        return (ref if ref is not None else now_ms()) - self.ts_ms > self.ttl_ms

    def summary(self) -> str:
        return (
            f"[{self.signal}/{self.kind}] {self.symbol} "
            f"net {self.net_edge_bps:.1f}bps on ${self.notional_usd:,.0f} "
            f"=> ${self.expected_pnl_usd:,.2f}"
        )


@dataclass
class RiskDecision:
    approved: bool
    reasons: list[str] = field(default_factory=list)
    scaled_notional_usd: Optional[Decimal] = None

    def reject(self, reason: str) -> "RiskDecision":
        self.approved = False
        self.reasons.append(reason)
        return self


@dataclass
class Order:
    id: str
    opportunity_id: str
    instrument: Instrument
    side: Side
    quote_notional: Decimal
    limit_price: Decimal
    expected_price: Decimal = ZERO   # what the signal priced the leg at
    state: OrderState = OrderState.NEW
    venue_order_id: str = ""
    filled_base: Decimal = ZERO
    filled_quote: Decimal = ZERO
    fee_usd: Decimal = ZERO
    error: str = ""
    ts_ms: int = field(default_factory=now_ms)

    @property
    def avg_price(self) -> Decimal:
        if self.filled_base == 0:
            return ZERO
        return self.filled_quote / self.filled_base

    @property
    def slippage_bps(self) -> Decimal:
        """Realized fill versus the price the signal assumed."""
        if self.expected_price <= 0 or self.filled_base <= 0:
            return ZERO
        signed = (self.avg_price - self.expected_price) / self.expected_price
        if self.side is Side.SELL:
            signed = -signed          # selling below expectation is the cost
        return signed * 10000

    @property
    def is_done(self) -> bool:
        return self.state in (
            OrderState.FILLED, OrderState.CANCELLED,
            OrderState.REJECTED, OrderState.FAILED,
        )


@dataclass
class ExecutionResult:
    opportunity_id: str
    mode: Mode
    orders: list[Order]
    id: str = field(default_factory=lambda: new_id("exec"))
    #: Net cash across the legs. For a round trip this *is* the P&L; for a
    #: position that stays open it is just the cost of getting in.
    cash_flow_usd: Decimal = ZERO
    #: Only non-zero once the position is flat. An open carry trade has
    #: realized nothing yet no matter what its cash flow looks like.
    realized_pnl_usd: Decimal = ZERO
    position_open: bool = False
    success: bool = False
    unwound: bool = False
    message: str = ""
    ts_ms: int = field(default_factory=now_ms)

    @property
    def total_fees_usd(self) -> Decimal:
        return sum((o.fee_usd for o in self.orders), ZERO)


@dataclass
class PositionLeg:
    instrument: Instrument
    side: Side
    base_qty: Decimal
    entry_price: Decimal
    entry_notional: Decimal


@dataclass
class Position:
    """An open, non-flat position that something must eventually close.

    Every field here exists to answer one of two questions at mark time: is
    this still worth holding, and what would it cost to get out?
    """

    id: str
    opportunity_id: str
    signal: str
    kind: str
    symbol: str
    asset_class: AssetClass
    legs: list[PositionLeg]
    notional_usd: Decimal
    entry_cost_usd: Decimal          # fees + slippage paid to open
    opened_ms: int = field(default_factory=now_ms)
    accrued_usd: Decimal = ZERO      # funding collected so far
    mark_pnl_usd: Decimal = ZERO     # unrealized, excluding accrual
    exit_rule: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)
    closed: bool = False
    close_reason: str = ""
    realized_pnl_usd: Decimal = ZERO

    @property
    def age_hours(self) -> Decimal:
        return Decimal(now_ms() - self.opened_ms) / Decimal(3_600_000)

    @property
    def total_pnl_usd(self) -> Decimal:
        """Everything so far: accrual, mark, and what it cost to get in."""
        return self.accrued_usd + self.mark_pnl_usd - self.entry_cost_usd

    @property
    def venues(self) -> list[str]:
        seen: list[str] = []
        for leg in self.legs:
            if leg.instrument.venue not in seen:
                seen.append(leg.instrument.venue)
        return seen


def clamp(value: Decimal, low: Decimal, high: Decimal) -> Decimal:
    return max(low, min(high, value))


def bps(part: Decimal, whole: Decimal) -> Decimal:
    if whole == 0:
        return ZERO
    return part / whole * 10000


def mean(values: Iterable[Decimal]) -> Decimal:
    vals = list(values)
    if not vals:
        return ZERO
    return sum(vals, ZERO) / Decimal(len(vals))
