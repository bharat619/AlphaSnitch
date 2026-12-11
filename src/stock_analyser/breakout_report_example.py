"""Persist a complete synthetic Phase 2 breakout and holding walkthrough."""

import argparse
import os
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from stock_analyser.atr import ATRProvenance, declare_atr_series, observe_atr
from stock_analyser.breakout import BreakoutPolicy, qualify_breakout
from stock_analyser.breakout_example import EXAMPLE_CUTOFF
from stock_analyser.breakout_report import (
    BreakoutReportInputs,
    BreakoutReportService,
    EntryEarningsInputs,
    HoldingReportInputs,
    render_breakout_report,
)
from stock_analyser.cache import load_snapshot
from stock_analyser.calendars import ExchangeCalendarAdapter
from stock_analyser.collection import immutable_write
from stock_analyser.config import load_environment
from stock_analyser.contracts import (
    AnalysisRequest,
    DataReadinessReport,
    OperationalStatus,
    SymbolMapping,
)
from stock_analyser.earnings import freeze_earnings_evidence
from stock_analyser.earnings_example import example_inputs as earnings_fixture
from stock_analyser.fixtures import fixture_id
from stock_analyser.holding_example import example_step_inputs
from stock_analyser.indicator_example import freeze_example
from stock_analyser.markets import US_MARKET
from stock_analyser.persistence import Database
from stock_analyser.persistence.records import RunRecord
from stock_analyser.reports import ReportInput
from stock_analyser.risk import ExecutionPriceMapping, FixedCostAllowances, assess_risk
from stock_analyser.sizing import risk_identity
from stock_analyser.sizing_example import sizing_inputs_for

SIGNAL = date(2026, 10, 7)
STAMP = datetime(2026, 10, 7, 21, tzinfo=UTC)
ENTRY = date(2026, 10, 8)
EVENT = date(2026, 11, 5)


def _history(calendar, stock):
    sessions = calendar.schedule(US_MARKET, stock.venue, SIGNAL - timedelta(days=600), SIGNAL)
    sessions = sessions[-260:]
    rows = []
    for index, session in enumerate(sessions):
        close = Decimal(100) + Decimal(index - 258) / Decimal(100)
        rows.append(
            dict(
                session=session.session.isoformat(),
                timestamp=session.closes_at.isoformat(),
                open=str(close),
                high=str(close + 1),
                low=str(close - 1),
                close=str(close),
                volume="1000000",
            )
        )
    rows[-1].update(open="102", high="102", low="100", close="102", volume="1500000")
    return rows, sessions


def _evidence_files(directory, stock, calendar):
    _, policy, sources = earnings_fixture()
    references = []
    for source in sources:
        event = source.events[0]
        announcement = event.announcement.model_copy(
            update=dict(
                original_date=EVENT,
                normalized_session_date=EVENT,
                published_at=STAMP - timedelta(hours=2),
                retrieved_at=STAMP,
            )
        )
        evidence = source.model_copy(
            update=dict(
                events=(event.model_copy(update={"announcement": announcement}),),
                coverage_start=SIGNAL,
                coverage_as_of=STAMP - timedelta(hours=1),
                published_at=STAMP - timedelta(minutes=30),
                retrieved_at=STAMP,
                available_at=STAMP,
            )
        )
        references.append(freeze_earnings_evidence(directory / "earnings", evidence))
    rows, sessions = _history(calendar, stock)
    common = dict(
        rows=rows,
        calendar=calendar,
        market_instrument=(US_MARKET, stock),
        as_of=STAMP,
        publication_sessions=sessions,
    )
    raw, _, _, _ = freeze_example(directory, adjustment="raw", minimum_bars=260, **common)
    adjusted, provenance, _, _ = freeze_example(
        directory, adjustment="split", minimum_bars=260, **common
    )
    return (
        raw,
        adjusted,
        provenance,
        EntryEarningsInputs(policy=policy, references=tuple(references)),
    )


def _foundation(raw):
    packet = load_snapshot(raw)
    stock = raw.metadata.instrument
    market = raw.metadata.market
    run = RunRecord(
        run_id=fixture_id("breakout-report:run"),
        request=AnalysisRequest(
            request_id=fixture_id("breakout-report:request"),
            mode="buy",
            market_id=market.market_id,
            instrument_ids=(stock.instrument_id,),
            requested_as_of=STAMP,
            strategy_version="breakout-report-1",
            history=(packet.resolution.requirement,),
        ),
        market=market,
        configuration={"synthetic": True},
        source_version=packet.source_version,
        component_versions=packet.component_versions,
        history_resolutions=(packet.resolution,),
        status=OperationalStatus.SUCCEEDED,
        created_at=STAMP,
        updated_at=STAMP,
    )
    return ReportInput(
        run_id=run.run_id,
        run=run,
        report=DataReadinessReport(
            run_id=run.run_id,
            request=run.request,
            status=run.status,
            availability=raw.metadata.availability,
            evidence=(raw.metadata,),
        ),
        instruments=(stock,),
        collection_stages=(),
        snapshots=(raw,),
        packets=(packet,),
    )


