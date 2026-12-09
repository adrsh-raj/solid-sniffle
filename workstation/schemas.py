"""Canonical schemas, finite validators, and plugin protocols for QuantDesk."""
from __future__ import annotations

import math
from datetime import date, datetime
from typing import Annotated, Any, Literal, Protocol, runtime_checkable

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator


def require_finite(value: float) -> float:
    """Reject NaN and Inf at schema boundaries."""
    if not math.isfinite(value):
        raise ValueError(f"Non-finite numeric value is not permitted: {value!r}")
    return float(value)


def require_positive(value: float) -> float:
    val = require_finite(value)
    if val <= 0:
        raise ValueError(f"Value must be strictly positive, got {val}")
    return val


def require_nonnegative(value: float) -> float:
    val = require_finite(value)
    if val < 0:
        raise ValueError(f"Value must be nonnegative, got {val}")
    return val


FiniteFloat = Annotated[float, AfterValidator(require_finite)]
PositiveFloat = Annotated[float, AfterValidator(require_positive)]
NonNegativeFloat = Annotated[float, AfterValidator(require_nonnegative)]

ScopeType = Literal[
    "SINGLE",
    "INDUSTRY",
    "SECTOR",
    "BUSINESS_GROUP",
    "CUSTOM_BASKET",
    "INDEX_UNIVERSE",
    "CROSS_ASSET",
]
AdjustmentStatus = Literal["unknown", "raw", "vendor-adjusted"]
DatasetKind = Literal["historical", "synthetic"]
ShortLegPolicy = Literal["LONG_ONLY", "INTRADAY", "FUTURES"]
PartialFillPolicy = Literal["drop", "limit_to_participation", "carry_next_bar"]
JobStatus = Literal["queued", "running", "succeeded", "failed", "cancelled"]
CapabilityStatus = Literal["AVAILABLE", "NEEDS DATA"]
CalendarState = Literal["VERIFIED", "PARTIAL", "UNVERIFIED", "OUTSIDE_COVERAGE"]
CostMode = Literal["VERIFIED_HISTORICAL", "USER_CONFIGURED", "ILLUSTRATIVE"]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class QualityReport(StrictModel):
    duplicates: int = 0
    conflicting_duplicates: int = 0
    identical_duplicates_removed: int = 0
    missing_weekdays: int = 0
    weekend_rows: int = 0
    moves_over_20pct: int = 0
    unexplained_outliers: int = 0
    zero_volume: int = 0
    stale_price_bars: int = 0
    unsupported_actions: int = 0
    timezone: str = "Asia/Kolkata"
    calendar: str = "Weekday screen only"
    calendar_id: str | None = None
    calendar_hash: str | None = None
    calendar_state: CalendarState = "UNVERIFIED"
    calendar_verified_for_acceptance: bool = False
    calendar_warning: str | None = None
    missing_symbol_sessions: int = 0
    off_calendar_symbol_sessions: int = 0


class DatasetManifest(StrictModel):
    id: str
    name: str
    provider: str = "upload"
    segment: str = "NSE_EQ"
    kind: DatasetKind = "historical"
    synthetic: bool = False
    adjustment: AdjustmentStatus = "unknown"
    has_actions: bool = False
    has_unsupported_actions: bool = False
    unsupported_action_reasons: list[str] = Field(default_factory=list)
    rows: int = Field(ge=0)
    symbols: list[str]
    instrument_ids: list[str] = Field(default_factory=list)
    first: str
    last: str
    frequency: str = "1d"
    price_basis: str = "raw"
    currency: str = "INR"
    timezone: str = "Asia/Kolkata"
    calendar_id: str | None = None
    calendar_hash: str | None = None
    raw_sha256: str | None = None
    parquet_path: str | None = None
    code_version: str = ""
    created_at: datetime | None = None
    quality: QualityReport | dict[str, Any] = Field(default_factory=dict)


