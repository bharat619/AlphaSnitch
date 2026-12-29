"""Offline descriptive daily observations over authenticated retained evidence.

No recommendations, provider calls, database writes or Phase 1 schema changes.
"""

import json
from dataclasses import dataclass
from datetime import date, datetime
from decimal import (
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from fractions import Fraction
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, TypeAdapter, ValidationError, model_validator

from stock_analyser.cache import digest, load_snapshot, verified
from stock_analyser.calendars import CutoffPolicy, HistoryResolver, SessionCalendar
from stock_analyser.collection import price_ratio_is_discontinuous
from stock_analyser.contracts import (
    Contract,
    EvidenceMetadata,
    FeedCoverage,
    HistoryRequirement,
    Instrument,
    MarketContext,
    PositiveInt,
    PriceBar,
    Text,
)
from stock_analyser.persistence.records import SnapshotReference

Feature = Literal[
    "prior_high", "prior_mean_volume", "relative_volume", "close_distance", "close_above_prior_high"
]


class ObservationSpec(Contract):
    """Lookbacks and full-session duration must be chosen explicitly by the caller."""

    feature_id: Feature
    formula_version: Literal["prior-session-1"] = "prior-session-1"
    implementation_version: Literal["decimal-fraction-1"] = "decimal-fraction-1"
    price_lookback: PositiveInt
    volume_lookback: PositiveInt
    regular_session_seconds: PositiveInt
    timeframe: Literal["daily"] = "daily"
    price_basis: Literal["split"] = "split"
    volume_scope: Literal["full-regular-sessions-only-1"] = "full-regular-sessions-only-1"
    division_digits: Literal[50] = 50
    comparison_tolerance: Literal["0"] = "0"

    @property
    def units(self) -> str:
        return {
            "prior_high": "quote_currency",
            "close_distance": "quote_currency",
            "prior_mean_volume": "shares",
            "relative_volume": "ratio",
            "close_above_prior_high": "boolean",
        }[self.feature_id]


class PriorLevelSpec(Contract):
    """Independent prior-session reference windows for extrema and strict pivots."""

    feature_id: Literal["trailing_extrema", "strict_pivots", "latest_confirmed_pivots"]
    formula_version: Literal["prior-levels-1"] = "prior-levels-1"
    implementation_version: Literal["strict-wick-1"] = "strict-wick-1"
    lookback: Literal[20] = 20
    timeframe: Literal["daily"] = "daily"
    price_basis: Literal["split"] = "split"
    max_input_digits: Literal[200] = 200
    max_abs_exponent: Literal[200] = 200

    @property
    def history_requirement(self) -> HistoryRequirement:
        return HistoryRequirement(
            timeframe=self.timeframe,
            minimum_bars={
                "trailing_extrema": self.lookback,
                "strict_pivots": self.lookback + 1,
                "latest_confirmed_pivots": 3,
            }[self.feature_id],
            adjustment=self.price_basis,
        )


class ReversalSpec(Contract):
    """Strict causal reversal, with a completed prefix ending at the decision session."""

    feature_id: Literal["causal_reversal"] = "causal_reversal"
    formula_version: Literal["causal-reversal-1"] = "causal-reversal-1"
    implementation_version: Literal["strict-wick-close-1"] = "strict-wick-close-1"
    timeframe: Literal["daily"] = "daily"
    price_basis: Literal["split"] = "split"
    trend_bars: Literal[3] = 3
    expiry_sessions: Literal[3] = 3
    followup_sessions: Annotated[int, Field(strict=True, ge=0, le=3)] = 0
    max_input_digits: Literal[200] = 200
    max_abs_exponent: Literal[200] = 200

    @property
    def history_requirement(self) -> HistoryRequirement:
        return HistoryRequirement(
            timeframe=self.timeframe,
            minimum_bars=self.trend_bars + 1 + self.followup_sessions,
            adjustment=self.price_basis,
        )


class SMASpec(Contract):
    """A completed-close mean ending an explicit number of sessions before t."""

    feature_id: Literal["sma"] = "sma"
    formula_version: Literal["sma-close-1"] = "sma-close-1"
    implementation_version: Literal["daily-sma-1"] = "daily-sma-1"
    period: PositiveInt
    session_offset: Annotated[int, Field(strict=True, ge=0)] = 0
    timeframe: Literal["daily"] = "daily"
    price_basis: Literal["split"] = "split"
    division_digits: Literal[50] = 50
    comparison_tolerance: Literal["0"] = "0"

    @property
    def units(self) -> str:
        return "quote_currency"

    @property
    def history_requirement(self) -> HistoryRequirement:
        return HistoryRequirement(
            timeframe=self.timeframe,
            minimum_bars=self.period + self.session_offset,
            adjustment=self.price_basis,
        )


class EMASpec(Contract):
    """A recursively smoothed daily close from an explicitly fixed first session."""

    feature_id: Literal["ema"] = "ema"
    formula_version: Literal["sma-seed-alpha-2-over-n-plus-1"] = "sma-seed-alpha-2-over-n-plus-1"
    implementation_version: Literal["daily-ema-1"] = "daily-ema-1"
    numeric_version: Literal["fraction-single-round-half-even-50-1"] = (
        "fraction-single-round-half-even-50-1"
    )
    period: PositiveInt
    timeframe: Literal["daily"] = "daily"
    price_basis: Literal["split"] = "split"
    units: Literal["quote_currency"] = "quote_currency"
    warmup_bars: Literal[0] = 0
    digits: Literal[50] = 50
    max_bars: Literal[25000] = 25000
    max_input_digits: Literal[200] = 200
    max_abs_exponent: Literal[200] = 200

    @property
    def history_requirement(self) -> HistoryRequirement:
        return HistoryRequirement(
            timeframe=self.timeframe,
            minimum_bars=self.period,
            warmup_bars=self.warmup_bars,
            adjustment=self.price_basis,
        )


class RSISpec(Contract):
    """Descriptive Wilder RSI from consecutive completed split-adjusted daily closes."""

    feature_id: Literal["rsi14"] = "rsi14"
    formula_version: Literal["wilder-close-change-mean-seed-1"] = "wilder-close-change-mean-seed-1"
    implementation_version: Literal["daily-rsi14-1"] = "daily-rsi14-1"
    numeric_version: Literal["fraction-single-round-half-even-50-1"] = (
        "fraction-single-round-half-even-50-1"
    )
    period: Literal[14] = 14
    timeframe: Literal["daily"] = "daily"
    price_basis: Literal["split"] = "split"
    units: Literal["index_0_to_100"] = "index_0_to_100"
    warmup_bars: Literal[0] = 0
    digits: Literal[50] = 50
    max_bars: Literal[25000] = 25000
    max_input_digits: Literal[200] = 200
    max_abs_exponent: Literal[200] = 200
    role: Literal["informational"] = "informational"

    @property
    def history_requirement(self) -> HistoryRequirement:
        return HistoryRequirement(
            timeframe=self.timeframe,
            minimum_bars=self.period + 1,
            warmup_bars=self.warmup_bars,
            adjustment=self.price_basis,
        )


class ROCSpec(Contract):
    """Signed percent change over N completed daily session intervals."""

    feature_id: Literal["roc"] = "roc"
    formula_version: Literal["close-percent-change-1"] = "close-percent-change-1"
    implementation_version: Literal["daily-roc-1"] = "daily-roc-1"
    numeric_version: Literal["fraction-half-even-50-and-2-1"] = "fraction-half-even-50-and-2-1"
    period: Annotated[PositiveInt, Field(le=25000)] = 10
    timeframe: Literal["daily"] = "daily"
    price_basis: Literal["split"] = "split"
    units: Literal["percent"] = "percent"
    warmup_bars: Literal[0] = 0
    digits: Literal[50] = 50
    display_places: Literal[2] = 2
    max_input_digits: Literal[200] = 200
    max_abs_exponent: Literal[200] = 200
    role: Literal["informational"] = "informational"

    @property
    def history_requirement(self) -> HistoryRequirement:
        return HistoryRequirement(
            timeframe=self.timeframe,
            minimum_bars=self.period + 1,
            warmup_bars=self.warmup_bars,
            adjustment=self.price_basis,
        )


StochasticFeature = Literal["stochastic_raw_k", "stochastic_slow_k", "stochastic_slow_d"]


class StochasticSpec(Contract):
    """One component of the daily slow 14/3/3 stochastic oscillator."""

    feature_id: StochasticFeature
    formula_version: Literal["daily-stochastic-14-3-3-1"] = "daily-stochastic-14-3-3-1"
    implementation_version: Literal["daily-stochastic-1"] = "daily-stochastic-1"
    numeric_version: Literal["fraction-single-round-half-even-50-1"] = (
        "fraction-single-round-half-even-50-1"
    )
    range_period: Literal[14] = 14
    slow_k_period: Literal[3] = 3
    slow_d_period: Literal[3] = 3
    timeframe: Literal["daily"] = "daily"
    price_basis: Literal["split"] = "split"
    units: Literal["index_0_to_100"] = "index_0_to_100"
    warmup_bars: Literal[0] = 0
    digits: Literal[50] = 50
    max_input_digits: Literal[200] = 200
    max_abs_exponent: Literal[200] = 200
    role: Literal["informational"] = "informational"

    @property
    def history_requirement(self) -> HistoryRequirement:
        minimum = {
            "stochastic_raw_k": self.range_period,
            "stochastic_slow_k": self.range_period + self.slow_k_period - 1,
            "stochastic_slow_d": self.range_period + self.slow_k_period + self.slow_d_period - 2,
        }[self.feature_id]
        return HistoryRequirement(
            timeframe=self.timeframe,
            minimum_bars=minimum,
            warmup_bars=self.warmup_bars,
            adjustment=self.price_basis,
        )


def daily_stochastic_specs() -> tuple[StochasticSpec, StochasticSpec, StochasticSpec]:
    return (
        StochasticSpec(feature_id="stochastic_raw_k"),
        StochasticSpec(feature_id="stochastic_slow_k"),
        StochasticSpec(feature_id="stochastic_slow_d"),
    )


BollingerFeature = Literal[
    "bollinger_lower",
    "bollinger_middle",
    "bollinger_upper",
    "bollinger_width",
    "bollinger_position",
]


class BollingerSpec(Contract):
    """One component of the daily SMA20 population-standard-deviation bands."""

    feature_id: BollingerFeature
    formula_version: Literal["sma20-population-2sigma-1"] = "sma20-population-2sigma-1"
    implementation_version: Literal["daily-bollinger-1"] = "daily-bollinger-1"
    numeric_version: Literal["fraction-variance-decimal-sqrt-half-even-50-1"] = (
        "fraction-variance-decimal-sqrt-half-even-50-1"
    )
    period: Literal[20] = 20
    multiplier: Literal[2] = 2
    ddof: Literal[0] = 0
    timeframe: Literal["daily"] = "daily"
    price_basis: Literal["split"] = "split"
    warmup_bars: Literal[0] = 0
    digits: Literal[50] = 50
    max_input_digits: Literal[200] = 200
    max_abs_exponent: Literal[200] = 200
    role: Literal["informational"] = "informational"

    @property
    def units(self) -> str:
        return (
            "ratio"
            if self.feature_id in ("bollinger_width", "bollinger_position")
            else "quote_currency"
        )

    @property
    def history_requirement(self) -> HistoryRequirement:
        return HistoryRequirement(
            timeframe=self.timeframe,
            minimum_bars=self.period,
            warmup_bars=self.warmup_bars,
            adjustment=self.price_basis,
        )


def daily_bollinger_specs() -> tuple[
    BollingerSpec, BollingerSpec, BollingerSpec, BollingerSpec, BollingerSpec
]:
    return (
        BollingerSpec(feature_id="bollinger_lower"),
        BollingerSpec(feature_id="bollinger_middle"),
        BollingerSpec(feature_id="bollinger_upper"),
        BollingerSpec(feature_id="bollinger_width"),
        BollingerSpec(feature_id="bollinger_position"),
    )


class AnnualizationProfile(Contract):
    """Explicit versioned annualization inputs for a market configuration."""

    market_id: Text
    market_configuration_version: Text
    strategy_profile: Text
    profile_id: Text
    revision: Text
    sessions_per_year: PositiveInt


US_VOLATILITY_PROFILE = AnnualizationProfile(
    market_id="US",
    market_configuration_version="us-2",
    strategy_profile="us-swing-1",
    profile_id="us-daily-volatility",
    revision="1",
    sessions_per_year=252,
)


class HistoricalVolatilitySpec(Contract):
    """Annualized sample dispersion of twenty daily close-to-close log returns."""

    feature_id: Literal["historical_volatility"] = "historical_volatility"
    formula_version: Literal["daily-log-return-sample-20-1"] = "daily-log-return-sample-20-1"
    implementation_version: Literal["daily-volatility-1"] = "daily-volatility-1"
    numeric_version: Literal["fraction-log512-variance-sqrt512-half-even-50-1"] = (
        "fraction-log512-variance-sqrt512-half-even-50-1"
    )
    period: Literal[20] = 20
    ddof: Literal[1] = 1
    timeframe: Literal["daily"] = "daily"
    price_basis: Literal["split"] = "split"
    units: Literal["fraction"] = "fraction"
    warmup_bars: Literal[0] = 0
    digits: Literal[50] = 50
    guard_digits: Literal[512] = 512
    max_input_digits: Literal[200] = 200
    max_abs_exponent: Literal[200] = 200
    role: Literal["informational"] = "informational"
    annualization_profile: AnnualizationProfile | None = None

    @property
    def history_requirement(self) -> HistoryRequirement:
        return HistoryRequirement(
            timeframe=self.timeframe,
            minimum_bars=self.period + 1,
            warmup_bars=self.warmup_bars,
            adjustment=self.price_basis,
        )

    def profile_reason(self, market: MarketContext) -> str | None:
        profile = self.annualization_profile
        if profile is None:
            return "MISSING_ANNUALIZATION_PROFILE"
        if profile != US_VOLATILITY_PROFILE:
            return "UNSUPPORTED_ANNUALIZATION_PROFILE"
        if (
            profile.market_id != market.market_id
            or profile.market_configuration_version != market.configuration_version
            or profile.strategy_profile != market.strategy_profile
        ):
            return "INCOMPATIBLE_ANNUALIZATION_PROFILE"
        return None


def daily_historical_volatility_spec(
    profile: AnnualizationProfile | None = None,
) -> HistoricalVolatilitySpec:
    return HistoricalVolatilitySpec(annualization_profile=profile)


MACDFeature = Literal["macd", "macd_signal", "macd_histogram"]


class MACDSpec(Contract):
    """A component of the versioned daily 12/26/9 close-based MACD."""

    feature_id: MACDFeature
    formula_version: Literal["daily-macd-12-26-9-1"] = "daily-macd-12-26-9-1"
    implementation_version: Literal["daily-macd-1"] = "daily-macd-1"
    ema_formula_version: Literal["sma-seed-alpha-2-over-n-plus-1"] = (
        "sma-seed-alpha-2-over-n-plus-1"
    )
    numeric_version: Literal["fraction-single-round-half-even-50-1"] = (
        "fraction-single-round-half-even-50-1"
    )
    fast_period: Literal[12] = 12
    slow_period: Literal[26] = 26
    signal_period: Literal[9] = 9
    timeframe: Literal["daily"] = "daily"
    price_basis: Literal["split"] = "split"
    units: Literal["quote_currency_per_share"] = "quote_currency_per_share"
    warmup_bars: Literal[0] = 0
    digits: Literal[50] = 50
    role: Literal["informational"] = "informational"

    @property
    def history_requirement(self) -> HistoryRequirement:
        return HistoryRequirement(
            timeframe=self.timeframe,
            minimum_bars=(
                self.slow_period
                if self.feature_id == "macd"
                else self.slow_period + self.signal_period - 1
            ),
            warmup_bars=self.warmup_bars,
            adjustment=self.price_basis,
        )


def daily_macd_specs() -> tuple[MACDSpec, MACDSpec, MACDSpec]:
    return (
        MACDSpec(feature_id="macd"),
        MACDSpec(feature_id="macd_signal"),
        MACDSpec(feature_id="macd_histogram"),
    )


def daily_ema_specs() -> tuple[EMASpec, ...]:
    return tuple(EMASpec(period=period) for period in (20, 50, 100, 200))


def daily_trend_specs() -> tuple[SMASpec, SMASpec, SMASpec]:
    return SMASpec(period=50), SMASpec(period=200), SMASpec(period=50, session_offset=10)


def sma_history_requirement(specs: tuple[SMASpec, ...]) -> HistoryRequirement:
    """Combine only the daily split-price dependencies, not universe eligibility."""
    if not specs:
        raise ValueError("At least one SMA specification is required")
    return HistoryRequirement(
        timeframe="daily", minimum_bars=max(s.history_requirement.required_bars for s in specs)
    )


class PublicationEvidence(Contract):
    session: date
    claimed_at: AwareDatetime | None = None
    verified_at: AwareDatetime | None = None
    # An audit reference is required for a verified claim. Mere claimed_at is insufficient.
    verification_reference: Text | None = None

    @model_validator(mode="after")
    def proof_required(self):
        if self.verified_at is not None and self.verification_reference is None:
            raise ValueError("Verified publication requires an audit reference")
        return self


class InputProvenance(Contract):
    """Explicit supplemental assertions; hash is retained with every observation.

    Existing packets do not assert a verified volume convention or publication.
    Supplying this sidecar never clears an existing PUBLICATION_UNVERIFIED blocker.
    """

    snapshot_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    volume_adjustment: Literal["split_consistent", "unverified"]
    volume_verification_reference: Text | None = None
    publications: tuple[PublicationEvidence, ...] = ()

    @model_validator(mode="after")
    def consistent(self):
        if self.volume_adjustment == "split_consistent" and not self.volume_verification_reference:
            raise ValueError("Verified volume convention requires an audit reference")
        if len({p.session for p in self.publications}) != len(self.publications):
            raise ValueError("Duplicate publication provenance")
        return self


class RollingPriceProvenance(Contract):
    """Snapshot-bound split-adjustment and publication proofs for a rolling price window."""

    snapshot_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    adjustment_revision: Text
    adjustment_verification_reference: Text
    publications: tuple[PublicationEvidence, ...] = ()

    @model_validator(mode="after")
    def unique_publications(self) -> Self:
        if len({proof.session for proof in self.publications}) != len(self.publications):
            raise ValueError("Duplicate publication provenance")
        return self


class RollingPriceSeries(Contract):
    instrument: Instrument
    market: MarketContext
    provider: Text
    feed: FeedCoverage
    calendar_data_version: Text

    @model_validator(mode="after")
    def compatible_instrument(self) -> Self:
        self.market.validate_instrument(self.instrument)
        return self

    def matches(self, evidence: EvidenceMetadata) -> bool:
        return (
            evidence.instrument == self.instrument
            and evidence.market == self.market
            and evidence.feed == self.feed
            and bool(evidence.sources)
            and all(source.provider == self.provider for source in evidence.sources)
        )

    @property
    def identity(self) -> str:
        return digest(self.model_dump(mode="json"))


class BarReference(Contract):
    session: date
    source_row: int
    source_sha256: Text
    row_sha256: Text
    closes_at: AwareDatetime
    retrieved_at: AwareDatetime
    publication: PublicationEvidence | None
    first_proven_at: AwareDatetime


class Observation(Contract):
    specification: ObservationSpec
    units: Text
    specification_sha256: Text
    instrument: Instrument
    market: MarketContext
    provider: Text
    feed: FeedCoverage
    price_basis: Text
    volume_basis: Text
    snapshot_id: UUID
    snapshot_sha256: Text
    provenance: InputProvenance
    provenance_sha256: Text
    calendar_data_version: Text
    observed_session: date
    as_of: AwareDatetime
    calculated_at: AwareDatetime
    available_at: AwareDatetime | None
    historical_availability: Literal["verified", "unknown"]
    prior_sessions: tuple[date, ...]
    contributors: tuple[BarReference, ...]
    status: Literal["AVAILABLE", "UNAVAILABLE"]
    reasons: tuple[Text, ...]
    value: Annotated[Decimal, Field(allow_inf_nan=False)] | bool | None

    @model_validator(mode="after")
    def consistent(self):
        if (self.status == "AVAILABLE") != (self.value is not None):
            raise ValueError("Available observations require a value")
        if (self.status == "UNAVAILABLE") != bool(self.reasons):
            raise ValueError("Unavailable observations require reasons")
        if self.status == "AVAILABLE" and (
            self.available_at is None or self.available_at > self.as_of
        ):
            raise ValueError("Observation precedes required inputs")
        if self.calculated_at < self.as_of:
            raise ValueError("Calculation time precedes evaluation as-of")
        return self

    def semantic_bytes(self) -> bytes:
        """Run time is separate; all input, specification and availability lineage remains."""
        from stock_analyser.collection import encode

        return encode(self.model_dump(mode="json", exclude={"calculated_at"}))


class ExactSum(Contract):
    # Strings avoid JSON precision loss and support exact replay of window sums.
    numerator: Annotated[str, Field(pattern=r"^[1-9][0-9]*$")]
    denominator: Annotated[str, Field(pattern=r"^[1-9][0-9]*$")]

    def fraction(self) -> Fraction:
        return Fraction(int(self.numerator), int(self.denominator))


class SMAObservation(Observation):
    specification: SMASpec
    value: Annotated[Decimal, Field(gt=0, allow_inf_nan=False)] | None
    window_sessions: tuple[date, ...]
    exact_sum: ExactSum | None
    assessment_close: Annotated[Decimal, Field(gt=0, allow_inf_nan=False)] | None

    @model_validator(mode="after")
    def sma_consistent(self):
        if (self.status == "AVAILABLE") != (self.exact_sum is not None):
            raise ValueError("Available SMA observations require an exact sum")
        if self.status == "AVAILABLE":
            if len(self.window_sessions) != self.specification.period:
                raise ValueError("SMA window length differs from its specification")
            if self.window_sessions != tuple(sorted(set(self.window_sessions))):
                raise ValueError("SMA window must be unique and ascending")
            end = self.window_sessions[-1]
            if (self.specification.session_offset == 0 and end != self.observed_session) or (
                self.specification.session_offset > 0 and end >= self.observed_session
            ):
                raise ValueError("SMA window ends at an incompatible assessment session")
            if self.prior_sessions != tuple(
                d for d in self.window_sessions if d < self.observed_session
            ):
                raise ValueError("SMA prior sessions differ from its window")
            if tuple(r.session for r in self.contributors) != self.window_sessions:
                raise ValueError("SMA contributors differ from its window")
            if self.value != _decimal(self.exact_sum.fraction() / self.specification.period):
                raise ValueError("SMA display differs from its exact sum")
            if (self.specification.session_offset == 0) != (self.assessment_close is not None):
                raise ValueError("Current SMA requires its assessment close")
        elif self.assessment_close is not None:
            raise ValueError("Unavailable SMA cannot expose an assessment close")
        return self


def _decimal_context(precision: int = 50) -> Context:
    # Supply every setting: localcontext() alone inherits traps/exponent limits.
    return Context(
        prec=precision,
        rounding=ROUND_HALF_EVEN,
        Emin=-999999,
        Emax=999999,
        capitals=1,
        clamp=0,
        flags=[],
        traps=[InvalidOperation, DivisionByZero, Overflow],
    )


def _decimal(value: Fraction) -> Decimal:
    with localcontext(_decimal_context()):
        return Decimal(value.numerator) / Decimal(value.denominator)


@dataclass(frozen=True)
class FixedPriceWindow:
    anchor_session: date
    max_input_digits: int
    max_abs_exponent: int


@dataclass
class _ObservationInputs:
    provider: str
    calendar_data_version: str
    prior_sessions: tuple[date, ...]
    window_sessions: tuple[date, ...]
    contributors: tuple[BarReference, ...]
    availability_unknown: bool
    reasons: list[str]
    prices: dict[date, PriceBar]
    volumes: dict[date, Decimal]

    @property
    def available_at(self) -> datetime | None:
        return max((ref.first_proven_at for ref in self.contributors), default=None)


def _bounded_price_operand(
    value: Decimal,
    limits: FixedPriceWindow
    | ROCSpec
    | StochasticSpec
    | BollingerSpec
    | HistoricalVolatilitySpec
    | PriorLevelSpec
    | ReversalSpec,
) -> bool:
    parts = value.as_tuple()
    return len(parts.digits) <= limits.max_input_digits and (
        abs(parts.exponent) <= limits.max_abs_exponent
    )


def _price_failure_reasons(error: Exception, is_roc_start: bool) -> tuple[str, ...]:
    if is_roc_start and isinstance(error, ValidationError):
        errors = error.errors(include_url=False)
        if any(
            issue["loc"] == ("close",)
            and issue["type"] == "greater_than"
            and Decimal(str(issue["input"])).is_zero()
            for issue in errors
        ):
            # PriceBar still rejects the close. Keep other OHLC failures visible.
            return (
                ("ZERO_DENOMINATOR",) if len(errors) == 1 else ("ZERO_DENOMINATOR", "INVALID_OHLC")
            )
    return ("INVALID_OHLC",)


def _observation_inputs(
    snapshot: SnapshotReference,
    specification: ObservationSpec
    | SMASpec
    | ROCSpec
    | StochasticSpec
    | BollingerSpec
    | HistoricalVolatilitySpec
    | PriorLevelSpec
    | ReversalSpec,
    provenance: InputProvenance | RollingPriceProvenance,
    calendar: SessionCalendar,
    observed_session: date,
    *,
    as_of: datetime,
    fixed_window: FixedPriceWindow | None = None,
    strict_sma: bool = False,
) -> _ObservationInputs:
    """Authenticate the packet and validate only the dependencies of the requested window."""
    packet = load_snapshot(snapshot)
    meta = packet.metadata
    spec = specification
    sma = isinstance(spec, SMASpec)
    roc = isinstance(spec, ROCSpec)
    prior_level = isinstance(spec, PriorLevelSpec)
    retained_window = isinstance(
        spec,
        (StochasticSpec, BollingerSpec, HistoricalVolatilitySpec, PriorLevelSpec, ReversalSpec),
    )
    if strict_sma and (not sma or fixed_window is not None):
        raise ValueError("Strict SMA validation requires a nonrecursive SMA")
    retained_window = retained_window or strict_sma
    rolling = roc or retained_window
    strict_price_window = (
        PriorLevelSpec(feature_id="trailing_extrema")
        if strict_sma
        else spec
        if rolling
        else fixed_window
    )
    if fixed_window is not None and (not sma or spec.session_offset != 0):
        raise ValueError("Fixed-anchor price evidence requires a current daily SMA window")
    volume = spec.feature_id in ("prior_mean_volume", "relative_volume")
    needs_current = not prior_level and spec.feature_id not in ("prior_high", "prior_mean_volume")
    lookback = (
        spec.history_requirement.required_bars
        if prior_level
        else spec.history_requirement.required_bars - 1
        if sma or rolling
        else spec.volume_lookback
        if volume
        else spec.price_lookback
    )
    reasons = []
    if provenance.snapshot_sha256 != snapshot.sha256:
        reasons.append("INCOMPATIBLE_PROVENANCE")
    source = next((s for s in meta.sources if s.reference == packet.raw_reference), None)
    if source is None:
        raise ValueError("Packet raw source is not authenticated by its metadata")
    # Use the verified bytes, not packet.bars: legacy normalization drops OHLC
    # when volume alone is missing. No local finding can excuse a broken hash.
    raw = verified(source.reference, source.sha256)
    resolution = packet.resolution
    if (
        resolution.market_id != meta.market.market_id
        or resolution.market_configuration_version != meta.market.configuration_version
        or resolution.venue != meta.instrument.venue
        or resolution.calendar not in meta.market.calendars
        or (rolling and resolution.session_cutoff != meta.session_cutoff)
        or resolution.timezone != meta.market.timezone
        or resolution.requirement.adjustment != meta.adjustment
        or packet.response.get("retrieved_at")
        not in (
            source.retrieved_at.isoformat().replace("+00:00", "Z"),
            source.retrieved_at.isoformat(),
        )
        or meta.timeframe != "daily"
        or resolution.requirement.timeframe != "daily"
        or packet.response.get("provider") != source.provider
        or packet.response.get("provider_symbol") != source.provider_symbol
        or packet.response.get("feed") != meta.feed.model_dump(mode="json")
    ):
        reasons.append("INCOMPATIBLE_IDENTITY_OR_FEED")
    if meta.adjustment != "split" or packet.response.get("adjustment") != "split":
        reasons.append("INCOMPATIBLE_PRICE_BASIS")
    if (
        volume
        and meta.feed.kind != "synthetic"
        and (meta.market.market_id != "US" or spec.regular_session_seconds != 23400)
    ):
        reasons.append("UNSUPPORTED_SESSION_SCOPE")
    volume_basis = provenance.volume_adjustment if isinstance(provenance, InputProvenance) else None
    if volume and volume_basis != "split_consistent":
        reasons.append("UNVERIFIED_VOLUME_BASIS")

    sessions = ()
    prior = ()
    labels = ()
    version = "unsupported"
    try:
        version = calendar.data_version(meta.market, meta.instrument.venue)
        if version != resolution.calendar_data_version:
            reasons.append("INCOMPATIBLE_CALENDAR_VERSION")
        current = calendar.schedule(
            meta.market, meta.instrument.venue, observed_session, observed_session
        )
        if len(current) != 1 or current[0].session != observed_session:
            raise ValueError("Assessment is not a unique calendar session")
        if not prior_level and current[0].closes_at > as_of:
            reasons.append("SESSION_INCOMPLETE")
        policy = CutoffPolicy(daily_grace_seconds=0)
        if fixed_window is not None:
            policy = policy.model_copy(update={"earliest_session": fixed_window.anchor_session})
        elif rolling:
            policy = policy.model_copy(
                update={"earliest_session": resolution.policy.earliest_session}
            )
        resolved = HistoryResolver(calendar, policy).resolve(
            meta.market,
            meta.instrument.venue,
            HistoryRequirement(timeframe="daily", minimum_bars=lookback + 1),
            current[0].closes_at,
        )
        if sma or rolling:
            all_sessions = tuple(p.session_end for p in resolved.periods)
            if not all_sessions or all_sessions[-1] != observed_session:
                raise ValueError("Calendar omitted the assessment session")
            if len(all_sessions) != lookback + 1:
                reasons.append("INSUFFICIENT_HISTORY")
            if sma:
                end = max(0, len(all_sessions) - spec.session_offset)
                labels = all_sessions[max(0, end - spec.period) : end]
            else:
                labels = all_sessions[:-1] if prior_level else all_sessions
            prior = tuple(d for d in labels if d < observed_session)
        else:
            prior = tuple(
                p.session_end for p in resolved.periods if p.session_end < observed_session
            )
            if len(prior) != lookback:
                reasons.append("INSUFFICIENT_HISTORY")
            labels = (*prior, observed_session) if needs_current else prior
        sessions = calendar.schedule(
            meta.market,
            meta.instrument.venue,
            resolved.history_start or observed_session,
            observed_session,
        )
        label_set = set(labels)
        sessions = tuple(s for s in sessions if s.session in label_set)
        if strict_price_window is not None and tuple(s.session for s in sessions) != labels:
            raise ValueError("Calendar schedule differs from the resolved price window")
        if rolling and tuple(s.closes_at for s in sessions) != tuple(
            period.closes_at for period in resolved.periods if period.session_end in label_set
        ):
            raise ValueError("Calendar closes differ from the resolved price window")
        if any(s.closes_at > as_of for s in sessions):
            reasons.append("SESSION_INCOMPLETE")
        if volume and any(
            (s.closes_at - s.opens_at).total_seconds() != spec.regular_session_seconds
            for s in sessions
        ):
            reasons.append("SHORTENED_OR_INCOMPATIBLE_SESSION")
    except (ValueError, KeyError, OverflowError):
        reasons.append("UNSUPPORTED_CALENDAR")
        labels = ()

    if fixed_window is not None and (not labels or labels[0] != fixed_window.anchor_session):
        reasons.append("INCOMPATIBLE_ANCHOR_HISTORY")

    label_set = set(labels)
    rows_by_session = {}
    window_rows = []
    try:
        rows = json.loads(raw, parse_float=Decimal, parse_constant=Decimal)["bars"]
        if not isinstance(rows, list):
            raise ValueError
        # Invalid labels cannot be safely assigned to a field-local session.
        for index, row in enumerate(rows):
            day = date.fromisoformat(row["session"])
            rows_by_session.setdefault(day, []).append((index, row))
            if rolling and day in label_set:
                window_rows.append(day)
    except (ValueError, TypeError, KeyError):
        rows_by_session.clear()
        reasons.append("INVALID_PAYLOAD")
    if window_rows != sorted(window_rows):
        reasons.append("UNORDERED_SESSIONS")
    if any(day not in rows_by_session for day in labels):
        reasons.append("INSUFFICIENT_HISTORY")
    refs, prices, volumes = [], {}, {}
    pubs = {p.session: p for p in provenance.publications}
    retained_closes = (
        {period.session_end: period.closes_at for period in resolution.periods}
        if retained_window
        else {}
    )
    schedule = {s.session: s for s in sessions}
    unknown = not labels
    for day in labels:
        matching = rows_by_session.get(day, ())
        if len(matching) != 1:
            unknown = True
            reasons.append("MISSING_SESSION" if not matching else "DUPLICATE_SESSION")
            continue
        index, row = matching[0]
        session = schedule[day]
        prior_reason_count = len(reasons)
        if strict_price_window is not None:
            if (
                source.session_start is None
                or source.session_end is None
                or not source.session_start <= day <= source.session_end
            ):
                reasons.append("SOURCE_SESSION_UNCOVERED")
            try:
                symbol = meta.instrument.provider_symbol(source.provider, day)
            except ValueError:
                symbol = None
            if (
                symbol != source.provider_symbol
                or row.get("provider_symbol", source.provider_symbol) != source.provider_symbol
            ):
                reasons.append("SYMBOL_MISMATCH")
        if retained_window and retained_closes.get(day) != session.closes_at:
            reasons.append("INCOMPATIBLE_RETAINED_HISTORY")
        publication = pubs.get(day)
        proven = source.retrieved_at
        if publication is None or publication.verified_at is None:
            unknown = True
            reasons.append("PUBLICATION_UNVERIFIED")
        else:
            proven = max(proven, publication.verified_at)
            if publication.verified_at < session.closes_at:
                reasons.append("INVALID_PUBLICATION_TIME")
        proven = max(proven, session.closes_at)
        refs.append(
            BarReference(
                session=day,
                source_row=index,
                source_sha256=source.sha256,
                row_sha256=digest(json.loads(json.dumps(row, default=str))),
                closes_at=session.closes_at,
                retrieved_at=source.retrieved_at,
                publication=publication,
                first_proven_at=proven,
            )
        )
        if proven > as_of:
            reasons.append("INPUT_NOT_YET_AVAILABLE")
        try:
            if row.get("completed", True) is not True:
                raise ValueError
            timestamp = datetime.fromisoformat(row["timestamp"])
            if timestamp != session.closes_at or timestamp > source.retrieved_at:
                raise ValueError
            for key, expected in (
                ("instrument_id", str(meta.instrument.instrument_id)),
                ("provider", source.provider),
                ("feed_id", meta.feed.feed_id),
                ("adjustment", "split"),
            ):
                if key in row and row[key] != expected:
                    raise ValueError
        except (ValueError, TypeError, KeyError):
            reasons.append("INVALID_BAR_PROVENANCE")
        if volume:
            if row.get("volume_adjustment", volume_basis) != volume_basis:
                reasons.append("INCOMPATIBLE_VOLUME_BASIS")
            try:
                value = Decimal(str(row["volume"]))
                if not value.is_finite() or value < 0:
                    raise ValueError
                volumes[day] = value
            except (ValueError, TypeError, KeyError, ArithmeticError):
                reasons.append("MISSING_VOLUME" if row.get("volume") is None else "INVALID_VOLUME")
        else:
            try:
                price = PriceBar.model_validate(
                    {
                        "session": day,
                        **{k: row[k] for k in ("open", "high", "low", "close")},
                        "volume": "0",
                    }
                )
            except (ValidationError, KeyError, TypeError) as error:
                is_roc_start = (
                    roc
                    and len(labels) == lookback + 1
                    and day == labels[0]
                    and len(reasons) == prior_reason_count
                )
                reasons.extend(_price_failure_reasons(error, is_roc_start))
            else:
                if strict_price_window is not None and any(
                    not _bounded_price_operand(value, strict_price_window)
                    for value in (price.open, price.high, price.low, price.close)
                ):
                    reasons.append("NUMERIC_RESOURCE_LIMIT")
                else:
                    prices[day] = price
    if strict_price_window is not None:
        for previous, current in zip(labels, labels[1:], strict=False):
            if (
                previous in prices
                and current in prices
                and price_ratio_is_discontinuous(
                    Fraction(prices[current].open) / Fraction(prices[previous].close)
                )
            ):
                reasons.append("CORPORATE_ACTION_DISCONTINUITY")
    # Only errors explicitly revalidated field-by-field may be localized. Unknown
    # quality failures remain packet-wide blockers, including publication uncertainty.
    local_codes = {
        "INVALID_OHLCV",
        "INVALID_TIMESTAMP",
        "MISSING_SESSION",
        "STALE_DATA",
        "INSUFFICIENT_HISTORY",
        "DUPLICATE_SESSION",
        "UNEXPECTED_SESSION",
    }
    reported_flags = packet.response.get("quality_flags", ())
    if (
        rolling
        and isinstance(reported_flags, (tuple, list))
        and "UNORDERED_SESSIONS" not in reported_flags
    ):
        local_codes.add("UNORDERED_SESSIONS")
    for finding in packet.findings:
        if finding.session is not None and (
            finding.session > observed_session
            or (prior_level and finding.session == observed_session)
        ):
            continue
        # The dated collection heuristic can skip rows that lack volume.
        # Strict price windows already rechecked it on adjacent authenticated OHLC.
        if (
            strict_price_window is not None
            and finding.code == "CORPORATE_ACTION_DISCONTINUITY"
            and finding.row is None
            and finding.session is not None
        ):
            continue
        if finding.severity == "error" and finding.code not in local_codes:
            reasons.append(finding.code)
            if finding.code == "PUBLICATION_UNVERIFIED":
                unknown = True
    for flag in meta.quality_flags:
        if flag == "PUBLICATION_UNVERIFIED":
            reasons.append(flag)
            unknown = True
    if "PUBLICATION_UNVERIFIED" in {r.value for r in resolution.reasons}:
        reasons.append("PUBLICATION_UNVERIFIED")
        unknown = True
    return _ObservationInputs(
        source.provider, version, prior, labels, tuple(refs), unknown, reasons, prices, volumes
    )


def observe(
    snapshot: SnapshotReference,
    specification: ObservationSpec | SMASpec,
    provenance: InputProvenance,
    calendar: SessionCalendar,
    observed_session: date,
    *,
    as_of: datetime,
    calculated_at: datetime,
    fixed_window: FixedPriceWindow | None = None,
    strict_sma: bool = False,
) -> Observation | SMAObservation:
    """Validate the entire hash chain before field-local raw-row interpretation.

    Integrity failures raise ValueError/OSError, never return salvaged observations.
    Calendar failures return explicit unavailability. Future raw rows are ignored
    only after authenticating the whole packet, and cannot contribute to t.
    Fixed recursive windows also check their anchor and price operand bounds.
    """
    as_of = TypeAdapter(AwareDatetime).validate_python(as_of)
    calculated_at = TypeAdapter(AwareDatetime).validate_python(calculated_at)
    inputs = _observation_inputs(
        snapshot,
        specification,
        provenance,
        calendar,
        observed_session,
        as_of=as_of,
        fixed_window=fixed_window,
        strict_sma=strict_sma,
    )
    meta = snapshot.metadata
    spec = specification
    sma = isinstance(spec, SMASpec)
    volume = spec.feature_id in ("prior_mean_volume", "relative_volume")
    reasons = inputs.reasons
    labels, prior = inputs.window_sessions, inputs.prior_sessions
    prices, volumes = inputs.prices, inputs.volumes
    value = None
    exact_sum = None
    assessment_close = None
    if not reasons:
        if sma:
            total = sum((Fraction(prices[d].close) for d in labels), Fraction())
            exact_sum = ExactSum(numerator=str(total.numerator), denominator=str(total.denominator))
            value = _decimal(total / spec.period)
            if spec.session_offset == 0:
                assessment_close = prices[observed_session].close
        elif volume:
            lookback = spec.volume_lookback
            mean = sum((Fraction(volumes[d]) for d in prior), Fraction()) / lookback
            if spec.feature_id == "prior_mean_volume":
                value = _decimal(mean)
            elif mean == 0:
                reasons.append("ZERO_DENOMINATOR")
            else:
                value = _decimal(Fraction(volumes[observed_session]) / mean)
        else:
            high = max(prices[d].high for d in prior)
            if spec.feature_id == "prior_high":
                value = high
            elif spec.feature_id == "close_above_prior_high":
                value = prices[observed_session].close > high
            else:
                close = prices[observed_session].close
                precision = max(
                    50,
                    len(close.as_tuple().digits)
                    + len(high.as_tuple().digits)
                    + abs(close.adjusted() - high.adjusted())
                    + 2,
                )
                with localcontext(_decimal_context(precision)):
                    value = close - high
    result_class = SMAObservation if sma else Observation
    extra = (
        dict(window_sessions=labels, exact_sum=exact_sum, assessment_close=assessment_close)
        if sma
        else {}
    )
    return result_class(
        specification=spec,
        specification_sha256=digest(spec.model_dump(mode="json")),
        units=spec.units,
        instrument=meta.instrument,
        market=meta.market,
        provider=inputs.provider,
        feed=meta.feed,
        price_basis=meta.adjustment,
        volume_basis=provenance.volume_adjustment,
        snapshot_id=meta.snapshot_id,
        snapshot_sha256=snapshot.sha256,
        provenance=provenance,
        provenance_sha256=digest(provenance.model_dump(mode="json")),
        calendar_data_version=inputs.calendar_data_version,
        observed_session=observed_session,
        as_of=as_of,
        calculated_at=calculated_at,
        available_at=inputs.available_at,
        historical_availability="unknown" if inputs.availability_unknown else "verified",
        prior_sessions=prior,
        contributors=inputs.contributors,
        status="UNAVAILABLE" if reasons else "AVAILABLE",
        reasons=tuple(dict.fromkeys(reasons)),
        value=value,
        **extra,
    )


class DailyTrendObservation(Contract):
    """Describes three price comparisons; this is not a BUY recommendation."""

    formula_version: Literal["daily-trend-1"] = "daily-trend-1"
    observations: tuple[SMAObservation, SMAObservation, SMAObservation]

    @model_validator(mode="after")
    def compatible(self):
        if tuple(o.specification for o in self.observations) != daily_trend_specs():
            raise ValueError("Daily trend requires SMA50, SMA200 and SMA50 lagged ten sessions")
        first = self.observations[0]
        for other in self.observations[1:]:
            for field in (
                "instrument",
                "market",
                "provider",
                "feed",
                "price_basis",
                "snapshot_id",
                "snapshot_sha256",
                "provenance_sha256",
                "calendar_data_version",
                "observed_session",
                "as_of",
                "calculated_at",
            ):
                if getattr(first, field) != getattr(other, field):
                    raise ValueError(f"Incompatible daily trend evidence: {field}")
        return self

    def comparisons(self) -> dict[str, bool | None]:
        current, slow, previous = self.observations
        fast_sum = current.exact_sum.fraction() if current.exact_sum else None
        slow_sum = slow.exact_sum.fraction() if slow.exact_sum else None
        previous_sum = previous.exact_sum.fraction() if previous.exact_sum else None
        return {
            "close_above_sma50": (
                50 * Fraction(current.assessment_close) > fast_sum if fast_sum is not None else None
            ),
            "sma50_above_sma200": (
                4 * fast_sum > slow_sum if fast_sum is not None and slow_sum is not None else None
            ),
            "sma50_rising": (
                fast_sum > previous_sum
                if fast_sum is not None and previous_sum is not None
                else None
            ),
        }

    @property
    def confirmed(self) -> bool | None:
        values = tuple(self.comparisons().values())
        return None if None in values else all(values)


def observe_daily_trend(
    snapshot: SnapshotReference,
    provenance: InputProvenance,
    calendar: SessionCalendar,
    observed_session: date,
    *,
    as_of: datetime,
    calculated_at: datetime,
) -> DailyTrendObservation:
    return DailyTrendObservation(
        observations=tuple(
            observe(
                snapshot,
                spec,
                provenance,
                calendar,
                observed_session,
                as_of=as_of,
                calculated_at=calculated_at,
            )
            for spec in daily_trend_specs()
        )
    )
