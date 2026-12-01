from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from stock_analyser.calendars import ExchangeCalendarAdapter
from stock_analyser.contracts import PriceBar
from stock_analyser.earnings import freeze_earnings_evidence
from stock_analyser.earnings_example import example_inputs
from stock_analyser.fixtures import fixture_id
from stock_analyser.holding import ConfirmedEntry, HoldingAssessment, HoldingBar, assess_holding
from stock_analyser.holding_example import example_steps
from stock_analyser.ledger import CorporateAction, fifo
from stock_analyser.markets import US_MARKET


@pytest.fixture(scope="module")
def walkthrough(tmp_path_factory):
    return dict(example_steps(tmp_path_factory.mktemp("holding-walkthrough")))


def test_confirmed_position_walkthrough(walkthrough):
    normal, missing, due, partial, overdue, closed = walkthrough.values()
    assert normal.no_exit_detected
    assert normal.lots[0].earnings.state == "SCHEDULED"
    assert normal.lots[0].thesis.state == "DISABLED"
    assert normal.ledger.position.cost_basis == Decimal("917.55")
    for result in (missing, due, partial, overdue):
        assert result.review_required and not result.no_exit_detected
        assert result.lots[0].earnings.state == "UNAVAILABLE"
        assert result.lots[0].holding_period.deadline == datetime(2026, 11, 4, 21, tzinfo=UTC)
    assert due.lots[0].holding_period.state == "DUE"
    assert due.ledger.position.quantity == 9
    assert partial.lots[0].holding_period.state == "DUE"
    assert partial.lots[0].quantity == 5
    assert partial.ledger.position.cost_basis == Decimal("509.75")
    assert partial.ledger.position.realized_pnl == 8
    assert "CONFIRMED_QUANTITY_CHANGED" in partial.changes
    assert overdue.lots[0].holding_period.state == "OVERDUE"
    assert overdue.lots[0].next_action == "RECONCILE_EXECUTION"
    assert overdue.lots[0].quantity == 5
    assert "POSITION_CLOSED" in closed.changes
    assert closed.ledger.position.quantity == closed.ledger.position.cost_basis == 0
    assert closed.ledger.position.realized_pnl == 13
    assert not closed.lots and not closed.review_required
    assert closed.closed_lot_history == overdue.lots
    assert HoldingAssessment.model_validate_json(overdue.model_dump_json()) == overdue


def price(assessment, session, start, *, low="102", high="104", close="103", available_at=None):
    return HoldingBar(
        instrument_id=assessment.ledger.instrument.instrument_id,
        currency=assessment.ledger.position.currency,
        starts_at=start,
        available_at=available_at or session.closes_at,
        reference=f"synthetic://price/{session.session}",
        bar=PriceBar(
            session=session.session, open=close, high=high, low=low, close=close, volume="202"
        ),
    )


def test_touches_on_same_bar_and_recovery_preserve_confirmed_quantity(walkthrough):
    result = walkthrough["normal"]
    calendar = ExchangeCalendarAdapter()
    ledger = result.ledger
    plan = result.lots[0].plan.model_copy(update={"close_at_or_below_breakout": True})
    first, second = calendar.schedule(
        US_MARKET, ledger.instrument.venue, date(2026, 10, 8), date(2026, 10, 9)
    )
    start = result.lots[0].entry.executed_at
    full_day = price(result, first, first.opens_at, low="98", high="108", close="101")
    recovery = price(result, second, second.opens_at)
    daily = assess_holding(US_MARKET, ledger, calendar, plans=(plan,), prices=(full_day, recovery))
    assert daily.lots[0].thesis.state == "OBSERVED"
    assert daily.lots[0].stop.state == daily.lots[0].target.state == "UNAVAILABLE"
    post_fill = price(result, first, start, low="99", high="108", close="101")
    both = assess_holding(US_MARKET, ledger, calendar, plans=(plan,), prices=(post_fill, recovery))
    lot = both.lots[0]
    assert lot.stop.state == lot.target.state == lot.thesis.state == "OBSERVED"
    assert lot.stop_target_order_unknown
    assert lot.quantity == 9
    later = assess_holding(
        US_MARKET,
        ledger.model_copy(update={"as_of": ledger.as_of + timedelta(minutes=1)}),
        calendar,
        plans=(plan,),
        prices=(recovery,),
        previous=both,
    )
    assert later.lots[0].stop.state == later.lots[0].target.state == "OBSERVED"
    assert later.lots[0].stop.review == ("COMPLETED_PRICE_BAR_UNAVAILABLE:2026-10-08",)
    assert later.lots[0].quantity == 9


