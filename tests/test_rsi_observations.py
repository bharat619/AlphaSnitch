import json
import subprocess
import sys
from datetime import date, timedelta
from decimal import ROUND_UP, Decimal, Inexact, Rounded, localcontext
from pathlib import Path

import pytest
from pydantic import ValidationError
from test_ema_observations import freeze, inputs

from stock_analyser.calendars import CutoffPolicy, HistoryResolver
from stock_analyser.indicator_example import example_inputs
from stock_analyser.indicators import RSISpec
from stock_analyser.rsi import (
    RSIObservation,
    _calculate_averages,
    _rsi_value,
    declare_rsi_series,
    observe_rsi,
    replay_rsi,
    rsi_history_requirement,
)
from stock_analyser.weekly_context import WeeklyContextSpec


def declared(calendar, *, anchor=0):
    market, instrument, _, _ = example_inputs()
    route = market.route("prices")
    return declare_rsi_series(
        instrument,
        market,
        route.provider,
        route.feed,
        calendar,
        anchor_session=calendar.sessions[anchor].session,
    )


def calculate(frozen, *, series=None, as_of=None, calculated_at=None):
    snapshot, provenance, calendar, session, stamp = frozen
    return observe_rsi(
        snapshot,
        series or declared(calendar),
        provenance,
        calendar,
        session,
        as_of=as_of or stamp,
        calculated_at=calculated_at or stamp,
    )


def test_owner_three_change_example():
    prices = tuple(map(Decimal, (10, 12, 11, 12, 11)))
    seed = _calculate_averages(prices[:4], 3)
    assert seed == (
        Decimal("1"),
        Decimal("0.33333333333333333333333333333333333333333333333333"),
    )
    assert _rsi_value(*seed) == Decimal(75)
    updated = _calculate_averages(prices, 3)
    assert updated == (
        Decimal("0.66666666666666666666666666666666666666666666666667"),
        Decimal("0.55555555555555555555555555555555555555555555555555"),
    )
    assert _rsi_value(*updated) == Decimal("54.545454545454545454545454545454545454545454545455")


@pytest.mark.parametrize(
    "count,expected",
    [
        (14, None),
        (15, Decimal(50)),
        (16, Decimal("53.571428571428571428571428571428571428571428571429")),
    ],
)
def test_daily_seed_and_first_update(tmp_path, count, expected):
    calendar, rows = inputs((100, 101) * 8)
    result = calculate(freeze(tmp_path, calendar, rows[:count], count))
    assert result.value == expected
    assert RSIObservation.model_validate_json(result.model_dump_json()) == result
    assert result.series.specification == RSISpec()
    assert result.constituent_evidence.window_sessions == tuple(
        session.session for session in calendar.sessions[:count]
    )
    if count == 14:
        assert result.status == "UNAVAILABLE" and result.reasons == ("INSUFFICIENT_SEED_HISTORY",)
        assert result.state is result.available_at is result.consumed_prefix_sha256 is None
    else:
        assert result.status == "AVAILABLE" and result.reasons == ()
        assert result.state.seed_session == calendar.sessions[14].session
        assert result.available_at == result.as_of
        assert result.consumed_prefix_sha256
        if count == 15:
            assert result.state.average_gain == result.state.average_loss == Decimal("0.5")
        else:
            assert result.state.average_gain == Decimal(
                "0.53571428571428571428571428571428571428571428571429"
            )
            assert result.state.average_loss == Decimal(
                "0.46428571428571428571428571428571428571428571428571"
            )


@pytest.mark.parametrize("direction,expected", [(1, 100), (-1, 0)])
def test_one_sided_seed_and_first_move_after_flat_seed(tmp_path, direction, expected):
    calendar, trending = inputs(tuple(100 + i * direction for i in range(17)))
    trending_result = calculate(freeze(tmp_path / "trend", calendar, trending[:15], 15))
    assert trending_result.value == expected
    states = trending_result.state
    assert (states.average_gain, states.average_loss) == (max(direction, 0), max(-direction, 0))

    calendar, rows = inputs((100,) * 16 + (100 + direction,))
    series = declared(calendar)
    for count in (15, 16):
        flat = calculate(freeze(tmp_path / f"flat-{count}", calendar, rows[:count], count))
        assert flat.series == series
        assert flat.value is flat.available_at is None and flat.status == "UNAVAILABLE"
        assert flat.reasons == ("FLAT_NO_MOVEMENT",)
        assert flat.state.average_gain == flat.state.average_loss == 0
        assert flat.state.seed_session == calendar.sessions[14].session
        assert flat.constituent_evidence.available_at == flat.as_of
        assert flat.consumed_prefix_sha256
        assert replay_rsi(flat, calendar, calculated_at=flat.calculated_at) == flat

    after = calculate(freeze(tmp_path / "move", calendar, rows, 17), series=series)
    assert after.value == expected
    assert after.state.seed_session == flat.state.seed_session
    nonzero = Decimal("0.071428571428571428571428571428571428571428571428571")
    states = after.state
    assert (states.average_gain, states.average_loss) == (
        (nonzero, Decimal(0)) if direction > 0 else (Decimal(0), nonzero)
    )


