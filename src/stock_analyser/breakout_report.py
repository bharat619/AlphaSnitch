"""Compose, persist, and replay a deterministic Phase 2 report for one listing."""

from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from stock_analyser.cache import digest, load_snapshot
from stock_analyser.calendars import SessionCalendar
from stock_analyser.collection import encode
from stock_analyser.contracts import Contract, DataAvailability
from stock_analyser.earnings import (
    EarningsAssessment,
    EarningsContext,
    EarningsEvidenceReference,
    EarningsPolicy,
    EarningsSourcePolicy,
    assess_earnings,
)
from stock_analyser.holding import FrozenHoldingPlan, HoldingAssessment, HoldingBar, assess_holding
from stock_analyser.ledger import HoldingLedgerSnapshot
from stock_analyser.persistence import Database
from stock_analyser.report_evidence import ReportEvidence, ReportEvidenceReader
from stock_analyser.reports import ReportInput, missing_packet_issue
from stock_analyser.sizing import SizingAssessment, SizingInputs, assess_sizing

ReportID = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class EntryEarningsInputs(Contract):
    policy: EarningsPolicy
    references: tuple[EarningsEvidenceReference, ...] = ()


class HoldingReportInputs(Contract):
    ledger: HoldingLedgerSnapshot
    plans: tuple[FrozenHoldingPlan, ...] = ()
    prices: tuple[HoldingBar, ...] = ()
    earnings_sources: tuple[EarningsSourcePolicy, ...] = ()
    earnings_references: tuple[EarningsEvidenceReference, ...] = ()


class BreakoutReportInputs(Contract):
    foundation: ReportInput
    sizing: SizingInputs
    entry_earnings: EntryEarningsInputs
    holding: HoldingReportInputs | None = None
    previous_report_id: ReportID | None = None

    @model_validator(mode="after")
    def consistent_scope(self) -> Self:
        setup = self.sizing.risk.setup
        meta = setup.stock_snapshot.metadata
        run = self.foundation.run
        scope = self.foundation.report.request.instrument_ids or (
            self.foundation.report.resolved_instrument_ids
        )
        if (
            run.market != meta.market
            or meta.instrument.instrument_id not in scope
            or meta.instrument not in self.foundation.instruments
        ):
            raise ValueError("Report inputs must refer to the same market and listing")
        if run.request.requested_as_of != setup.as_of or self.sizing.as_of < setup.as_of:
            raise ValueError("Report input cutoffs do not agree")
        if self.holding is not None:
            if (
                self.holding.ledger.instrument != meta.instrument
                or self.holding.ledger.as_of < self.sizing.as_of
            ):
                raise ValueError(
                    "Holding must cover the report listing at or after the sizing cutoff"
                )
        elif self.previous_report_id is not None:
            raise ValueError("A previous holding report requires a new holding ledger snapshot")
        snapshot_metadata = {
            reference.metadata.snapshot_id: reference.metadata
            for reference in self.foundation.snapshots
        }
        packet_ids = [packet.metadata.snapshot_id for packet in self.foundation.packets]
        if len(set(packet_ids)) != len(packet_ids) or any(
            snapshot_metadata.get(packet.metadata.snapshot_id) != packet.metadata
            for packet in self.foundation.packets
        ):
            raise ValueError("Foundation packets differ from report snapshots")
        for snapshot_id in snapshot_metadata.keys() - set(packet_ids):
            if (
                self.foundation.report.availability == DataAvailability.AVAILABLE
                or missing_packet_issue(snapshot_id) not in self.foundation.evidence_issues
            ):
                raise ValueError(f"Missing foundation evidence packet for {snapshot_id}")
        return self


class BreakoutReportResults(Contract):
    entry_earnings: EarningsAssessment | None
    sizing: SizingAssessment
    holding: HoldingAssessment | None
    recommendation_status: Literal["NOT_EVALUATED"] = "NOT_EVALUATED"


