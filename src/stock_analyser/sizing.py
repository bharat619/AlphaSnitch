"""Offline, single-candidate share capacity over retained account and risk evidence."""

from collections import defaultdict
from datetime import timedelta
from fractions import Fraction
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BeforeValidator,
    Field,
    TypeAdapter,
    field_validator,
    model_validator,
)

from stock_analyser.cache import digest
from stock_analyser.calendars import SessionCalendar
from stock_analyser.contracts import Contract, Currency, Text
from stock_analyser.ledger import Position, decimal_input, portfolio_state_with_reconciliation
from stock_analyser.risk import Cost, Hash, Price, RiskAssessment, replay_risk
from stock_analyser.universe_policy import TECHNOLOGY_RULES_V1

Amount = Annotated[Cost, BeforeValidator(decimal_input)]
Positive = Annotated[Price, BeforeValidator(decimal_input)]
Percent = Annotated[Amount, Field(le=100)]
SECTORS = {TECHNOLOGY_RULES_V1.source_sector, *TECHNOLOGY_RULES_V1.other_known_sectors}


class SizingPolicy(Contract):
    version: Literal["advisory-sizing-1"] = "advisory-sizing-1"
    trade_risk_pct: Percent | None = None
    instrument_pct: Percent | None = None
    portfolio_risk_pct: Percent | None = None
    sector_pct: Percent | None = None
    max_age_seconds: Annotated[int, Field(strict=True, ge=0)] | None = None


class SectorAllocation(Contract):
    """Fractions of marked value in the declared taxonomy, including fund look-through."""

    taxonomy_version: Text | None = None
    source_reference: Text | None = None
    weights: dict[Text, Amount]

    def supported(self, kind):
        return (
            self.source_reference is not None
            and self.taxonomy_version == TECHNOLOGY_RULES_V1.taxonomy_version
            and self.weights.keys() <= SECTORS
            and all(w > 0 for w in self.weights.values())
            and sum(map(Fraction, self.weights.values())) == 1
            and (kind == "fund" or len(self.weights) == 1)
        )


class MarkedHolding(Contract):
    instrument_id: UUID
    currency: Currency
    kind: Literal["stock", "fund", "unsupported"]
    quantity: Positive
    # Portion of the total position held outside the supplied execution ledger.
    external_quantity: Amount | None = None
    mark: Positive | None = None
    marked_at: AwareDatetime | None = None
    protective_exit: Positive | None = None
    remaining_exit_cost_per_share: Amount | None = None
    exit_status: Literal["active", "triggered", "unknown"] | None = None
    verified_exit_reference: Text | None = None
    sectors: SectorAllocation | None = None


class RecordedHoldings(Contract):
    """Caller-selected account scope of a consistent ledger snapshot."""

    account_id: Text
    portfolio_revision: Text | None = None
    as_of: AwareDatetime
    positions: tuple[Position, ...]
    unresolved_event_ids: dict[UUID, tuple[UUID, ...]] | None = None

    @classmethod
    def from_ledger(cls, database, *, account_id, as_of):
        positions, revision, unresolved = portfolio_state_with_reconciliation(database)
        return cls(
            account_id=account_id,
            as_of=as_of,
            positions=positions,
            portfolio_revision=revision,
            unresolved_event_ids=unresolved,
        )

    @field_validator("positions")
    @classmethod
    def bounded_quantities(cls, positions):
        # Ledger Position also reads legacy records with unrestricted Decimal scale.
        amount = TypeAdapter(Amount)
        for position in positions:
            amount.validate_python(position.quantity.copy_abs())
        return positions


class AccountSnapshot(Contract):
    account_id: Text
    currency: Currency
    source_reference: Text | None = None
    as_of: AwareDatetime
    # All balances and plans are attested current as of this single snapshot.
    cash: Amount | None = None
    uncommitted_cash: Amount | None = None
    unnetted_liabilities: Amount | None = None
    all_holdings_included: bool = False
    holdings: tuple[MarkedHolding, ...] | None = None
    ledger: RecordedHoldings | None = None


class CandidateTerms(Contract):
    """Manual execution terms and classification for this exact proposed entry."""

    risk_sha256: Hash
    source_reference: Text | None = None
    as_of: AwareDatetime
    quantity_increment: Positive | None = None
    fixed_entry_fee_per_share: Amount | None = None
    sectors: SectorAllocation | None = None


