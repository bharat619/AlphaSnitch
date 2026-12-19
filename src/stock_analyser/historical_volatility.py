"""Annualized daily historical volatility over retained split-adjusted closes."""

import hashlib
from datetime import date, datetime
from decimal import Decimal, localcontext
from fractions import Fraction
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, Field, TypeAdapter, model_validator

from stock_analyser.cache import digest
from stock_analyser.calendars import SessionCalendar
from stock_analyser.collection import encode
from stock_analyser.contracts import (
    Contract,
    FeedCoverage,
    Instrument,
    MarketContext,
    PriceBar,
    Text,
)
from stock_analyser.indicators import (
    BarReference,
    HistoricalVolatilitySpec,
    RollingPriceProvenance,
    RollingPriceSeries,
    _decimal_context,
    _observation_inputs,
)
from stock_analyser.persistence.records import SnapshotReference

Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
VolatilityValue = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]


class VolatilityProvenance(RollingPriceProvenance):
    """Snapshot-bound split adjustment and publication proofs."""


class VolatilitySeries(RollingPriceSeries):
    specification: HistoricalVolatilitySpec

    @property
    def identity(self) -> str:
        with localcontext(_decimal_context()):
            return super().identity


def declare_historical_volatility_series(
    instrument: Instrument,
    market: MarketContext,
    provider: str,
    feed: FeedCoverage,
    calendar: SessionCalendar,
    specification: HistoricalVolatilitySpec | None = None,
) -> VolatilitySeries:
    """Bind the intended daily series to its explicit annualization profile."""
    return VolatilitySeries(
        instrument=instrument,
        market=market,
        provider=provider,
        feed=feed,
        calendar_data_version=calendar.data_version(market, instrument.venue),
        specification=specification if specification is not None else HistoricalVolatilitySpec(),
    )


def _calculate(prices: tuple[PriceBar, ...], spec: HistoricalVolatilitySpec) -> Decimal:
    closes = tuple(Fraction(bar.close) for bar in prices)
    ratios = tuple(end / start for start, end in zip(closes, closes[1:], strict=False))
    # Exact ratios guarantee zero dispersion even when their logarithms are irrational.
    if all(ratio == ratios[0] for ratio in ratios):
        return Decimal(0)
    profile = spec.annualization_profile
    assert profile is not None
    with localcontext(_decimal_context(spec.guard_digits)):
        returns = tuple(
            Fraction((Decimal(ratio.numerator) / Decimal(ratio.denominator)).ln())
            for ratio in ratios
        )
        mean = sum(returns, Fraction()) / spec.period
        variance = sum(((value - mean) ** 2 for value in returns), Fraction()) / (
            spec.period - spec.ddof
        )
        annualized = variance * profile.sessions_per_year
        volatility = (Decimal(annualized.numerator) / Decimal(annualized.denominator)).sqrt()
    with localcontext(_decimal_context(spec.digits)):
        return +volatility


def _consumed_window(
    series: VolatilitySeries,
    provenance: VolatilityProvenance,
    as_of: datetime,
    contributors: tuple[BarReference, ...],
) -> str:
    return digest(
        {
            "series": series.identity,
            "as_of": as_of.isoformat(),
            "adjustment_revision": provenance.adjustment_revision,
            "adjustment_verification_reference": provenance.adjustment_verification_reference,
            "inputs": [
                ref.model_dump(mode="json", exclude={"source_row", "source_sha256"})
                for ref in contributors
            ],
        }
    )


