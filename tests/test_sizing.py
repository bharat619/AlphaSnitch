import os
import subprocess
import sys
from datetime import timedelta
from decimal import Decimal, Inexact, localcontext
from fractions import Fraction
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from stock_analyser.ledger import Position
from stock_analyser.risk import assess_risk
from stock_analyser.sizing import (
    SizingAssessment,
    SizingInputs,
    SizingPolicy,
    _size,
    assess_sizing,
    replay_sizing,
    risk_identity,
)
from stock_analyser.sizing_example import example_sizing_inputs


@pytest.fixture(scope="module")
def example(tmp_path_factory):
    return example_sizing_inputs(tmp_path_factory.mktemp("sizing"))


def with_changes(model, **updates):
    return type(model).model_validate({**model.model_dump(), **updates})


def sized(example, **updates):
    inputs, calendar = example
    return assess_sizing(with_changes(inputs, **updates), calendar).result


def test_policy_examples_and_round_down():
    policy = SizingPolicy(
        trade_risk_pct="0.5", instrument_pct=10, portfolio_risk_pct=3, sector_pct=30
    )
    params = dict(
        equity=Fraction(10000),
        cash=Fraction(3000),
        same_instrument=Fraction(0),
        open_risk=Fraction(0),
        sectors={},
        candidate_sector="Technology",
        policy=policy,
        entry=Fraction("101.90"),
        entry_fee=Fraction("0.05"),
        loss=Fraction(3),
        increment=Fraction(1),
    )
    result = _size(**params)
    assert result.quantity == "9"
    limits = result.constraints
    assert [limits[key].maximum_quantity for key in ("trade_risk", "cash", "instrument")] == [
        "16",
        "29",
        "9",
    ]
    assert Fraction(result.purchase_notional) == Fraction("917.10")
    assert Fraction(result.entry_outlay) == Fraction("917.55")
    assert result.modeled_new_loss == "27"
    result = _size(
        **(params | {"open_risk": Fraction(240), "sectors": {"Technology": Fraction(2800)}})
    )
    assert result.quantity == "1" and result.binding_constraints == ("sector",)
    assert result.constraints["portfolio_risk"].maximum_quantity == "20"
    assert result.constraints["portfolio_risk"].after == "243"
    assert Fraction(result.constraints["sector"].after) == Fraction("2901.90")


def test_sizing_retains_replayable_evidence(example):
    inputs, calendar = example
    assessment = assess_sizing(inputs, calendar)
    value = assessment.result
    assert value.status == "AVAILABLE" and value.quantity == "1"
    assert value.net_equity == "10000"
    assert value.binding_constraints == ("sector",)
    assert value.constraints["sector"].existing == "2800"
    assert value.constraints["portfolio_risk"].existing == "240"
    assert value.constraints["portfolio_risk"].after == "243"
    assert Fraction(value.entry_outlay) == Fraction("359.95")
    assert value.recommendation_status == "NOT_EVALUATED"
    restored = SizingAssessment.model_validate_json(assessment.model_dump_json())
    with localcontext() as ctx:
        ctx.prec = 2
        ctx.traps[Inexact] = True
        assert replay_sizing(restored, calendar) == assessment
    damaged = assessment.model_dump(mode="json")
    damaged["result"]["quantity"] = "2"
    with pytest.raises(ValidationError, match="differs from retained inputs"):
        SizingAssessment.model_validate(damaged)


@pytest.mark.parametrize(
    "name,change",
    [
        ("trade_risk", {"trade_risk_pct": "0.03"}),
        ("portfolio_risk", {"portfolio_risk_pct": "2.43"}),
        ("instrument", {"instrument_pct": "3.599"}),
        ("sector", {"sector_pct": "31.599"}),
        ("cash", {}),
    ],
)
def test_every_limit_can_bind_independently(example, name, change):
    inputs, _ = example
    policy = with_changes(inputs.policy, **({"sector_pct": "100"} | change))
    account = (
        with_changes(inputs.account, uncommitted_cash="359.95")
        if name == "cash"
        else inputs.account
    )
    result = sized(example, policy=policy, account=account)
    assert result.quantity == "1" and result.binding_constraints == (name,)
    assert result.constraints[name].limit == result.constraints[name].after


