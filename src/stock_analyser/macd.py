"""Fixed-anchor daily MACD observations over retained split-adjusted closes."""

import hashlib
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from fractions import Fraction
from itertools import accumulate, islice
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, Field, TypeAdapter, model_validator

from stock_analyser.cache import digest
from stock_analyser.calendars import SessionCalendar
from stock_analyser.collection import encode
from stock_analyser.contracts import (
    Contract,
    FeedCoverage,
    HistoryRequirement,
    Instrument,
    MarketContext,
    Text,
)
from stock_analyser.ema import (
    EMAProvenance,
    FixedAnchorPriceSeries,
    Hash,
    _consumed_prefix,
    _ema_states,
    _fixed_close_evidence,
    _fixed_price_labels,
    canonical_ema,
)
from stock_analyser.indicators import (
    EMASpec,
    MACDFeature,
    MACDSpec,
    SMAObservation,
    SMASpec,
    _decimal,
    daily_macd_specs,
)
from stock_analyser.persistence.records import SnapshotReference

SignedValue = Annotated[Decimal, Field(allow_inf_nan=False)]
_EMA_LIMITS = EMASpec(period=12)


class MACDSeries(FixedAnchorPriceSeries):
    specifications: tuple[MACDSpec, MACDSpec, MACDSpec] = daily_macd_specs()

    @model_validator(mode="after")
    def complete(self) -> Self:
        if self.specifications != daily_macd_specs():
            raise ValueError("MACD series requires line, signal and histogram specifications")
        return self


def declare_macd_series(
    instrument: Instrument,
    market: MarketContext,
    provider: str,
    feed: FeedCoverage,
    calendar: SessionCalendar,
    *,
    anchor_session: date,
) -> MACDSeries:
    """Pin a shared first session for the daily fast and slow EMAs."""
    series = MACDSeries(
        instrument=instrument,
        market=market,
        provider=provider,
        feed=feed,
        calendar_data_version=calendar.data_version(market, instrument.venue),
        anchor_session=anchor_session,
    )
    _fixed_price_labels(series, calendar, anchor_session, _EMA_LIMITS.max_bars)
    return series


def macd_history_requirement(
    series: MACDSeries,
    calendar: SessionCalendar,
    observed_session: date,
    *,
    feature_id: MACDFeature = "macd_histogram",
) -> HistoryRequirement:
    """Resolve a component's daily minimum, expanding to retain its whole anchor."""
    labels = _fixed_price_labels(series, calendar, observed_session, _EMA_LIMITS.max_bars)
    spec = MACDSpec(feature_id=feature_id)
    requirement = spec.history_requirement
    return requirement.model_copy(
        update={"minimum_bars": max(requirement.minimum_bars, len(labels))}
    )


class MACDLineInputs(Contract):
    fast_ema: SignedValue
    fast_seed_session: date
    slow_ema: SignedValue
    slow_seed_session: date


class MACDSignalInput(Contract):
    session: date
    macd: SignedValue
    available_at: AwareDatetime


class MACDHistogramInputs(Contract):
    macd: SignedValue
    signal: SignedValue


class MACDComponent(Contract):
    specification: MACDSpec
    value: SignedValue | None = None
    available_at: AwareDatetime | None = None
    status: Literal["AVAILABLE", "UNAVAILABLE"]
    reasons: tuple[Text, ...] = ()

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.status == "AVAILABLE":
            if self.value is None or self.available_at is None or self.reasons:
                raise ValueError("Available MACD component requires a value and availability")
        elif self.value is not None or self.available_at is not None or not self.reasons:
            raise ValueError("Unavailable MACD component requires reasons and no value")
        return self


class MACDLine(MACDComponent):
    inputs: MACDLineInputs | None = None


class MACDSignal(MACDComponent):
    inputs: tuple[MACDSignalInput, ...] = ()


class MACDHistogram(MACDComponent):
    inputs: MACDHistogramInputs | None = None


