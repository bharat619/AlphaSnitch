"""Causal daily reversal observations over authenticated retained price evidence."""

import hashlib
from datetime import date, datetime
from decimal import localcontext
from typing import Literal, Self
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, TypeAdapter, model_serializer, model_validator

from stock_analyser.cache import digest, load_snapshot
from stock_analyser.calendars import SessionCalendar
from stock_analyser.collection import encode
from stock_analyser.contracts import Contract, Text
from stock_analyser.indicators import (
    BarReference,
    ReversalSpec,
    RollingPriceProvenance,
    RollingPriceSeries,
    _bounded_price_operand,
    _decimal_context,
    _observation_inputs,
)
from stock_analyser.persistence.records import SnapshotReference
from stock_analyser.prior_levels import Hash, Pivot, Price, WickInput, _pivots

Direction = Literal["bullish", "bearish"]
Status = Literal[
    "NO_CANDIDATE", "CANDIDATE", "PENDING", "INVALIDATED", "CONFIRMED", "EXPIRED", "UNAVAILABLE"
]
TERMINAL = {"NO_CANDIDATE", "INVALIDATED", "CONFIRMED", "EXPIRED"}


class ReversalSeries(RollingPriceSeries):
    @model_serializer(mode="wrap", when_used="json")
    def canonical_json(self, handler):
        with localcontext(_decimal_context()):
            return handler(self)


class ReversalBar(WickInput):
    open: Price
    close: Price

    @model_validator(mode="after")
    def valid_prices(self) -> Self:
        if not self.low <= min(self.open, self.close) <= max(self.open, self.close) <= self.high:
            raise ValueError("Invalid retained reversal OHLC")
        if not all(
            _bounded_price_operand(p, ReversalSpec())
            for p in (self.open, self.high, self.low, self.close)
        ):
            raise ValueError("Reversal price exceeds supported numerical bounds")
        return self


class ReversalDecision(Contract):
    status: Status
    reason: Text
    event_session: date | None = None
    event_close: AwareDatetime | None = None
    available_at: AwareDatetime | None = None
    extreme: Price | None = None
    threshold: Price | None = None
    pivot: Pivot | None = None


def _decision(bars: tuple[ReversalBar, ...], direction: Direction) -> ReversalDecision:
    a, b, predecessor, origin, *followups = bars
    bullish = direction == "bullish"
    trend = (
        a.close > b.close > predecessor.close if bullish else a.close < b.close < predecessor.close
    )
    extreme = origin.low if bullish else origin.high
    threshold = origin.high if bullish else origin.low
    wick = extreme < predecessor.low if bullish else extreme > predecessor.high
    status, reason = "CANDIDATE", "ORIGIN_WICK_AND_TREND"
    pivot = None
    if not trend or not wick:
        status, reason = (
            "NO_CANDIDATE",
            "TREND_NOT_STRICT" if not trend else "ORIGIN_WICK_NOT_STRICT",
        )
        extreme = threshold = None
    else:
        for index, bar in enumerate(followups, 1):
            breached = bar.low <= extreme if bullish else bar.high >= extreme
            crossed = bar.close > threshold if bullish else bar.close < threshold
            if breached:
                status, reason = "INVALIDATED", "ORIGIN_EXTREME_TOUCHED_OR_CROSSED"
                break
            if index == 1:
                pivot = next(
                    p
                    for p in _pivots((predecessor, origin, bar))
                    if p.side == ("low" if bullish else "high")
                )
            if crossed:
                status, reason = "CONFIRMED", "CLOSE_CROSSED_ORIGIN_THRESHOLD"
                break
            if index == 3:
                status, reason = "EXPIRED", "THREE_FOLLOWUP_SESSIONS_ELAPSED"
            else:
                status, reason = "PENDING", "AWAITING_STRICT_CLOSE_CROSS"
    last = bars[-1].reference
    return ReversalDecision(
        status=status,
        reason=reason,
        event_session=last.session,
        event_close=last.closes_at,
        available_at=max(b.reference.first_proven_at for b in bars),
        extreme=extreme,
        threshold=threshold,
        pivot=pivot,
    )