def test_flat_update_decays_both_averages_and_ignores_ambient_decimal_context(tmp_path):
    calendar, rows = inputs((100, 102) * 7 + (100, 100))
    frozen = freeze(tmp_path, calendar, rows, 16)
    original = calculate(frozen)
    with localcontext() as context:
        context.prec, context.rounding, context.Emin, context.Emax = 2, ROUND_UP, -1, 1
        context.traps[Inexact] = context.traps[Rounded] = True
        result = calculate(frozen)
        assert result.semantic_bytes() == original.semantic_bytes()
        assert RSIObservation.model_validate_json(result.model_dump_json()) == result
    assert original.value == Decimal(50)
    assert (
        original.state.average_gain
        == original.state.average_loss
        == Decimal("0.92857142857142857142857142857142857142857142857143")
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"period": 3},
        {"timeframe": "weekly"},
        {"price_basis": "raw"},
        {"warmup_bars": 1},
        {"formula_version": "unversioned"},
        {"role": "qualification"},
    ],
)
def test_production_specification_fixes_the_approved_contract(overrides):
    with pytest.raises(ValidationError):
        RSISpec(**overrides)


def test_history_expands_from_anchor_independently_of_weekly_context():
    calendar, _ = inputs((100,) * 200)
    series = declared(calendar, anchor=150)
    last = calendar.sessions[-1]
    baseline = rsi_history_requirement(series, calendar, series.anchor_session)
    assert baseline == series.specification.history_requirement
    assert (
        baseline.required_bars,
        baseline.timeframe,
        baseline.adjustment,
        baseline.warmup_bars,
    ) == (
        15,
        "daily",
        "split",
        0,
    )
    daily = rsi_history_requirement(series, calendar, last.session)
    weekly = WeeklyContextSpec().history_requirement
    assert (daily.required_bars, daily.timeframe) == (50, "daily")
    assert (weekly.required_bars, weekly.timeframe) == (34, "weekly")
    cutoff = last.closes_at + timedelta(hours=2)
    resolver = HistoryResolver(
        calendar, CutoffPolicy(daily_grace_seconds=0, weekly_grace_seconds=0)
    )
    venue = series.instrument.venue
    daily_resolved = resolver.resolve(series.market, venue, daily, cutoff)
    weekly_resolved = resolver.resolve(series.market, venue, weekly, cutoff)
    assert len(daily_resolved.periods) == 50
    assert daily_resolved.history_start == series.anchor_session
    assert len(weekly_resolved.periods) == 34
    assert weekly_resolved.history_start < series.anchor_session


def test_anchor_must_be_an_expected_session_before_loading_evidence():
    calendar, _ = inputs((100,) * 20)
    market, instrument, _, _ = example_inputs()
    route = market.route("prices")
    with pytest.raises(ValueError, match="fixed-anchor session history"):
        declare_rsi_series(
            instrument,
            market,
            route.provider,
            route.feed,
            calendar,
            anchor_session=date(2000, 1, 1),
        )


@pytest.mark.parametrize(
    "mutation,reason",
    [
        ("missing-anchor", "MISSING_SESSION"),
        ("gap", "MISSING_SESSION"),
        ("duplicate", "DUPLICATE_SESSION"),
        ("invalid-close", "INVALID_OHLC"),
        ("incomplete", "INVALID_BAR_PROVENANCE"),
        ("raw-basis", "INCOMPATIBLE_PRICE_BASIS"),
        ("uncovered", "SOURCE_SESSION_UNCOVERED"),
        ("publication-unverified", "PUBLICATION_UNVERIFIED"),
        ("numeric-limit", "NUMERIC_RESOURCE_LIMIT"),
    ],
)
def test_invalid_expected_input_blocks_state_and_value(tmp_path, mutation, reason):
    calendar, rows = inputs((100, 101) * 9)
    kwargs = {}
    if mutation == "missing-anchor":
        rows.pop(0)
    elif mutation == "gap":
        rows.pop(3)
    elif mutation == "duplicate":
        rows.insert(10, dict(rows[10]))
    elif mutation == "invalid-close":
        rows[4]["close"] = "NaN"
    elif mutation == "incomplete":
        rows[-1]["completed"] = False
    elif mutation == "raw-basis":
        kwargs["adjustment"] = "raw"
    elif mutation == "uncovered":
        kwargs["minimum_bars"] = 15
    elif mutation == "publication-unverified":
        kwargs["publication_sessions"] = calendar.sessions[1:]
    else:
        rows[10]["high"] = "1e201"
    result = calculate(freeze(tmp_path, calendar, rows, 18, **kwargs))
    assert result.status == "UNAVAILABLE" and reason in result.reasons
    assert (
        result.state is result.value is result.available_at is result.consumed_prefix_sha256 is None
    )


