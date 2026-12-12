"""Fixed-anchor daily Wilder RSI over retained split-adjusted close evidence."""

import hashlib
from datetime import date, datetime
from decimal import Decimal
from fractions import Fraction
from itertools import islice, pairwise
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
    _fixed_close_evidence,
    _fixed_price_labels,
)
from stock_analyser.indicators import RSISpec, SMAObservation, SMASpec, _decimal
from stock_analyser.persistence.records import SnapshotReference
from stock_analyser.wilder import wilder_seed, wilder_update

RSIValue = Annotated[Decimal, Field(ge=0, le=100, allow_inf_nan=False)]
Average = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]


class RSISeries(FixedAnchorPriceSeries):
    specification: RSISpec = RSISpec()


def declare_rsi_series(
    instrument: Instrument,
    market: MarketContext,
    provider: str,
    feed: FeedCoverage,
    calendar: SessionCalendar,
    *,
    anchor_session: date,
) -> RSISeries:
    """Declare the first expected exchange session before inspecting prices."""
    series = RSISeries(
        instrument=instrument,
        market=market,
        provider=provider,
        feed=feed,
        calendar_data_version=calendar.data_version(market, instrument.venue),
        anchor_session=anchor_session,
    )
    _fixed_price_labels(series, calendar, anchor_session, series.specification.max_bars)
    return series


def rsi_history_requirement(
    series: RSISeries, calendar: SessionCalendar, observed_session: date
) -> HistoryRequirement:
    """Expand the seed requirement to cover the entire anchored daily prefix."""
    spec = series.specification
    labels = _fixed_price_labels(series, calendar, observed_session, spec.max_bars)
    requirement = spec.history_requirement
    return requirement.model_copy(
        update={"minimum_bars": max(requirement.minimum_bars, len(labels))}
    )


class RSIState(Contract):
    seed_session: date
    average_gain: Average
    average_loss: Average


def _rsi_value(gain: Decimal, loss: Decimal) -> Decimal | None:
    gain, loss = Fraction(gain), Fraction(loss)
    total = gain + loss
    return _decimal(100 * gain / total) if total else None


def _calculate_averages(closes: tuple[Decimal, ...], period: int) -> tuple[Decimal, Decimal]:
    """Seed the gain/loss states and traverse an already validated close prefix."""
    changes = (current - previous for previous, current in pairwise(map(Fraction, closes)))
    seed = tuple(islice(changes, period))
    zero = Fraction()
    gain = wilder_seed(tuple(max(change, zero) for change in seed), period)
    loss = wilder_seed(tuple(max(-change, zero) for change in seed), period)
    for change in changes:
        gain = wilder_update(gain, max(change, zero), period)
        loss = wilder_update(loss, max(-change, zero), period)
    return gain, loss


class RSIObservation(Contract):
    series: RSISeries
    series_sha256: Hash
    snapshot: SnapshotReference
    provenance: EMAProvenance
    provenance_sha256: Hash
    observed_session: date
    as_of: AwareDatetime
    calculated_at: AwareDatetime
    constituent_evidence: SMAObservation | None
    consumed_prefix_sha256: Hash | None
    state: RSIState | None
    value: RSIValue | None
    available_at: AwareDatetime | None
    status: Literal["AVAILABLE", "UNAVAILABLE"]
    reasons: tuple[Text, ...]

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.series_sha256 != self.series.identity:
            raise ValueError("RSI series hash mismatch")
        if self.provenance_sha256 != digest(self.provenance.model_dump(mode="json")):
            raise ValueError("RSI provenance hash mismatch")
        if self.calculated_at < self.as_of:
            raise ValueError("Calculation precedes assessment cutoff")
        if (self.status == "AVAILABLE") != (self.value is not None) or (
            self.status == "UNAVAILABLE"
        ) != bool(self.reasons):
            raise ValueError("RSI status differs from its value or reasons")
        if self.state is None:
            if (
                self.value is not None
                or self.available_at is not None
                or self.consumed_prefix_sha256 is not None
                or "FLAT_NO_MOVEMENT" in self.reasons
            ):
                raise ValueError("RSI requires canonical gain and loss states")
            return self
        evidence = self.constituent_evidence
        if evidence is None or evidence.status != "AVAILABLE":
            raise ValueError("RSI state requires validated price evidence")
        labels = evidence.window_sessions
        period = self.series.specification.period
        if (
            len(labels) <= period
            or labels[0] != self.series.anchor_session
            or labels[-1] != self.observed_session
            or self.state.seed_session != labels[period]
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
            or self.consumed_prefix_sha256 is None
        ):
            raise ValueError("RSI state differs from its evidence")
        if self.state.average_gain == self.state.average_loss == 0:
            if self.reasons != ("FLAT_NO_MOVEMENT",) or self.available_at is not None:
                raise ValueError("Flat RSI requires unavailable status and a flat-history reason")
        elif self.value is None or self.available_at != evidence.available_at:
            raise ValueError("Defined RSI requires a value and availability from its evidence")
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


def observe_rsi(
    snapshot: SnapshotReference,
    series: RSISeries,
    provenance: EMAProvenance,
    calendar: SessionCalendar,
    observed_session: date,
    *,
    as_of: datetime,
    calculated_at: datetime,
) -> RSIObservation:
    """Calculate daily RSI from the declared reference close through assessment."""
    as_of = TypeAdapter(AwareDatetime).validate_python(as_of)
    calculated_at = TypeAdapter(AwareDatetime).validate_python(calculated_at)
    spec = series.specification
    minimum_bars = spec.history_requirement.required_bars
    fixed = _fixed_close_evidence(
        snapshot,
        series,
        provenance,
        calendar,
        observed_session,
        as_of=as_of,
        calculated_at=calculated_at,
        limits=spec,
        minimum_bars=minimum_bars,
    )
    evidence = fixed.observation
    reasons = fixed.reasons
    state = value = prefix = available_at = None
    if fixed.labels and len(fixed.labels) < minimum_bars:
        reasons += ("INSUFFICIENT_SEED_HISTORY",)
    if fixed.closes:
        assert evidence is not None
        gain, loss = _calculate_averages(fixed.closes, spec.period)
        state = RSIState(
            seed_session=fixed.labels[spec.period], average_gain=gain, average_loss=loss
        )
        prefix = _consumed_prefix(series, provenance, evidence)
        value = _rsi_value(gain, loss)
        if value is None:
            reasons = ("FLAT_NO_MOVEMENT",)
        else:
            available_at = evidence.available_at
    return RSIObservation(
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
        state=state,
        value=value,
        available_at=available_at,
        status="AVAILABLE" if value is not None else "UNAVAILABLE",
        reasons=reasons,
    )


def replay_rsi(
    observation: RSIObservation,
    calendar: SessionCalendar,
    *,
    calculated_at: datetime,
) -> RSIObservation:
    """Recalculate the original prefix and verify its full semantic record."""
    replay = observe_rsi(
        observation.snapshot,
        observation.series,
        observation.provenance,
        calendar,
        observation.observed_session,
        as_of=observation.as_of,
        calculated_at=calculated_at,
    )
    if replay.semantic_bytes() != observation.semantic_bytes():
        raise ValueError("RSI observation differs from authenticated evidence replay")
    return replay