class VolatilityObservation(Contract):
    series: VolatilitySeries
    series_sha256: Hash
    snapshot: SnapshotReference
    provenance: VolatilityProvenance
    provenance_sha256: Hash
    calendar_data_version: Text
    observed_session: date
    as_of: AwareDatetime
    calculated_at: AwareDatetime
    window_sessions: tuple[date, ...]
    contributors: tuple[BarReference, ...]
    consumed_window_sha256: Hash | None
    value: VolatilityValue | None
    available_at: AwareDatetime | None
    status: Literal["AVAILABLE", "UNAVAILABLE"]
    reasons: tuple[Text, ...]

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.series_sha256 != self.series.identity:
            raise ValueError("Volatility series hash mismatch")
        if self.provenance_sha256 != digest(self.provenance.model_dump(mode="json")):
            raise ValueError("Volatility provenance hash mismatch")
        if self.calculated_at < self.as_of:
            raise ValueError("Calculation precedes assessment cutoff")
        computed = (
            self.value,
            self.available_at,
            self.consumed_window_sha256,
        )
        if self.status == "UNAVAILABLE":
            if not self.reasons or any(item is not None for item in computed):
                raise ValueError("Unavailable Volatility requires reasons and no computed result")
            return self
        if self.reasons or any(item is None for item in computed):
            raise ValueError("Available Volatility requires complete results and no reasons")
        spec = self.series.specification
        meta = self.snapshot.metadata
        if (
            spec.profile_reason(self.series.market) is not None
            or not self.series.matches(meta)
            or self.provenance.snapshot_sha256 != self.snapshot.sha256
            or self.calendar_data_version != self.series.calendar_data_version
            or meta.timeframe != spec.timeframe
            or meta.adjustment != spec.price_basis
        ):
            raise ValueError(
                "Available Volatility requires compatible snapshot and series evidence"
            )
        sessions = self.window_sessions
        if (
            len(sessions) != spec.history_requirement.required_bars
            or sessions != tuple(sorted(set(sessions)))
            or sessions[-1] != self.observed_session
            or tuple(ref.session for ref in self.contributors) != sessions
        ):
            raise ValueError("Volatility requires the complete ordered window ending at assessment")
        if (
            self.available_at != max(ref.first_proven_at for ref in self.contributors)
            or self.available_at > self.as_of
        ):
            raise ValueError(
                "Volatility availability differs from its supporting input availability"
            )
        if self.consumed_window_sha256 != _consumed_window(
            self.series, self.provenance, self.as_of, self.contributors
        ):
            raise ValueError("Volatility window hash mismatch")
        return self

    def semantic_bytes(self) -> bytes:
        """All assessment evidence except the reproducible calculation time."""
        with localcontext(_decimal_context()):
            return encode(self.model_dump(mode="json", exclude={"calculated_at"}))

    @property
    def identity(self) -> str:
        return hashlib.sha256(self.semantic_bytes()).hexdigest()


def observe_historical_volatility(
    snapshot: SnapshotReference,
    series: VolatilitySeries,
    provenance: VolatilityProvenance,
    calendar: SessionCalendar,
    observed_session: date,
    *,
    as_of: datetime,
    calculated_at: datetime,
) -> VolatilityObservation:
    """Authenticate and evaluate the rolling window ending at the assessed session."""
    as_of = TypeAdapter(AwareDatetime).validate_python(as_of)
    calculated_at = TypeAdapter(AwareDatetime).validate_python(calculated_at)
    with localcontext(_decimal_context()):
        inputs = _observation_inputs(
            snapshot,
            series.specification,
            provenance,
            calendar,
            observed_session,
            as_of=as_of,
        )
    reasons = inputs.reasons
    if not series.matches(snapshot.metadata):
        reasons.append("INCOMPATIBLE_SERIES_IDENTITY")
    if inputs.calendar_data_version != series.calendar_data_version:
        reasons.append("INCOMPATIBLE_CALENDAR_VERSION")
    profile_reason = series.specification.profile_reason(series.market)
    if profile_reason is not None:
        reasons.append(profile_reason)
    value = available_at = consumed_window_sha256 = None
    if not reasons:
        value = _calculate(
            tuple(inputs.prices[day] for day in inputs.window_sessions), series.specification
        )
        available_at = inputs.available_at
        consumed_window_sha256 = _consumed_window(series, provenance, as_of, inputs.contributors)
    return VolatilityObservation(
        series=series,
        series_sha256=series.identity,
        snapshot=snapshot,
        provenance=provenance,
        provenance_sha256=digest(provenance.model_dump(mode="json")),
        calendar_data_version=inputs.calendar_data_version,
        observed_session=observed_session,
        as_of=as_of,
        calculated_at=calculated_at,
        window_sessions=inputs.window_sessions,
        contributors=inputs.contributors,
        consumed_window_sha256=consumed_window_sha256,
        value=value,
        available_at=available_at,
        status="UNAVAILABLE" if reasons else "AVAILABLE",
        reasons=tuple(dict.fromkeys(reasons)),
    )


def replay_historical_volatility(
    observation: VolatilityObservation,
    calendar: SessionCalendar,
    *,
    calculated_at: datetime,
) -> VolatilityObservation:
    """Recompute from the retained chain and compare the full semantic record."""
    replay = observe_historical_volatility(
        observation.snapshot,
        observation.series,
        observation.provenance,
        calendar,
        observation.observed_session,
        as_of=observation.as_of,
        calculated_at=calculated_at,
    )
    if replay.semantic_bytes() != observation.semantic_bytes():
        raise ValueError("Volatility observation differs from authenticated evidence replay")
    return replay