class SizingInputs(Contract):
    account_id: Text
    as_of: AwareDatetime
    risk: RiskAssessment
    terms: CandidateTerms | None = None
    account: AccountSnapshot | None = None
    policy: SizingPolicy


class LimitResult(Contract):
    # Exact rational strings, in account currency except for maximum_quantity.
    limit: str
    existing: str
    amount_per_share: str
    maximum_quantity: str
    after: str
    existing_breach: bool


class SizingResult(Contract):
    status: Literal["AVAILABLE", "ZERO", "UNAVAILABLE"]
    reasons: tuple[Text, ...] = ()
    quantity: str | None = None
    net_equity: str | None = None
    purchase_notional: str | None = None
    entry_outlay: str | None = None
    modeled_new_loss: str | None = None
    constraints: dict[str, LimitResult] = Field(default_factory=dict)
    binding_constraints: tuple[Text, ...] = ()
    existing_sector_breaches: dict[Text, str] = Field(default_factory=dict)
    recommendation_status: Literal["NOT_EVALUATED"] = "NOT_EVALUATED"


def risk_identity(risk):
    return digest(risk.model_dump(mode="json", exclude={"calculated_at"}))


def _fresh(stamp, cutoff, max_age):
    age_us = (cutoff - stamp) // timedelta(microseconds=1)
    return age_us >= 0 and (max_age is None or age_us <= max_age * 1_000_000)


def _holding_blockers(account, cutoff, max_age):
    reasons = []
    holdings = account.holdings
    if holdings is None or not account.all_holdings_included:
        reasons.append("ACCOUNT_HOLDINGS_INCOMPLETE")
    ledger = account.ledger
    if ledger is None:
        reasons.append("RECORDED_HOLDINGS_UNAVAILABLE")
    elif ledger.portfolio_revision is None:
        reasons.append("RECORDED_REVISION_UNAVAILABLE")
    elif ledger.account_id != account.account_id or ledger.as_of != account.as_of:
        reasons.append("RECORDED_HOLDINGS_SCOPE_OR_TIME_MISMATCH")

    if ledger is not None and ledger.unresolved_event_ids is None:
        reasons.append("LEDGER_EVENT_COVERAGE_UNAVAILABLE")

    recorded = {}
    for position in ledger.positions if ledger else ():
        key = position.instrument_id
        if key in recorded or position.reconciliation_required or position.quantity < 0:
            reasons.append(f"LEDGER_RECONCILIATION_REQUIRED/{key}")
        recorded[key] = position

    seen = set()
    for holding in holdings or ():
        key = holding.instrument_id
        if key in seen:
            reasons.append(f"DUPLICATE_HOLDING/{key}")
        seen.add(key)
        pos = recorded.get(key)
        if ledger and ledger.unresolved_event_ids and ledger.unresolved_event_ids.get(key):
            reasons.append(f"LEDGER_RECONCILIATION_REQUIRED/{key}")
        if (
            holding.external_quantity is None
            or Fraction(holding.quantity) - Fraction(holding.external_quantity)
            != (Fraction(pos.quantity) if pos else 0)
            or (pos and pos.quantity and pos.currency != holding.currency)
        ):
            reasons.append(f"HOLDING_QUANTITY_OR_CURRENCY_UNRECONCILED/{key}")
        if holding.currency != account.currency:
            reasons.append(f"HOLDING_FX_UNSUPPORTED/{key}")
        if holding.kind == "unsupported":
            reasons.append(f"UNSUPPORTED_HOLDING/{key}")
        if holding.mark is None or holding.marked_at is None:
            reasons.append(f"MARK_UNAVAILABLE/{key}")
        elif holding.marked_at > account.as_of or not _fresh(holding.marked_at, cutoff, max_age):
            reasons.append(f"MARK_OUTSIDE_SNAPSHOT_WINDOW/{key}")
        if (
            holding.exit_status != "active"
            or holding.verified_exit_reference is None
            or holding.protective_exit is None
            or holding.remaining_exit_cost_per_share is None
        ):
            reasons.append(f"EXIT_PLAN_UNAVAILABLE/{key}")
        if holding.mark is not None and holding.protective_exit is not None:
            if holding.mark <= holding.protective_exit:
                reasons.append(f"PROTECTIVE_EXIT_REQUIRES_RECONCILIATION/{key}")
        if holding.sectors is None or not holding.sectors.supported(holding.kind):
            reasons.append(f"SECTOR_COVERAGE_UNAVAILABLE/{key}")
    for key, pos in recorded.items():
        if pos.quantity and key not in seen:
            reasons.append(f"RECORDED_HOLDING_MISSING/{key}")
    return reasons