def _risk(snapshot, provenance, calendar):
    stock = snapshot.metadata.instrument
    setup = qualify_breakout(
        snapshot,
        provenance,
        calendar,
        BreakoutPolicy(profile="stock"),
        as_of=STAMP,
        calculated_at=STAMP,
        cutoff_policy=EXAMPLE_CUTOFF,
    )
    route = US_MARKET.route("prices")
    series = declare_atr_series(
        stock,
        US_MARKET,
        route.provider,
        route.feed,
        calendar,
        SIGNAL,
        policy_series_id="report-walkthrough",
    )
    atr = observe_atr(
        snapshot,
        series,
        ATRProvenance(
            **provenance.model_dump(),
            adjustment_revision="synthetic-split-1",
            adjustment_verification_reference="synthetic://report-adjustment",
        ),
        calendar,
        SIGNAL,
        as_of=STAMP,
        calculated_at=STAMP,
    )
    execution = dict(
        instrument_id=stock.instrument_id,
        execution_session=ENTRY,
        currency="USD",
        execution_basis="synthetic-report-execution",
        available_at=STAMP,
    )
    mapping = ExecutionPriceMapping(
        **execution,
        signal_snapshot_sha256=snapshot.sha256,
        adjustment_revision=atr.provenance.adjustment_revision,
        factor_numerator=1,
        factor_denominator=1,
        price_increment=Decimal("0.01"),
        verified=True,
        verification_reference="synthetic://report-mapping",
    )
    costs = FixedCostAllowances(
        **execution,
        winning_exit=Decimal("0.10"),
        losing_exit=Decimal("0.10"),
        assumptions_reference="synthetic://report-costs",
    )
    return assess_risk(setup, atr, mapping, costs, Decimal("101.90"), calendar, calculated_at=STAMP)


def example_reports(directory: Path, service: BreakoutReportService):
    context, _, _ = earnings_fixture()
    stock = context.instrument.model_copy(
        update={
            "provider_symbols": (
                SymbolMapping(provider="massive", symbol="ACME", effective_from=date(2020, 1, 1)),
            )
        }
    )
    calendar = ExchangeCalendarAdapter()
    raw, adjusted, provenance, earnings = _evidence_files(directory, stock, calendar)
    risk = _risk(adjusted, provenance, calendar)
    sizing = sizing_inputs_for(risk)
    foundation = _foundation(raw)
    entry_only = BreakoutReportInputs(foundation=foundation, sizing=sizing, entry_earnings=earnings)
    yield "entry-only", service.save(entry_only, calendar)
    previous = None
    for name, ledger, arguments in example_step_inputs(
        directory,
        US_MARKET,
        calendar,
        stock=stock,
        risk_reference=risk_identity(risk),
        frozen_at=STAMP,
    ):
        inputs = BreakoutReportInputs(
            foundation=foundation,
            sizing=sizing,
            entry_earnings=earnings,
            holding=HoldingReportInputs(ledger=ledger, **arguments),
            previous_report_id=previous,
        )
        previous = service.save(inputs, calendar)
        yield name, previous
        if name == "normal":
            failed_risk = assess_risk(
                risk.setup,
                risk.atr,
                risk.mapping,
                risk.costs,
                Decimal("102.00"),
                calendar,
                calculated_at=STAMP,
            )
            unavailable_reference = earnings.references[0].model_copy(
                update={"reference": str((directory / "missing-earnings.json").resolve())}
            )
            failed = BreakoutReportInputs(
                foundation=foundation,
                sizing=sizing_inputs_for(failed_risk),
                entry_earnings=EntryEarningsInputs(
                    policy=earnings.policy, references=(unavailable_reference,)
                ),
                holding=inputs.holding,
            )
            yield "entry-blocked", service.save(failed, calendar)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    load_environment()
    url = os.environ.get("STOCK_ANALYSER_DATABASE_URL")
    if not url:
        parser.error("Set STOCK_ANALYSER_DATABASE_URL first")
    database = Database(url)
    try:
        database.initialize()
        service = BreakoutReportService(database)
        for name, report_id in example_reports(args.output / "sources", service):
            report = service.replay(report_id)
            immutable_write(args.output / f"{name}.md", render_breakout_report(report))
            immutable_write(
                args.output / f"{name}.json", render_breakout_report(report, as_json=True)
            )
            print(f"{name} {report_id}")
    finally:
        database.close()


if __name__ == "__main__":
    main()