def test_fractional_shares_exact_ties_and_one_cent_less(example):
    inputs, _ = example
    terms = with_changes(inputs.terms, quantity_increment="0.2")
    account = with_changes(inputs.account, uncommitted_cash="71.99")
    policy = with_changes(inputs.policy, trade_risk_pct="0.006")
    result = sized(example, terms=terms, account=account, policy=policy)
    assert result.quantity == "1/5"
    assert result.binding_constraints == ("trade_risk", "cash")
    result = sized(
        example, terms=terms, account=with_changes(account, uncommitted_cash="71.98"), policy=policy
    )
    assert result.quantity == "0" and result.status == "ZERO"
    assert result.binding_constraints == ("cash",)


@pytest.mark.parametrize(
    "key",
    ["trade_risk_pct", "instrument_pct", "portfolio_risk_pct", "sector_pct", "max_age_seconds"],
)
def test_missing_setting_keeps_size_unknown_even_if_cash_is_zero(example, key):
    inputs, _ = example
    result = sized(
        example,
        policy=with_changes(inputs.policy, **{key: None}),
        account=with_changes(inputs.account, uncommitted_cash="0"),
    )
    assert result.status == "UNAVAILABLE" and result.quantity is None
    assert f"{key.upper()}_UNSET" in result.reasons


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"account_id": "other"}, "ACCOUNT_SCOPE_MISMATCH"),
        ({"source_reference": None}, "ACCOUNT_SOURCE_UNAVAILABLE"),
        ({"cash": None}, "ACCOUNT_BALANCES_INCOMPLETE"),
        ({"uncommitted_cash": "6001"}, "UNCOMMITTED_CASH_EXCEEDS_CASH"),
        ({"all_holdings_included": False}, "ACCOUNT_HOLDINGS_INCOMPLETE"),
        ({"holdings": None}, "ACCOUNT_HOLDINGS_INCOMPLETE"),
        ({"ledger": None}, "RECORDED_HOLDINGS_UNAVAILABLE"),
        ({"currency": "EUR"}, "CANDIDATE_FX_UNSUPPORTED"),
    ],
)
def test_missing_or_inconsistent_account(example, changes, reason):
    inputs, _ = example
    result = sized(example, account=with_changes(inputs.account, **changes))
    assert result.quantity is None and reason in result.reasons


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"mark": None}, "MARK_UNAVAILABLE"),
        ({"currency": "INR"}, "HOLDING_FX_UNSUPPORTED"),
        ({"kind": "unsupported"}, "UNSUPPORTED_HOLDING"),
        ({"exit_status": "triggered"}, "EXIT_PLAN_UNAVAILABLE"),
        ({"remaining_exit_cost_per_share": None}, "EXIT_PLAN_UNAVAILABLE"),
        ({"verified_exit_reference": None}, "EXIT_PLAN_UNAVAILABLE"),
        ({"protective_exit": "200"}, "PROTECTIVE_EXIT_REQUIRES_RECONCILIATION"),
        ({"sectors": None}, "SECTOR_COVERAGE_UNAVAILABLE"),
        ({"kind": "stock"}, "SECTOR_COVERAGE_UNAVAILABLE"),
        ({"external_quantity": None}, "HOLDING_QUANTITY_OR_CURRENCY_UNRECONCILED"),
    ],
)
def test_unavailable_holding_evidence_identifies_instrument(example, changes, reason):
    inputs, _ = example
    holding = with_changes(inputs.account.holdings[0], **changes)
    result = sized(example, account=with_changes(inputs.account, holdings=(holding,)))
    assert result.status == "UNAVAILABLE"
    assert f"{reason}/{holding.instrument_id}" in result.reasons


@pytest.mark.parametrize(
    "changes",
    [
        {"weights": {"Technology": "0.8", "Healthcare": "0.1"}},
        {"weights": {"Unknown sector": "1"}},
        {"taxonomy_version": "another-version"},
        {"source_reference": None},
    ],
)
def test_incomplete_or_incompatible_look_through(example, changes):
    inputs, _ = example
    h = inputs.account.holdings[0]
    h = with_changes(h, sectors=with_changes(h.sectors, **changes))
    result = sized(example, account=with_changes(inputs.account, holdings=(h,)))
    assert f"SECTOR_COVERAGE_UNAVAILABLE/{h.instrument_id}" in result.reasons