def _blockers(inputs):
    risk, terms, account, policy = inputs.risk, inputs.terms, inputs.account, inputs.policy
    cutoff = inputs.as_of
    reasons = []
    if risk.status != "PASS":
        reasons.append(f"RISK_{risk.status}")
    if cutoff < risk.setup.as_of or (risk.entry_session and cutoff >= risk.entry_session.opens_at):
        reasons.append("OUTSIDE_ENTRY_ASSESSMENT_WINDOW")
    for key in (
        "trade_risk_pct",
        "instrument_pct",
        "portfolio_risk_pct",
        "sector_pct",
        "max_age_seconds",
    ):
        if getattr(policy, key) is None:
            reasons.append(f"{key.upper()}_UNSET")
    if terms is None:
        reasons.append("CANDIDATE_TERMS_UNAVAILABLE")
    else:
        if terms.source_reference is None:
            reasons.append("CANDIDATE_TERMS_SOURCE_UNAVAILABLE")
        if terms.risk_sha256 != risk_identity(risk):
            reasons.append("CANDIDATE_RISK_MISMATCH")
        if not _fresh(terms.as_of, cutoff, policy.max_age_seconds):
            reasons.append("CANDIDATE_TERMS_OUTSIDE_WINDOW")
        instrument = risk.setup.stock_snapshot.metadata.instrument
        if terms.quantity_increment is None or (
            Fraction(terms.quantity_increment) % Fraction(instrument.quantity_increment)
        ):
            reasons.append("QUANTITY_INCREMENT_UNAVAILABLE_OR_INCOMPATIBLE")
        fee = terms.fixed_entry_fee_per_share
        if fee is None:
            reasons.append("FIXED_ENTRY_FEE_UNAVAILABLE")
        elif risk.costs and fee > min(risk.costs.winning_exit, risk.costs.losing_exit):
            reasons.append("ENTRY_FEE_EXCEEDS_ROUND_TRIP_ALLOWANCE")
        if terms.sectors is None or not terms.sectors.supported("stock"):
            reasons.append("CANDIDATE_SECTOR_UNAVAILABLE")
    if account is None:
        reasons.append("ACCOUNT_SNAPSHOT_UNAVAILABLE")
    else:
        if account.source_reference is None:
            reasons.append("ACCOUNT_SOURCE_UNAVAILABLE")
        if inputs.account_id != account.account_id:
            reasons.append("ACCOUNT_SCOPE_MISMATCH")
        if not _fresh(account.as_of, cutoff, policy.max_age_seconds):
            reasons.append("ACCOUNT_OUTSIDE_WINDOW")
        if risk.mapping and risk.mapping.currency != account.currency:
            reasons.append("CANDIDATE_FX_UNSUPPORTED")
        if None in (account.cash, account.uncommitted_cash, account.unnetted_liabilities):
            reasons.append("ACCOUNT_BALANCES_INCOMPLETE")
        elif account.uncommitted_cash > account.cash:
            reasons.append("UNCOMMITTED_CASH_EXCEEDS_CASH")
        reasons.extend(_holding_blockers(account, cutoff, policy.max_age_seconds))
        for holding in account.holdings or ():
            if holding.instrument_id == risk.setup.stock_snapshot.metadata.instrument.instrument_id:
                if (
                    terms
                    and terms.sectors
                    and holding.sectors
                    and (
                        holding.kind != "stock" or holding.sectors.weights != terms.sectors.weights
                    )
                ):
                    reasons.append("SAME_INSTRUMENT_CLASSIFICATION_CONFLICT")
    return tuple(dict.fromkeys(reasons))