def test_split_prices_and_unavailable_future_bars(walkthrough):
    result = walkthrough["normal"]
    calendar = ExchangeCalendarAdapter()
    ledger = result.ledger
    entry = result.lots[0].entry
    first, second = calendar.schedule(
        US_MARKET, ledger.instrument.venue, date(2026, 10, 8), date(2026, 10, 9)
    )
    split = CorporateAction(
        instrument_id=ledger.instrument.instrument_id,
        kind="SPLIT",
        ratio="2",
        effective_at=second.opens_at,
        reason="fixture",
        idempotency_key="holding-split",
    )
    execution_id = result.lots[0].execution_id
    ledger = ledger.model_copy(
        update={
            "position": fifo([(execution_id, entry)], [(fixture_id("holding-split"), split)]),
            "splits": (split,),
        }
    )
    before_split = price(result, first, entry.executed_at)
    after_split = price(result, second, second.opens_at, low="50", high="54", close="52")
    plan = result.lots[0].plan
    assessment = assess_holding(
        US_MARKET,
        ledger,
        calendar,
        plans=(plan,),
        prices=(before_split, after_split),
    )
    assert assessment.lots[0].stop.state == "CLEAR"
    assert assessment.lots[0].target.state == "OBSERVED"
    assert assessment.lots[0].quantity == 18
    unpublished = after_split.model_copy(
        update={"available_at": ledger.as_of + timedelta(seconds=1)}
    )
    assessment = assess_holding(
        US_MARKET,
        ledger,
        calendar,
        plans=(plan,),
        prices=(before_split, unpublished),
    )
    assert assessment.lots[0].stop.state == assessment.lots[0].target.state == "UNAVAILABLE"


def test_fill_group_clock_and_correction(walkthrough):
    result = walkthrough["normal"]
    ledger = result.ledger
    plan = result.lots[0].plan
    entry_id, buy = plan.entry.execution_id, result.lots[0].entry
    later = buy.model_copy(
        update={
            "executed_at": buy.executed_at + timedelta(days=1),
            "idempotency_key": "later-fill",
        }
    )
    later_id = fixture_id("holding-later-fill")
    later_plan = plan.model_copy(
        update={
            "entry": ConfirmedEntry.bind(later_id, later),
            "first_fill": plan.entry,
        }
    )
    ledger = ledger.model_copy(
        update={
            "buys": {entry_id: buy, later_id: later},
            "position": fifo([(entry_id, buy), (later_id, later)]),
        }
    )
    calendar = ExchangeCalendarAdapter()
    result = assess_holding(US_MARKET, ledger, calendar, plans=(plan, later_plan))
    assert result.lots[0].holding_period.deadline == result.lots[1].holding_period.deadline
    corrected = buy.model_copy(update={"price": Decimal("101.50")})
    ledger = ledger.model_copy(
        update={
            "buys": {entry_id: corrected, later_id: later},
            "position": fifo([(entry_id, corrected), (later_id, later)]),
        }
    )
    invalidated = assess_holding(US_MARKET, ledger, calendar, plans=(plan, later_plan))
    assert invalidated.lots[0].plan is None
    assert invalidated.lots[0].holding_period.state == "UNAVAILABLE"
    assert invalidated.lots[1].holding_period.state == "UNAVAILABLE"
    assert "FIRST_FILL_UNAVAILABLE" in invalidated.lots[1].review


def earnings_references(tmp_path, sources, stamp, event_day, *, include_unknown=False):
    refs = []
    for source in sources:
        event = source.events[0]
        announcement = event.announcement.model_copy(
            update={
                "original_date": event_day,
                "normalized_session_date": event_day,
                "published_at": stamp,
                "retrieved_at": stamp,
            }
        )
        events = [event.model_copy(update={"announcement": announcement})]
        if include_unknown:
            unknown = announcement.model_copy(
                update={
                    "evidence_id": fixture_id(f"unknown-event:{source.source_id}"),
                    "original_timezone": "UTC",
                    "normalized_session_date": None,
                }
            )
            events.append(event.model_copy(update={"event_id": "unknown", "announcement": unknown}))
        revised = source.model_copy(
            update={
                "coverage_start": date(2026, 10, 8),
                "coverage_as_of": stamp,
                "published_at": stamp,
                "retrieved_at": stamp,
                "available_at": stamp,
                "events": tuple(events),
            }
        )
        refs.append(freeze_earnings_evidence(tmp_path, revised))
    return tuple(refs)