def test_preexisting_breaches_and_net_liabilities(example):
    inputs, _ = example
    account = with_changes(inputs.account, unnetted_liabilities="1000")
    result = sized(example, account=account, policy=with_changes(inputs.policy, sector_pct="12"))
    assert result.net_equity == "9000" and result.quantity == "0"
    assert result.constraints["sector"].existing_breach
    assert result.existing_sector_breaches == {"Technology": "2800", "Healthcare": "1200"}
    other = with_changes(inputs.terms.sectors, weights={"Industrials": "1"})
    result = sized(
        example,
        account=account,
        policy=with_changes(inputs.policy, sector_pct="12"),
        terms=with_changes(inputs.terms, sectors=other),
    )
    assert result.status == "AVAILABLE" and result.existing_sector_breaches["Technology"] == "2800"


def test_ledger_reconciliation_and_same_stock_exposure(example):
    inputs, _ = example
    iid = inputs.risk.mapping.instrument_id
    pos = Position(
        instrument_id=iid,
        venue="XNAS",
        currency="USD",
        quantity="2",
        cost_basis=None,
        realized_pnl=None,
        accounting_complete=False,
        lots=(),
    )
    account = inputs.account
    with pytest.raises(ValidationError, match="numeric limits"):
        with_changes(account.ledger, positions=(with_changes(pos, quantity="1e-50000"),))
    ledger = with_changes(account.ledger, positions=(pos,))
    h = with_changes(
        account.holdings[0],
        instrument_id=iid,
        kind="stock",
        quantity="3",
        external_quantity="1",
        sectors=inputs.terms.sectors,
    )
    account = with_changes(account, holdings=(h,), ledger=ledger)
    result = sized(
        example, account=account, policy=with_changes(inputs.policy, instrument_pct="15")
    )
    assert result.quantity == "1" and result.binding_constraints == ("instrument",)
    assert result.constraints["instrument"].existing == "600"
    assert result.constraints["portfolio_risk"].existing == "36"
    for updates, reason in [
        ({"holdings": ()}, "RECORDED_HOLDING_MISSING"),
        ({"holdings": (h, h)}, "DUPLICATE_HOLDING"),
        (
            {"holdings": (with_changes(h, external_quantity="0"),)},
            "HOLDING_QUANTITY_OR_CURRENCY_UNRECONCILED",
        ),
        (
            {
                "ledger": with_changes(
                    ledger, positions=(with_changes(pos, reconciliation_required=(uuid4(),)),)
                )
            },
            "LEDGER_RECONCILIATION_REQUIRED",
        ),
        (
            {"ledger": with_changes(ledger, account_id="other")},
            "RECORDED_HOLDINGS_SCOPE_OR_TIME_MISMATCH",
        ),
    ]:
        blocked = sized(example, account=with_changes(account, **updates))
        assert blocked.quantity is None and any(r.startswith(reason) for r in blocked.reasons)
    conflict = with_changes(h, sectors=with_changes(h.sectors, weights={"Energy": "1"}))
    assert (
        "SAME_INSTRUMENT_CLASSIFICATION_CONFLICT"
        in sized(example, account=with_changes(account, holdings=(conflict,))).reasons
    )


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"quantity_increment": "0.000000001"}, "QUANTITY_INCREMENT_UNAVAILABLE_OR_INCOMPATIBLE"),
        ({"quantity_increment": None}, "QUANTITY_INCREMENT_UNAVAILABLE_OR_INCOMPATIBLE"),
        ({"fixed_entry_fee_per_share": None}, "FIXED_ENTRY_FEE_UNAVAILABLE"),
        ({"fixed_entry_fee_per_share": "0.11"}, "ENTRY_FEE_EXCEEDS_ROUND_TRIP_ALLOWANCE"),
        ({"risk_sha256": "0" * 64}, "CANDIDATE_RISK_MISMATCH"),
        ({"sectors": None}, "CANDIDATE_SECTOR_UNAVAILABLE"),
        ({"source_reference": None}, "CANDIDATE_TERMS_SOURCE_UNAVAILABLE"),
    ],
)
def test_candidate_terms_blockers(example, changes, reason):
    inputs, _ = example
    result = sized(example, terms=with_changes(inputs.terms, **changes))
    assert result.quantity is None and reason in result.reasons


