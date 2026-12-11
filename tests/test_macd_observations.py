import json
import subprocess
import sys
from datetime import timedelta
from decimal import ROUND_UP, Decimal, Inexact, Rounded, localcontext
from pathlib import Path

import pytest
from pydantic import ValidationError
from test_ema_observations import freeze, inputs

from stock_analyser.calendars import CutoffPolicy, HistoryResolver
from stock_analyser.indicator_example import example_inputs
from stock_analyser.indicators import MACDSpec, daily_macd_specs
from stock_analyser.macd import (
    MACDObservation,
    _calculate_macd,
    declare_macd_series,
    macd_history_requirement,
    observe_macd,
    replay_macd,
)
from stock_analyser.weekly_context import WeeklyContextSpec


def declared(calendar, *, anchor=0):
    market, instrument, _, _ = example_inputs()
    route = market.route("prices")
    return declare_macd_series(
        instrument,
        market,
        route.provider,
        route.feed,
        calendar,
        anchor_session=calendar.sessions[anchor].session,
    )


def calculate(frozen, *, series=None, as_of=None, calculated_at=None):
    snapshot, provenance, calendar, session, stamp = frozen
    return observe_macd(
        snapshot,
        series or declared(calendar),
        provenance,
        calendar,
        session,
        as_of=as_of or stamp,
        calculated_at=calculated_at or stamp,
    )


def components(observation):
    return observation.macd, observation.signal, observation.histogram


def test_owner_miniature():
    prices = tuple(map(Decimal, (1, 2, 3, 4)))
    periods = dict(fast_period=2, slow_period=3, signal_period=2)
    third = _calculate_macd(prices[:3], **periods)
    assert (third.fast, third.slow, third.line) == (Decimal("2.5"), Decimal(2), (Decimal("0.5"),))
    assert third.signal is None and third.histogram is None
    fourth = _calculate_macd(prices, **periods)
    assert fourth.line == (Decimal("0.5"), Decimal("0.5"))
    assert fourth.signal == Decimal("0.5") and fourth.histogram == 0


@pytest.mark.parametrize("count", range(25, 36))
def test_production_readiness_and_component_provenance(tmp_path, count):
    calendar, rows = inputs(tuple(range(100, 136)))
    observation = calculate(freeze(tmp_path, calendar, rows[:count], count))
    line, signal, histogram = components(observation)
    assert tuple(part.specification for part in components(observation)) == daily_macd_specs()
    assert observation.constituent_evidence.window_sessions == tuple(
        session.session for session in calendar.sessions[:count]
    )
    if count < 26:
        assert (line.status, line.value, line.available_at, line.inputs) == (
            "UNAVAILABLE",
            None,
            None,
            None,
        )
        assert line.reasons == ("INSUFFICIENT_SEED_HISTORY",)
        assert observation.consumed_prefix_sha256 is None
    else:
        assert (line.status, line.value, line.available_at, line.reasons) == (
            "AVAILABLE",
            Decimal(7),
            observation.as_of,
            (),
        )
        assert line.inputs.fast_seed_session == calendar.sessions[11].session
        assert line.inputs.slow_seed_session == calendar.sessions[25].session
        assert line.inputs.fast_ema == Decimal(count + 99) - Decimal("5.5")
        assert line.inputs.slow_ema == Decimal(count + 99) - Decimal("12.5")
        assert observation.consumed_prefix_sha256
    if count < 34:
        for component in (signal, histogram):
            assert component.status == "UNAVAILABLE" and component.value is None
            assert component.available_at is None
            assert component.reasons == ("INSUFFICIENT_SIGNAL_HISTORY",)
        assert signal.inputs == () and histogram.inputs is None
    else:
        for component, value in ((signal, Decimal(7)), (histogram, Decimal(0))):
            assert component.status == "AVAILABLE" and component.value == value
            assert component.available_at == observation.as_of
            assert not component.reasons
        assert histogram.inputs.macd == histogram.inputs.signal == Decimal(7)
        assert [item.session for item in signal.inputs] == [
            session.session for session in calendar.sessions[25:count]
        ]
        assert {item.macd for item in signal.inputs} == {Decimal(7)}
        assert {item.available_at for item in signal.inputs} == {observation.as_of}
    assert MACDObservation.model_validate_json(observation.model_dump_json()) == observation