class MACDObservation(Contract):
    series: MACDSeries
    series_sha256: Hash
    snapshot: SnapshotReference
    provenance: EMAProvenance
    provenance_sha256: Hash
    observed_session: date
    as_of: AwareDatetime
    calculated_at: AwareDatetime
    constituent_evidence: SMAObservation | None
    consumed_prefix_sha256: Hash | None
    macd: MACDLine
    signal: MACDSignal
    histogram: MACDHistogram

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.series_sha256 != self.series.identity:
            raise ValueError("MACD series hash mismatch")
        if self.provenance_sha256 != digest(self.provenance.model_dump(mode="json")):
            raise ValueError("MACD provenance hash mismatch")
        if self.calculated_at < self.as_of:
            raise ValueError("Calculation precedes assessment cutoff")
        line, signal, histogram = self.macd, self.signal, self.histogram
        components = (line, signal, histogram)
        if tuple(part.specification for part in components) != self.series.specifications:
            raise ValueError("MACD component specifications differ from the declared series")
        if any((part.status == "AVAILABLE") != bool(part.inputs) for part in components):
            raise ValueError("MACD component inputs must correspond to available state")
        if line.status == "UNAVAILABLE":
            if self.consumed_prefix_sha256 is not None or any(
                part.status == "AVAILABLE" for part in (signal, histogram)
            ):
                raise ValueError("MACD dependencies require an available line")
            return self
        evidence = self.constituent_evidence
        spec = line.specification
        if (
            self.consumed_prefix_sha256 is None
            or evidence is None
            or evidence.status != "AVAILABLE"
            or line.available_at != evidence.available_at
            or line.available_at > self.as_of
        ):
            raise ValueError("Available MACD requires validated price evidence")
        labels = evidence.window_sessions
        if (
            len(labels) < spec.slow_period
            or labels[0] != self.series.anchor_session
            or labels[-1] != self.observed_session
            or line.inputs.fast_seed_session != labels[spec.fast_period - 1]
            or line.inputs.slow_seed_session != labels[spec.slow_period - 1]
            or evidence.specification != SMASpec(period=len(labels))
            or evidence.instrument != self.series.instrument
            or evidence.market != self.series.market
            or evidence.provider != self.series.provider
            or evidence.feed != self.series.feed
            or evidence.price_basis != spec.price_basis
            or evidence.calendar_data_version != self.series.calendar_data_version
            or evidence.snapshot_sha256 != self.snapshot.sha256
            or evidence.snapshot_id != self.snapshot.metadata.snapshot_id
            or self.provenance.snapshot_sha256 != self.snapshot.sha256
            or evidence.provenance != self.provenance.price_provenance
            or evidence.observed_session != self.observed_session
            or evidence.as_of != self.as_of
            or evidence.calculated_at != self.calculated_at
        ):
            raise ValueError("MACD state differs from its price evidence")
        signal_labels = labels[spec.slow_period - 1 :]
        ready = len(signal_labels) >= spec.signal_period
        if any((part.status == "AVAILABLE") != ready for part in (signal, histogram)):
            raise ValueError("MACD signal and histogram availability differs from seed history")
        if ready and (
            tuple(item.session for item in signal.inputs) != signal_labels
            or signal.inputs[-1].macd != line.value
            or signal.inputs[-1].available_at != line.available_at
            or signal.available_at != line.available_at
            or histogram.available_at != line.available_at
            or histogram.inputs.macd != line.value
            or histogram.inputs.signal != signal.value
        ):
            raise ValueError("MACD signal or histogram differs from its dependencies")
        return self

    def semantic_bytes(self) -> bytes:
        return encode(
            self.model_dump(
                mode="json",
                exclude={"calculated_at": True, "constituent_evidence": {"calculated_at"}},
            )
        )

    @property
    def identity(self) -> str:
        return hashlib.sha256(self.semantic_bytes()).hexdigest()


@dataclass(frozen=True)
class _MACDValues:
    fast: Decimal
    slow: Decimal
    line: tuple[Decimal, ...]
    signal: Decimal | None
    histogram: Decimal | None


def _difference(left: Decimal, right: Decimal) -> Decimal:
    return _decimal(Fraction(left) - Fraction(right))


def _calculate_macd(
    closes: tuple[Decimal, ...], *, fast_period: int, slow_period: int, signal_period: int
) -> _MACDValues:
    """Traverse each EMA once over the already validated, sufficiently long prefix."""
    fast_states = islice(_ema_states(closes, fast_period), slow_period - fast_period, None)
    slow_states = _ema_states(closes, slow_period)
    line = []
    for fast, slow in zip(fast_states, slow_states, strict=True):
        line.append(_difference(fast, slow))
    signal = canonical_ema(line, signal_period)
    histogram = None if signal is None else _difference(line[-1], signal)
    return _MACDValues(fast, slow, tuple(line), signal, histogram)