def _size(
    *,
    equity,
    cash,
    same_instrument,
    open_risk,
    sectors,
    candidate_sector,
    policy,
    entry,
    entry_fee,
    loss,
    increment,
):
    if equity <= 0:
        return SizingResult(
            status="ZERO",
            reasons=("NON_POSITIVE_NET_EQUITY",),
            net_equity=str(equity),
            quantity="0",
            purchase_notional="0",
            entry_outlay="0",
            modeled_new_loss="0",
        )
    # All operands are Fractions. Each row represents existing + q * per_share <= limit.
    sector_limit = equity * Fraction(policy.sector_pct) / 100
    limits = {
        "trade_risk": (equity * Fraction(policy.trade_risk_pct) / 100, 0, loss),
        "cash": (cash, 0, entry + entry_fee),
        "instrument": (equity * Fraction(policy.instrument_pct) / 100, same_instrument, entry),
        "portfolio_risk": (equity * Fraction(policy.portfolio_risk_pct) / 100, open_risk, loss),
        "sector": (sector_limit, sectors.get(candidate_sector, 0), entry),
    }
    capacities = {
        name: max(0, (limit - existing) // (per_share * increment)) * increment
        for name, (limit, existing, per_share) in limits.items()
    }
    quantity = min(capacities.values())
    binding = []
    constraints = {}
    for name, (limit, existing, per_share) in limits.items():
        after = existing + quantity * per_share
        if quantity > 0 and after > limit:
            raise ArithmeticError(f"Rounded quantity exceeds {name}")
        if after + increment * per_share > limit:
            binding.append(name)
        constraints[name] = LimitResult(
            limit=str(limit),
            existing=str(existing),
            amount_per_share=str(per_share),
            maximum_quantity=str(capacities[name]),
            after=str(after),
            existing_breach=existing > limit,
        )
    return SizingResult(
        status="AVAILABLE" if quantity else "ZERO",
        quantity=str(quantity),
        net_equity=str(equity),
        purchase_notional=str(quantity * entry),
        entry_outlay=str(quantity * (entry + entry_fee)),
        modeled_new_loss=str(quantity * loss),
        constraints=constraints,
        binding_constraints=tuple(binding),
        existing_sector_breaches={
            k: str(value) for k, value in sectors.items() if value > sector_limit
        },
    )


def _evaluate(inputs):
    reasons = _blockers(inputs)
    if reasons:
        return SizingResult(status="UNAVAILABLE", reasons=reasons)
    account, risk, terms = inputs.account, inputs.risk, inputs.terms
    instrument = risk.mapping.instrument_id
    sector = next(iter(terms.sectors.weights))
    equity = Fraction(account.cash) - Fraction(account.unnetted_liabilities)
    open_risk = same_instrument = Fraction(0)
    sectors = defaultdict(Fraction)
    for holding in account.holdings:
        quantity = Fraction(holding.quantity)
        marked_value = quantity * Fraction(holding.mark)
        net_exit = quantity * (
            Fraction(holding.protective_exit) - Fraction(holding.remaining_exit_cost_per_share)
        )
        equity += marked_value
        open_risk += max(0, marked_value - net_exit)
        for name, weight in holding.sectors.weights.items():
            sectors[name] += marked_value * Fraction(weight)
        if holding.instrument_id == instrument:
            same_instrument += marked_value
    return _size(
        equity=equity,
        cash=Fraction(account.uncommitted_cash),
        same_instrument=same_instrument,
        open_risk=open_risk,
        sectors=sectors,
        candidate_sector=sector,
        policy=inputs.policy,
        entry=Fraction(risk.proposed_entry),
        entry_fee=Fraction(terms.fixed_entry_fee_per_share),
        loss=Fraction(risk.exact_values["planned_loss"]),
        increment=Fraction(terms.quantity_increment),
    )


class SizingAssessment(Contract):
    inputs: SizingInputs
    result: SizingResult

    @model_validator(mode="after")
    def consistent(self):
        if self.result != _evaluate(self.inputs):
            raise ValueError("Sizing result differs from retained inputs")
        return self


def assess_sizing(inputs: SizingInputs, calendar: SessionCalendar) -> SizingAssessment:
    """Authenticate the underlying risk evidence before computing advisory share capacity."""
    inputs = SizingInputs.model_validate_json(inputs.model_dump_json())
    replay_risk(inputs.risk, calendar, calculated_at=inputs.risk.calculated_at)
    return SizingAssessment(inputs=inputs, result=_evaluate(inputs))


def replay_sizing(assessment: SizingAssessment, calendar: SessionCalendar) -> SizingAssessment:
    replay = assess_sizing(assessment.inputs, calendar)
    if replay != assessment:
        raise ValueError("Sizing assessment differs from authenticated replay")
    return replay
