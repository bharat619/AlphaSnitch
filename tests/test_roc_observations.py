import json
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_UP, Decimal, Inexact, Rounded, localcontext
from pathlib import Path

import pytest
from pydantic import ValidationError

from stock_analyser.cache import load_snapshot
from stock_analyser.calendars import CalendarSession, CutoffPolicy, HistoryResolver
from stock_analyser.collection import encode, immutable_write
from stock_analyser.contracts import HistoryRequirement
from stock_analyser.fixtures import FixtureSessionCalendar
from stock_analyser.indicator_example import example_inputs, freeze_example
from stock_analyser.indicators import ROCSpec
from stock_analyser.persistence.records import SnapshotReference
from stock_analyser.roc import (
    ROCObservation,
    ROCProvenance,
    declare_roc_series,
    observe_roc,
    replay_roc,
)
from stock_analyser.sma_example import sma_example_inputs


def inputs(closes):
    calendar, rows = sma_example_inputs(len(closes))
    numbers = tuple(map(Decimal, closes))
    for i, (close, row) in enumerate(zip(numbers, rows, strict=True)):
        opened = numbers[max(i - 1, 0)]
        row.update(open=str(opened), high=str(max(opened, close)), low=str(min(opened, close)))
        row["close"] = str(close)
    return calendar, rows


def declared(calendar, spec=None, *, market_instrument=None):
    market, instrument = market_instrument or example_inputs()[:2]
    route = market.route("prices")
    return declare_roc_series(instrument, market, route.provider, route.feed, calendar, spec)


def freeze(path, calendar, rows, *, assessed=-1, minimum_bars=None, revision="split-v1", **kwargs):
    session = calendar.sessions[assessed]
    stamp = session.closes_at + timedelta(hours=1)
    snapshot, publication, _, _ = freeze_example(
        path,
        calendar=calendar,
        rows=rows,
        minimum_bars=minimum_bars or len(calendar.sessions),
        as_of=stamp,
        **kwargs,
    )
    provenance = ROCProvenance(
        snapshot_sha256=snapshot.sha256,
        adjustment_revision=revision,
        adjustment_verification_reference="synthetic://split-audit",
        publications=publication.publications,
    )
    return snapshot, provenance, calendar, session.session, stamp


def calculate(frozen, *, series=None, as_of=None, calculated_at=None):
    snapshot, provenance, calendar, session, stamp = frozen
    return observe_roc(
        snapshot,
        series or declared(calendar, ROCSpec(period=2)),
        provenance,
        calendar,
        session,
        as_of=as_of or stamp,
        calculated_at=calculated_at or as_of or stamp,
    )


def replace_provenance(frozen, **update):
    snapshot, provenance, *rest = frozen
    return snapshot, provenance.model_copy(update=update), *rest


def replace_packet(path, frozen, **update):
    snapshot, provenance, *rest = frozen
    packet = load_snapshot(snapshot).model_copy(update=update)
    sha = immutable_write(path, encode(packet.model_dump(mode="json")))
    adjusted = SnapshotReference(metadata=packet.metadata, reference=str(path), sha256=sha)
    return adjusted, provenance.model_copy(update={"snapshot_sha256": sha}), *rest


@pytest.mark.parametrize(
    "overrides",
    [
        {"period": True},
        {"period": 0},
        {"period": -1},
        {"period": "2"},
        {"period": 2.0},
        {"timeframe": "weekly"},
        {"price_basis": "raw"},
        {"price_basis": "total_return"},
        {"warmup_bars": 1},
        {"numeric_version": "unversioned"},
    ],
)
def test_daily_spec_requires_supported_typed_inputs(overrides):
    with pytest.raises(ValidationError):
        ROCSpec(**overrides)


