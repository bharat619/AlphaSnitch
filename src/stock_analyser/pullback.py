"""Descriptive, candidate-addressed daily pullback evidence and offline replay."""

import hashlib
import re
from datetime import date, datetime
from decimal import Decimal, localcontext
from fractions import Fraction
from itertools import pairwise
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
    _bounded_price_operand,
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
        fast, slow, _ = self.trend.observations
        if any(o.observed_session != self.session for o in self.trend.observations):
            raise ValueError("Trend session differs from pullback evidence")
        # A strict one-session input repeats the current, unshifted trend checks.
        # Every blocker from that input is already present in the trend windows.
        blockers = {reason for o in self.trend.observations for reason in o.reasons}
        if blockers != set(self.reasons):
            raise ValueError("Pullback blockers differ from scoped trend evidence")
        if (
            fast.status == slow.status == "AVAILABLE"
            and fast.assessment_close != slow.assessment_close
        ):
            raise ValueError("Current trend windows disagree on the assessment close")
        if self.reasons and (self.bar is not None or self.reference is not None):
            raise ValueError("Unavailable pullback inputs cannot expose a decisive bar")
        if not self.reasons:
            if self.bar is None or self.reference is None or self.trend.confirmed is None:
                raise ValueError("Missing decisive pullback inputs")
            if (
                self.bar.session != self.session
                or self.reference.session != self.session
                or self.reference.closes_at != self.closes_at
                or self.bar.close != fast.assessment_close
                or self.reference != fast.contributors[-1]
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
        self._validate_windows()
        events = _derive(self.prior_trend, self.zone_component, self.steps, self.candidate_session)
        if (
            not events
            or events != self.transitions
            or (self.steps and tuple(event.session for event in events) != dates)
            or (events[-1].state == "WAITING_CONFIRMATION" and dates[-1] != self.assessed_session)
        ):
            raise ValueError("Pullback transitions differ from retained evidence")
        if any(event.first_proven_at and event.first_proven_at > self.as_of for event in events):
            raise ValueError("Pullback event precedes its proof")
        return self

    def _validate_windows(self) -> None:
        zone = self.zone_component
        prior = self.prior_trend
        if bool(zone.window_sessions) != (prior is not None):
            raise ValueError("Prior trend differs from zone history")
        if prior is None:
            if self.steps or zone.contributors:
                raise ValueError("Missing pullback history")
            return

        if self.steps and (self.zone is None or prior.reasons or not prior.trend.confirmed):
            raise ValueError("Traversal continues after a blocked or failed prerequisite")

        # The slow window retains exchange labels even for missing or invalid rows.
        # Append exactly one traversed session before slicing each new window.
        history = prior.trend.observations[1].window_sessions
        if (
            not history
            or history != tuple(sorted(set(history)))
            or history[-1] != prior.session
            or prior.session >= self.candidate_session
            or history[-zone.specification.lookback :] != zone.window_sessions
        ):
            raise ValueError("Prior trend differs from retained exchange history")
        meta = self.snapshot.metadata
        if self.zone and (
            not self.series.matches(meta)
            or self.provenance.snapshot_sha256 != self.snapshot.sha256
            or meta.timeframe != self.specification.timeframe
            or meta.adjustment != self.specification.price_basis
            or zone.available_at > self.as_of
        ):
            raise ValueError("Incompatible retained zone identity")
        provenance = _trend_provenance(self.provenance)
        provenance_hash = digest(provenance.model_dump(mode="json"))
        steps = (prior, *self.steps)
        references = self._retained_rows(steps)
        calendar_version = prior.trend.observations[0].calendar_data_version
        provider = prior.trend.observations[0].provider
        if provider not in {source.provider for source in meta.sources}:
            raise ValueError("Missing trend provider in snapshot")
        if self.zone and calendar_version != self.series.calendar_data_version:
            raise ValueError("Zone and trend calendar versions differ")
        # A proven current SMA50 covers every one of the prior twenty wicks.
        # The declared series and calendar binding are specific to prior levels.
        if prior.trend.observations[0].status == "AVAILABLE":
            blockers = set()
            if not self.series.matches(meta):
                blockers.add("INCOMPATIBLE_SERIES_IDENTITY")
            if calendar_version != self.series.calendar_data_version:
                blockers.add("INCOMPATIBLE_CALENDAR_VERSION")
            if set(zone.reasons) != blockers:
                raise ValueError("Zone blockers contradict proven prior inputs")
        for step in steps:
            if step is not prior:
                history = (*history, step.session)
            for observation in step.trend.observations:
                spec = observation.specification
                end = max(0, len(history) - spec.session_offset)
                expected = history[max(0, end - spec.period) : end]
                if (
                    observation.window_sessions != expected
                    or observation.prior_sessions != tuple(d for d in expected if d < step.session)
                    or observation.snapshot_sha256 != self.snapshot.sha256
                    or observation.snapshot_id != meta.snapshot_id
                    or observation.instrument != meta.instrument
                    or observation.market != meta.market
                    or observation.feed != meta.feed
                    or observation.provider != provider
                    or observation.price_basis != meta.adjustment
                    or observation.volume_basis != provenance.volume_adjustment
                    or observation.units != spec.units
                    or observation.as_of != self.as_of
                    or observation.calculated_at != self.calculated_at
                    or observation.provenance != provenance
                    or observation.provenance_sha256 != provenance_hash
                    or observation.specification_sha256 != digest(spec.model_dump(mode="json"))
                    or observation.calendar_data_version != calendar_version
                    or (
                        observation.status == "AVAILABLE"
                        and (
                            observation.historical_availability != "verified"
                            or observation.price_basis != spec.price_basis
                            or meta.timeframe != spec.timeframe
                        )
                    )
                    or observation.available_at
                    != max((ref.first_proven_at for ref in observation.contributors), default=None)
                ):
                    raise ValueError("Incompatible scoped trend lineage or window")
            current = references.get(step.session)
            if current and current.closes_at != step.closes_at:
                raise ValueError("Session close differs from retained row proof")
            if step.bar and (
                step.bar.volume != 0
                or any(
                    not _bounded_price_operand(value, zone.specification)
                    for value in (step.bar.open, step.bar.high, step.bar.low, step.bar.close)
                )
            ):
                raise ValueError("Decisive bar differs from scoped price inputs")
        if (
            prior.bar
            and zone.wicks
            and (prior.bar.low != zone.wicks[-1].low or prior.bar.high != zone.wicks[-1].high)
        ):
            raise ValueError("Prior bar differs from zone wicks")

        self._validate_sums(steps)

    def _validate_sums(self, steps: tuple[SessionEvidence, ...]) -> None:
        """Bound exact window sums and their differences using only retained prices."""
        limits = self.zone_component.specification
        scale = 10**limits.max_abs_exponent
        default = (Fraction(1, scale), (10**limits.max_input_digits - 1) * scale)
        bounds = {
            w.reference.session: (Fraction(w.low), Fraction(w.high))
            for w in self.zone_component.wicks
        }
        windows = [(set(), Fraction())]
        for step in steps:
            for observation in step.trend.observations:
                if observation.status != "AVAILABLE":
                    continue
                close = observation.assessment_close
                if close is not None:
                    if not _bounded_price_operand(close, limits):
                        raise ValueError("Assessment close exceeds scoped price limits")
                    price = Fraction(close)
                    low, high = bounds.get(step.session, default)
                    if not low <= price <= high:
                        raise ValueError("Assessment close differs from retained wick")
                    bounds[step.session] = (price, price)
                total = observation.exact_sum.fraction()
                if scale % total.denominator:
                    raise ValueError("Trend sum exceeds scoped price precision")
                windows.append((set(observation.window_sessions), total))

        # Common dates cancel, so even overlapping or lagged sums constrain each other.
        def minimum_difference(left, right):
            return sum(bounds.get(day, default)[0] for day in left - right) - sum(
                bounds.get(day, default)[1] for day in right - left
            )

        for left, total in windows:
            for right, other in windows:
                if total - other < minimum_difference(left, right):
                    raise ValueError("Trend sums contradict retained prices")

    def _retained_rows(self, steps: tuple[SessionEvidence, ...]) -> dict[date, BarReference]:
        """Check shared rows once, including partial evidence retained by blocked windows."""
        sources = {(s.sha256, s.retrieved_at): s for s in self.snapshot.metadata.sources}
        publications = {p.session: p for p in self.provenance.publications}
        trends = tuple(o for step in steps for o in step.trend.observations)
        windows = (self.zone_component, *trends)
        references = {ref.session: ref for window in windows for ref in window.contributors}
        required = set()
        for window in windows:
            if window.contributors != tuple(
                references[day] for day in window.window_sessions if day in references
            ):
                raise ValueError("Overlapping windows disagree on retained rows")
            if len(window.contributors) == len(window.window_sessions) and (
                "MISSING_SESSION" in window.reasons or "DUPLICATE_SESSION" in window.reasons
            ):
                raise ValueError("Missing or duplicate session has a retained unique row")
            if window.status == "AVAILABLE":
                if any(
                    previous.source_sha256 == current.source_sha256
                    and previous.source_row >= current.source_row
                    for previous, current in pairwise(window.contributors)
                ):
                    raise ValueError("Retained source rows differ from exchange order")
                required.update(window.window_sessions)
        if required and self.provenance.snapshot_sha256 != self.snapshot.sha256:
            raise ValueError("Incompatible price provenance")
        identities = {(ref.source_sha256, ref.source_row) for ref in references.values()}
        if len(identities) != len(references):
            raise ValueError("Multiple sessions claim the same source row")
        provider = trends[0].provider
        for ref in references.values():
            source = sources.get((ref.source_sha256, ref.retrieved_at))
            publication = publications.get(ref.session)
            verified = publication.verified_at if publication else None
            proven = max(ref.closes_at, ref.retrieved_at, verified or ref.closes_at)
            if (
                source is None
                or source.provider != provider
                or ref.source_row < 0
                or not re.fullmatch(r"[a-f0-9]{64}", ref.row_sha256)
                or ref.publication != publication
                or ref.first_proven_at != proven
            ):
                raise ValueError("Incompatible retained row identity or proof")
            if ref.session in required and (
                source.session_start is None
                or source.session_end is None
                or not source.session_start <= ref.session <= source.session_end
                or verified is None
                or verified < ref.closes_at
                or ref.retrieved_at < ref.closes_at
                or proven > self.as_of
            ):
                raise ValueError("Unproven retained input")
        return references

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


def _trend_provenance(provenance: RollingPriceProvenance) -> InputProvenance:
    return InputProvenance(
        snapshot_sha256=provenance.snapshot_sha256,
        volume_adjustment="unverified",
        publications=provenance.publications,
    )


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
    schedule = calendar.schedule(
        snapshot.metadata.market,
        snapshot.metadata.instrument.venue,
        candidate_session,
        assessed_session,
    )
    if (
        not schedule
        or schedule[0].session != candidate_session
        or schedule[-1].session != assessed_session
    ):
        raise ValueError("Candidate and assessment must be exchange sessions")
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
        trend_provenance = _trend_provenance(provenance)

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
