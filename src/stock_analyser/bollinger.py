"""Daily Bollinger observations over retained split-adjusted closes."""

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
    BollingerSpec,
    RollingPriceProvenance,
    RollingPriceSeries,
    _decimal,
    _decimal_context,
    _observation_inputs,
    daily_bollinger_specs,
)
from stock_analyser.persistence.records import SnapshotReference

Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
BollingerValue = Annotated[Decimal, Field(allow_inf_nan=False)]


class BollingerProvenance(RollingPriceProvenance):
    """Snapshot-bound adjustment revision and audit references."""


class BollingerSeries(RollingPriceSeries):
    specifications: tuple[
        BollingerSpec, BollingerSpec, BollingerSpec, BollingerSpec, BollingerSpec
    ] = daily_bollinger_specs()

    @model_validator(mode="after")
    def complete(self) -> Self:
        if self.specifications != daily_bollinger_specs():
            raise ValueError("Bollinger series requires all five daily Bollinger specifications")
        return self

    @property
    def identity(self) -> str:
        # Instrument increments may use Decimal scientific notation in JSON.
        # Use the same canonical context for creation and replay validation.
        with localcontext(_decimal_context()):
            return super().identity


def declare_bollinger_series(
    instrument: Instrument,
    market: MarketContext,
    provider: str,
    feed: FeedCoverage,
    calendar: SessionCalendar,
) -> BollingerSeries:
    """Declare the identity of the daily SMA20 ± 2σ series before assessment."""
    return BollingerSeries(
        instrument=instrument,
        market=market,
        provider=provider,
        feed=feed,
        calendar_data_version=calendar.data_version(market, instrument.venue),
    )


class BollingerComponent(Contract):
    specification: BollingerSpec
    window_sessions: tuple[date, ...]
    contributors: tuple[BarReference, ...]
    consumed_window_sha256: Hash | None = None
    value: BollingerValue | None = None
    available_at: AwareDatetime | None = None
    status: Literal["AVAILABLE", "UNAVAILABLE"]
    reasons: tuple[Text, ...] = ()

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.status == "AVAILABLE":
            if self.value is None or self.available_at is None or self.reasons:
                raise ValueError("Available bollinger component requires a value and availability")
        elif self.value is not None or self.available_at is not None or not self.reasons:
            raise ValueError("Unavailable bollinger component requires reasons and no value")
        if self.value is not None and self.consumed_window_sha256 is None:
            raise ValueError("Bollinger values require a consumed window")
        return self


def _consumed_window(
    series: BollingerSeries,
    spec: BollingerSpec,
    provenance: BollingerProvenance,
    as_of: datetime,
    contributors: tuple[BarReference, ...],
) -> str:
    return digest(
        {
            "series": series.identity,
            "feature_id": spec.feature_id,
            "as_of": as_of.isoformat(),
            "adjustment_revision": provenance.adjustment_revision,
            "adjustment_verification_reference": provenance.adjustment_verification_reference,
            "inputs": [
                row.model_dump(mode="json", exclude={"source_row", "source_sha256"})
                for row in contributors
            ],
        }
    )


class BollingerObservation(Contract):
    series: BollingerSeries
    series_sha256: Hash
    snapshot: SnapshotReference
    provenance: BollingerProvenance
    provenance_sha256: Hash
    calendar_data_version: Text
    observed_session: date
    as_of: AwareDatetime
    calculated_at: AwareDatetime
    bollinger_lower: BollingerComponent
    bollinger_middle: BollingerComponent
    bollinger_upper: BollingerComponent
    bollinger_width: BollingerComponent
    bollinger_position: BollingerComponent

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.series_sha256 != self.series.identity:
            raise ValueError("Bollinger series hash mismatch")
        if self.provenance_sha256 != digest(self.provenance.model_dump(mode="json")):
            raise ValueError("Bollinger provenance hash mismatch")
        if self.calculated_at < self.as_of:
            raise ValueError("Calculation precedes assessment cutoff")
        components = (
            self.bollinger_lower,
            self.bollinger_middle,
            self.bollinger_upper,
            self.bollinger_width,
            self.bollinger_position,
        )
        if tuple(part.specification for part in components) != self.series.specifications:
            raise ValueError("Bollinger component specifications differ from the declared series")
        meta = self.snapshot.metadata
        for part in components:
            if part.consumed_window_sha256 is None:
                continue
            spec = part.specification
            labels = part.window_sessions
            if (
                not self.series.matches(meta)
                or self.provenance.snapshot_sha256 != self.snapshot.sha256
                or self.calendar_data_version != self.series.calendar_data_version
                or meta.timeframe != spec.timeframe
                or meta.adjustment != spec.price_basis
            ):
                raise ValueError("Calculated bollinger inputs require compatible evidence")
            if (
                len(labels) != spec.history_requirement.required_bars
                or labels != tuple(sorted(set(labels)))
                or labels[-1] != self.observed_session
                or tuple(row.session for row in part.contributors) != labels
            ):
                raise ValueError("Bollinger inputs require a complete ordered window")
            proven = max(row.first_proven_at for row in part.contributors)
            if proven > self.as_of or (part.value is not None and proven != part.available_at):
                raise ValueError("Bollinger availability differs from input availability")
            if part.consumed_window_sha256 != _consumed_window(
                self.series, spec, self.provenance, self.as_of, part.contributors
            ):
                raise ValueError("Bollinger window hash mismatch")
        return self

    def semantic_bytes(self) -> bytes:
        """All assessment evidence except the reproducible calculation time."""
        with localcontext(_decimal_context()):
            return encode(self.model_dump(mode="json", exclude={"calculated_at"}))

    @property
    def identity(self) -> str:
        return hashlib.sha256(self.semantic_bytes()).hexdigest()


