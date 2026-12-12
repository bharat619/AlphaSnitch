"""Rolling daily rate of change over retained split-adjusted closes."""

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
    EvidenceMetadata,
    FeedCoverage,
    Instrument,
    MarketContext,
    Text,
)
from stock_analyser.indicators import (
    BarReference,
    InputProvenance,
    PublicationEvidence,
    ROCSpec,
    _bounded_price_operand,
    _decimal,
    _decimal_context,
    _observation_inputs,
)
from stock_analyser.persistence.records import SnapshotReference

Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
PositiveClose = Annotated[Decimal, Field(gt=0, allow_inf_nan=False)]
ROCValue = Annotated[Decimal, Field(allow_inf_nan=False)]


class ROCProvenance(Contract):
    """Snapshot-bound split adjustment and publication proofs."""

    snapshot_sha256: Hash
    adjustment_revision: Text
    adjustment_verification_reference: Text
    publications: tuple[PublicationEvidence, ...] = ()

    @model_validator(mode="after")
    def unique_publications(self) -> Self:
        if len({proof.session for proof in self.publications}) != len(self.publications):
            raise ValueError("Duplicate publication provenance")
        return self


class ROCSeries(Contract):
    instrument: Instrument
    market: MarketContext
    provider: Text
    feed: FeedCoverage
    calendar_data_version: Text
    specification: ROCSpec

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


def declare_roc_series(
    instrument: Instrument,
    market: MarketContext,
    provider: str,
    feed: FeedCoverage,
    calendar: SessionCalendar,
    specification: ROCSpec | None = None,
) -> ROCSeries:
    """Bind the intended series and use the 10-interval daily specification by default."""
    return ROCSeries(
        instrument=instrument,
        market=market,
        provider=provider,
        feed=feed,
        calendar_data_version=calendar.data_version(market, instrument.venue),
        specification=specification if specification is not None else ROCSpec(),
    )


def _percent_change(start: Decimal, end: Decimal) -> tuple[Decimal, str]:
    exact = 100 * (Fraction(end) / Fraction(start) - 1)
    # Fraction rounding without ndigits rounds directly to an integer, ties to even.
    cents = round(exact * 100)
    whole, remainder = divmod(abs(cents), 100)
    sign = "+" if cents > 0 else "−" if cents < 0 else ""
    return _decimal(exact), f"{sign}{whole}.{remainder:02d}%"


