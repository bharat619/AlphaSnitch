import json
import subprocess
import sys
from datetime import timedelta
from decimal import ROUND_UP, Decimal, Inexact, Rounded, localcontext
from pathlib import Path

import pytest
from pydantic import ValidationError

from stock_analyser.cache import load_snapshot
from stock_analyser.calendars import CutoffPolicy, HistoryResolver
from stock_analyser.collection import encode, immutable_write
from stock_analyser.contracts import HistoryRequirement
from stock_analyser.fixtures import FixtureSessionCalendar
from stock_analyser.indicator_example import example_inputs, freeze_example
from stock_analyser.indicators import StochasticSpec, daily_stochastic_specs
from stock_analyser.persistence.records import SnapshotReference
from stock_analyser.stochastic import (
    StochasticObservation,
    StochasticProvenance,
    declare_stochastic_series,
    observe_stochastic,
    replay_stochastic,
)


def owner_inputs():
    market, _, calendar, rows = example_inputs()
    calendar = FixtureSessionCalendar(market, calendar.sessions[:19])
    closes = [15] * 13 + [18, 15, 12, 12, 18, 15]
    bars = [
        dict(row, open="15", high="20", low="10", close=str(close))
        for row, close in zip(rows[:19], closes, strict=True)
    ]
    return calendar, bars


def freeze(path, calendar, rows, *, bar=18, minimum_bars=None, **kwargs):
    session = calendar.sessions[bar - 1]
    at = session.closes_at + timedelta(hours=1)
    snapshot, publication, _, _ = freeze_example(
        path,
        calendar=calendar,
        rows=rows,
        minimum_bars=minimum_bars or bar,
        as_of=at,
        **kwargs,
    )
    provenance = StochasticProvenance(
        snapshot_sha256=snapshot.sha256,
        adjustment_revision="split-v1",
        adjustment_verification_reference="synthetic://split-audit",
        publications=publication.publications,
    )
    return snapshot, provenance, calendar, session.session, at


def assess(frozen, *, as_of=None, series=None):
    snapshot, provenance, calendar, session, retrieved = frozen
    if series is None:
        market, instrument = example_inputs()[:2]
        route = market.route("prices")
        series = declare_stochastic_series(instrument, market, route.provider, route.feed, calendar)
    return observe_stochastic(
        snapshot,
        series,
        provenance,
        calendar,
        session,
        as_of=as_of or retrieved,
        calculated_at=as_of or retrieved,
    )


def parts(result):
    return result.stochastic_raw_k, result.stochastic_slow_k, result.stochastic_slow_d


def values(result):
    return tuple(part.value for part in parts(result))


def revise_provenance(frozen, **fields):
    snapshot, provenance, *rest = frozen
    return snapshot, provenance.model_copy(update=fields), *rest


def replace_packet(path, frozen, **fields):
    snapshot, provenance, *rest = frozen
    packet = load_snapshot(snapshot).model_copy(update=fields)
    sha = immutable_write(path, encode(packet.model_dump(mode="json")))
    snapshot = SnapshotReference(metadata=packet.metadata, reference=str(path), sha256=sha)
    return snapshot, provenance.model_copy(update={"snapshot_sha256": sha}), *rest