def observe_macd(
    snapshot: SnapshotReference,
    series: MACDSeries,
    provenance: EMAProvenance,
    calendar: SessionCalendar,
    observed_session: date,
    *,
    as_of: datetime,
    calculated_at: datetime,
) -> MACDObservation:
    """Compute the three components from the same authenticated daily prefix."""
    as_of = TypeAdapter(AwareDatetime).validate_python(as_of)
    calculated_at = TypeAdapter(AwareDatetime).validate_python(calculated_at)
    line_spec, signal_spec, histogram_spec = series.specifications
    fixed = _fixed_close_evidence(
        snapshot,
        series,
        provenance,
        calendar,
        observed_session,
        as_of=as_of,
        calculated_at=calculated_at,
        limits=_EMA_LIMITS,
        minimum_bars=line_spec.slow_period,
    )
    evidence = fixed.observation
    values = prefix = None
    reasons = fixed.reasons
    if fixed.closes:
        assert evidence is not None
        values = _calculate_macd(
            fixed.closes,
            fast_period=line_spec.fast_period,
            slow_period=line_spec.slow_period,
            signal_period=line_spec.signal_period,
        )
        prefix = _consumed_prefix(series, provenance, evidence)
    line_reasons = signal_reasons = reasons
    if fixed.labels:
        if len(fixed.labels) < line_spec.history_requirement.required_bars:
            line_reasons += ("INSUFFICIENT_SEED_HISTORY",)
        if len(fixed.labels) < signal_spec.history_requirement.required_bars:
            signal_reasons += ("INSUFFICIENT_SIGNAL_HISTORY",)
    if values is None:
        line = MACDLine(specification=line_spec, status="UNAVAILABLE", reasons=line_reasons)
    else:
        assert evidence is not None
        line = MACDLine(
            specification=line_spec,
            status="AVAILABLE",
            value=values.line[-1],
            available_at=evidence.available_at,
            inputs=MACDLineInputs(
                fast_ema=values.fast,
                fast_seed_session=fixed.labels[line_spec.fast_period - 1],
                slow_ema=values.slow,
                slow_seed_session=fixed.labels[line_spec.slow_period - 1],
            ),
        )
    if values is None or values.signal is None:
        signal = MACDSignal(specification=signal_spec, status="UNAVAILABLE", reasons=signal_reasons)
        histogram = MACDHistogram(
            specification=histogram_spec, status="UNAVAILABLE", reasons=signal_reasons
        )
    else:
        assert evidence is not None
        start = line_spec.slow_period - 1
        proven = accumulate((row.first_proven_at for row in evidence.contributors), max)
        signal = MACDSignal(
            specification=signal_spec,
            status="AVAILABLE",
            value=values.signal,
            available_at=evidence.available_at,
            inputs=tuple(
                MACDSignalInput(session=session, macd=value, available_at=when)
                for session, value, when in zip(
                    fixed.labels[start:], values.line, islice(proven, start, None), strict=True
                )
            ),
        )
        histogram = MACDHistogram(
            specification=histogram_spec,
            status="AVAILABLE",
            value=values.histogram,
            available_at=evidence.available_at,
            inputs=MACDHistogramInputs(macd=values.line[-1], signal=values.signal),
        )
    return MACDObservation(
        series=series,
        series_sha256=series.identity,
        snapshot=snapshot,
        provenance=provenance,
        provenance_sha256=digest(provenance.model_dump(mode="json")),
        observed_session=observed_session,
        as_of=as_of,
        calculated_at=calculated_at,
        constituent_evidence=evidence,
        consumed_prefix_sha256=prefix,
        macd=line,
        signal=signal,
        histogram=histogram,
    )


def replay_macd(
    observation: MACDObservation,
    calendar: SessionCalendar,
    *,
    calculated_at: datetime,
) -> MACDObservation:
    """Reproduce all components from retained evidence and authenticate their states."""
    replay = observe_macd(
        observation.snapshot,
        observation.series,
        observation.provenance,
        calendar,
        observation.observed_session,
        as_of=observation.as_of,
        calculated_at=calculated_at,
    )
    if replay.semantic_bytes() != observation.semantic_bytes():
        raise ValueError("MACD observation differs from authenticated evidence replay")
    return replay