class FrozenBreakoutReport(Contract):
    report_version: Literal["breakout-report-1"] = "breakout-report-1"
    inputs: BreakoutReportInputs
    evidence: ReportEvidence
    results: BreakoutReportResults

    @property
    def identity(self) -> str:
        return digest(self.model_dump(mode="json"))


def _compose(inputs, reader, previous):
    setup = inputs.sizing.risk.setup
    meta = setup.stock_snapshot.metadata
    holding = inputs.holding
    with reader.read():
        packets = {p.metadata.snapshot_id: p for p in inputs.foundation.packets}
        for reference in inputs.foundation.snapshots:
            packet = packets.get(reference.metadata.snapshot_id)
            if packet is not None and load_snapshot(reference) != packet:
                raise ValueError("Foundation packet differs from authenticated evidence")
        sizing = assess_sizing(inputs.sizing, reader)
        earnings = None
        if setup.observed_session is not None:
            earnings = assess_earnings(
                EarningsContext(
                    market=meta.market,
                    instrument=meta.instrument,
                    signal_session=setup.observed_session,
                    signal_available_at=setup.available_at,
                    as_of=setup.as_of,
                ),
                inputs.entry_earnings.policy,
                inputs.entry_earnings.references,
                reader,
                calculated_at=setup.calculated_at,
            )
        holding_result = None
        if holding is not None:
            holding_result = assess_holding(
                meta.market,
                holding.ledger,
                reader,
                plans=holding.plans,
                prices=holding.prices,
                earnings_sources=holding.earnings_sources,
                earnings_references=holding.earnings_references,
                previous=previous,
            )
    return BreakoutReportResults(entry_earnings=earnings, sizing=sizing, holding=holding_result)


class BreakoutReportService:
    def __init__(self, database: Database):
        self.database = database

    def _previous(self, inputs: BreakoutReportInputs) -> HoldingAssessment | None:
        if inputs.previous_report_id is None:
            return None
        with self.database.read() as repo:
            record = repo.get_breakout_report(inputs.previous_report_id)
        previous = record.results.holding
        if (
            previous is None
            or inputs.holding is None
            or previous.market != inputs.foundation.run.market
            or previous.ledger.instrument != inputs.holding.ledger.instrument
            or previous.ledger.as_of >= inputs.holding.ledger.as_of
            or record.inputs.sizing.account_id != inputs.sizing.account_id
        ):
            raise ValueError("Previous report must cover the same holding at an earlier cutoff")
        return previous

    def save(self, inputs: BreakoutReportInputs, calendar: SessionCalendar) -> str:
        inputs = BreakoutReportInputs.model_validate_json(inputs.model_dump_json())
        previous = self._previous(inputs)
        evidence = ReportEvidence()
        results = _compose(inputs, ReportEvidenceReader(evidence, calendar), previous)
        record = FrozenBreakoutReport(inputs=inputs, evidence=evidence, results=results)
        with self.database.write() as repo:
            return repo.put_breakout_report(record)

    def replay(self, report_id: str) -> FrozenBreakoutReport:
        with self.database.read() as repo:
            record = repo.get_breakout_report(report_id)
        previous = self._previous(record.inputs)
        replay = _compose(record.inputs, ReportEvidenceReader(record.evidence), previous)
        if encode(replay.model_dump(mode="json")) != encode(record.results.model_dump(mode="json")):
            raise ValueError("Breakout report differs from offline replay")
        return record


def _outcome(label, status, failures=(), reasons=()):
    details = [status, *(f"Failed {reason}" for reason in failures), *reasons]
    return f"- {label} — " + " · ".join(details)


def breakout_report_payload(record: FrozenBreakoutReport) -> dict:
    return {
        "report_id": record.identity,
        "report_version": record.report_version,
        "previous_report_id": record.inputs.previous_report_id,
        "foundation": record.inputs.foundation.model_dump(mode="json"),
        **record.results.model_dump(mode="json"),
    }


