"""Rolling daily stochastic observations over retained split-adjusted HLC."""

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
    RollingPriceProvenance,
    RollingPriceSeries,
    StochasticSpec,
    _decimal,
    _decimal_context,
    _observation_inputs,
    daily_stochastic_specs,
)
from stock_analyser.persistence.records import SnapshotReference

Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
StochasticValue = Annotated[Decimal, Field(ge=0, le=100, allow_inf_nan=False)]
Price = Annotated[Decimal, Field(gt=0, allow_inf_nan=False)]


class StochasticProvenance(RollingPriceProvenance):
    """Snapshot-bound adjustment revision and audit references."""


class StochasticSeries(RollingPriceSeries):
    specifications: tuple[StochasticSpec, StochasticSpec, StochasticSpec] = daily_stochastic_specs()

    @model_validator(mode="after")
    def complete(self) -> Self:
        if self.specifications != daily_stochastic_specs():
            raise ValueError("Stochastic series requires raw K, slow K and slow D specifications")
        return self


def declare_stochastic_series(
    instrument: Instrument,
    market: MarketContext,
    provider: str,
    feed: FeedCoverage,
    calendar: SessionCalendar,
) -> StochasticSeries:
    """Declare the identity of the daily slow 14/3/3 series before assessment."""
    return StochasticSeries(
        instrument=instrument,
        market=market,
        provider=provider,
        feed=feed,
        calendar_data_version=calendar.data_version(market, instrument.venue),
    )


class StochasticRawInput(Contract):
    session: date
    lowest_low: Price
    highest_high: Price
    close: Price
    value: StochasticValue | None


class StochasticSlowKInput(Contract):
    session: date
    value: StochasticValue | None


class StochasticComponent(Contract):
    specification: StochasticSpec
    window_sessions: tuple[date, ...]
    contributors: tuple[BarReference, ...]
    raw_k_inputs: tuple[StochasticRawInput, ...] = ()
    slow_k_inputs: tuple[StochasticSlowKInput, ...] = ()
    consumed_window_sha256: Hash | None = None
    value: StochasticValue | None = None
    available_at: AwareDatetime | None = None
    status: Literal["AVAILABLE", "UNAVAILABLE"]
    reasons: tuple[Text, ...] = ()

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.status == "AVAILABLE":
            if self.value is None or self.available_at is None or self.reasons:
                raise ValueError("Available stochastic component requires a value and availability")
        elif self.value is not None or self.available_at is not None or not self.reasons:
            raise ValueError("Unavailable stochastic component requires reasons and no value")
        if bool(self.raw_k_inputs) != (self.consumed_window_sha256 is not None):
            raise ValueError("Calculated stochastic inputs require a consumed window")
        if self.consumed_window_sha256 is None and (self.value is not None or self.slow_k_inputs):
            raise ValueError("Stochastic values require a consumed window")
        return self