class Instrument(StrictModel):
    instrument_id: str
    exchange: str = "NSE"
    segment: str = "NSE_EQ"
    isin: str | None = None
    symbol: str
    previous_symbols: list[str] = Field(default_factory=list)
    name: str = ""
    sector: str = ""
    industry: str = ""
    sub_industry: str = ""
    market_cap_bucket: str = "unknown"
    lot_size: int = Field(1, ge=1)
    tick_size: PositiveFloat = 0.05
    multiplier: PositiveFloat = 1.0
    expiry: date | None = None
    currency: str = "INR"
    delisted_at: date | None = None
    active_from: date | None = None
    active_to: date | None = None
    source: str = "declared"


class MembershipInterval(StrictModel):
    universe_id: str
    instrument_id: str
    symbol: str
    effective_from: date
    effective_to: date | None = None
    available_at: datetime
    source: str
    is_member: bool = True


class CorporateAction(StrictModel):
    instrument_id: str
    symbol: str
    ex_date: date
    available_at: datetime
    action_type: Literal["split", "bonus", "dividend", "rights", "demerger", "none"]
    shares_per_old: PositiveFloat = 1.0
    cash_per_old: NonNegativeFloat = 0.0
    supported: bool = True
    unsupported_reason: str | None = None
    source: str = "user-supplied"


class Bar(StrictModel):
    instrument_id: str
    symbol: str
    exchange: str = "NSE"
    segment: str = "NSE_EQ"
    event_time: datetime
    available_at: datetime
    ingested_at: datetime
    open: PositiveFloat
    high: PositiveFloat
    low: PositiveFloat
    close: PositiveFloat
    volume: NonNegativeFloat
    oi: NonNegativeFloat | None = None
    delivery_pct: NonNegativeFloat | None = None
    bid: PositiveFloat | None = None
    ask: PositiveFloat | None = None
    share_multiplier: PositiveFloat = 1.0
    dividend: NonNegativeFloat = 0.0
    price_basis: AdjustmentStatus = "raw"
    currency: str = "INR"
    timezone: str = "Asia/Kolkata"

    @model_validator(mode="after")
    def validate_ohlc_and_spread(self) -> Bar:
        if self.low > min(self.open, self.close) or self.high < max(self.open, self.close):
            raise ValueError("OHLC bounds violated")
        if self.bid is not None and self.ask is not None and self.bid > self.ask:
            raise ValueError("bid cannot exceed ask")
        if self.delivery_pct is not None and self.delivery_pct > 100.0:
            raise ValueError("delivery_pct cannot exceed 100")
        return self


class SignalFrame(StrictModel):
    strategy_id: str
    strategy_version: str
    decision_time: datetime
    instrument_id: str
    symbol: str
    score: FiniteFloat | None = None
    eligible: bool = True
    horizon: str = "1d"
    reason_codes: list[str] = Field(default_factory=list)
    source_bar_ids: list[str] = Field(default_factory=list)


class TargetWeights(StrictModel):
    decision_time: datetime
    strategy_id: str
    weights: dict[str, FiniteFloat]
    cash_weight: FiniteFloat
    mode: ShortLegPolicy = "LONG_ONLY"
    gross_exposure: NonNegativeFloat
    net_exposure: FiniteFloat
    binding_constraints: list[str] = Field(default_factory=list)
    reason: str = ""


class OrderIntent(StrictModel):
    intent_id: str
    decision_time: datetime
    instrument_id: str
    symbol: str
    side: Literal["BUY", "SELL"]
    quantity: int = Field(ge=0)
    target_price_basis: str = "next_open"
    strategy_id: str
    simulation_only: Literal[True] = True
    reason: str = ""


class SimulatedFill(StrictModel):
    fill_id: int
    signal_bar: int
    fill_bar: int
    signal_time: str
    timestamp: str
    instrument_id: str = ""
    symbol: str = ""
    side: Literal["BUY", "SELL"]
    requested_qty: int = Field(ge=0)
    quantity: int = Field(ge=0)
    residual_qty: int = Field(0, ge=0)
    residual_policy: PartialFillPolicy = "limit_to_participation"
    price: PositiveFloat
    execution_price: PositiveFloat
    gross_amount: FiniteFloat = 0.0
    slippage_cost: NonNegativeFloat = 0.0
    fee_breakdown: dict[str, NonNegativeFloat] = Field(default_factory=dict)
    total_cost: NonNegativeFloat = 0.0
    net_amount: FiniteFloat = 0.0
    cash_after: FiniteFloat
    currency: str = "INR"