@pytest.mark.parametrize("event_day", (date(2026, 10, 12), date(2099, 10, 12)))
def test_holding_deadline_is_independent_of_earnings(walkthrough, tmp_path, event_day):
    normal = walkthrough["normal"]
    ledger = normal.ledger
    _, policy, sources = example_inputs()
    refs = earnings_references(tmp_path, sources, ledger.as_of, event_day, include_unknown=True)

    class BoundedCalendar(ExchangeCalendarAdapter):
        def schedule(self, market, venue, start, end):
            if end.year > 2026:
                raise ValueError("Event date outside fixture calendar")
            return super().schedule(market, venue, start, end)

    calendar = BoundedCalendar()
    plan = normal.lots[0].plan
    result = assess_holding(
        US_MARKET,
        ledger,
        calendar,
        plans=(plan,),
        earnings_sources=policy.sources,
        earnings_references=refs,
    )
    lot = result.lots[0]
    assert lot.holding_period.state == "SCHEDULED"
    assert lot.earnings.earnings_event.event_date == event_day
    if event_day.year > 2026:
        assert lot.earnings.state == "UNAVAILABLE"
        assert "PRE_EVENT_CALENDAR_UNAVAILABLE" in lot.earnings.review
        return
    assert lot.earnings.deadline == datetime(2026, 10, 9, 20, tzinfo=UTC)
    assert lot.earnings.state == "OVERDUE"
    assert lot.earnings.review == ("issuer:EVENT_UNRESOLVED", "independent:EVENT_UNRESOLVED")
    later = assess_holding(
        US_MARKET,
        ledger.model_copy(update={"as_of": ledger.as_of + timedelta(days=1)}),
        calendar,
        plans=(plan,),
        earnings_sources=policy.sources,
        previous=result,
    )
    assert later.lots[0].earnings.state == "OVERDUE"
    assert "EARLIER_EARNINGS_EXIT_UNRECONCILED" in later.lots[0].earnings.review


@pytest.mark.parametrize("change", ("calendar-outage", "reordered-sources", "backdated-split"))
def test_observed_stop_survives_independent_evidence_gaps(walkthrough, change):
    normal = walkthrough["normal"]
    ledger, sources = normal.ledger, normal.earnings_sources
    lot = normal.lots[0]
    calendar = ExchangeCalendarAdapter()
    entry_day = lot.entry.executed_at.date()
    (session,) = calendar.schedule(US_MARKET, ledger.instrument.venue, entry_day, entry_day)
    touched = price(normal, session, lot.entry.executed_at, low="98")
    previous = assess_holding(
        US_MARKET, ledger, calendar, plans=(lot.plan,), prices=(touched,), earnings_sources=sources
    )
    assert previous.lots[0].stop.state == "OBSERVED"
    ledger = ledger.model_copy(update={"as_of": ledger.as_of + timedelta(minutes=1)})

    if change == "calendar-outage":

        class UnavailableCalendar(ExchangeCalendarAdapter):
            def schedule(self, market, venue, start, end):
                raise ValueError("Calendar temporarily unavailable")

        calendar = UnavailableCalendar()
    elif change == "reordered-sources":
        sources = sources[::-1]
    else:
        split = CorporateAction(
            instrument_id=ledger.instrument.instrument_id,
            kind="SPLIT",
            ratio="2",
            effective_at=session.closes_at - timedelta(hours=1),
            reason="confirmed backdated split",
            idempotency_key="backdated-split",
        )
        ledger = ledger.model_copy(
            update={
                "splits": (split,),
                "position": fifo(
                    [(lot.execution_id, lot.entry)], [(fixture_id("backdated-split"), split)]
                ),
            }
        )

    updated = assess_holding(
        US_MARKET, ledger, calendar, plans=(lot.plan,), earnings_sources=sources, previous=previous
    )
    checked = updated.lots[0]
    if change == "backdated-split":
        assert checked.stop.state == "UNAVAILABLE"
        return
    assert checked.stop.state == "OBSERVED"
    assert checked.stop.evidence == (touched.reference,)
    assert checked.next_action == "RECONCILE_EXECUTION"
    if change == "calendar-outage":
        assert checked.stop.review == ("HOLDING_CALENDAR_UNAVAILABLE",)
    else:
        assert "ASSESSMENT_SCOPE_CHANGED" not in updated.changes