@pytest.mark.parametrize(
    "last,expected",
    [
        ("103.51", ("0.28", "0.056", "0.224")),
        ("96.49", ("-0.28", "-0.056", "-0.224")),
        ("100", ("0", "0", "0")),
    ],
)
def test_signed_signal_update_under_hostile_decimal_context(tmp_path, last, expected):
    calendar, rows = inputs((Decimal(100),) * 34 + (Decimal(last),))
    frozen = freeze(tmp_path, calendar, rows, 35)
    default = calculate(frozen)
    with localcontext() as context:
        context.prec, context.rounding, context.Emin, context.Emax = 2, ROUND_UP, -1, 1
        context.traps[Inexact] = context.traps[Rounded] = True
        observation = calculate(frozen)
        assert observation.semantic_bytes() == default.semantic_bytes()
        assert MACDObservation.model_validate_json(observation.model_dump_json()) == observation
    assert tuple(part.value for part in components(observation)) == tuple(map(Decimal, expected))
    assert [item.macd for item in observation.signal.inputs[:-1]] == [Decimal(0)] * 9
    assert observation.signal.inputs[-1].macd == observation.macd.value


def test_later_signal_updates_the_seed_instead_of_averaging_a_rolling_window(tmp_path):
    calendar, rows = inputs((100,) * 33 + (Decimal("103.51"), 100))
    seed = calculate(freeze(tmp_path / "seed", calendar, rows, 34))
    assert seed.macd.value == Decimal("0.28")
    assert seed.signal.value == Decimal("0.031111111111111111111111111111111111111111111111111")
    assert seed.histogram.value == Decimal("0.24888888888888888888888888888888888888888888888889")
    observation = calculate(freeze(tmp_path / "update", calendar, rows, 35))
    assert len(observation.signal.inputs) == 10
    assert observation.macd.value == Decimal("0.21618233618233618233618233618233618233618233618")
    assert observation.signal.value == Decimal(
        "0.068125356125356125356125356125356125356125356124889"
    )
    assert observation.histogram.value == Decimal(
        "0.14805698005698005698005698005698005698005698005511"
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"fast_period": 2},
        {"slow_period": 3},
        {"signal_period": 2},
        {"timeframe": "weekly"},
        {"price_basis": "raw"},
        {"warmup_bars": 1},
        {"formula_version": "unversioned"},
    ],
)
def test_fixed_versioned_specification(overrides):
    with pytest.raises(ValidationError):
        MACDSpec(feature_id="macd", **overrides)


def test_daily_minima_grow_independently_of_weekly_context():
    calendar, _ = inputs((100,) * 200)
    series = declared(calendar, anchor=150)
    last = calendar.sessions[-1]
    specs = series.specifications
    assert [spec.history_requirement.required_bars for spec in specs] == [26, 34, 34]
    for spec in specs:
        minimum = macd_history_requirement(
            series, calendar, series.anchor_session, feature_id=spec.feature_id
        )
        assert minimum == spec.history_requirement
        assert (minimum.timeframe, minimum.adjustment, minimum.warmup_bars) == ("daily", "split", 0)
    weekly = WeeklyContextSpec().history_requirement
    daily = macd_history_requirement(series, calendar, last.session)
    assert (daily.required_bars, weekly.required_bars) == (50, 34)
    assert (daily.timeframe, weekly.timeframe) == ("daily", "weekly")
    cutoff = last.closes_at + timedelta(hours=2)
    resolver = HistoryResolver(
        calendar, CutoffPolicy(daily_grace_seconds=0, weekly_grace_seconds=0)
    )
    daily_resolved = resolver.resolve(series.market, series.instrument.venue, daily, cutoff)
    weekly_resolved = resolver.resolve(series.market, series.instrument.venue, weekly, cutoff)
    assert len(daily_resolved.periods) == 50
    assert daily_resolved.history_start == series.anchor_session
    assert len(weekly_resolved.periods) == 34
    assert weekly_resolved.history_start < series.anchor_session
    assert all(period.session_start != period.session_end for period in weekly_resolved.periods)


@pytest.mark.parametrize(
    "mutation,reason",
    [
        ("missing-anchor", "MISSING_SESSION"),
        ("gap", "MISSING_SESSION"),
        ("duplicate", "DUPLICATE_SESSION"),
        ("invalid-close", "INVALID_OHLC"),
        ("raw-basis", "INCOMPATIBLE_PRICE_BASIS"),
        ("uncovered", "SOURCE_SESSION_UNCOVERED"),
        ("publication-unverified", "PUBLICATION_UNVERIFIED"),
        ("numeric-limit", "NUMERIC_RESOURCE_LIMIT"),
    ],
)
def test_unsupported_expected_input_blocks_all_components(tmp_path, mutation, reason):
    calendar, rows = inputs((100,) * 40)
    kwargs = {}
    if mutation == "missing-anchor":
        rows.pop(0)
    elif mutation == "gap":
        rows.pop(7)
    elif mutation == "duplicate":
        rows.insert(10, dict(rows[10]))
    elif mutation == "invalid-close":
        rows[18]["close"] = "NaN"
    elif mutation == "raw-basis":
        kwargs["adjustment"] = "raw"
    elif mutation == "uncovered":
        kwargs["minimum_bars"] = 34
    elif mutation == "publication-unverified":
        kwargs["publication_sessions"] = calendar.sessions[1:]
    else:
        rows[10]["high"] = "1e201"
    observation = calculate(freeze(tmp_path, calendar, rows, 40, **kwargs))
    assert all(
        part.status == "UNAVAILABLE" and part.value is None for part in components(observation)
    )
    assert all(
        part.available_at is None and reason in part.reasons for part in components(observation)
    )
    assert observation.consumed_prefix_sha256 is None