class Position(StrictModel):
    instrument_id: str
    symbol: str
    quantity: int
    avg_cost: NonNegativeFloat
    market_price: NonNegativeFloat
    market_value: FiniteFloat
    unrealized_pnl: FiniteFloat
    currency: str = "INR"
    lot_size: int = Field(1, ge=1)
    multiplier: PositiveFloat = 1.0


class CashLedger(StrictModel):
    bar: int
    timestamp: str
    cash: FiniteFloat
    assets_value: FiniteFloat = 0.0
    liabilities: NonNegativeFloat = 0.0
    nav: FiniteFloat
    equity: FiniteFloat
    drawdown: NonNegativeFloat
    invested: FiniteFloat
    reconciled: bool = True
    currency: str = "INR"


class RiskEvent(StrictModel):
    event_id: str
    timestamp: str
    rule: str
    verdict: Literal["APPROVED", "REDUCED", "REJECTED", "HALTED"]
    instrument_id: str = ""
    requested_size: FiniteFloat = 0.0
    approved_size: FiniteFloat = 0.0
    limit_value: FiniteFloat | None = None
    actual_value: FiniteFloat | None = None
    reason: str


class Trial(StrictModel):
    attempt_id: str
    config_id: str
    run_id: str | None = None
    dataset_id: str
    strategy_id: str
    status: JobStatus = "succeeded"
    seed: int | None = None
    code_version: str = ""
    params: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    finished_at: datetime | None = None
    error: str | None = None


class RunManifest(StrictModel):
    run_id: str
    config_id: str
    dataset_id: str
    code_version: str
    dependency_versions: dict[str, str] = Field(default_factory=dict)
    cost_model_version: str = "zero"
    calendar_version: str | None = None
    seed: int | None = None
    synthetic: bool = False
    status: JobStatus = "succeeded"
    created_at: datetime
    notes: str = ""


class ValidationReport(StrictModel):
    run_id: str
    trial_count: int = Field(ge=0)
    effective_trials: int = Field(ge=0)
    psr: FiniteFloat | None = None
    dsr: FiniteFloat | None = None
    pbo: FiniteFloat | None = None
    holdout_unlocked: bool = False
    holdout_uses: int = Field(0, ge=0)
    warnings: list[str] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)


class Dossier(StrictModel):
    dossier_id: str
    strategy_id: str
    strategy_version: str
    hypothesis: str
    economic_rationale: str
    run_ids: list[str] = Field(default_factory=list)
    artifact_hashes: dict[str, str] = Field(default_factory=dict)
    scorecard_total: FiniteFloat | None = None
    stage: Literal["RESEARCH", "INCUBATION", "PILOT", "SCALED", "RETIRED"] = "RESEARCH"
    created_at: datetime


class Decision(StrictModel):
    decision_id: str
    dossier_id: str
    gate: str
    verdict: Literal["APPROVE", "CONDITIONAL", "REJECT", "RETIRE"]
    reviewer_role: Literal["Researcher", "Risk", "PM"]
    reviewer: str
    reason: str
    evidence_hashes: list[str] = Field(default_factory=list)
    timestamp: datetime


class MetricValue(StrictModel):
    value: FiniteFloat | None
    unit: str
    formula: str
    sample_size: int = Field(ge=0)
    undefined_reason: str | None = None


class DataCapability(StrictModel):
    dataset_key: str
    status: CapabilityStatus
    missing_fields: list[str] = Field(default_factory=list)
    missing_dates: list[str] = Field(default_factory=list)
    verification_status: str = "UNVERIFIED"
    provenance: dict[str, Any] = Field(default_factory=dict)
    available_at: str | None = None
    coverage_start: str | None = None
    coverage_end: str | None = None
    message: str


