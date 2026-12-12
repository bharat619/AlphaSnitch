"""Fixed-anchor daily exponential moving averages over retained price evidence."""

import hashlib
import json
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from fractions import Fraction
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, Field, TypeAdapter, model_validator

from stock_analyser.cache import digest, load_snapshot, verified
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
from stock_analyser.indicators import (
    EMASpec,
    FixedPriceWindow,
    InputProvenance,
    RSISpec,
    SMAObservation,
    SMASpec,
    _decimal,
    _decimal_context,
    observe,
)
from stock_analyser.persistence.records import SnapshotReference

Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
EMAValue = Annotated[Decimal, Field(gt=0, allow_inf_nan=False)]
_MAX_WORKING_EXPONENT_SPAN = 10_000
_UNSCALED_EXPONENT_LIMIT = 1_000


class EMAProvenance(InputProvenance):
    """Snapshot-bound split-adjustment revision and its audit reference."""

    adjustment_revision: Text
    adjustment_verification_reference: Text

    @property
    def price_provenance(self) -> InputProvenance:
        return InputProvenance.model_validate(
            self.model_dump(include=set(InputProvenance.model_fields))
        )


class FixedAnchorPriceSeries(Contract):
    instrument: Instrument
    market: MarketContext
    provider: Text
    feed: FeedCoverage
    calendar_data_version: Text
    anchor_session: date

    @model_validator(mode="after")
    def compatible_instrument(self) -> Self:
        self.market.validate_instrument(self.instrument)
        return self

    @property
    def identity(self) -> str:
        return digest(self.model_dump(mode="json"))


class EMASeries(FixedAnchorPriceSeries):
    specification: EMASpec


def declare_ema_series(
    instrument: Instrument,
    market: MarketContext,
    provider: str,
    feed: FeedCoverage,
    calendar: SessionCalendar,
    specification: EMASpec,
    *,
    anchor_session: date,
) -> EMASeries:
    """Bind the caller's explicit first input session before loading any prices."""
    series = EMASeries(
        specification=specification,
        instrument=instrument,
        market=market,
        provider=provider,
        feed=feed,
        calendar_data_version=calendar.data_version(market, instrument.venue),
        anchor_session=anchor_session,
    )
    _fixed_price_labels(series, calendar, anchor_session, specification.max_bars)
    return series


def _fixed_price_labels(
    series: FixedAnchorPriceSeries,
    calendar: SessionCalendar,
    observed_session: date,
    max_bars: int,
) -> tuple[date, ...]:
    if observed_session < series.anchor_session:
        raise ValueError("Assessment precedes fixed anchor")
    current_version = calendar.data_version(series.market, series.instrument.venue)
    if current_version != series.calendar_data_version:
        raise ValueError("Calendar differs from series declaration")
    if (observed_session - series.anchor_session).days > 366 * 150:
        raise ValueError("History exceeds resource limits")
    sessions = calendar.schedule(
        series.market, series.instrument.venue, series.anchor_session, observed_session
    )
    labels = tuple(session.session for session in sessions)
    if (
        not labels
        or labels != tuple(sorted(set(labels)))
        or labels[0] != series.anchor_session
        or labels[-1] != observed_session
        or len(labels) > max_bars
    ):
        raise ValueError("Invalid or excessive fixed-anchor session history")
    return labels


def ema_history_requirement(
    series: EMASeries,
    calendar: SessionCalendar,
    observed_session: date,
) -> HistoryRequirement:
    """Keep the seed floor and expand requests to the entire anchored daily span."""
    labels = _fixed_price_labels(series, calendar, observed_session, series.specification.max_bars)
    return HistoryRequirement(
        timeframe=series.specification.timeframe,
        minimum_bars=max(series.specification.period, len(labels)),
        adjustment=series.specification.price_basis,
        warmup_bars=series.specification.warmup_bars,
    )


def _shift(value: Decimal, power: int) -> Decimal:
    if not value:
        return Decimal(0)
    sign, digits, exponent = value.as_tuple()
    return Decimal((sign, digits, exponent + power))


def _validate_ema_inputs(values: Sequence[Decimal], period: int) -> None:
    if type(period) is not int or period < 1:
        raise ValueError("EMA period must be a positive integer")
    if any(not isinstance(value, Decimal) or not value.is_finite() for value in values):
        raise ValueError("EMA inputs must be finite Decimals")


def _canonical_value(value: Decimal) -> Decimal:
    if not value:
        return Decimal(0)
    exponent = value.adjusted()
    if (
        abs(exponent) <= _UNSCALED_EXPONENT_LIMIT
        and abs(value.as_tuple().exponent) <= _UNSCALED_EXPONENT_LIMIT
    ):
        return _decimal(Fraction(value))
    return _shift(_decimal_context().plus(_shift(value, -exponent)), exponent)


