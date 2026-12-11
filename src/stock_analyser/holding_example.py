"""Run the synthetic nine-share holding walkthrough with no live providers."""

import argparse
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from stock_analyser.calendars import ExchangeCalendarAdapter
from stock_analyser.collection import encode, immutable_write
from stock_analyser.contracts import PriceBar
from stock_analyser.earnings import freeze_earnings_evidence
from stock_analyser.earnings_example import example_inputs
from stock_analyser.fixtures import fixture_id
from stock_analyser.holding import ConfirmedEntry, FrozenHoldingPlan, HoldingBar, assess_holding
from stock_analyser.ledger import Fee, HoldingLedgerSnapshot, TradeConfirmation, fifo
from stock_analyser.markets import US_MARKET


def example_steps(output: Path):
    previous = None
    calendar = ExchangeCalendarAdapter()
    for name, ledger, arguments in example_step_inputs(output, US_MARKET, calendar):
        previous = assess_holding(US_MARKET, ledger, calendar, previous=previous, **arguments)
        yield name, previous


def example_step_inputs(
    output: Path, market, calendar, *, stock=None, risk_reference=None, frozen_at=None
):
    context, earnings_policy, earnings_sources = example_inputs()
    stock = stock or context.instrument
    zone = ZoneInfo(market.timezone)
    entry_id = fixture_id("holding-example:buy")
    trade_fields = dict(instrument_id=stock.instrument_id, venue=stock.venue, currency="USD")
    buy = TradeConfirmation(
        **trade_fields,
        side="BUY",
        quantity="9",
        price="101.90",
        fees=(Fee(amount="0.45", currency="USD"),),
        executed_at=datetime(2026, 10, 8, 10, tzinfo=zone),
        idempotency_key="holding-example-buy",
    )
    partial = TradeConfirmation(
        **trade_fields,
        side="SELL",
        quantity="4",
        price="104",
        fees=(Fee(amount="0.20", currency="USD"),),
        executed_at=datetime(2026, 11, 4, 15, 30, tzinfo=zone),
        idempotency_key="holding-example-partial",
    )
    final = TradeConfirmation(
        **trade_fields,
        side="SELL",
        quantity="5",
        price="103",
        fees=(Fee(amount="0.25", currency="USD"),),
        executed_at=datetime(2026, 11, 5, 10, tzinfo=zone),
        idempotency_key="holding-example-final",
    )
    plan = FrozenHoldingPlan(
        entry=ConfirmedEntry.bind(entry_id, buy),
        frozen_at=frozen_at or buy.executed_at - timedelta(days=1),
        risk_reference=risk_reference or "synthetic://holding-walkthrough/risk-v1",
        breakout="101",
        stop="99",
        target="108",
        max_holding_sessions=20,
        close_at_or_below_breakout=False,
    )
    sessions = calendar.schedule(market, stock.venue, date(2026, 10, 8), date(2026, 11, 4))
    prices = tuple(
        HoldingBar(
            instrument_id=stock.instrument_id,
            currency="USD",
            starts_at=max(session.opens_at, buy.executed_at),
            available_at=session.closes_at + timedelta(hours=1),
            reference=f"synthetic://holding-walkthrough/prices/{session.session}",
            bar=PriceBar(
                session=session.session,
                open="103",
                high="104",
                low="102",
                close="103",
                volume="1000",
            ),
        )
        for session in sessions
    )
    initial = datetime(2026, 10, 9, 18, tzinfo=zone)
    refs = []
    for source in earnings_sources:
        event = source.events[0]
        event_day = date(2026, 11, 5)
        announcement = event.announcement.model_copy(
            update={
                "original_date": event_day,
                "normalized_session_date": event_day,
                "published_at": initial - timedelta(hours=2),
                "retrieved_at": initial,
            }
        )
        timed_source = source.model_copy(
            update={
                "events": (event.model_copy(update={"announcement": announcement}),),
                "coverage_start": buy.executed_at.date(),
                "coverage_as_of": initial - timedelta(hours=1),
                "published_at": initial,
                "retrieved_at": initial,
                "available_at": initial,
            }
        )
        refs.append(freeze_earnings_evidence(output / "earnings", timed_source))

    executions = (
        (entry_id, buy),
        (fixture_id("holding-example:partial"), partial),
        (fixture_id("holding-example:final"), final),
    )
    steps = (
        ("normal", initial, 1, tuple(refs)),
        ("earnings-missing", datetime(2026, 11, 3, 18, tzinfo=zone), 1, ()),
        ("due", datetime(2026, 11, 4, 10, tzinfo=zone), 1, ()),
        ("partial-sale", partial.executed_at, 2, ()),
        ("overdue", datetime(2026, 11, 4, 16, 5, tzinfo=zone), 2, ()),
        ("closed", final.executed_at, 3, ()),
    )
    for name, as_of, count, earnings_references in steps:
        ledger = HoldingLedgerSnapshot(
            instrument=stock,
            position=fifo(list(executions[:count])),
            buys={entry_id: buy},
            as_of=as_of,
            revision=f"synthetic-ledger-{count}",
        )
        yield (
            name,
            ledger,
            dict(
                plans=(plan,),
                prices=tuple(price for price in prices if price.available_at <= as_of),
                earnings_sources=earnings_policy.sources,
                earnings_references=earnings_references,
            ),
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    for name, assessment in example_steps(args.output):
        immutable_write(args.output / f"{name}.json", encode(assessment.model_dump(mode="json")))
        position = assessment.ledger.position
        deadline = assessment.lots[0].holding_period.state if assessment.lots else "CLOSED"
        print(
            f"{name}: {position.quantity} shares, {deadline}, review={assessment.review_required}"
        )


if __name__ == "__main__":
    main()