def test_cutoff_and_earlier_inputs_with_late_publication(tmp_path):
    calendar, rows = inputs((100,) * 34)
    frozen = freeze(tmp_path, calendar, rows, 34)
    close = calendar.sessions[-1].closes_at
    for cutoff, reason in (
        (close - timedelta(seconds=1), "SESSION_INCOMPLETE"),
        (close + timedelta(minutes=20), "INPUT_NOT_YET_AVAILABLE"),
    ):
        assert all(reason in part.reasons for part in components(calculate(frozen, as_of=cutoff)))

    snapshot, provenance, calendar, session, stamp = frozen
    late = stamp + timedelta(minutes=5)
    publication = provenance.publications[0].model_copy(update={"verified_at": late})
    delayed = provenance.model_copy(
        update={"publications": (publication, *provenance.publications[1:])}
    )
    amended = snapshot, delayed, calendar, session, stamp
    blocked = calculate(amended)
    assert all("INPUT_NOT_YET_AVAILABLE" in part.reasons for part in components(blocked))
    available = calculate(amended, as_of=late, calculated_at=late)
    assert all(part.available_at == late for part in components(available))
    assert all(item.available_at == late for item in available.signal.inputs)


def test_future_rows_corrections_and_new_anchors_have_distinct_lineage(tmp_path):
    calendar, rows = inputs((100,) * 34 + (101,) * 36)
    series = declared(calendar)
    original = calculate(freeze(tmp_path / "first", calendar, rows[:34], 34), series=series)
    future_rows = [dict(row) for row in rows]
    future_rows[35]["close"] = "NaN"
    extended = calculate(freeze(tmp_path / "future", calendar, future_rows, 34), series=series)
    assert components(extended) == components(original)
    assert extended.consumed_prefix_sha256 == original.consumed_prefix_sha256
    assert extended.identity != original.identity

    corrected_rows = [dict(row) for row in rows[:34]]
    corrected_rows[0].update(close="99", low="99")
    corrected = calculate(
        freeze(tmp_path / "correction", calendar, corrected_rows, 34, revision="split-v2"),
        series=series,
    )
    assert corrected.series_sha256 == original.series_sha256
    assert corrected.identity != original.identity
    assert corrected.consumed_prefix_sha256 != original.consumed_prefix_sha256
    assert corrected.macd.value != original.macd.value

    missing = [row for row in rows if row["session"] != calendar.sessions[6].session.isoformat()]
    frozen = freeze(tmp_path / "gap", calendar, missing, 70)
    assert calculate(frozen, series=series).macd.status == "UNAVAILABLE"
    restarted = calculate(frozen, series=declared(calendar, anchor=7))
    assert all(part.status == "AVAILABLE" for part in components(restarted))
    assert restarted.series_sha256 != original.series_sha256


def test_serialized_offline_replay_and_tampering(tmp_path):
    calendar, rows = inputs((100,) * 33 + (Decimal("103.51"),))
    frozen = freeze(tmp_path, calendar, rows, 34)
    original = calculate(frozen)
    retained = tmp_path / "macd-observation.json"
    retained.write_text(original.model_dump_json())
    sessions = json.dumps([session.model_dump(mode="json") for session in calendar.sessions])
    script = """
import json
import sys
from datetime import timedelta
from pathlib import Path
from stock_analyser.calendars import CalendarSession
from stock_analyser.fixtures import FixtureSessionCalendar
from stock_analyser.macd import MACDObservation, replay_macd

original = MACDObservation.model_validate_json(Path(sys.argv[1]).read_bytes())
sessions = tuple(CalendarSession.model_validate(row) for row in json.loads(sys.argv[2]))
calendar = FixtureSessionCalendar(original.series.market, sessions)
result = replay_macd(original, calendar, calculated_at=original.calculated_at + timedelta(days=1))
sys.stdout.buffer.write(result.semantic_bytes())
"""
    replay = subprocess.check_output([sys.executable, "-c", script, str(retained), sessions])
    assert replay == original.semantic_bytes()

    forged = original.model_dump(mode="json")
    forged["signal"]["inputs"][0]["macd"] = "7"
    changed = MACDObservation.model_validate(forged)
    with pytest.raises(ValueError, match="differs from authenticated evidence replay"):
        replay_macd(changed, calendar, calculated_at=original.calculated_at)
    reference = Path(original.snapshot.reference)
    reference.chmod(0o600)
    reference.write_text("{}")
    with pytest.raises(ValueError, match="hash mismatch"):
        replay_macd(original, calendar, calculated_at=original.calculated_at)