def test_owner_fixture_and_completed_session_boundaries(tmp_path):
    calendar, rows = owner_inputs()
    expected = [
        (None, None, None),
        (80, None, None),
        (50, None, None),
        (20, 50, None),
        (20, 30, None),
        (80, 40, 40),
    ]
    for bar, want in enumerate(expected, start=13):
        result = assess(freeze(tmp_path / str(bar), calendar, rows[:bar], bar=bar))
        assert values(result) == want
        assert tuple(part.specification for part in parts(result)) == daily_stochastic_specs()
        for part, value in zip(parts(result), want, strict=True):
            if value is None:
                assert part.available_at is None
                assert "INSUFFICIENT_HISTORY" in part.reasons
            else:
                assert part.reasons == ()
                assert part.available_at == result.as_of
    raw, slow_k, slow_d = parts(result)
    assert (raw.raw_k_inputs[0].lowest_low, raw.raw_k_inputs[0].highest_high) == (10, 20)
    assert raw.raw_k_inputs[0].close == 18
    assert tuple(item.value for item in slow_k.raw_k_inputs) == (20, 20, 80)
    assert tuple(item.value for item in slow_d.raw_k_inputs) == (80, 50, 20, 20, 80)
    assert tuple(item.value for item in slow_d.slow_k_inputs) == (50, 30, 40)
    for size, part in zip((14, 16, 18), parts(result), strict=True):
        assert part.window_sessions == tuple(s.session for s in calendar.sessions[18 - size : 18])
        assert tuple(ref.session for ref in part.contributors) == part.window_sessions
        assert all(
            ref.source_sha256 == result.snapshot.metadata.sources[0].sha256
            for ref in part.contributors
        )
    assert StochasticObservation.model_validate_json(result.model_dump_json()) == result


@pytest.mark.parametrize(
    "overrides",
    [
        {"range_period": 13},
        {"slow_k_period": 2},
        {"slow_d_period": 2},
        {"warmup_bars": 1},
        {"timeframe": "weekly"},
        {"price_basis": "raw"},
        {"numeric_version": "unversioned"},
    ],
)
def test_daily_spec_rejects_unsupported_configurations(overrides):
    with pytest.raises(ValidationError):
        StochasticSpec(feature_id="stochastic_raw_k", **overrides)


def test_daily_history_independent_of_weekly_across_holiday(tmp_path):
    calendar, rows = owner_inputs()
    # Remove a weekday from the exchange calendar. Only actual sessions count.
    hole = 7
    calendar = FixtureSessionCalendar(
        example_inputs()[0], calendar.sessions[:hole] + calendar.sessions[hole + 1 :]
    )
    rows.pop(hole)
    result = assess(freeze(tmp_path, calendar, rows))
    assert all(part.status == "AVAILABLE" for part in parts(result))
    assert result.stochastic_slow_d.window_sessions == tuple(s.session for s in calendar.sessions)
    resolver = HistoryResolver(calendar)
    series = result.series
    for part, minimum in zip(parts(result), (14, 16, 18), strict=True):
        requirement = part.specification.history_requirement
        assert requirement == HistoryRequirement(timeframe="daily", minimum_bars=minimum)
        daily = resolver.resolve(series.market, series.instrument.venue, requirement, result.as_of)
        weekly = resolver.resolve(
            series.market,
            series.instrument.venue,
            HistoryRequirement(timeframe="weekly", minimum_bars=minimum),
            result.as_of,
        )
        assert tuple(p.session_end for p in daily.periods) == part.window_sessions
        assert len(weekly.periods) < minimum


@pytest.mark.parametrize(("close", "expected"), [("10", 0), ("20", 100)])
def test_extreme_closes_with_positive_range(tmp_path, close, expected):
    calendar, rows = owner_inputs()
    rows[13]["close"] = close
    result = assess(freeze(tmp_path, calendar, rows[:14], bar=14))
    assert values(result) == (expected, None, None)


def test_inclusive_range_and_expiring_extrema(tmp_path):
    calendar, rows = owner_inputs()
    rows[0].update(low="5", high="30")
    rows[13]["close"] = "15"
    early = assess(freeze(tmp_path / "early", calendar, rows[:14], bar=14)).stochastic_raw_k
    assert (early.raw_k_inputs[0].lowest_low, early.raw_k_inputs[0].highest_high, early.value) == (
        5,
        30,
        40,
    )
    rows[14]["high"] = "25"
    later = assess(freeze(tmp_path / "later", calendar, rows[:15], bar=15)).stochastic_raw_k
    assert (later.raw_k_inputs[0].lowest_low, later.raw_k_inputs[0].highest_high, later.value) == (
        10,
        25,
        Decimal("33." + "3" * 48),
    )


