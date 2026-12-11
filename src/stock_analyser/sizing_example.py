"""Synthetic advisory sizing from retained risk evidence and a manual account snapshot."""

import argparse
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from stock_analyser.collection import encode, immutable_write
from stock_analyser.risk import assess_risk
from stock_analyser.risk_example import example_inputs
from stock_analyser.sizing import (
    AccountSnapshot,
    CandidateTerms,
    MarkedHolding,
    RecordedHoldings,
    SectorAllocation,
    SizingInputs,
    SizingPolicy,
    assess_sizing,
    replay_sizing,
    risk_identity,
)
from stock_analyser.universe_policy import TECHNOLOGY_RULES_V1


def example_sizing_inputs(directory):
    setup, atr, mapping, costs, calendar = example_inputs(directory)
    stamp = setup.as_of
    risk = assess_risk(setup, atr, mapping, costs, Decimal("359.90"), calendar, calculated_at=stamp)
    return sizing_inputs_for(risk), calendar


def sizing_inputs_for(risk):
    stamp = risk.setup.as_of
    classification = SectorAllocation(
        taxonomy_version=TECHNOLOGY_RULES_V1.taxonomy_version,
        source_reference="synthetic://classification",
        weights={"Technology": "1"},
    )
    fund = MarkedHolding(
        instrument_id=UUID("7be98a3d-f12f-414e-8499-f4dbe2308b0e"),
        currency="USD",
        kind="fund",
        quantity="20",
        external_quantity="20",
        mark="200",
        marked_at=stamp,
        protective_exit="189",
        remaining_exit_cost_per_share="1",
        exit_status="active",
        verified_exit_reference="synthetic://fund-exit",
        sectors=SectorAllocation(
            taxonomy_version=classification.taxonomy_version,
            source_reference="synthetic://fund-constituents",
            weights={"Technology": "0.7", "Healthcare": "0.3"},
        ),
    )
    account = AccountSnapshot(
        account_id="example",
        currency="USD",
        source_reference="synthetic://account",
        as_of=stamp,
        cash="6000",
        uncommitted_cash="3000",
        unnetted_liabilities="0",
        all_holdings_included=True,
        holdings=(fund,),
        ledger=RecordedHoldings(
            account_id="example",
            portfolio_revision="synthetic-empty-ledger",
            as_of=stamp,
            positions=(),
            unresolved_event_ids={},
        ),
    )
    terms = CandidateTerms(
        risk_sha256=risk_identity(risk),
        source_reference="synthetic://execution-terms",
        as_of=stamp,
        quantity_increment="1",
        fixed_entry_fee_per_share="0.05",
        sectors=classification,
    )
    policy = SizingPolicy(
        trade_risk_pct="0.5",
        instrument_pct="10",
        portfolio_risk_pct="3",
        sector_pct="32",
        max_age_seconds=60,
    )
    return SizingInputs(
        account_id=account.account_id,
        as_of=stamp,
        risk=risk,
        account=account,
        terms=terms,
        policy=policy,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    inputs, calendar = example_sizing_inputs(args.output / "sources")
    for name, sector_limit in (("one-share", "32"), ("zero", "28"), ("unset", None)):
        policy = SizingPolicy.model_validate(
            {**inputs.policy.model_dump(), "sector_pct": sector_limit}
        )
        assessment = assess_sizing(inputs.model_copy(update={"policy": policy}), calendar)
        replay_sizing(assessment, calendar)
        immutable_write(args.output / f"{name}.json", encode(assessment.model_dump(mode="json")))
        result = assessment.result
        print(
            f"{name}: {result.status}, shares={result.quantity}, "
            f"binding={result.binding_constraints}, reasons={result.reasons}"
        )


if __name__ == "__main__":
    main()