class ReversalObservation(Contract):
    specification: ReversalSpec
    specification_sha256: Hash
    series: ReversalSeries
    series_sha256: Hash
    snapshot: SnapshotReference
    provenance: RollingPriceProvenance
    provenance_sha256: Hash
    calendar_data_version: Text
    direction: Direction
    origin_session: date
    through_session: date
    through_close: AwareDatetime | None
    as_of: AwareDatetime
    calculated_at: AwareDatetime
    window_sessions: tuple[date, ...]
    contributors: tuple[BarReference, ...]
    bars: tuple[ReversalBar, ...]
    decision: ReversalDecision
    reasons: tuple[Text, ...] = ()

    @model_serializer(mode="wrap", when_used="json")
    def canonical_json(self, handler):
        with localcontext(_decimal_context()):
            return handler(self)

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.calculated_at < self.as_of or self.origin_session > self.through_session:
            raise ValueError("Invalid reversal assessment times")
        if (
            self.specification_sha256 != digest(self.specification.model_dump(mode="json"))
            or self.series_sha256 != self.series.identity
            or self.provenance_sha256 != digest(self.provenance.model_dump(mode="json"))
        ):
            raise ValueError("Reversal contract hash mismatch")
        if self.decision.status == "UNAVAILABLE":
            if (
                not self.reasons
                or self.bars
                or self.decision
                != ReversalDecision(status="UNAVAILABLE", reason="REQUIRED_EVIDENCE_UNAVAILABLE")
            ):
                raise ValueError("Unavailable reversal requires reasons and no decision evidence")
            return self
        market_zone = ZoneInfo(self.series.market.timezone)
        if (
            self.through_close is None
            or self.through_close > self.as_of
            or self.through_close.astimezone(market_zone).date() != self.through_session
        ):
            raise ValueError("Invalid reversal through-session close")
        if (
            self.reasons
            or len(self.bars) != self.specification.history_requirement.required_bars
            or tuple(b.reference for b in self.bars) != self.contributors
            or tuple(r.session for r in self.contributors) != self.window_sessions
            or self.window_sessions != tuple(sorted(set(self.window_sessions)))
            or self.window_sessions[3] != self.origin_session
            or self.window_sessions[-1] > self.through_session
        ):
            raise ValueError("Inconsistent reversal evidence window")
        if (
            not self.series.matches(self.snapshot.metadata)
            or self.snapshot.metadata.adjustment != "split"
            or self.snapshot.metadata.timeframe != "daily"
            or self.provenance.snapshot_sha256 != self.snapshot.sha256
            or self.calendar_data_version != self.series.calendar_data_version
        ):
            raise ValueError("Incompatible reversal evidence")
        if (
            self.window_sessions[-1] == self.through_session
            and self.contributors[-1].closes_at != self.through_close
        ):
            raise ValueError("Reversal through-session close differs from contributing bar")
        publications = {proof.session: proof for proof in self.provenance.publications}
        sources = {
            (source.sha256, source.retrieved_at): source
            for source in self.snapshot.metadata.sources
        }
        row_identities = set()
        for ref in self.contributors:
            source = sources.get((ref.source_sha256, ref.retrieved_at))
            row_identity = ref.source_sha256, ref.source_row
            if (
                ref.publication is None
                or ref.publication != publications.get(ref.session)
                or ref.publication.verified_at is None
                or ref.publication.verified_at < ref.closes_at
                or ref.retrieved_at < ref.closes_at
                or ref.first_proven_at
                != max(ref.closes_at, ref.retrieved_at, ref.publication.verified_at)
                or ref.first_proven_at > self.as_of
                or source is None
                or source.session_start is None
                or source.session_end is None
                or not source.session_start <= ref.session <= source.session_end
                or ref.source_row < 0
                or row_identity in row_identities
            ):
                raise ValueError("Invalid reversal source or publication proof")
            row_identities.add(row_identity)
        if self.decision != _decision(self.bars, self.direction) or any(
            _decision(self.bars[:end], self.direction).status in TERMINAL
            for end in range(4, len(self.bars))
        ):
            raise ValueError("Reversal decision differs from retained evidence")
        if (
            self.decision.status not in TERMINAL
            and self.window_sessions[-1] != self.through_session
        ):
            raise ValueError("Pending reversal must reach the requested session")
        return self

    def semantic_bytes(self) -> bytes:
        return encode(self.model_dump(mode="json", exclude={"calculated_at"}))

    @property
    def identity(self) -> str:
        return hashlib.sha256(self.semantic_bytes()).hexdigest()


