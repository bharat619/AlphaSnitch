"""Descriptive, candidate-addressed daily pullback evidence and offline replay."""

import hashlib
from datetime import date, datetime
from decimal import Decimal, localcontext
from typing import Literal, Self

from pydantic import AwareDatetime, TypeAdapter, model_serializer, model_validator

from stock_analyser.cache import digest
from stock_analyser.calendars import SessionCalendar
from stock_analyser.collection import encode
from stock_analyser.contracts import Contract, PriceBar
from stock_analyser.indicators import (
    BarReference,
    DailyTrendObservation,
    InputProvenance,
    RollingPriceProvenance,
    SMASpec,
    _decimal_context,
    _observation_inputs,
    daily_trend_specs,
    observe,
)
from stock_analyser.persistence.records import SnapshotReference
from stock_analyser.prior_levels import (
    ExactDecimal,
    Hash,
    PriorLevelComponent,
    PriorLevelSeries,
    observe_prior_levels,
)

State = Literal[
    "WAITING",
    "WAITING_CONFIRMATION",
    "CONFIRMED",
    "INVALIDATED",
    "EXPIRED",
    "INSUFFICIENT_EVIDENCE",
]


class PullbackSpec(Contract):
    formula_version: Literal["daily-pullback-1"] = "daily-pullback-1"
    direction: Literal["long"] = "long"
    trend_version: Literal["daily-trend-1"] = "daily-trend-1"
    zone_version: Literal["prior-levels-1"] = "prior-levels-1"
    tolerance_bps: Literal[50] = 50
    confirmation_sessions: Literal[2] = 2
    timeframe: Literal["daily"] = "daily"
    price_basis: Literal["split"] = "split"


class FrozenZone(Contract):
    level: ExactDecimal
    lower: ExactDecimal
    upper: ExactDecimal
    origins: tuple[date, ...]


def _zone(component: PriorLevelComponent) -> FrozenZone | None:
    if component.status != "AVAILABLE":
        return None
    low = next(item for item in component.extrema if item.side == "low")
    with localcontext(_decimal_context(210)):
        return FrozenZone(
            level=low.price,
            lower=low.price * Decimal("0.995"),
            upper=low.price * Decimal("1.005"),
            origins=low.origins,
        )


class SessionEvidence(Contract):
    session: date
    closes_at: AwareDatetime
    trend: DailyTrendObservation
    bar: PriceBar | None
    reference: BarReference | None
    reasons: tuple[str, ...]

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if any(o.observed_session != self.session for o in self.trend.observations):
            raise ValueError("Trend session differs from pullback evidence")
        if any(reason not in self.reasons for o in self.trend.observations for reason in o.reasons):
            raise ValueError("Pullback evidence omits trend blockers")
        if self.reasons and (self.bar is not None or self.reference is not None):
            raise ValueError("Unavailable pullback inputs cannot expose a decisive bar")
        if not self.reasons:
            if self.bar is None or self.reference is None or self.trend.confirmed is None:
                raise ValueError("Missing decisive pullback inputs")
            if (
                self.bar.session != self.session
                or self.reference.session != self.session
                or self.reference.closes_at != self.closes_at
                or self.bar.close != self.trend.observations[0].assessment_close
                or self.reference != self.trend.observations[0].contributors[-1]
            ):
                raise ValueError("Bar differs from trend evidence")
        return self

    @property
    def first_proven_at(self) -> datetime:
        return max(
            self.reference.first_proven_at, *(o.available_at for o in self.trend.observations)
        )


class Transition(Contract):
    state: State
    reasons: tuple[str, ...]
    session: date
    closes_at: AwareDatetime | None = None
    first_proven_at: AwareDatetime | None = None


def _transition(step: SessionEvidence, state: State, reason: str, known_at=None) -> Transition:
    return Transition(
        state=state,
        reasons=(reason,),
        session=step.session,
        closes_at=step.closes_at,
        first_proven_at=known_at,
    )