def test_first_value_waits_for_completion_retrieval_and_entire_publication_prefix(tmp_path):
    calendar, rows = inputs((100, 101) * 8)
    frozen = freeze(tmp_path, calendar, rows[:15], 15)
    snapshot, provenance, calendar, session, stamp = frozen
    close = calendar.sessions[14].closes_at
    for cutoff, reason in (
        (close - timedelta(seconds=1), "SESSION_INCOMPLETE"),
        (close + timedelta(minutes=20), "INPUT_NOT_YET_AVAILABLE"),
    ):
        assert reason in calculate(frozen, as_of=cutoff).reasons

    original = calculate(frozen)
    assert original.available_at == stamp
    late = stamp + timedelta(minutes=5)
    pub = provenance.publications[0].model_copy(
        update={"verified_at": late, "verification_reference": "synthetic://revised-publication"}
    )
    revised = provenance.model_copy(update={"publications": (pub, *provenance.publications[1:])})
    amended = snapshot, revised, calendar, session, stamp
    blocked = calculate(amended)
    assert "INPUT_NOT_YET_AVAILABLE" in blocked.reasons and blocked.available_at is None
    available = calculate(amended, as_of=late, calculated_at=late)
    assert available.value == original.value and available.available_at == late
    assert available.constituent_evidence.contributors[0].first_proven_at == late
    assert available.consumed_prefix_sha256 != original.consumed_prefix_sha256
    assert available.identity != original.identity
    assert replay_rsi(original, calendar, calculated_at=late).identity == original.identity


def test_future_append_and_corrections_bind_the_consumed_prefix(tmp_path):
    calendar, rows = inputs((100, 101) * 9)
    series = declared(calendar)
    original = calculate(freeze(tmp_path / "original", calendar, rows[:15], 15), series=series)
    future_rows = [dict(row) for row in rows]
    future_rows[16]["close"] = "NaN"
    extended = calculate(freeze(tmp_path / "future", calendar, future_rows, 15), series=series)
    assert (extended.value, extended.state, extended.available_at) == (
        original.value,
        original.state,
        original.available_at,
    )
    assert extended.consumed_prefix_sha256 == original.consumed_prefix_sha256
    assert extended.identity != original.identity

    corrected_rows = [dict(row) for row in rows[:15]]
    corrected_rows[0].update(close="99", low="99")
    corrected = calculate(
        freeze(tmp_path / "correction", calendar, corrected_rows, 15, revision="split-v2"),
        series=series,
    )
    assert corrected.series_sha256 == original.series_sha256
    assert corrected.identity != original.identity
    assert corrected.consumed_prefix_sha256 != original.consumed_prefix_sha256
    assert corrected.value != original.value

    snapshot, provenance, calendar, session, stamp = freeze(
        tmp_path / "proof", calendar, rows[:15], 15
    )
    proof = provenance.model_copy(
        update={"adjustment_verification_reference": "synthetic://revised-adjustment-proof"}
    )
    reproved = calculate((snapshot, proof, calendar, session, stamp), series=series)
    assert reproved.value == original.value
    assert reproved.consumed_prefix_sha256 != original.consumed_prefix_sha256


def test_offline_replay_in_a_new_process_and_tamper_detection(tmp_path):
    calendar, rows = inputs((100, 101) * 8)
    original = calculate(freeze(tmp_path, calendar, rows, 16))
    record = tmp_path / "rsi-observation.json"
    record.write_text(original.model_dump_json())
    sessions = json.dumps([session.model_dump(mode="json") for session in calendar.sessions])
    script = """
import json
import sys
from datetime import timedelta
from pathlib import Path
from stock_analyser.calendars import CalendarSession
from stock_analyser.fixtures import FixtureSessionCalendar
from stock_analyser.rsi import RSIObservation, replay_rsi

original = RSIObservation.model_validate_json(Path(sys.argv[1]).read_bytes())
sessions = tuple(CalendarSession.model_validate(row) for row in json.loads(sys.argv[2]))
calendar = FixtureSessionCalendar(original.series.market, sessions)
result = replay_rsi(original, calendar, calculated_at=original.calculated_at + timedelta(days=1))
sys.stdout.buffer.write(result.semantic_bytes())
"""
    replay = subprocess.check_output([sys.executable, "-c", script, str(record), sessions])
    assert replay == original.semantic_bytes()

    forged = original.model_dump(mode="json")
    forged["state"]["average_gain"] = "0.2"
    changed = RSIObservation.model_validate(forged)
    with pytest.raises(ValueError, match="differs from authenticated evidence replay"):
        replay_rsi(changed, calendar, calculated_at=original.calculated_at)
    raw = Path(original.snapshot.metadata.sources[0].reference)
    raw.chmod(0o600)
    raw.write_text("{}")
    with pytest.raises(ValueError, match="hash mismatch"):
        replay_rsi(original, calendar, calculated_at=original.calculated_at)