def _consumed_window(
    series: StochasticSeries,
    spec: StochasticSpec,
    provenance: StochasticProvenance,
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


class StochasticObservation(Contract):
    series: StochasticSeries
    series_sha256: Hash
    snapshot: SnapshotReference
    provenance: StochasticProvenance
    provenance_sha256: Hash
    calendar_data_version: Text
    observed_session: date
    as_of: AwareDatetime
    calculated_at: AwareDatetime
    stochastic_raw_k: StochasticComponent
    stochastic_slow_k: StochasticComponent
    stochastic_slow_d: StochasticComponent

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.series_sha256 != self.series.identity:
            raise ValueError("Stochastic series hash mismatch")
        if self.provenance_sha256 != digest(self.provenance.model_dump(mode="json")):
            raise ValueError("Stochastic provenance hash mismatch")
        if self.calculated_at < self.as_of:
            raise ValueError("Calculation precedes assessment cutoff")
        components = (self.stochastic_raw_k, self.stochastic_slow_k, self.stochastic_slow_d)
        if tuple(part.specification for part in components) != self.series.specifications:
            raise ValueError("Stochastic component specifications differ from the declared series")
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
                raise ValueError("Calculated stochastic inputs require compatible evidence")
            if (
                len(labels) != spec.history_requirement.required_bars
                or labels != tuple(sorted(set(labels)))
                or labels[-1] != self.observed_session
                or tuple(row.session for row in part.contributors) != labels
                or tuple(item.session for item in part.raw_k_inputs)
                != labels[spec.range_period - 1 :]
            ):
                raise ValueError("Stochastic inputs require a complete ordered window")
            expected_slow_labels = (
                labels[spec.range_period + spec.slow_k_period - 2 :]
                if spec.feature_id == "stochastic_slow_d"
                else ()
            )
            if tuple(item.session for item in part.slow_k_inputs) != expected_slow_labels:
                raise ValueError("Stochastic slow K inputs differ from the completed windows")
            proven = max(row.first_proven_at for row in part.contributors)
            if proven > self.as_of or (part.value is not None and proven != part.available_at):
                raise ValueError("Stochastic availability differs from input availability")
            if part.consumed_window_sha256 != _consumed_window(
                self.series, spec, self.provenance, self.as_of, part.contributors
            ):
                raise ValueError("Stochastic window hash mismatch")
        return self

    def semantic_bytes(self) -> bytes:
        """All assessment evidence except the reproducible calculation time."""
        with localcontext(_decimal_context()):
            return encode(self.model_dump(mode="json", exclude={"calculated_at"}))

    @property
    def identity(self) -> str:
        return hashlib.sha256(self.semantic_bytes()).hexdigest()


def _raw_input(window: tuple[PriceBar, ...]) -> StochasticRawInput:
    low = min(bar.low for bar in window)
    high = max(bar.high for bar in window)
    close = window[-1].close
    value = (
        None
        if high == low
        else _decimal(100 * (Fraction(close) - Fraction(low)) / (Fraction(high) - Fraction(low)))
    )
    return StochasticRawInput(
        session=window[-1].session, lowest_low=low, highest_high=high, close=close, value=value
    )


def _smooth(values: tuple[Decimal | None, ...]) -> Decimal | None:
    terms = tuple(Fraction(value) for value in values if value is not None)
    return _decimal(sum(terms, Fraction()) / len(terms)) if len(terms) == len(values) else None


def _calculate(
    prices: tuple[PriceBar, ...], spec: StochasticSpec
) -> tuple[tuple[StochasticRawInput, ...], tuple[StochasticSlowKInput, ...], Decimal | None]:
    period = spec.range_period
    raw = tuple(_raw_input(prices[end - period : end]) for end in range(period, len(prices) + 1))
    if spec.feature_id == "stochastic_raw_k":
        return raw, (), raw[-1].value
    k_period = spec.slow_k_period
    slow = tuple(
        StochasticSlowKInput(
            session=raw[end - 1].session,
            value=_smooth(tuple(item.value for item in raw[end - k_period : end])),
        )
        for end in range(k_period, len(raw) + 1)
    )
    if spec.feature_id == "stochastic_slow_k":
        return raw, (), slow[-1].value
    return raw, slow, _smooth(tuple(item.value for item in slow))


def observe_stochastic(
    snapshot: SnapshotReference,
    series: StochasticSeries,
    provenance: StochasticProvenance,
    calendar: SessionCalendar,
    observed_session: date,
    *,
    as_of: datetime,
    calculated_at: datetime,
) -> StochasticObservation:
    """Independently authenticate and evaluate the three trailing daily windows."""
    as_of = TypeAdapter(AwareDatetime).validate_python(as_of)
    calculated_at = TypeAdapter(AwareDatetime).validate_python(calculated_at)
    compatible_series = series.matches(snapshot.metadata)
    parts = []
    with localcontext(_decimal_context()):
        for spec in series.specifications:
            inputs = _observation_inputs(
                snapshot, spec, provenance, calendar, observed_session, as_of=as_of
            )
            reasons = inputs.reasons
            if not compatible_series:
                reasons.append("INCOMPATIBLE_SERIES_IDENTITY")
            if inputs.calendar_data_version != series.calendar_data_version:
                reasons.append("INCOMPATIBLE_CALENDAR_VERSION")
            raw = slow = ()
            value = available_at = window_hash = None
            if not reasons:
                prices = tuple(inputs.prices[day] for day in inputs.window_sessions)
                raw, slow, value = _calculate(prices, spec)
                window_hash = _consumed_window(series, spec, provenance, as_of, inputs.contributors)
                if value is None:
                    reasons.append("ZERO_RANGE")
                else:
                    available_at = inputs.available_at
            parts.append(
                StochasticComponent(
                    specification=spec,
                    window_sessions=inputs.window_sessions,
                    contributors=inputs.contributors,
                    raw_k_inputs=raw,
                    slow_k_inputs=slow,
                    consumed_window_sha256=window_hash,
                    value=value,
                    available_at=available_at,
                    status="UNAVAILABLE" if reasons else "AVAILABLE",
                    reasons=tuple(dict.fromkeys(reasons)),
                )
            )
    raw_k, slow_k, slow_d = parts
    return StochasticObservation(
        series=series,
        series_sha256=series.identity,
        snapshot=snapshot,
        provenance=provenance,
        provenance_sha256=digest(provenance.model_dump(mode="json")),
        calendar_data_version=inputs.calendar_data_version,
        observed_session=observed_session,
        as_of=as_of,
        calculated_at=calculated_at,
        stochastic_raw_k=raw_k,
        stochastic_slow_k=slow_k,
        stochastic_slow_d=slow_d,
    )


def replay_stochastic(
    observation: StochasticObservation,
    calendar: SessionCalendar,
    *,
    calculated_at: datetime,
) -> StochasticObservation:
    """Recalculate from the retained source chain and compare the full semantic record."""
    replay = observe_stochastic(
        observation.snapshot,
        observation.series,
        observation.provenance,
        calendar,
        observation.observed_session,
        as_of=observation.as_of,
        calculated_at=calculated_at,
    )
    if replay.semantic_bytes() != observation.semantic_bytes():
        raise ValueError("Stochastic observation differs from authenticated evidence replay")
    return replay