def canonical_ema(values: Sequence[Decimal], period: int) -> Decimal | None:
    """Return the final EMA of an ordered series of finite signed decimal inputs."""
    _validate_ema_inputs(values, period)
    if len(values) < period:
        return None
    if period == 1:
        # Alpha is one, so only the final input can affect the output.
        return _canonical_value(values[-1])
    working_values, scale = _working_ema_inputs(values)
    result = None
    for state in _ema_recurrence(working_values, period):
        result = state
    assert result is not None
    # Intermediate states can exceed Decimal's representable magnitude after
    # rescaling, even when the final output is representable.
    return _shift(result, scale) if scale else result


def _ema_states(values: Sequence[Decimal], period: int) -> Iterator[Decimal]:
    """Yield canonical states from the seed onward for validated inputs and period."""
    if len(values) < period:
        return
    if period == 1:
        yield from map(_canonical_value, values)
        return
    working_values, scale = _working_ema_inputs(values)
    for state in _ema_recurrence(working_values, period):
        yield _shift(state, scale) if scale else state


def _working_ema_inputs(values: Sequence[Decimal]) -> tuple[Sequence[Decimal], int]:
    nonzero = tuple(value for value in values if value)
    highest_digit = max((value.adjusted() for value in nonzero), default=0)
    lowest_digit = min((value.as_tuple().exponent for value in nonzero), default=0)
    if highest_digit - lowest_digit > _MAX_WORKING_EXPONENT_SPAN:
        raise ValueError("EMA input exponent span exceeds the exact arithmetic resource limit")

    # A common power of ten preserves the recurrence and significant-digit rounding.
    # Shift the compact Decimal representations before converting them to integers.
    scale = 0
    if highest_digit > _UNSCALED_EXPONENT_LIMIT or lowest_digit < -_UNSCALED_EXPONENT_LIMIT:
        scale = highest_digit
        if scale:
            values = tuple(_shift(value, -scale) for value in values)
    return values, scale


def _ema_recurrence(values: Sequence[Decimal], period: int) -> Iterator[Decimal]:
    state = _decimal(sum((Fraction(value) for value in values[:period]), Fraction()) / period)
    alpha = Fraction(2, period + 1)
    yield state
    for value in values[period:]:
        previous = Fraction(state)
        state = _decimal(previous + alpha * (Fraction(value) - previous))
        yield state


class EMAObservation(Contract):
    series: EMASeries
    series_sha256: Hash
    snapshot: SnapshotReference
    provenance: EMAProvenance
    provenance_sha256: Hash
    observed_session: date
    as_of: AwareDatetime
    calculated_at: AwareDatetime
    constituent_evidence: SMAObservation | None
    consumed_prefix_sha256: Hash | None
    seed_session: date | None
    value: EMAValue | None
    available_at: AwareDatetime | None
    status: Literal["AVAILABLE", "UNAVAILABLE"]
    reasons: tuple[Text, ...]

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.series_sha256 != self.series.identity:
            raise ValueError("EMA series hash mismatch")
        if self.provenance_sha256 != digest(self.provenance.model_dump(mode="json")):
            raise ValueError("EMA provenance hash mismatch")
        if self.calculated_at < self.as_of:
            raise ValueError("Calculation precedes assessment cutoff")
        if self.status == "UNAVAILABLE":
            if not self.reasons or any(
                value is not None
                for value in (
                    self.value,
                    self.seed_session,
                    self.available_at,
                    self.consumed_prefix_sha256,
                )
            ):
                raise ValueError("Unavailable EMA requires reasons and no usable state")
            return self
        evidence = self.constituent_evidence
        if (
            self.reasons
            or evidence is None
            or evidence.status != "AVAILABLE"
            or self.value is None
            or self.consumed_prefix_sha256 is None
            or self.available_at is None
            or self.available_at > self.as_of
        ):
            raise ValueError("Available EMA requires validated state and evidence")
        labels = evidence.window_sessions
        period = self.series.specification.period
        if (
            len(labels) < period
            or labels[0] != self.series.anchor_session
            or labels[-1] != self.observed_session
            or self.seed_session != labels[period - 1]
            or evidence.specification != SMASpec(period=len(labels))
            or evidence.instrument != self.series.instrument
            or evidence.market != self.series.market
            or evidence.provider != self.series.provider
            or evidence.feed != self.series.feed
            or evidence.price_basis != self.series.specification.price_basis
            or evidence.calendar_data_version != self.series.calendar_data_version
            or evidence.snapshot_sha256 != self.snapshot.sha256
            or evidence.snapshot_id != self.snapshot.metadata.snapshot_id
            or self.provenance.snapshot_sha256 != self.snapshot.sha256
            or evidence.provenance != self.provenance.price_provenance
            or evidence.observed_session != self.observed_session
            or evidence.as_of != self.as_of
            or evidence.calculated_at != self.calculated_at
            or evidence.available_at != self.available_at
        ):
            raise ValueError("EMA state differs from its evidence")
        return self

    def semantic_bytes(self) -> bytes:
        return encode(
            self.model_dump(
                mode="json",
                exclude={
                    "calculated_at": True,
                    "constituent_evidence": {"calculated_at"},
                },
            )
        )

    @property
    def identity(self) -> str:
        return hashlib.sha256(self.semantic_bytes()).hexdigest()