def _calculate(prices: tuple[PriceBar, ...]) -> tuple[Decimal | None, ...]:
    closes = tuple(Fraction(bar.close) for bar in prices)
    mean = sum(closes, Fraction()) / len(closes)
    variance = sum(((close - mean) ** 2 for close in closes), Fraction()) / len(closes)
    with localcontext(_decimal_context()):
        sigma = Fraction(_decimal(variance).sqrt())
    lower = mean - 2 * sigma
    upper = mean + 2 * sigma
    spread = 4 * sigma
    return (
        _decimal(lower),
        _decimal(mean),
        _decimal(upper),
        _decimal(spread / mean) if mean else None,
        _decimal((closes[-1] - lower) / spread) if spread else None,
    )


def observe_bollinger(
    snapshot: SnapshotReference,
    series: BollingerSeries,
    provenance: BollingerProvenance,
    calendar: SessionCalendar,
    observed_session: date,
    *,
    as_of: datetime,
    calculated_at: datetime,
) -> BollingerObservation:
    """Authenticate the common trailing daily window and evaluate all five components."""
    as_of = TypeAdapter(AwareDatetime).validate_python(as_of)
    calculated_at = TypeAdapter(AwareDatetime).validate_python(calculated_at)
    compatible_series = series.matches(snapshot.metadata)
    parts = []
    with localcontext(_decimal_context()):
        inputs = _observation_inputs(
            snapshot, series.specifications[0], provenance, calendar, observed_session, as_of=as_of
        )
        reasons = inputs.reasons
        if not compatible_series:
            reasons.append("INCOMPATIBLE_SERIES_IDENTITY")
        if inputs.calendar_data_version != series.calendar_data_version:
            reasons.append("INCOMPATIBLE_CALENDAR_VERSION")
        values = (
            _calculate(tuple(inputs.prices[day] for day in inputs.window_sessions))
            if not reasons
            else (None,) * len(series.specifications)
        )
        for spec, value in zip(series.specifications, values, strict=True):
            component_reasons = list(reasons)
            window_hash = available_at = None
            if not reasons:
                window_hash = _consumed_window(series, spec, provenance, as_of, inputs.contributors)
                if value is None:
                    component_reasons.append(
                        "ZERO_MIDDLE" if spec.feature_id == "bollinger_width" else "ZERO_RANGE"
                    )
                else:
                    available_at = inputs.available_at
            parts.append(
                BollingerComponent(
                    specification=spec,
                    window_sessions=inputs.window_sessions,
                    contributors=inputs.contributors,
                    consumed_window_sha256=window_hash,
                    value=value,
                    available_at=available_at,
                    status="UNAVAILABLE" if component_reasons else "AVAILABLE",
                    reasons=tuple(dict.fromkeys(component_reasons)),
                )
            )
    lower, middle, upper, width, position = parts
    return BollingerObservation(
        series=series,
        series_sha256=series.identity,
        snapshot=snapshot,
        provenance=provenance,
        provenance_sha256=digest(provenance.model_dump(mode="json")),
        calendar_data_version=inputs.calendar_data_version,
        observed_session=observed_session,
        as_of=as_of,
        calculated_at=calculated_at,
        bollinger_lower=lower,
        bollinger_middle=middle,
        bollinger_upper=upper,
        bollinger_width=width,
        bollinger_position=position,
    )


def replay_bollinger(
    observation: BollingerObservation,
    calendar: SessionCalendar,
    *,
    calculated_at: datetime,
) -> BollingerObservation:
    """Recalculate from the retained source chain and compare the full semantic record."""
    replay = observe_bollinger(
        observation.snapshot,
        observation.series,
        observation.provenance,
        calendar,
        observation.observed_session,
        as_of=observation.as_of,
        calculated_at=calculated_at,
    )
    if replay.semantic_bytes() != observation.semantic_bytes():
        raise ValueError("Bollinger observation differs from authenticated evidence replay")
    return replay