def test_production_history_boundary_and_weekly_independence(tmp_path):
    calendar, rows = inputs(tuple(range(100, 111)))
    series = declared(calendar)
    requirement = series.specification.history_requirement
    assert series.specification.period == 10
    assert requirement == HistoryRequirement(timeframe="daily", minimum_bars=11)
    stamp = calendar.sessions[-1].closes_at + timedelta(hours=1)
    resolver = HistoryResolver(calendar)
    daily = resolver.resolve(series.market, series.instrument.venue, requirement, stamp)
    weekly = resolver.resolve(
        series.market,
        series.instrument.venue,
        HistoryRequirement(timeframe="weekly", minimum_bars=11),
        stamp,
    )
    assert len(daily.periods) == 11
    assert len(weekly.periods) < 11

    short = calculate(
        freeze(tmp_path / "short", calendar, rows[1:], minimum_bars=10), series=series
    )
    assert short.status == "UNAVAILABLE"
    assert "MISSING_SESSION" in short.reasons
    assert "INSUFFICIENT_HISTORY" in short.reasons
    assert short.available_at is None and short.start_reference is None

    complete = calculate(
        freeze(tmp_path / "complete", calendar, rows, minimum_bars=11), series=series
    )
    assert complete.value == 10
    assert complete.start_close == 100 and complete.end_close == 110
    assert complete.start_reference.session == calendar.sessions[0].session
    assert complete.end_reference.session == calendar.sessions[-1].session
    assert len(complete.contributors) == 11
    assert complete.available_at == complete.as_of


@pytest.mark.parametrize(("floor_index", "value"), [(0, Decimal(10)), (1, None)])
def test_roc_uses_historical_floor_from_retained_packet(tmp_path, monkeypatch, floor_index, value):
    days = (date(1989, 12, 28), date(1989, 12, 29), date(1990, 1, 2))
    _, rows = inputs((100, 105, 110))
    market, instrument = example_inputs()[:2]
    symbol = instrument.provider_symbols[0].model_copy(update={"effective_from": days[0]})
    instrument = instrument.model_copy(update={"provider_symbols": (symbol,)})
    market_instrument = (market, instrument)
    sessions = tuple(
        CalendarSession(
            session=day,
            opens_at=datetime(day.year, day.month, day.day, 14, tzinfo=UTC),
            closes_at=datetime(day.year, day.month, day.day, 20, tzinfo=UTC),
        )
        for day in days
    )
    for row, session in zip(rows, sessions, strict=True):
        row.update(session=session.session.isoformat(), timestamp=session.closes_at.isoformat())
    calendar = FixtureSessionCalendar(market, sessions)
    floor = days[floor_index]
    monkeypatch.setattr(
        "stock_analyser.indicator_example.CutoffPolicy",
        lambda **options: CutoffPolicy(earliest_session=floor, **options),
    )
    frozen = freeze(tmp_path, calendar, rows[floor_index:], market_instrument=market_instrument)
    assert load_snapshot(frozen[0]).resolution.policy.earliest_session == floor

    series = declared(calendar, ROCSpec(period=2), market_instrument=market_instrument)
    result = calculate(frozen, series=series)
    assert result.window_sessions == days[floor_index:]
    assert result.value == value
    if value is None:
        assert result.reasons == ("INSUFFICIENT_HISTORY",)
    else:
        assert result.status == "AVAILABLE"
        assert result.display == "+10.00%"
        assert replay_roc(result, calendar, calculated_at=result.calculated_at) == result


@pytest.mark.parametrize(
    ("end", "value", "display"), [(110, 10, "+10.00%"), (90, -10, "−10.00%"), (100, 0, "0.00%")]
)
def test_owner_walkthrough(tmp_path, end, value, display):
    calendar, rows = inputs((100, 105, end))
    observation = calculate(freeze(tmp_path, calendar, rows))
    assert (observation.status, observation.value, observation.display) == (
        "AVAILABLE",
        value,
        display,
    )
    assert ROCObservation.model_validate_json(observation.model_dump_json()) == observation


def test_calendar_resolves_holiday_and_weekend_in_rolling_window(tmp_path):
    market, _, calendar, source = example_inputs()
    # On this synthetic calendar the selected range includes Friday to Monday.
    # Close Tuesday for a synthetic holiday, so the final interval spans it.
    rows = [row for row in source if row["session"] in {"2026-10-23", "2026-10-26", "2026-10-28"}]
    sessions = tuple(
        s for s in calendar.sessions if s.session.isoformat() in {r["session"] for r in rows}
    )
    calendar = FixtureSessionCalendar(market, sessions)
    frozen = freeze(tmp_path, calendar, rows)
    result = calculate(frozen)
    assert result.status == "AVAILABLE"
    assert result.window_sessions == (date(2026, 10, 23), date(2026, 10, 26), date(2026, 10, 28))
    for closed in (date(2026, 10, 24), date(2026, 10, 27)):
        snapshot, provenance, calendar, _, stamp = frozen
        unavailable = calculate((snapshot, provenance, calendar, closed, stamp))
        assert "UNSUPPORTED_CALENDAR" in unavailable.reasons
        assert unavailable.window_sessions == ()


