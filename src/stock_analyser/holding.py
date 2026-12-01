"""Offline exit assessments over a confirmed ledger revision and dated evidence."""

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction
from math import prod
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BeforeValidator, Field, model_validator

from stock_analyser.cache import digest
from stock_analyser.calendars import CalendarSession, SessionCalendar, calendar_reference
from stock_analyser.contracts import Contract, Currency, MarketContext, PositiveInt, PriceBar, Text
from stock_analyser.earnings import (
    EarningsEvidenceReference,
    EarningsSourcePolicy,
    Hash,
    load_earnings_evidence,
    select_earnings_sources,
)
from stock_analyser.ledger import (
    HoldingLedgerSnapshot,
    Positive,
    TradeConfirmation,
    decimal_input,
)


class ConfirmedEntry(Contract):
    execution_id: UUID
    confirmation_sha256: Hash

    @classmethod
    def bind(cls, execution_id: UUID, trade: TradeConfirmation):
        return cls(
            execution_id=execution_id,
            confirmation_sha256=digest(trade.model_dump(mode="json")),
        )

    def resolve(self, ledger: HoldingLedgerSnapshot) -> TradeConfirmation | None:
        trade = ledger.buys.get(self.execution_id)
        if trade is not None and self == self.bind(self.execution_id, trade):
            return trade
        return None


class FrozenHoldingPlan(Contract):
    policy_version: Literal["breakout-holding-1"] = "breakout-holding-1"
    entry: ConfirmedEntry
    # Explicit association supplied when several fills belong to the same plan.
    first_fill: ConfirmedEntry | None = None
    frozen_at: AwareDatetime
    risk_reference: Text
    breakout: Annotated[Fraction, BeforeValidator(decimal_input), Field(gt=0)]
    stop: Positive
    target: Positive
    max_holding_sessions: PositiveInt | None
    close_at_or_below_breakout: bool

    @model_validator(mode="after")
    def ordered_levels(self):
        if not self.stop < self.breakout < self.target:
            raise ValueError("Expected stop < breakout < target")
        return self


class HoldingBar(Contract):
    """A completed regular-session raw bar or its explicitly post-entry portion."""

    instrument_id: UUID
    currency: Currency
    price_basis: Literal["raw"] = "raw"
    bar: PriceBar
    starts_at: AwareDatetime
    available_at: AwareDatetime
    reference: Text


class EarningsExitEvent(Contract):
    event_id: Text
    event_date: date


class ExitCheck(Contract):
    state: Literal["CLEAR", "SCHEDULED", "DUE", "OVERDUE", "OBSERVED", "UNAVAILABLE", "DISABLED"]
    session: date | None = None
    deadline: AwareDatetime | None = None
    available_at: AwareDatetime | None = None
    evidence: tuple[Text, ...] = ()
    earnings_event: EarningsExitEvent | None = None
    review: tuple[Text, ...] = ()

    @property
    def active(self) -> bool:
        return self.state in {"OBSERVED", "DUE", "OVERDUE"}


class LotAssessment(Contract):
    execution_id: UUID
    entry: TradeConfirmation
    quantity: Decimal
    plan: FrozenHoldingPlan | None
    stop: ExitCheck
    target: ExitCheck
    holding_period: ExitCheck
    earnings: ExitCheck
    current_earnings_event: EarningsExitEvent | None = None
    thesis: ExitCheck
    stop_target_order_unknown: bool
    review: tuple[Text, ...]
    next_action: Literal["RECONCILE_EXECUTION", "REVIEW_EVIDENCE", "REVIEW_DEADLINE"] | None

    @property
    def checks(self) -> tuple[ExitCheck, ...]:
        return self.stop, self.target, self.holding_period, self.earnings, self.thesis


class HoldingAssessment(Contract):
    market: MarketContext
    ledger: HoldingLedgerSnapshot
    calendar_version: Text | None
    earnings_sources: tuple[EarningsSourcePolicy, ...]
    lots: tuple[LotAssessment, ...]
    changes: tuple[Text, ...]
    closed_lot_history: tuple[LotAssessment, ...]
    review_required: bool
    no_exit_detected: bool
    recommendation_status: Literal["NOT_EVALUATED"] = "NOT_EVALUATED"