def test_time_boundaries_use_assessment_cutoff(example):
    inputs, _ = example
    stamp = inputs.as_of
    assert sized(example, as_of=stamp + timedelta(seconds=60)).quantity == "1"
    result = sized(example, as_of=stamp + timedelta(seconds=60, microseconds=1))
    assert {"ACCOUNT_OUTSIDE_WINDOW", "CANDIDATE_TERMS_OUTSIDE_WINDOW"} <= set(result.reasons)
    assert (
        "OUTSIDE_ENTRY_ASSESSMENT_WINDOW"
        in sized(example, as_of=inputs.risk.entry_session.opens_at).reasons
    )
    h = inputs.account.holdings[0]
    for marked in (stamp + timedelta(microseconds=1), stamp - timedelta(seconds=61)):
        result = sized(
            example,
            account=with_changes(inputs.account, holdings=(with_changes(h, marked_at=marked),)),
        )
        assert f"MARK_OUTSIDE_SNAPSHOT_WINDOW/{h.instrument_id}" in result.reasons
    result = sized(example, as_of=stamp - timedelta(microseconds=1))
    assert {
        "ACCOUNT_OUTSIDE_WINDOW",
        "CANDIDATE_TERMS_OUTSIDE_WINDOW",
        "OUTSIDE_ENTRY_ASSESSMENT_WINDOW",
    } <= set(result.reasons)


def test_failed_risk_and_missing_account_remain_separate(example):
    inputs, calendar = example
    r = inputs.risk
    failed = assess_risk(
        r.setup, r.atr, r.mapping, r.costs, Decimal("360"), calendar, calculated_at=r.calculated_at
    )
    assert failed.status == "FAIL"
    result = sized(
        example,
        risk=failed,
        account=None,
        terms=with_changes(inputs.terms, risk_sha256=risk_identity(failed)),
    )
    assert result.status == "UNAVAILABLE" and result.quantity is None
    assert {"RISK_FAIL", "ACCOUNT_SNAPSHOT_UNAVAILABLE"} <= set(result.reasons)


def test_replay_authenticates_underlying_price_evidence(tmp_path):
    inputs, calendar = example_sizing_inputs(tmp_path)
    source = Path(inputs.risk.setup.stock_snapshot.metadata.sources[0].reference)
    source.chmod(0o644)
    source.write_bytes(b"{}")
    with pytest.raises(ValueError, match="hash mismatch"):
        assess_sizing(inputs, calendar)


def test_no_float_settings_or_invalid_percentages():
    for invalid in (0.5, True, "-1", "101", "1e-5000"):
        with pytest.raises(ValidationError):
            SizingPolicy(trade_risk_pct=invalid)


def test_walkthrough_is_reproducible_in_a_fresh_process(tmp_path):
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    cmd = [sys.executable, "-m", "stock_analyser.sizing_example", "--output", str(tmp_path)]
    first = subprocess.check_output(cmd, env=env)
    saved = {p.name: p.read_bytes() for p in tmp_path.glob("*.json")}
    assert set(saved) == {"one-share.json", "zero.json", "unset.json"}
    assert subprocess.check_output(cmd, env=env) == first
    for name, data in saved.items():
        assert (tmp_path / name).read_bytes() == data
        assessment = SizingAssessment.model_validate_json(data)
        assert isinstance(assessment.inputs, SizingInputs)


@pytest.mark.parametrize("liabilities,equity", [("11000", "-1000"), ("10000", "0")])
def test_non_positive_equity_explains_zero_capacity(example, liabilities, equity):
    inputs, _ = example
    result = sized(example, account=with_changes(inputs.account, unnetted_liabilities=liabilities))
    assert result.status == "ZERO" and result.net_equity == equity
    assert result.reasons == ("NON_POSITIVE_NET_EQUITY",)
    assert (
        result.quantity
        == result.purchase_notional
        == result.entry_outlay
        == result.modeled_new_loss
        == "0"
    )
    assert (
        not result.constraints
        and not result.binding_constraints
        and not result.existing_sector_breaches
    )


def test_legacy_ledger_without_event_coverage_cannot_clear_sizing(example):
    inputs, _ = example
    ledger = inputs.account.ledger.model_dump(exclude={"unresolved_event_ids"})
    result = sized(example, account=with_changes(inputs.account, ledger=ledger))
    assert result.status == "UNAVAILABLE" and result.quantity is None
    assert "LEDGER_EVENT_COVERAGE_UNAVAILABLE" in result.reasons