def observe_reversal(
    snapshot: SnapshotReference,
    series: ReversalSeries,
    provenance: RollingPriceProvenance,
    calendar: SessionCalendar,
    origin_session: date,
    through_session: date,
    direction: Direction,
    *,
    as_of: datetime,
    calculated_at: datetime,
) -> ReversalObservation:
    """Evaluate a specified origin through a completed session until the first terminal event."""
    as_of = TypeAdapter(AwareDatetime).validate_python(as_of)
    calculated_at = TypeAdapter(AwareDatetime).validate_python(calculated_at)
    direction = TypeAdapter(Direction).validate_python(direction)
    load_snapshot(snapshot)
    reasons = []
    spec = ReversalSpec()
    labels = contributors = bars = ()
    version = "unsupported"
    through_close = None
    decision = ReversalDecision(status="UNAVAILABLE", reason="REQUIRED_EVIDENCE_UNAVAILABLE")
    if origin_session > through_session:
        raise ValueError("Origin must precede or equal through-session")
    try:
        version = calendar.data_version(series.market, series.instrument.venue)
        sessions = calendar.schedule(
            series.market, series.instrument.venue, origin_session, through_session
        )
        days = tuple(s.session for s in sessions)
        if (
            not days
            or days[0] != origin_session
            or days[-1] != through_session
            or days != tuple(sorted(set(days)))
        ):
            raise ValueError("Origin and through-session must be expected sessions")
        through_close = sessions[-1].closes_at
        if through_close > as_of:
            reasons.append("SESSION_INCOMPLETE")
    except (ValueError, KeyError, OverflowError):
        reasons.append("UNSUPPORTED_CALENDAR")
    if not reasons:
        for index, session in enumerate(sessions[:4]):
            spec = ReversalSpec(followup_sessions=index)
            with localcontext(_decimal_context()):
                inputs = _observation_inputs(
                    snapshot, spec, provenance, calendar, session.session, as_of=as_of
                )
            labels, contributors = inputs.window_sessions, inputs.contributors
            reasons.extend(inputs.reasons)
            if not series.matches(snapshot.metadata):
                reasons.append("INCOMPATIBLE_SERIES_IDENTITY")
            if inputs.calendar_data_version != version or version != series.calendar_data_version:
                reasons.append("INCOMPATIBLE_CALENDAR_VERSION")
            if reasons:
                bars = ()
                decision = ReversalDecision(
                    status="UNAVAILABLE", reason="REQUIRED_EVIDENCE_UNAVAILABLE"
                )
                break
            bars = tuple(
                ReversalBar(
                    reference=ref,
                    open=inputs.prices[ref.session].open,
                    high=inputs.prices[ref.session].high,
                    low=inputs.prices[ref.session].low,
                    close=inputs.prices[ref.session].close,
                )
                for ref in contributors
            )
            decision = _decision(bars, direction)
            if decision.status in TERMINAL:
                break
    return ReversalObservation(
        specification=spec,
        specification_sha256=digest(spec.model_dump(mode="json")),
        series=series,
        series_sha256=series.identity,
        snapshot=snapshot,
        provenance=provenance,
        provenance_sha256=digest(provenance.model_dump(mode="json")),
        calendar_data_version=version,
        direction=direction,
        origin_session=origin_session,
        through_session=through_session,
        through_close=through_close,
        as_of=as_of,
        calculated_at=calculated_at,
        window_sessions=labels,
        contributors=contributors,
        bars=bars,
        decision=decision,
        reasons=tuple(dict.fromkeys(reasons)),
    )


def replay_reversal(
    observation: ReversalObservation, calendar: SessionCalendar, *, calculated_at: datetime
) -> ReversalObservation:
    replay = observe_reversal(
        observation.snapshot,
        observation.series,
        observation.provenance,
        calendar,
        observation.origin_session,
        observation.through_session,
        observation.direction,
        as_of=observation.as_of,
        calculated_at=calculated_at,
    )
    if replay.semantic_bytes() != observation.semantic_bytes():
        raise ValueError("Reversal observation differs from authenticated evidence replay")
    return replay