def _unavailable(*reasons: str) -> ExitCheck:
    return ExitCheck(state="UNAVAILABLE", review=tuple(dict.fromkeys(reasons)))


def _deadline(session: CalendarSession, as_of, today, *, available_at, evidence=(), review=()):
    if as_of > session.closes_at:
        state = "OVERDUE"
    elif today == session.session:
        state = "DUE"
    else:
        state = "SCHEDULED"
    return ExitCheck(
        state=state,
        session=session.session,
        deadline=session.closes_at,
        available_at=available_at,
        evidence=evidence,
        review=tuple(dict.fromkeys(review)),
    )


def _schedule(market, ledger, plans, calendar):
    zone = ZoneInfo(market.timezone)
    today = ledger.as_of.astimezone(zone).date()
    entry_days = [
        ledger.buys[lot.execution_id].executed_at.astimezone(zone).date()
        for lot in ledger.position.lots
    ]
    anchors = [
        plan.first_fill.resolve(ledger) for plan in plans.values() if plan.first_fill is not None
    ]
    first_day = min(
        (
            *entry_days,
            *(entry.executed_at.astimezone(zone).date() for entry in anchors if entry is not None),
        )
    )
    duration = max((plan.max_holding_sessions or 1 for plan in plans.values()), default=1)
    venue = ledger.instrument.venue
    try:
        start = first_day - timedelta(days=14)
        end = max(today, max(entry_days) + timedelta(days=duration * 3))
        version, sessions = _venue_schedule(market, venue, calendar, start, end)
    except (OverflowError, ValueError):
        return today, None, ()
    return today, version, sessions


def _venue_schedule(market, venue, calendar, start, end):
    zone = ZoneInfo(market.timezone)
    calendar_reference(market, venue)
    version = calendar.data_version(market, venue)
    sessions = calendar.schedule(market, venue, start, end)
    dates = [item.session for item in sessions]
    if dates != sorted(set(dates)) or any(
        not start <= item.session <= end
        or item.opens_at.astimezone(zone).date() != item.session
        or item.closes_at.astimezone(zone).date() != item.session
        for item in sessions
    ):
        raise ValueError("Invalid venue schedule")
    return version, sessions


def _entry_session(entry, sessions):
    return next((s for s in sessions if s.opens_at <= entry.executed_at < s.closes_at), None)


def _holding_deadline(plan, entry_session, sessions, ledger, today):
    if plan is None:
        return _unavailable("FROZEN_ENTRY_PLAN_UNAVAILABLE")
    if plan.max_holding_sessions is None:
        return _unavailable("HOLDING_PERIOD_UNSET")
    if not sessions:
        return _unavailable("HOLDING_CALENDAR_UNAVAILABLE")
    if entry_session is None:
        return _unavailable("ENTRY_REGULAR_SESSION_UNAVAILABLE")
    eligible = [s for s in sessions if s.session >= entry_session.session]
    if len(eligible) < plan.max_holding_sessions:
        return _unavailable("HOLDING_CALENDAR_UNAVAILABLE")
    return _deadline(
        eligible[plan.max_holding_sessions - 1],
        ledger.as_of,
        today,
        available_at=ledger.as_of,
        evidence=(plan.risk_reference,),
    )