def _derive(prior, component, steps, candidate):
    zone = _zone(component)
    events = []
    reasons = tuple(
        dict.fromkeys(
            (*component.reasons, *(prior.reasons if prior else ("INSUFFICIENT_HISTORY",)))
        )
    )
    if reasons:
        return (Transition(state="INSUFFICIENT_EVIDENCE", reasons=reasons, session=candidate),)
    known = max(prior.first_proven_at, component.available_at)
    if not prior.trend.confirmed:
        return (_transition(prior, "WAITING", "TREND_PREREQUISITE_FAILED", prior.first_proven_at),)
    original_high = None
    for index, step in enumerate(steps):
        if step.reasons:
            events.append(
                Transition(
                    state="INSUFFICIENT_EVIDENCE",
                    reasons=step.reasons,
                    session=step.session,
                    closes_at=step.closes_at,
                )
            )
            break
        known = max(known, step.first_proven_at)
        bar = step.bar
        if index == 0:
            if bar.low > zone.upper or bar.high < zone.lower:
                state, reason = "WAITING", "ZONE_MISSED"
            elif not step.trend.confirmed:
                state, reason = "INVALIDATED", "TREND_BROKEN"
            elif bar.close < zone.lower:
                state, reason = "WAITING", "TOUCH_CLOSE_BELOW_ZONE"
            else:
                original_high = bar.high
                state, reason = "WAITING_CONFIRMATION", "ZONE_TOUCHED"
        elif not step.trend.confirmed:
            state, reason = "INVALIDATED", "TREND_BROKEN"
        elif bar.close < zone.lower:
            state, reason = "INVALIDATED", "CLOSE_BELOW_ZONE"
        elif bar.close > original_high:
            state, reason = "CONFIRMED", "CLOSE_ABOVE_TOUCH_HIGH"
        elif index == 2:
            state, reason = "EXPIRED", "CONFIRMATION_DEADLINE"
        else:
            state, reason = "WAITING_CONFIRMATION", "CONFIRMATION_PENDING"
        events.append(_transition(step, state, reason, known))
        if state != "WAITING_CONFIRMATION":
            break
    return tuple(events)


class PullbackObservation(Contract):
    specification: PullbackSpec = PullbackSpec()
    specification_sha256: Hash
    series: PriorLevelSeries
    series_sha256: Hash
    snapshot: SnapshotReference
    provenance: RollingPriceProvenance
    provenance_sha256: Hash
    candidate_session: date
    assessed_session: date
    as_of: AwareDatetime
    calculated_at: AwareDatetime
    prior_trend: SessionEvidence | None
    zone_component: PriorLevelComponent
    zone: FrozenZone | None
    steps: tuple[SessionEvidence, ...]
    transitions: tuple[Transition, ...]

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if (
            self.specification_sha256 != digest(self.specification.model_dump(mode="json"))
            or self.series_sha256 != self.series.identity
            or self.provenance_sha256 != digest(self.provenance.model_dump(mode="json"))
            or self.candidate_session > self.assessed_session
            or self.calculated_at < self.as_of
            or self.zone != _zone(self.zone_component)
            or self.zone_component.specification.feature_id != "trailing_extrema"
        ):
            raise ValueError("Inconsistent pullback identity or zone")
        dates = tuple(step.session for step in self.steps)
        if (
            len(dates) > 3
            or dates != tuple(sorted(set(dates)))
            or (dates and (dates[0] != self.candidate_session or dates[-1] > self.assessed_session))
        ):
            raise ValueError("Inconsistent pullback traversal")
        if self.prior_trend and (
            not self.zone_component.window_sessions
            or self.prior_trend.session != self.zone_component.window_sessions[-1]
        ):
            raise ValueError("Prior trend differs from zone endpoint")
        meta = self.snapshot.metadata
        sources = {(source.sha256, source.retrieved_at): source for source in meta.sources}
        publications = {p.session: p for p in self.provenance.publications}
        refs = (
            list(self.zone_component.contributors)
            if self.zone_component.status == "AVAILABLE"
            else []
        )
        if refs and (
            not self.series.matches(meta)
            or self.provenance.snapshot_sha256 != self.snapshot.sha256
            or self.zone_component.window_sessions[-1] >= self.candidate_session
        ):
            raise ValueError("Incompatible retained zone identity")
        for step in (*((self.prior_trend,) if self.prior_trend else ()), *self.steps):
            for observation in step.trend.observations:
                if (
                    observation.snapshot_sha256 != self.snapshot.sha256
                    or observation.snapshot_id != meta.snapshot_id
                    or observation.instrument != meta.instrument
                    or observation.market != meta.market
                    or observation.feed != meta.feed
                    or observation.as_of != self.as_of
                    or observation.calculated_at != self.calculated_at
                    or observation.provenance.publications != self.provenance.publications
                    or observation.provenance.snapshot_sha256 != self.provenance.snapshot_sha256
                    or observation.specification_sha256
                    != digest(observation.specification.model_dump(mode="json"))
                ):
                    raise ValueError("Incompatible scoped trend lineage")
                if observation.status == "AVAILABLE":
                    refs.extend(observation.contributors)
        for ref in refs:
            source = sources.get((ref.source_sha256, ref.retrieved_at))
            publication = publications.get(ref.session)
            if (
                source is None
                or source.session_start is None
                or source.session_end is None
                or not source.session_start <= ref.session <= source.session_end
                or publication is None
                or publication != ref.publication
                or publication.verified_at is None
                or publication.verified_at < ref.closes_at
                or ref.retrieved_at < ref.closes_at
                or ref.first_proven_at
                != max(ref.closes_at, ref.retrieved_at, publication.verified_at)
                or ref.first_proven_at > self.as_of
            ):
                raise ValueError("Incompatible retained row proof")
        events = _derive(self.prior_trend, self.zone_component, self.steps, self.candidate_session)
        if (
            not events
            or events != self.transitions
            or (self.steps and len(events) != len(self.steps))
            or (events[-1].state == "WAITING_CONFIRMATION" and dates[-1] != self.assessed_session)
        ):
            raise ValueError("Pullback transitions differ from retained evidence")
        if any(event.first_proven_at and event.first_proven_at > self.as_of for event in events):
            raise ValueError("Pullback event precedes its proof")
        return self

    @property
    def state(self) -> State:
        return self.transitions[-1].state

    @property
    def reasons(self) -> tuple[str, ...]:
        return self.transitions[-1].reasons

    @model_serializer(mode="wrap", when_used="json")
    def canonical_json(self, handler):
        with localcontext(_decimal_context()):
            return handler(self)

    def semantic_bytes(self) -> bytes:
        payload = self.model_dump(mode="json")
        payload.pop("calculated_at")
        for item in [payload["prior_trend"], *payload["steps"]]:
            if item:
                for observation in item["trend"]["observations"]:
                    observation.pop("calculated_at")
        return encode(payload)

    @property
    def identity(self) -> str:
        return hashlib.sha256(self.semantic_bytes()).hexdigest()