@pytest.mark.parametrize("defect", ["MISSING_SESSION", "DUPLICATE_SESSION"])
def test_interior_gap_or_duplicate_blocks_only_while_in_window(tmp_path, defect):
    calendar, rows = inputs((100, 105, 110, 111, 112))
    if defect == "MISSING_SESSION":
        retained = [rows[0], *rows[2:]]
    else:
        # Deliberately out of order. Once the duplicate rolls out, the retained
        # expected rows remain unique and ordered.
        retained = [*rows, rows[1]]
    blocked = calculate(freeze(tmp_path / "blocked", calendar, retained, assessed=2))
    assert blocked.status == "UNAVAILABLE"
    assert defect in blocked.reasons
    assert blocked.window_sessions == tuple(s.session for s in calendar.sessions[:3])
    assert [ref.session for ref in blocked.contributors] == [
        calendar.sessions[0].session,
        calendar.sessions[2].session,
    ]
    assert blocked.start_reference is not None and blocked.end_reference is not None

    recovered = calculate(freeze(tmp_path / "recovered", calendar, retained))
    assert recovered.status == "AVAILABLE"
    assert recovered.start_close == 110 and recovered.end_close == 112
    assert recovered.window_sessions == tuple(s.session for s in calendar.sessions[2:])


@pytest.mark.parametrize(
    ("row", "update", "reason"),
    [
        (0, {"close": "0"}, "ZERO_DENOMINATOR"),
        (0, {"close": "-0e-2"}, "ZERO_DENOMINATOR"),
        (0, {"close": "-1"}, "INVALID_OHLC"),
        (0, {"close": "NaN"}, "INVALID_OHLC"),
        (1, {"close": "0"}, "INVALID_OHLC"),
        (2, {"close": "0"}, "INVALID_OHLC"),
        (1, {"close": "Infinity"}, "INVALID_OHLC"),
        (1, {"high": "1"}, "INVALID_OHLC"),
        (1, {"low": None}, "INVALID_OHLC"),
        (1, {"completed": False}, "INVALID_BAR_PROVENANCE"),
        (1, {"adjustment": "total_return"}, "INVALID_BAR_PROVENANCE"),
        (1, {"feed_id": "other"}, "INVALID_BAR_PROVENANCE"),
        (1, {"provider_symbol": "other"}, "SYMBOL_MISMATCH"),
    ],
)
def test_bad_inputs_have_explicit_reasons(tmp_path, row, update, reason):
    calendar, rows = inputs((100, 105, 110))
    rows[row].update(update)
    result = calculate(freeze(tmp_path, calendar, rows))
    assert result.status == "UNAVAILABLE"
    assert result.reasons == (reason,)
    assert result.value is None and result.display is None


def test_starting_zero_is_identified_alongside_other_invalid_ohlc(tmp_path):
    calendar, rows = inputs((100, 105, 110))
    rows[0].update(open="0", high="0", low="0", close="0")
    result = calculate(freeze(tmp_path, calendar, rows))
    assert result.reasons == ("ZERO_DENOMINATOR", "INVALID_OHLC")
    assert result.start_close is None and result.value is None


@pytest.mark.parametrize("adjustment", ["raw", "total_return"])
def test_unsupported_price_basis(tmp_path, adjustment):
    calendar, rows = inputs((100, 105, 110))
    frozen = freeze(tmp_path, calendar, rows, adjustment=adjustment)
    assert "INCOMPATIBLE_PRICE_BASIS" in calculate(frozen).reasons