@dataclass(frozen=True)
class _FixedCloseEvidence:
    labels: tuple[date, ...]
    observation: SMAObservation | None
    closes: tuple[Decimal, ...]
    reasons: tuple[str, ...]


def _fixed_close_evidence(
    snapshot: SnapshotReference,
    series: FixedAnchorPriceSeries,
    provenance: EMAProvenance,
    calendar: SessionCalendar,
    observed_session: date,
    *,
    as_of: datetime,
    calculated_at: datetime,
    limits: EMASpec | RSISpec,
    minimum_bars: int,
) -> _FixedCloseEvidence:
    """Validate the shared daily window before reading the authenticated close rows."""
    packet = load_snapshot(snapshot)
    meta = packet.metadata
    reasons = []
    evidence = None
    labels = ()
    closes = ()
    if (
        meta.instrument != series.instrument
        or meta.market != series.market
        or meta.feed != series.feed
        or any(source.provider != series.provider for source in meta.sources)
    ):
        reasons.append("INCOMPATIBLE_SERIES_IDENTITY")
    if provenance.snapshot_sha256 != snapshot.sha256:
        reasons.append("INCOMPATIBLE_PROVENANCE")
    try:
        labels = _fixed_price_labels(series, calendar, observed_session, limits.max_bars)
    except (ValueError, KeyError, OverflowError):
        reasons.append("INVALID_ANCHOR_OR_CALENDAR")
    if labels and not reasons:
        evidence = observe(
            snapshot,
            SMASpec(period=len(labels)),
            provenance.price_provenance,
            calendar,
            observed_session,
            as_of=as_of,
            calculated_at=calculated_at,
            fixed_window=FixedPriceWindow(
                series.anchor_session, limits.max_input_digits, limits.max_abs_exponent
            ),
        )
        assert isinstance(evidence, SMAObservation)
        reasons.extend(evidence.reasons)
        if evidence.window_sessions != labels:
            reasons.append("INCOMPATIBLE_ANCHOR_HISTORY")
    if not reasons and len(labels) >= minimum_bars:
        assert evidence is not None
        source = next(source for source in meta.sources if source.reference == packet.raw_reference)
        rows = json.loads(verified(source.reference, source.sha256), parse_float=Decimal)["bars"]
        closes = tuple(Decimal(str(rows[ref.source_row]["close"])) for ref in evidence.contributors)
    return _FixedCloseEvidence(labels, evidence, closes, tuple(dict.fromkeys(reasons)))


def _consumed_prefix(
    series: FixedAnchorPriceSeries, provenance: EMAProvenance, evidence: SMAObservation
) -> str:
    return digest(
        {
            "series": series.identity,
            "adjustment_revision": provenance.adjustment_revision,
            "adjustment_verification_reference": provenance.adjustment_verification_reference,
            "inputs": [
                {
                    "session": ref.session.isoformat(),
                    "row_sha256": ref.row_sha256,
                    "closes_at": ref.closes_at.isoformat(),
                    "publication": ref.publication.model_dump(mode="json"),
                }
                for ref in evidence.contributors
            ],
        }
    )


def observe_ema(
    snapshot: SnapshotReference,
    series: EMASeries,
    provenance: EMAProvenance,
    calendar: SessionCalendar,
    observed_session: date,
    *,
    as_of: datetime,
    calculated_at: datetime,
) -> EMAObservation:
    """Recompute the complete fixed prefix using authenticated retained price evidence."""
    as_of = TypeAdapter(AwareDatetime).validate_python(as_of)
    calculated_at = TypeAdapter(AwareDatetime).validate_python(calculated_at)
    spec = series.specification
    fixed = _fixed_close_evidence(
        snapshot,
        series,
        provenance,
        calendar,
        observed_session,
        as_of=as_of,
        calculated_at=calculated_at,
        limits=spec,
        minimum_bars=spec.period,
    )
    reasons = fixed.reasons
    if fixed.labels and len(fixed.labels) < spec.period:
        reasons += ("INSUFFICIENT_SEED_HISTORY",)
    value = seed_session = prefix = available_at = None
    evidence = fixed.observation
    if not reasons:
        assert evidence is not None
        value = canonical_ema(fixed.closes, spec.period)
        seed_session = fixed.labels[spec.period - 1]
        prefix = _consumed_prefix(series, provenance, evidence)
        available_at = evidence.available_at
    return EMAObservation(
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
        seed_session=seed_session,
        value=value,
        available_at=available_at,
        status="UNAVAILABLE" if reasons else "AVAILABLE",
        reasons=tuple(dict.fromkeys(reasons)),
    )


def replay_ema(
    observation: EMAObservation,
    calendar: SessionCalendar,
    *,
    calculated_at: datetime,
) -> EMAObservation:
    """Reproduce and authenticate a serialized observation from its original sources."""
    replay = observe_ema(
        observation.snapshot,
        observation.series,
        observation.provenance,
        calendar,
        observation.observed_session,
        as_of=observation.as_of,
        calculated_at=calculated_at,
    )
    if replay.semantic_bytes() != observation.semantic_bytes():
        raise ValueError("EMA observation differs from authenticated evidence replay")
    return replay