def _earnings_deadline(
    ledger, market, sources, evidence, errors, calendar, entry_day, holding, today
):
    selected, usable, source_reasons = select_earnings_sources(
        ledger.instrument,
        market.timezone,
        ledger.as_of,
        sources,
        evidence,
    )
    reasons = list((*errors, *source_reasons))
    if holding.session is None:
        reasons.append("HOLDING_WINDOW_UNAVAILABLE")
    horizon = max(today, holding.session or today)
    event_sets = []
    available = []
    for source in selected:
        sid = source.source_id
        if not source.coverage_start <= today <= horizon <= source.coverage_end:
            reasons.append(f"{sid}:FORWARD_COVERAGE_INCOMPLETE")
        if source.recent_event_state == "UNKNOWN":
            reasons.append(f"{sid}:RECENT_EVENT_UNKNOWN")
        # A calendar retrieved after an event can carry that event as the recent release.
        dates = set()
        for event in (*source.events, source.recent_event):
            if event is None or event.release_state == "CANCELLED":
                continue
            day = event.announcement.normalized_session_date
            if day is None or event.release_state not in {"SCHEDULED", "CONFIRMED"}:
                reasons.append(f"{sid}:EVENT_UNRESOLVED")
            elif event.announcement.published_at is None:
                reasons.append(f"{sid}:EVENT_PUBLICATION_UNVERIFIED")
            elif day >= entry_day and (event.release_state == "CONFIRMED" or day >= today):
                dates.add((event.event_id, day))
            elif event.release_state == "SCHEDULED" and day < today:
                reasons.append(f"{sid}:PAST_SCHEDULED_EVENT")
        if source in usable:
            event_sets.append(dates)
            available.append(source.available_at)

    # Corroborated dates survive unrelated missing coverage or unresolved event dates.
    if event_sets and any(events != event_sets[0] for events in event_sets):
        reasons.append("EARNINGS_SOURCE_CONFLICT")
    agreed = set()
    if (
        len(usable) == len(sources)
        and {source.role for source in sources} == {"issuer", "independent"}
        and len({source.publisher_id for source in sources}) == len(sources)
    ):
        agreed = set.intersection(*event_sets)
    if agreed:
        event_id, day = min(agreed, key=lambda event: (event[1], event[0]))
        # An unsupported earnings date cannot invalidate the holding and price calendar.
        try:
            _, prior = _venue_schedule(
                market,
                ledger.instrument.venue,
                calendar,
                day - timedelta(days=14),
                day - timedelta(days=1),
            )
        except (OverflowError, ValueError):
            prior = ()
        event = EarningsExitEvent(event_id=event_id, event_date=day)
        references = (event_id, *(source.coverage_reference for source in usable))
        if prior:
            return _deadline(
                prior[-1],
                ledger.as_of,
                today,
                available_at=max(available),
                evidence=references,
                review=reasons,
            ).model_copy(update={"earnings_event": event})
        return ExitCheck(
            state="UNAVAILABLE",
            available_at=max(available),
            evidence=references,
            earnings_event=event,
            review=tuple(dict.fromkeys((*reasons, "PRE_EVENT_CALENDAR_UNAVAILABLE"))),
        )
    if reasons:
        return _unavailable(*reasons)
    return ExitCheck(
        state="CLEAR",
        available_at=max(available),
        evidence=tuple(source.coverage_reference for source in usable),
    )


def _session_price_bars(ledger, session, options):
    """Resolve records for each window and check the consistency of nested windows."""
    windows = defaultdict(list)
    for bar in options:
        windows[bar.starts_at].append(bar)

    usable, reasons = [], []
    for start, records in sorted(windows.items()):
        if ledger.position.reconciliation_required or any(
            start < split.effective_at <= session.closes_at for split in ledger.splits
        ):
            reasons.append("PRICE_BASIS_UNRESOLVED")
            continue
        prices = {(r.bar.open, r.bar.high, r.bar.low, r.bar.close) for r in records}
        if len(prices) != 1:
            reasons.append("PRICE_BAR_CONFLICT")
            continue
        usable.append(min(records, key=lambda record: (record.available_at, record.reference)))

    # Each window ends at the same close. A narrower window's extrema must
    # fit within the wider window and both must have the same closing price.
    if any(
        not wide.bar.low <= narrow.bar.low <= narrow.bar.high <= wide.bar.high
        or wide.bar.close != narrow.bar.close
        for wide, narrow in zip(usable, usable[1:], strict=False)
    ):
        return (), tuple(dict.fromkeys((*reasons, "PRICE_BAR_CONFLICT")))
    return usable, tuple(dict.fromkeys(reasons))