def observe_pullback(
    snapshot: SnapshotReference,
    series: PriorLevelSeries,
    provenance: RollingPriceProvenance,
    calendar: SessionCalendar,
    candidate_session: date,
    assessed_session: date,
    *,
    as_of: datetime,
    calculated_at: datetime,
) -> PullbackObservation:
    """Assess one named candidate; terminal traversal stops at its decisive close."""
    as_of = TypeAdapter(AwareDatetime).validate_python(as_of)
    calculated_at = TypeAdapter(AwareDatetime).validate_python(calculated_at)
    if assessed_session < candidate_session:
        raise ValueError("Assessment cannot precede candidate")
    with localcontext(_decimal_context()):
        zone = observe_prior_levels(
            snapshot,
            series,
            provenance,
            calendar,
            candidate_session,
            as_of=as_of,
            calculated_at=calculated_at,
        ).trailing_extrema
        trend_provenance = InputProvenance(
            snapshot_sha256=provenance.snapshot_sha256,
            volume_adjustment="unverified",
            publications=provenance.publications,
        )

        def session_evidence(day):
            schedule = calendar.schedule(
                snapshot.metadata.market, snapshot.metadata.instrument.venue, day, day
            )
            trend = DailyTrendObservation(
                observations=tuple(
                    observe(
                        snapshot,
                        spec,
                        trend_provenance,
                        calendar,
                        day,
                        as_of=as_of,
                        calculated_at=calculated_at,
                        strict_sma=True,
                    )
                    for spec in daily_trend_specs()
                )
            )
            inputs = _observation_inputs(
                snapshot, SMASpec(period=1), provenance, calendar, day, as_of=as_of, strict_sma=True
            )
            reasons = tuple(
                dict.fromkeys(
                    (*inputs.reasons, *(r for o in trend.observations for r in o.reasons))
                )
            )
            return SessionEvidence(
                session=day,
                closes_at=schedule[0].closes_at,
                trend=trend,
                bar=inputs.prices[day] if not reasons else None,
                reference=inputs.contributors[0] if not reasons else None,
                reasons=reasons,
            )

        prior = session_evidence(zone.window_sessions[-1]) if zone.window_sessions else None
        steps = []
        events = _derive(prior, zone, steps, candidate_session)
        if not events:
            schedule = calendar.schedule(
                series.market, series.instrument.venue, candidate_session, assessed_session
            )
            if (
                not schedule
                or schedule[0].session != candidate_session
                or schedule[-1].session != assessed_session
            ):
                raise ValueError("Candidate and assessment must be exchange sessions")
            for session in schedule[:3]:
                steps.append(session_evidence(session.session))
                events = _derive(prior, zone, steps, candidate_session)
                if events[-1].state != "WAITING_CONFIRMATION":
                    break
        spec = PullbackSpec()
        return PullbackObservation(
            specification_sha256=digest(spec.model_dump(mode="json")),
            series=series,
            series_sha256=series.identity,
            snapshot=snapshot,
            provenance=provenance,
            provenance_sha256=digest(provenance.model_dump(mode="json")),
            candidate_session=candidate_session,
            assessed_session=assessed_session,
            as_of=as_of,
            calculated_at=calculated_at,
            prior_trend=prior,
            zone_component=zone,
            zone=_zone(zone),
            steps=tuple(steps),
            transitions=events,
        )


def replay_pullback(
    observation: PullbackObservation, calendar: SessionCalendar, *, calculated_at: datetime
) -> PullbackObservation:
    replay = observe_pullback(
        observation.snapshot,
        observation.series,
        observation.provenance,
        calendar,
        observation.candidate_session,
        observation.assessed_session,
        as_of=observation.as_of,
        calculated_at=calculated_at,
    )
    if replay.semantic_bytes() != observation.semantic_bytes():
        raise ValueError("Pullback observation differs from authenticated evidence replay")
    return replay