def render_breakout_report(record: FrozenBreakoutReport, *, as_json: bool = False) -> bytes:
    if as_json:
        return encode(breakout_report_payload(record))
    label = record.identity
    foundation = record.inputs.foundation
    results = record.results
    sizing = results.sizing
    risk = sizing.inputs.risk
    setup = risk.setup
    earnings = results.entry_earnings
    holding = results.holding
    instrument = setup.stock_snapshot.metadata.instrument
    lines = [
        f"# Breakout report · {instrument.symbol}",
        "",
        f"Report ID `{label}`",
        f"Entry cutoff {setup.as_of.isoformat()}",
        f"Recommendation {results.recommendation_status}",
        "",
        "## Entry assessment",
        "",
        _outcome(
            "Foundation",
            foundation.report.availability.value,
            reasons=tuple(
                reason
                for reason in (
                    f"Collection {foundation.report.status.value}",
                    foundation.report.reason,
                    *foundation.evidence_issues,
                )
                if reason
            ),
        ),
        _outcome("Technical setup", setup.status, reasons=setup.context_reasons),
        *(
            _outcome(gate.group, gate.status, gate.failed_conditions, gate.unavailable_reasons)
            for gate in setup.gates
        ),
        _outcome(
            "Weekly context",
            setup.weekly_context.classification,
            reasons=setup.weekly_context.reasons,
        ),
        _outcome(
            "Earnings", earnings.status, earnings.failed_conditions, earnings.unavailable_reasons
        )
        if earnings
        else _outcome("Earnings", "UNAVAILABLE", reasons=("Signal session unavailable",)),
        _outcome("Risk", risk.status, risk.failed_conditions, risk.unavailable_reasons),
        _outcome("Sizing", sizing.result.status, reasons=sizing.result.reasons),
    ]
    lines.extend(["", f"Sizing cutoff {sizing.inputs.as_of.isoformat()}"])
    if sizing.result.quantity is not None:
        lines.append(f"Advisory quantity {sizing.result.quantity}")
    account = sizing.inputs.account
    if account and account.ledger and account.ledger.portfolio_revision:
        lines.append(f"Sizing ledger revision `{account.ledger.portfolio_revision}`")
    lines.extend(["", "## Holding assessment", ""])
    if holding is not None:
        lines.extend(_render_holding(holding, record.inputs.previous_report_id))
    else:
        lines.append("Holding assessment unavailable")
    return ("\n".join(lines) + "\n").encode()


def _render_holding(holding: HoldingAssessment, previous_report_id: str | None) -> list[str]:
    position = holding.ledger.position
    lines = [
        f"Holding cutoff {holding.ledger.as_of.isoformat()} · revision `{holding.ledger.revision}`",
        f"Confirmed quantity {position.quantity} · FIFO basis {position.cost_basis} "
        f"· realized P&L {position.realized_pnl} {position.currency}",
    ]
    if holding.review_required:
        lines.append("Review required")
    elif holding.no_exit_detected:
        lines.append("No exit condition detected")
    if position.quantity == 0 and "POSITION_CLOSED" in holding.changes:
        lines.append("Ledger position reached zero")
    if previous_report_id:
        lines.append(f"Previous report `{previous_report_id}`")
    for lot in holding.lots:
        lines.extend(["", f"### Lot {lot.execution_id} · {lot.quantity} shares", ""])
        for name, check in zip(
            ("Stop", "Target", "Holding period", "Earnings", "Thesis"), lot.checks, strict=True
        ):
            deadline = f" · deadline {check.deadline.isoformat()}" if check.deadline else ""
            lines.append(_outcome(name, check.state + deadline, reasons=check.review))
        if lot.review:
            lines.extend(f"- Review {reason}" for reason in lot.review)
    for lot in holding.closed_lot_history:
        for name, check in zip(
            ("Stop", "Target", "Holding period", "Earnings", "Thesis"), lot.checks, strict=True
        ):
            if check.active or check.review:
                deadline = f" · deadline {check.deadline.isoformat()}" if check.deadline else ""
                lines.append(
                    _outcome(
                        f"Closed lot {lot.execution_id} · {name}",
                        check.state + deadline,
                        reasons=check.review,
                    )
                )
    lines.extend(f"- Change {change}" for change in holding.changes)
    return lines