def _price_checks(ledger, plan, entry, entry_session, sessions, bars):
    names = ("stop", "target", "thesis")
    disabled = ExitCheck(state="DISABLED")
    if plan is None or entry_session is None:
        reason = (
            "FROZEN_ENTRY_PLAN_UNAVAILABLE"
            if plan is None
            else "ENTRY_REGULAR_SESSION_UNAVAILABLE"
            if sessions
            else "HOLDING_CALENDAR_UNAVAILABLE"
        )
        unavailable = _unavailable(reason)
        return (
            unavailable,
            unavailable,
            (disabled if plan and not plan.close_at_or_below_breakout else unavailable),
        )

    review = {name: [] for name in names}
    observed = {}
    latest = {}
    for session in sessions:
        if session.session < entry_session.session or session.closes_at > ledger.as_of:
            continue
        start = max(session.opens_at, entry.executed_at)
        options = [
            bar
            for bar in bars.get(session.session, ())
            if session.opens_at <= bar.starts_at < session.closes_at
            and session.closes_at <= bar.available_at <= ledger.as_of
        ]
        usable, reasons = _session_price_bars(ledger, session, options)
        if not options:
            reasons = ("COMPLETED_PRICE_BAR_UNAVAILABLE",)
        for name in names:
            review[name].extend(f"{reason}:{session.session}" for reason in reasons)
        if not usable:
            continue

        exact = next((bar for bar in usable if bar.starts_at == start), None)
        if exact is None:
            for name in ("stop", "target"):
                review[name].append(f"PRICE_WINDOW_INCOMPLETE:{session.session}")
        else:
            latest["stop"] = latest["target"] = exact

        # The earliest published proof is sufficient, even for a shorter
        # window. Pre-entry extrema cannot establish a post-fill touch.
        for bar in sorted(usable, key=lambda record: (record.available_at, record.starts_at)):
            ratio = prod(
                (
                    Fraction(split.ratio)
                    for split in ledger.splits
                    if entry.executed_at < split.effective_at <= bar.starts_at
                ),
                start=Fraction(1),
            )
            comparisons = (
                Fraction(bar.bar.low) * ratio <= Fraction(plan.stop),
                Fraction(bar.bar.high) * ratio >= Fraction(plan.target),
                Fraction(bar.bar.close) * ratio <= Fraction(plan.breakout),
            )
            latest["thesis"] = bar
            for name, reached in zip(names, comparisons, strict=True):
                if (
                    reached
                    and name not in observed
                    and (name == "thesis" or bar.starts_at >= start)
                ):
                    observed[name] = ExitCheck(
                        state="OBSERVED",
                        session=session.session,
                        available_at=bar.available_at,
                        evidence=(bar.reference,),
                    )

    checks = []
    for name in names:
        if name == "thesis" and not plan.close_at_or_below_breakout:
            checks.append(disabled)
            continue
        current = observed.get(name)
        if current:
            checks.append(current.model_copy(update={"review": tuple(review[name])}))
        elif review[name] or name not in latest:
            checks.append(_unavailable(*(review[name] or ("NO_COMPLETED_POST_ENTRY_BAR",))))
        else:
            bar = latest[name]
            checks.append(
                ExitCheck(
                    state="CLEAR",
                    session=bar.bar.session,
                    available_at=bar.available_at,
                    evidence=(bar.reference,),
                )
            )
    return tuple(checks)


def _retain_observed_price(current: ExitCheck, previous: ExitCheck) -> ExitCheck:
    if previous.state == "OBSERVED" and (
        current.state != "OBSERVED" or previous.session <= current.session
    ):
        return previous.model_copy(update={"review": current.review})
    return current