class CalendarRegistryEntry(StrictModel):
    calendar_id: str
    exchange: str
    market_segment: str
    timezone: str = "Asia/Kolkata"
    source_reference: str
    retrieved_at: str
    verification_status: CalendarState = "VERIFIED"
    coverage_start: str
    coverage_end: str
    content_hash: str
    sessions: list[dict[str, Any]] = Field(default_factory=list)


class FeeScheduleEntry(StrictModel):
    schedule_id: str
    version: str
    exchange: str = "NSE"
    segment: str = "NSE_EQ"
    classification: Literal["delivery", "intraday", "futures", "options"]
    effective_from: str
    effective_to: str | None = None
    cost_mode: CostMode = "ILLUSTRATIVE"
    source_reference: str = "illustrative"
    verification_status: Literal["VERIFIED", "USER_CONFIGURED", "ILLUSTRATIVE"] = "ILLUSTRATIVE"
    brokerage_bps: NonNegativeFloat = 0.0
    brokerage_flat_inr: NonNegativeFloat = 0.0
    brokerage_max_inr: NonNegativeFloat = 0.0
    stt_buy_bps: NonNegativeFloat = 0.0
    stt_sell_bps: NonNegativeFloat = 0.0
    exchange_txn_bps: NonNegativeFloat = 0.0
    sebi_bps: NonNegativeFloat = 0.0
    stamp_buy_bps: NonNegativeFloat = 0.0
    gst_rate: NonNegativeFloat = 0.18
    dp_sell_inr: NonNegativeFloat = 0.0
    borrow_daily_bps: NonNegativeFloat = 0.0
    gst_taxable_components: list[str] = Field(default_factory=lambda: ["brokerage", "exchange", "sebi"])
    dp_application_rule: str = "sell_delivery_only"


class JobRecord(StrictModel):
    job_id: str
    kind: str
    status: JobStatus
    progress: NonNegativeFloat = 0.0
    message: str = ""
    result_id: str | None = None
    error: str | None = None
    created_at: datetime
    updated_at: datetime


class ScopeSelection(StrictModel):
    scope_type: ScopeType = "SINGLE"
    symbols: list[str] = Field(default_factory=list)
    sectors: list[str] = Field(default_factory=list)
    industries: list[str] = Field(default_factory=list)
    group_name: str | None = None
    universe_id: str | None = None
    as_of: datetime | None = None
    tradeable_only: bool = True


class TaxonomySector(StrictModel):
    sector: str
    industries: list[str] = Field(default_factory=list)


class LinkageEdge(StrictModel):
    source: str
    target: str
    sign: Literal[1, -1]
    rationale: str
    effective_from: date = date(2020, 1, 1)


@runtime_checkable
class DataAdapter(Protocol):
    name: str

    def fetch(self, *args: Any, **kwargs: Any) -> Any: ...


@runtime_checkable
class SignalPlugin(Protocol):
    name: str
    version: str

    def signal(self, bars: Any, params: Any, mode: str = "vectorised") -> Any: ...


@runtime_checkable
class OptimizerPlugin(Protocol):
    name: str

    def optimize(self, expected_returns: Any, covariance: Any, **constraints: Any) -> dict[str, float]: ...


@runtime_checkable
class CostModelPlugin(Protocol):
    version: str
    basis: str

    def estimate_cost(
        self,
        *,
        side: str,
        segment: str,
        quantity: int,
        price: float,
        adv: float = 0.0,
        volatility: float = 0.0,
        bid: float | None = None,
        ask: float | None = None,
    ) -> dict[str, Any]: ...


@runtime_checkable
class RiskRulePlugin(Protocol):
    name: str

    def check(self, *args: Any, **kwargs: Any) -> RiskEvent: ...


@runtime_checkable
class ReportPlugin(Protocol):
    name: str

    def render(self, payload: dict[str, Any]) -> str | bytes: ...