def test_zero_range_propagates_without_skipping_and_recovers(tmp_path):
    calendar, rows = owner_inputs()
    for row in rows[:14]:
        row.update(open="15", high="15", low="15", close="15")
    all_parts = {}
    for bar in range(14, 20):
        all_parts[bar] = parts(assess(freeze(tmp_path / str(bar), calendar, rows[:bar], bar=bar)))
    raw = all_parts[14][0]
    assert raw.reasons == ("ZERO_RANGE",)
    assert raw.raw_k_inputs[0].lowest_low == raw.raw_k_inputs[0].highest_high == 15
    assert raw.consumed_window_sha256 and raw.available_at is None
    assert all_parts[15][0].status == "AVAILABLE"
    assert all_parts[16][1].reasons == ("ZERO_RANGE",)
    assert all_parts[17][1].status == "AVAILABLE"
    slow_d = all_parts[18][2]
    assert slow_d.reasons == ("ZERO_RANGE",)
    assert tuple(operand.value is None for operand in slow_d.slow_k_inputs) == (True, False, False)
    assert all_parts[19][2].status == "AVAILABLE"


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("defect", ["MISSING_SESSION", "DUPLICATE_SESSION", "INVALID_OHLC"])
def test_old_defects_block_only_slow_d_at_bar_18(tmp_path, index, defect):
    calendar, rows = owner_inputs()
    rows = rows[:18]
    if defect == "MISSING_SESSION":
        rows.pop(index)
    elif defect == "DUPLICATE_SESSION":
        rows.append(rows[index])
    else:
        rows[index]["low"] = "16"
    result = assess(freeze(tmp_path, calendar, rows))
    assert values(result) == (80, 40, None)
    assert defect in result.stochastic_slow_d.reasons
    assert result.stochastic_slow_d.consumed_window_sha256 is None


@pytest.mark.parametrize(
    ("patch", "reason"),
    [
        ({"close": "0"}, "INVALID_OHLC"),
        ({"high": "NaN"}, "INVALID_OHLC"),
        ({"open": "1", "low": "1"}, "CORPORATE_ACTION_DISCONTINUITY"),
        ({"completed": False}, "INVALID_BAR_PROVENANCE"),
        ({"adjustment": "raw"}, "INVALID_BAR_PROVENANCE"),
        ({"provider_symbol": "wrong"}, "SYMBOL_MISMATCH"),
        ({"timestamp": "2026-10-28T19:00:00Z"}, "INVALID_BAR_PROVENANCE"),
    ],
)
def test_invalid_consumed_rows_are_explicit(tmp_path, patch, reason):
    calendar, rows = owner_inputs()
    rows[17].update(patch)
    result = assess(freeze(tmp_path, calendar, rows[:18]))
    assert values(result) == (None, None, None)
    assert all(reason in part.reasons for part in parts(result))


def test_input_basis_history_provenance_and_order_are_verified(tmp_path):
    calendar, rows = owner_inputs()
    frozen = freeze(tmp_path / "normal", calendar, rows[:18])
    result = assess(frozen)
    wrong_provider = result.series.model_copy(update={"provider": "other"})
    assert all(
        "INCOMPATIBLE_SERIES_IDENTITY" in part.reasons
        for part in parts(assess(frozen, series=wrong_provider))
    )
    foreign = revise_provenance(frozen, snapshot_sha256="0" * 64)
    assert all("INCOMPATIBLE_PROVENANCE" in part.reasons for part in parts(assess(foreign)))
    unsupported = freeze(tmp_path / "unsupported", calendar, rows[:18], adjustment="raw")
    assert all("INCOMPATIBLE_PRICE_BASIS" in part.reasons for part in parts(assess(unsupported)))
    short = assess(freeze(tmp_path / "short", calendar, rows[:18], minimum_bars=17))
    assert values(short) == (80, 40, None)
    assert "SOURCE_SESSION_UNCOVERED" in short.stochastic_slow_d.reasons
    packet = load_snapshot(frozen[0])
    first, *remaining = packet.resolution.periods
    earlier = first.model_copy(update={"closes_at": first.closes_at - timedelta(minutes=1)})
    mismatched = replace_packet(
        tmp_path / "mismatched.json",
        frozen,
        resolution=packet.resolution.model_copy(update={"periods": (earlier, *remaining)}),
    )
    invalid_history = assess(mismatched)
    assert values(invalid_history) == (80, 40, None)
    assert invalid_history.stochastic_slow_d.reasons == ("INCOMPATIBLE_RETAINED_HISTORY",)
    weekly = replace_packet(
        tmp_path / "weekly.json",
        frozen,
        metadata=packet.metadata.model_copy(update={"timeframe": "weekly"}),
    )
    assert all("INCOMPATIBLE_IDENTITY_OR_FEED" in part.reasons for part in parts(assess(weekly)))
    rows[0], rows[1] = rows[1], rows[0]
    unordered = assess(freeze(tmp_path / "unordered", calendar, rows[:18]))
    assert values(unordered) == (80, 40, None)
    assert unordered.stochastic_slow_d.reasons == ("UNORDERED_SESSIONS",)