def _assess_lot(
    ledger,
    market,
    lot,
    plan,
    today,
    sessions,
    bars,
    sources,
    evidence,
    errors,
    prior,
    calendar,
    carry_earnings,
):
    entry = ledger.buys[lot.execution_id]
    review = []
    if plan is None or plan.entry.resolve(ledger) is None or plan.frozen_at > entry.executed_at:
        plan = None
        review.append("FROZEN_ENTRY_PLAN_UNAVAILABLE")
    anchor = entry
    if plan and plan.first_fill:
        anchor = plan.first_fill.resolve(ledger)
        if anchor is None or not plan.frozen_at <= anchor.executed_at <= entry.executed_at:
            anchor = None
            review.append("FIRST_FILL_UNAVAILABLE")
    if prior and (prior.plan != plan or prior.entry != entry):
        prior = None

    entry_session = _entry_session(entry, sessions)
    first_session = _entry_session(anchor, sessions) if anchor is not None else None
    holding = _holding_deadline(plan, first_session, sessions, ledger, today)
    earnings = _earnings_deadline(
        ledger,
        market,
        sources,
        evidence,
        errors,
        calendar,
        entry.executed_at.astimezone(ZoneInfo(market.timezone)).date(),
        holding,
        today,
    )
    current_earnings_event = earnings.earnings_event
    if (
        prior
        and carry_earnings
        and prior.earnings.deadline is not None
        and (
            (earnings.state == "UNAVAILABLE" and prior.earnings.active)
            or (
                prior.earnings.state == "OVERDUE"
                and (earnings.deadline is None or prior.earnings.deadline < earnings.deadline)
            )
        )
    ):
        earnings = prior.earnings.model_copy(
            update={
                "state": "OVERDUE"
                if ledger.as_of > prior.earnings.deadline
                else prior.earnings.state,
                "review": (*earnings.review, "EARLIER_EARNINGS_EXIT_UNRECONCILED"),
            }
        )
    stop, target, thesis = _price_checks(ledger, plan, entry, entry_session, sessions, bars)
    if prior:
        stop = _retain_observed_price(stop, prior.stop)
        target = _retain_observed_price(target, prior.target)
        thesis = _retain_observed_price(thesis, prior.thesis)
    checks = (stop, target, holding, earnings, thesis)
    if ledger.position.reconciliation_required:
        review.append("CORPORATE_ACTION_RECONCILIATION_REQUIRED")
    if not ledger.position.accounting_complete:
        review.append("LEDGER_ACCOUNTING_INCOMPLETE")
    for check in checks:
        review.extend(check.review)
    reconcile = any(check.state in {"OBSERVED", "OVERDUE"} for check in checks) or bool(
        ledger.position.reconciliation_required
    )
    return LotAssessment(
        execution_id=lot.execution_id,
        entry=entry,
        quantity=lot.quantity,
        plan=plan,
        stop=stop,
        target=target,
        holding_period=holding,
        earnings=earnings,
        current_earnings_event=current_earnings_event,
        thesis=thesis,
        stop_target_order_unknown=(
            stop.state == target.state == "OBSERVED"
            and (stop.session == target.session or bool(stop.review or target.review))
        ),
        review=tuple(dict.fromkeys(review)),
        next_action=(
            "RECONCILE_EXECUTION"
            if reconcile
            else "REVIEW_DEADLINE"
            if any(check.state == "DUE" for check in checks)
            else "REVIEW_EVIDENCE"
            if review
            else "REVIEW_DEADLINE"
            if any(check.state == "SCHEDULED" for check in checks)
            else None
        ),
    )


def _changes(previous, ledger, lots, same_scope):
    if previous is None:
        return ()
    if not same_scope:
        return ("ASSESSMENT_SCOPE_CHANGED",)
    changes = []
    if previous.ledger.revision != ledger.revision:
        changes.append("LEDGER_REVISION_CHANGED")
    if previous.ledger.position.quantity != ledger.position.quantity:
        changes.append("CONFIRMED_QUANTITY_CHANGED")
    prior = {lot.execution_id: lot for lot in previous.lots}
    current = {lot.execution_id: lot for lot in lots}
    if prior.keys() != current.keys():
        changes.append("OPEN_LOTS_CHANGED")
    if previous.ledger.position.quantity > 0 and ledger.position.quantity == 0:
        changes.append("POSITION_CLOSED")
    for execution_id in prior:
        if execution_id not in current:
            continue
        old, new = prior[execution_id], current[execution_id]
        if old.plan != new.plan or old.entry != new.entry:
            changes.append("ENTRY_CONTEXT_CHANGED")
        elif old.current_earnings_event != new.current_earnings_event or [
            (c.state, c.deadline, c.earnings_event, c.review) for c in old.checks
        ] != [(c.state, c.deadline, c.earnings_event, c.review) for c in new.checks]:
            changes.append("EXIT_CHECKS_CHANGED")
    return tuple(dict.fromkeys(changes))