@pytest.mark.parametrize(
    "window,offset,low,expected,incomplete",
    (
        ("nested", 10, "99", "OBSERVED", True),
        ("covers-full-window", -5, "97", "OBSERVED", False),
        ("identical", 0, "98", "OBSERVED", True),
        ("same-window-conflict", 0, "97", "UNAVAILABLE", False),
        ("nested-conflict", 10, "97", "UNAVAILABLE", False),
    ),
)
def test_price_windows_distinguish_nesting_and_conflicts(
    walkthrough, window, offset, low, expected, incomplete
):
    normal = walkthrough["normal"]
    ledger, lot = normal.ledger, normal.lots[0]
    calendar = ExchangeCalendarAdapter()
    start = lot.entry.executed_at
    first, second = calendar.schedule(
        US_MARKET, ledger.instrument.venue, start.date(), ledger.as_of.date()
    )
    partial_start = start + timedelta(minutes=5)
    partial = price(normal, first, partial_start, low="98")
    other = price(normal, first, partial_start + timedelta(minutes=offset), low=low).model_copy(
        update={"reference": f"synthetic://price/{window}"}
    )
    later = price(normal, second, second.opens_at)
    result = assess_holding(
        US_MARKET,
        ledger,
        calendar,
        plans=(lot.plan,),
        prices=(other, partial, later),
    )
    stop = result.lots[0].stop
    assert stop.state == expected
    assert (f"PRICE_BAR_CONFLICT:{first.session}" in stop.review) == (expected == "UNAVAILABLE")
    assert (f"PRICE_WINDOW_INCOMPLETE:{first.session}" in stop.review) == incomplete


def test_earnings_date_change_with_same_deadline_is_visible(walkthrough, tmp_path):
    normal = walkthrough["normal"]
    ledger = normal.ledger
    calendar = ExchangeCalendarAdapter()
    plan = normal.lots[0].plan
    _, policy, sources = example_inputs()
    saturday, monday = date(2026, 10, 10), date(2026, 10, 12)
    earlier = assess_holding(
        US_MARKET,
        ledger,
        calendar,
        plans=(plan,),
        earnings_sources=policy.sources,
        earnings_references=earnings_references(tmp_path, sources, ledger.as_of, saturday),
    )
    ledger = ledger.model_copy(update={"as_of": ledger.as_of + timedelta(minutes=1)})
    updated = assess_holding(
        US_MARKET,
        ledger,
        calendar,
        plans=(plan,),
        earnings_sources=policy.sources,
        earnings_references=earnings_references(tmp_path, sources, ledger.as_of, monday),
        previous=earlier,
    )

    first, second = earlier.lots[0].earnings, updated.lots[0].earnings
    assert first.state == second.state == "OVERDUE"
    assert first.deadline == second.deadline == datetime(2026, 10, 9, 20, tzinfo=UTC)
    assert first.earnings_event.event_id == second.earnings_event.event_id
    assert first.earnings_event.event_date == saturday
    assert second.earnings_event.event_date == monday
    assert updated.changes == ("EXIT_CHECKS_CHANGED",)

    tuesday = date(2026, 10, 13)
    ledger = ledger.model_copy(update={"as_of": ledger.as_of + timedelta(minutes=1)})
    later = assess_holding(
        US_MARKET,
        ledger,
        calendar,
        plans=(plan,),
        earnings_sources=policy.sources,
        earnings_references=earnings_references(tmp_path, sources, ledger.as_of, tuesday),
        previous=updated,
    )
    lot = later.lots[0]
    assert lot.earnings.deadline == second.deadline
    assert lot.earnings.earnings_event.event_date == monday
    assert lot.current_earnings_event.event_date == tuesday
    assert later.changes == ("EXIT_CHECKS_CHANGED",)