def test_incompatible_timeframe_series_and_provenance(tmp_path):
    calendar, rows = inputs((100, 105, 110))
    frozen = freeze(tmp_path, calendar, rows)
    snapshot = frozen[0]
    series = declared(calendar, ROCSpec(period=2))
    wrong_series = series.model_copy(update={"provider": "other"})
    assert "INCOMPATIBLE_SERIES_IDENTITY" in calculate(frozen, series=wrong_series).reasons
    wrong_calendar = series.model_copy(update={"calendar_data_version": "other"})
    assert "INCOMPATIBLE_CALENDAR_VERSION" in calculate(frozen, series=wrong_calendar).reasons
    weekly = snapshot.metadata.model_copy(update={"timeframe": "weekly"})
    changed = replace_packet(tmp_path / "weekly.json", frozen, metadata=weekly)
    assert "INCOMPATIBLE_IDENTITY_OR_FEED" in calculate(changed).reasons
    foreign = replace_provenance(frozen, snapshot_sha256="0" * 64)
    assert "INCOMPATIBLE_PROVENANCE" in calculate(foreign).reasons


def test_short_source_coverage_blocks_establishing_continuity(tmp_path):
    calendar, rows = inputs((100, 105, 110))
    frozen = freeze(tmp_path, calendar, rows, minimum_bars=2)
    result = calculate(frozen)
    assert result.reasons == ("SOURCE_SESSION_UNCOVERED",)


def test_interior_publication_controls_availability_inclusive_of_cutoff(tmp_path):
    calendar, rows = inputs((100, 105, 110))
    frozen = freeze(tmp_path, calendar, rows)
    stamp = frozen[-1]
    proofs = list(frozen[1].publications)
    assert len(proofs) == 3
    missing = replace_provenance(frozen, publications=(proofs[0], proofs[2]))
    assert calculate(missing).reasons == ("PUBLICATION_UNVERIFIED",)
    late = stamp + timedelta(minutes=1)
    proofs[1] = proofs[1].model_copy(update={"verified_at": late})
    later = replace_provenance(frozen, publications=tuple(proofs))

    blocked = calculate(later)
    assert blocked.reasons == ("INPUT_NOT_YET_AVAILABLE",)
    assert blocked.available_at is None
    assert blocked.contributors[1].first_proven_at == late
    assert blocked.end_reference.first_proven_at == stamp

    available = calculate(later, as_of=late)
    assert available.status == "AVAILABLE"
    assert available.available_at == late
    assert available.value == 10
    assert (
        "SESSION_INCOMPLETE"
        in calculate(later, as_of=calendar.sessions[-1].closes_at - timedelta(seconds=1)).reasons
    )


def test_numeric_resource_limits_apply_to_raw_and_serialized_prices(tmp_path):
    calendar, rows = inputs((100, 105, 110))
    observation = calculate(freeze(tmp_path / "normal", calendar, rows))
    forged = observation.model_dump(mode="json")
    forged["end_close"] = "1e99999999"
    with pytest.raises(ValidationError, match="ROC endpoint price exceeds numeric limits"):
        ROCObservation.model_validate(forged)

    rows[2].update(high="1e201", close="1e201")
    unavailable = calculate(freeze(tmp_path / "large", calendar, rows))
    assert unavailable.reasons == ("NUMERIC_RESOURCE_LIMIT",)


def test_no_volume_dependency_and_shared_continuity_checks(tmp_path):
    calendar, rows = inputs((100, 105, 110))
    rows[0].pop("volume")
    rows[1]["volume"] = "NaN"
    rows[2]["volume"] = None
    result = calculate(freeze(tmp_path / "volume", calendar, rows))
    assert result.value == 10

    rows[1].update(open="200", high="200")
    result = calculate(freeze(tmp_path / "discontinuity", calendar, rows))
    assert result.reasons == ("CORPORATE_ACTION_DISCONTINUITY",)


@pytest.mark.parametrize(
    ("end", "canonical", "display"),
    [
        ("100.005", "0.005", "0.00%"),
        ("100.015", "0.015", "+0.02%"),
        ("99.985", "-0.015", "−0.02%"),
        ("100.005" + "0" * 60 + "1", "0.005", "+0.01%"),
        ("99.995" + "0" * 60 + "1", "-0.005", "0.00%"),
    ],
)
def test_display_rounds_exact_fraction_directly_to_two_places(tmp_path, end, canonical, display):
    calendar, rows = inputs(("100", "100", end))
    result = calculate(freeze(tmp_path, calendar, rows))
    assert (result.value, result.display) == (Decimal(canonical), display)