def assess_holding(
    market: MarketContext,
    ledger: HoldingLedgerSnapshot,
    calendar: SessionCalendar,
    *,
    plans: tuple[FrozenHoldingPlan, ...] = (),
    prices: tuple[HoldingBar, ...] = (),
    earnings_sources: tuple[EarningsSourcePolicy, ...] = (),
    earnings_references: tuple[EarningsEvidenceReference, ...] = (),
    previous: HoldingAssessment | None = None,
) -> HoldingAssessment:
    """Evaluate each remaining FIFO lot. The report cutoff is the ledger snapshot cutoff."""
    market.validate_instrument(ledger.instrument)
    by_entry = {plan.entry.execution_id: plan for plan in plans}
    if len(by_entry) != len(plans):
        raise ValueError("Multiple frozen plans supplied for one execution")
    if len({source.source_id for source in earnings_sources}) != len(earnings_sources):
        raise ValueError("Duplicate earnings source policy")
    same_holding = bool(
        previous
        and previous.market == market
        and previous.ledger.instrument == ledger.instrument
        and previous.ledger.as_of < ledger.as_of
    )
    same_scope = same_holding and {s.source_id: s for s in previous.earnings_sources} == {
        s.source_id: s for s in earnings_sources
    }
    prior = {}
    if same_holding and previous.ledger.splits == tuple(
        split for split in ledger.splits if split.effective_at <= previous.ledger.as_of
    ):
        prior = {lot.execution_id: lot for lot in previous.lots}
    lots = ()
    version = None
    if ledger.position.lots:
        evidence, errors = load_earnings_evidence(earnings_references)
        bars = defaultdict(list)
        for bar in prices:
            if (bar.instrument_id, bar.currency) == (
                ledger.instrument.instrument_id,
                ledger.position.currency,
            ):
                bars[bar.bar.session].append(bar)
        active_plans = {
            lot.execution_id: by_entry[lot.execution_id]
            for lot in ledger.position.lots
            if lot.execution_id in by_entry
        }
        today, version, sessions = _schedule(market, ledger, active_plans, calendar)
        carry_earnings = same_scope and previous.calendar_version == version
        lots = tuple(
            _assess_lot(
                ledger,
                market,
                lot,
                by_entry.get(lot.execution_id),
                today,
                sessions,
                bars,
                earnings_sources,
                evidence,
                errors,
                prior.get(lot.execution_id),
                calendar,
                carry_earnings,
            )
            for lot in ledger.position.lots
        )
    review_required = bool(
        ledger.position.reconciliation_required
        or not ledger.position.accounting_complete
        or any(lot.review or lot.next_action == "RECONCILE_EXECUTION" for lot in lots)
    )
    open_ids = {lot.execution_id for lot in lots}
    closed_lot_history = ()
    if same_scope:
        closed_lot_history = tuple(
            lot
            for lot in (*previous.closed_lot_history, *previous.lots)
            if lot.execution_id not in open_ids
            and lot.entry == ledger.buys.get(lot.execution_id)
            and (lot.review or any(check.active for check in lot.checks))
        )
    return HoldingAssessment(
        market=market,
        ledger=ledger,
        calendar_version=version,
        earnings_sources=earnings_sources,
        lots=lots,
        changes=_changes(previous, ledger, lots, same_scope),
        closed_lot_history=closed_lot_history,
        review_required=review_required,
        no_exit_detected=bool(lots)
        and not review_required
        and not any(check.active for lot in lots for check in lot.checks),
    )