def _consumed_window(
    series: ROCSeries,
    provenance: ROCProvenance,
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


class ROCObservation(Contract):
    series: ROCSeries
    series_sha256: Hash
    snapshot: SnapshotReference
    provenance: ROCProvenance
    provenance_sha256: Hash
    calendar_data_version: Text
    observed_session: date
    as_of: AwareDatetime
    calculated_at: AwareDatetime
    window_sessions: tuple[date, ...]
    contributors: tuple[BarReference, ...]
    consumed_window_sha256: Hash | None
    start_close: PositiveClose | None
    end_close: PositiveClose | None
    value: ROCValue | None
    display: Text | None
    available_at: AwareDatetime | None
    status: Literal["AVAILABLE", "UNAVAILABLE"]
    reasons: tuple[Text, ...]

    @property
    def start_reference(self) -> BarReference | None:
        if len(self.window_sessions) != self.series.specification.history_requirement.required_bars:
            return None
        return next(
            (ref for ref in self.contributors if ref.session == self.window_sessions[0]), None
        )

    @property
    def end_reference(self) -> BarReference | None:
        return next(
            (ref for ref in self.contributors if ref.session == self.observed_session), None
        )

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.series_sha256 != self.series.identity:
            raise ValueError("ROC series hash mismatch")
        if self.provenance_sha256 != digest(self.provenance.model_dump(mode="json")):
            raise ValueError("ROC provenance hash mismatch")
        if self.calculated_at < self.as_of:
            raise ValueError("Calculation precedes assessment cutoff")
        computed = (
            self.start_close,
            self.end_close,
            self.value,
            self.display,
            self.available_at,
            self.consumed_window_sha256,
        )
        if self.status == "UNAVAILABLE":
            if not self.reasons or any(item is not None for item in computed):
                raise ValueError("Unavailable ROC requires reasons and no computed result")
            return self
        if self.reasons or any(item is None for item in computed):
            raise ValueError("Available ROC requires complete results and no reasons")
        spec = self.series.specification
        meta = self.snapshot.metadata
        if (
            not self.series.matches(meta)
            or self.provenance.snapshot_sha256 != self.snapshot.sha256
            or self.calendar_data_version != self.series.calendar_data_version
            or meta.timeframe != spec.timeframe
            or meta.adjustment != spec.price_basis
        ):
            raise ValueError("Available ROC requires compatible snapshot and series evidence")
        sessions = self.window_sessions
        if (
            len(sessions) != spec.history_requirement.required_bars
            or sessions != tuple(sorted(set(sessions)))
            or sessions[-1] != self.observed_session
            or tuple(ref.session for ref in self.contributors) != sessions
        ):
            raise ValueError("ROC requires the complete ordered window ending at assessment")
        if (
            self.available_at != max(ref.first_proven_at for ref in self.contributors)
            or self.available_at > self.as_of
        ):
            raise ValueError("ROC availability differs from its supporting input availability")
        assert self.start_close is not None and self.end_close is not None
        if not all(
            _bounded_price_operand(close, spec) for close in (self.start_close, self.end_close)
        ):
            raise ValueError("ROC endpoint price exceeds numeric limits")
        if (self.value, self.display) != _percent_change(self.start_close, self.end_close):
            raise ValueError("ROC calculation differs from its endpoint closes")
        if self.consumed_window_sha256 != _consumed_window(
            self.series, self.provenance, self.as_of, self.contributors
        ):
            raise ValueError("ROC window hash mismatch")
        return self

    def semantic_bytes(self) -> bytes:
        """All assessment evidence except the reproducible calculation time."""
        with localcontext(_decimal_context()):
            return encode(self.model_dump(mode="json", exclude={"calculated_at"}))

    @property
    def identity(self) -> str:
        return hashlib.sha256(self.semantic_bytes()).hexdigest()


def observe_roc(
    snapshot: SnapshotReference,
    series: ROCSeries,
    provenance: ROCProvenance,
    calendar: SessionCalendar,
    observed_session: date,
    *,
    as_of: datetime,
    calculated_at: datetime,
) -> ROCObservation:
    """Authenticate and evaluate the rolling window ending at the assessed session."""
    as_of = TypeAdapter(AwareDatetime).validate_python(as_of)
    calculated_at = TypeAdapter(AwareDatetime).validate_python(calculated_at)
    with localcontext(_decimal_context()):
        inputs = _observation_inputs(
            snapshot,
            series.specification,
            InputProvenance(
                snapshot_sha256=provenance.snapshot_sha256,
                volume_adjustment="unverified",
                publications=provenance.publications,
            ),
            calendar,
            observed_session,
            as_of=as_of,
        )
    reasons = inputs.reasons
    if not series.matches(snapshot.metadata):
        reasons.append("INCOMPATIBLE_SERIES_IDENTITY")
    if inputs.calendar_data_version != series.calendar_data_version:
        reasons.append("INCOMPATIBLE_CALENDAR_VERSION")
    start = end = value = display = available_at = consumed_window_sha256 = None
    if not reasons:
        start_session, *_, end_session = inputs.window_sessions
        start, end = inputs.prices[start_session].close, inputs.prices[end_session].close
        value, display = _percent_change(start, end)
        available_at = inputs.available_at
        consumed_window_sha256 = _consumed_window(series, provenance, as_of, inputs.contributors)
    return ROCObservation(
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
        start_close=start,
        end_close=end,
        value=value,
        display=display,
        available_at=available_at,
        status="UNAVAILABLE" if reasons else "AVAILABLE",
        reasons=tuple(dict.fromkeys(reasons)),
    )


def replay_roc(
    observation: ROCObservation,
    calendar: SessionCalendar,
    *,
    calculated_at: datetime,
) -> ROCObservation:
    """Recompute from the retained chain and compare the full semantic record."""
    replay = observe_roc(
        observation.snapshot,
        observation.series,
        observation.provenance,
        calendar,
        observation.observed_session,
        as_of=observation.as_of,
        calculated_at=calculated_at,
    )
    if replay.semantic_bytes() != observation.semantic_bytes():
        raise ValueError("ROC observation differs from authenticated evidence replay")
    return replay