def test_canonical_rounds_to_50_digits_independent_of_ambient_settings(tmp_path):
    calendar, rows = inputs(("3", "3.5", "4"))
    frozen = freeze(tmp_path, calendar, rows)
    expected = calculate(frozen)
    with localcontext() as ctx:
        ctx.prec, ctx.rounding, ctx.Emin, ctx.Emax, ctx.capitals = 3, ROUND_UP, -2, 2, 0
        ctx.traps[Inexact] = ctx.traps[Rounded] = True
        result = calculate(frozen)
        assert result.identity == expected.identity
    assert result.value == Decimal("33." + "3" * 48)
    assert result.display == "+33.33%"


@pytest.mark.parametrize(("kept_digit", "rounded_digit"), [("2", "2"), ("3", "4")])
def test_canonical_half_even_at_50_significant_digits(tmp_path, kept_digit, rounded_digit):
    suffix = "." + "0" * 48
    end = f"101{suffix}{kept_digit}5"
    calendar, rows = inputs(("100", "100", end))
    result = calculate(freeze(tmp_path, calendar, rows))
    assert result.value == Decimal(f"1{suffix}{rounded_digit}")


def test_append_and_corrections_have_expected_evidence_identity(tmp_path):
    calendar, rows = inputs((100, 105, 110, 111, 112))
    frozen = freeze(tmp_path / "original", calendar, rows[:3], assessed=2)
    original = calculate(frozen)
    future = [*rows[:4], dict(rows[4], close="NaN")]
    appended = calculate(freeze(tmp_path / "append", calendar, future, assessed=2))
    assert appended.value == original.value
    assert appended.available_at == original.available_at
    assert appended.consumed_window_sha256 == original.consumed_window_sha256
    assert appended.identity != original.identity

    endpoints = [dict(row) for row in rows[:3]]
    endpoints[2].update(high="111", close="111")
    corrected_end = calculate(freeze(tmp_path / "end", calendar, endpoints, assessed=2))
    assert corrected_end.value == 11

    interior = [dict(row) for row in rows[:3]]
    interior[1]["close"] = "104"
    corrected_mid = calculate(freeze(tmp_path / "interior", calendar, interior, assessed=2))
    assert corrected_mid.value == original.value

    revised = calculate(
        freeze(tmp_path / "revised", calendar, rows[:3], assessed=2, revision="split-v2")
    )
    assert revised.value == original.value
    assert (
        len({r.consumed_window_sha256 for r in (original, corrected_end, corrected_mid, revised)})
        == 4
    )
    assert (
        replay_roc(original, calendar, calculated_at=original.as_of).identity == original.identity
    )


def test_offline_replay_in_a_new_process_and_tamper_detection(tmp_path):
    calendar, rows = inputs((100, 105, 110))
    original = calculate(freeze(tmp_path, calendar, rows))
    file = tmp_path / "roc.json"
    file.write_text(original.model_dump_json(), encoding="utf-8")
    sessions = json.dumps([session.model_dump(mode="json") for session in calendar.sessions])
    script = """
import json
import sys
from datetime import timedelta
from pathlib import Path

from stock_analyser.calendars import CalendarSession
from stock_analyser.fixtures import FixtureSessionCalendar
from stock_analyser.roc import ROCObservation, replay_roc

original = ROCObservation.model_validate_json(Path(sys.argv[1]).read_bytes())
sessions = tuple(CalendarSession.model_validate(row) for row in json.loads(sys.argv[2]))
calendar = FixtureSessionCalendar(original.series.market, sessions)
result = replay_roc(original, calendar, calculated_at=original.calculated_at + timedelta(days=1))
sys.stdout.buffer.write(result.semantic_bytes())
"""
    assert subprocess.check_output([sys.executable, "-c", script, str(file), sessions]) == (
        original.semantic_bytes()
    )

    altered = original.model_dump(mode="json")
    altered["contributors"][1]["source_row"] = 99
    forged = ROCObservation.model_validate(altered)
    with pytest.raises(ValueError, match="differs from authenticated evidence replay"):
        replay_roc(forged, calendar, calculated_at=original.calculated_at)

    raw = Path(original.snapshot.metadata.sources[0].reference)
    raw.chmod(0o600)
    raw.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="hash mismatch"):
        replay_roc(original, calendar, calculated_at=original.calculated_at)