def test_retained_calendar_floor_is_respected(tmp_path, monkeypatch):
    calendar, rows = owner_inputs()
    floor = calendar.sessions[1].session
    monkeypatch.setattr(
        "stock_analyser.indicator_example.CutoffPolicy",
        lambda **options: CutoffPolicy(earliest_session=floor, **options),
    )
    frozen = freeze(tmp_path, calendar, rows[1:18])
    result = assess(frozen)
    assert values(result) == (80, 40, None)
    assert result.stochastic_slow_d.window_sessions[0] == floor
    assert result.stochastic_slow_d.reasons == ("INSUFFICIENT_HISTORY",)


def test_latest_proof_is_component_specific_and_cutoff_inclusive(tmp_path):
    calendar, rows = owner_inputs()
    frozen = freeze(tmp_path, calendar, rows[:18])
    retrieved = frozen[-1]
    assert all(part.available_at == retrieved for part in parts(assess(frozen)))
    proofs = frozen[1].publications
    deadline = retrieved + timedelta(minutes=1)
    late = proofs[0].model_copy(update={"verified_at": deadline})
    delayed = revise_provenance(frozen, publications=(late, *proofs[1:]))
    before = assess(delayed)
    assert values(before) == (80, 40, None)
    assert before.stochastic_slow_d.reasons == ("INPUT_NOT_YET_AVAILABLE",)
    at = assess(delayed, as_of=deadline)
    assert values(at) == (80, 40, 40)
    assert tuple(part.available_at for part in parts(at)) == (retrieved, retrieved, deadline)
    no_proof = assess(revise_provenance(frozen, publications=proofs[1:]))
    assert no_proof.stochastic_slow_d.reasons == ("PUBLICATION_UNVERIFIED",)
    early = assess(frozen, as_of=calendar.sessions[17].closes_at - timedelta(seconds=1))
    assert all("SESSION_INCOMPLETE" in part.reasons for part in parts(early))
    late_retrieval = assess(frozen, as_of=retrieved - timedelta(seconds=1))
    assert all(part.reasons == ("INPUT_NOT_YET_AVAILABLE",) for part in parts(late_retrieval))


def test_no_volume_dependency_and_canonical_numeric_context(tmp_path):
    calendar, rows = owner_inputs()
    rows[0].pop("volume")
    rows[1]["volume"] = "NaN"
    for row in rows:
        row["high"] = "17"
    for row, close in zip(rows[13:18], (11, 12, 14, 11, 16), strict=True):
        row["close"] = str(close)
    frozen = freeze(tmp_path, calendar, rows[:18])
    normal = assess(frozen)
    with localcontext() as ctx:
        ctx.prec, ctx.rounding, ctx.Emin, ctx.Emax, ctx.capitals = 3, ROUND_UP, -2, 2, 0
        ctx.traps[Inexact] = ctx.traps[Rounded] = True
        assert assess(frozen).identity == normal.identity
    assert normal.stochastic_raw_k.value == Decimal(
        "85.714285714285714285714285714285714285714285714286"
    )
    assert normal.stochastic_slow_k.value == Decimal(
        "52.380952380952380952380952380952380952380952380952"
    )
    # Rounding the closed-form exact value instead would end in 540.
    assert normal.stochastic_slow_d.value == Decimal(
        "39.682539682539682539682539682539682539682539682539"
    )
    assert all(len(part.value.as_tuple().digits) == 50 for part in parts(normal))


def test_append_correction_adjustment_and_proof_identities(tmp_path):
    calendar, rows = owner_inputs()
    frozen = freeze(tmp_path / "original", calendar, rows[:18])
    original = assess(frozen)
    append = assess(freeze(tmp_path / "append", calendar, [*rows[:18], dict(rows[18], high="NaN")]))
    corrected_rows = [dict(row) for row in rows[:18]]
    corrected_rows[7]["high"] = "19"
    correction = assess(freeze(tmp_path / "correction", calendar, corrected_rows))
    adjustment = assess(revise_provenance(frozen, adjustment_revision="split-v2"))
    audit = assess(
        revise_provenance(frozen, adjustment_verification_reference="synthetic://split-audit-2")
    )
    proofs = list(frozen[1].publications)
    proofs[7] = proofs[7].model_copy(update={"verification_reference": "synthetic://proof-v2"})
    publication = assess(revise_provenance(frozen, publications=tuple(proofs)))
    for variant in (append, correction, adjustment, audit, publication):
        assert values(variant) == values(original)
        assert variant.identity != original.identity
    assert append.snapshot.sha256 != original.snapshot.sha256
    for original_part, appended_part in zip(parts(original), parts(append), strict=True):
        assert appended_part.available_at == original_part.available_at
        assert appended_part.consumed_window_sha256 == original_part.consumed_window_sha256
    for same_component in zip(
        *(parts(result) for result in (original, correction, adjustment, audit, publication)),
        strict=True,
    ):
        assert len({part.consumed_window_sha256 for part in same_component}) == 5
    assert replay_stochastic(original, calendar, calculated_at=original.calculated_at) == original


def test_offline_replay_in_fresh_process_and_tamper_detection(tmp_path):
    calendar, rows = owner_inputs()
    original = assess(freeze(tmp_path, calendar, rows[:18]))
    file = tmp_path / "stochastic.json"
    file.write_text(original.model_dump_json(), encoding="utf-8")
    sessions = json.dumps([session.model_dump(mode="json") for session in calendar.sessions])
    program = """
import json
import sys
from datetime import timedelta
from pathlib import Path

from stock_analyser.calendars import CalendarSession
from stock_analyser.fixtures import FixtureSessionCalendar
from stock_analyser.stochastic import StochasticObservation, replay_stochastic

original = StochasticObservation.model_validate_json(Path(sys.argv[1]).read_bytes())
sessions = tuple(CalendarSession.model_validate(row) for row in json.loads(sys.argv[2]))
calendar = FixtureSessionCalendar(original.series.market, sessions)
result = replay_stochastic(
    original, calendar, calculated_at=original.calculated_at + timedelta(days=1)
)
sys.stdout.buffer.write(result.semantic_bytes())
"""
    assert subprocess.check_output([sys.executable, "-c", program, str(file), sessions]) == (
        original.semantic_bytes()
    )
    changed = original.model_dump(mode="json")
    changed["stochastic_slow_d"]["value"] = "40.01"
    forged = StochasticObservation.model_validate(changed)
    with pytest.raises(ValueError, match="differs from authenticated evidence replay"):
        replay_stochastic(forged, calendar, calculated_at=original.calculated_at)

    changed = original.model_dump(mode="json")
    changed["stochastic_slow_d"]["contributors"][0]["source_row"] = 99
    forged = StochasticObservation.model_validate(changed)
    with pytest.raises(ValueError, match="differs from authenticated evidence replay"):
        replay_stochastic(forged, calendar, calculated_at=original.calculated_at)

    raw = Path(original.snapshot.metadata.sources[0].reference)
    raw.chmod(0o600)
    raw.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="hash mismatch"):
        replay_stochastic(original, calendar, calculated_at=original.calculated_at)
