import json
import subprocess
import sys
from datetime import timedelta
from decimal import ROUND_UP, Decimal, Inexact, Rounded, localcontext
from pathlib import Path

import pytest
from pydantic import ValidationError

from stock_analyser.bollinger import (
    BollingerObservation,
    BollingerProvenance,
    declare_bollinger_series,
    observe_bollinger,
    replay_bollinger,
)
from stock_analyser.cache import digest, load_snapshot
from stock_analyser.calendars import HistoryResolver
from stock_analyser.collection import encode, immutable_write
from stock_analyser.contracts import HistoryRequirement
from stock_analyser.indicator_example import example_inputs, freeze_example
from stock_analyser.indicators import BollingerSpec, daily_bollinger_specs
from stock_analyser.persistence.records import SnapshotReference


def owner_inputs():
    _, _, calendar, rows = example_inputs()
    closes = [1] * 10 + [3] * 10 + [3]
    bars = [
        dict(row, open=str(closes[max(0, index - 1)]), high="3", low="1", close=str(close))
        for index, (row, close) in enumerate(zip(rows, closes, strict=True))
    ]
    return calendar, bars


def freeze(path, calendar, rows, *, bar=20, minimum_bars=None, **kwargs):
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
    provenance = BollingerProvenance(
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
        series = declare_bollinger_series(instrument, market, route.provider, route.feed, calendar)
    return observe_bollinger(
        snapshot,
        series,
        provenance,
        calendar,
        session,
        as_of=as_of or retrieved,
        calculated_at=as_of or retrieved,
    )


def parts(result):
    return (
        result.bollinger_lower,
        result.bollinger_middle,
        result.bollinger_upper,
        result.bollinger_width,
        result.bollinger_position,
    )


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


def close_rows(closes):
    _, _, calendar, rows = example_inputs()
    prices = [Decimal(str(close)) for close in closes]
    return calendar, [
        dict(
            row,
            open=str(prices[max(0, i - 1)]),
            high=str(max(prices)),
            low=str(min(prices)),
            close=str(close),
        )
        for i, (row, close) in enumerate(zip(rows[: len(prices)], prices, strict=True))
    ]


def test_worked_example_and_history(tmp_path):
    calendar, rows = owner_inputs()
    short = assess(freeze(tmp_path / "short", calendar, rows[:19], bar=19))
    assert values(short) == (None,) * 5
    assert all("INSUFFICIENT_HISTORY" in part.reasons for part in parts(short))
    result = assess(freeze(tmp_path / "complete", calendar, rows[:20]))
    assert values(result) == (0, 2, 4, 2, Decimal("0.75"))
    assert tuple(part.specification for part in parts(result)) == daily_bollinger_specs()
    assert tuple(part.specification.units for part in parts(result)) == (
        "quote_currency",
        "quote_currency",
        "quote_currency",
        "ratio",
        "ratio",
    )
    for part in parts(result):
        assert part.window_sessions == tuple(s.session for s in calendar.sessions[:20])
        assert tuple(ref.session for ref in part.contributors) == part.window_sessions
        assert part.available_at == result.as_of
        assert part.specification.history_requirement == HistoryRequirement(
            timeframe="daily", minimum_bars=20
        )
    resolver = HistoryResolver(calendar)
    weekly = resolver.resolve(
        result.series.market,
        result.series.instrument.venue,
        HistoryRequirement(timeframe="weekly", minimum_bars=20),
        result.as_of,
    )
    assert len(weekly.periods) < 20
    assert BollingerObservation.model_validate_json(result.model_dump_json()) == result


@pytest.mark.parametrize(
    "overrides",
    [
        {"period": 19},
        {"multiplier": 3},
        {"ddof": 1},
        {"warmup_bars": 1},
        {"timeframe": "weekly"},
        {"price_basis": "raw"},
        {"numeric_version": "unversioned"},
    ],
)
def test_fixed_parameters(overrides):
    with pytest.raises(ValidationError):
        BollingerSpec(feature_id="bollinger_lower", **overrides)


def test_positive_flat_window(tmp_path):
    calendar, rows = close_rows([10] * 20)
    result = assess(freeze(tmp_path, calendar, rows))
    assert values(result) == (10, 10, 10, 0, None)
    part = result.bollinger_position
    assert part.reasons == ("ZERO_RANGE",)
    assert part.available_at is None and part.consumed_window_sha256


@pytest.mark.parametrize(("inside", "edge", "boundary"), [(10, 12, 1), (12, 10, 0)])
@pytest.mark.parametrize("offset", ["-0.000001", "0", "0.000001"])
def test_near_and_outside_bands(tmp_path, inside, edge, boundary, offset):
    last = Decimal(edge) + Decimal(offset)
    calendar, rows = close_rows([inside] * 16 + [edge] * 3 + [last])
    result = assess(freeze(tmp_path, calendar, rows))
    position = result.bollinger_position.value
    if offset == "0":
        assert position == boundary
        assert (result.bollinger_upper if boundary else result.bollinger_lower).value == edge
    elif offset.startswith("-"):
        assert position < boundary
    else:
        assert position > boundary


def test_irrational_sqrt_and_ambient_context(tmp_path):
    calendar, rows = close_rows([10] * 19 + [12])
    frozen = freeze(tmp_path, calendar, rows)
    result = assess(frozen)
    assert result.bollinger_middle.value == Decimal("10.1")
    assert result.bollinger_upper.value == Decimal(
        "10.971779788708134710447396396771923131827400785046"
    )
    assert result.bollinger_position.value > 1
    with localcontext() as ctx:
        ctx.prec, ctx.rounding, ctx.Emin, ctx.Emax, ctx.capitals = 3, ROUND_UP, -2, 2, 0
        ctx.traps[Inexact] = ctx.traps[Rounded] = True
        assert assess(frozen).identity == result.identity


@pytest.mark.parametrize("restrict_context", [False, True])
def test_series_identity_with_scientific_notation_instrument_increment(tmp_path, restrict_context):
    calendar, rows = owner_inputs()
    market, instrument = example_inputs()[:2]
    instrument = instrument.model_copy(update={"quantity_increment": Decimal("1E-7")})
    frozen = freeze(tmp_path, calendar, rows[:20], market_instrument=(market, instrument))
    route = market.route("prices")
    series = declare_bollinger_series(instrument, market, route.provider, route.feed, calendar)
    original = assess(frozen, series=series)
    serialized = original.model_dump_json()
    assert original.series_sha256 == series.identity == digest(series.model_dump(mode="json"))
    assert values(original) == (0, 2, 4, 2, Decimal("0.75"))

    with localcontext() as ctx:
        ctx.capitals = 0
        if restrict_context:
            ctx.prec, ctx.rounding, ctx.Emin, ctx.Emax = 3, ROUND_UP, -2, 2
            ctx.traps[Inexact] = ctx.traps[Rounded] = True
        declared = declare_bollinger_series(
            instrument, market, route.provider, route.feed, calendar
        )
        assert declared.identity == original.series_sha256
        restored = BollingerObservation.model_validate_json(serialized)
        observed = assess(frozen, series=declared)
        replayed = replay_bollinger(
            restored, calendar, calculated_at=original.calculated_at + timedelta(days=1)
        )
        for variant in (restored, observed, replayed):
            assert variant.series.identity == original.series_sha256
            assert variant.identity == original.identity
            assert variant.semantic_bytes() == original.semantic_bytes()
        assert BollingerObservation.model_validate_json(observed.model_dump_json()) == observed


def test_spread_below_published_band_resolution(tmp_path):
    calendar, rows = close_rows([1] * 10 + ["1." + "0" * 59 + "2"] * 10)
    result = assess(freeze(tmp_path, calendar, rows))
    assert values(result)[:3] == (1, 1, 1)
    assert result.bollinger_width.value > 0
    assert result.bollinger_position.value == Decimal("0.75")


@pytest.mark.parametrize("defect", ["MISSING_SESSION", "DUPLICATE_SESSION", "INVALID_OHLC"])
def test_expected_session_defects(tmp_path, defect):
    calendar, rows = owner_inputs()
    rows = rows[:20]
    if defect == "MISSING_SESSION":
        rows.pop(5)
    elif defect == "DUPLICATE_SESSION":
        rows.insert(5, rows[5].copy())
    else:
        rows[5]["close"] = "0"
    result = assess(freeze(tmp_path, calendar, rows))
    assert values(result) == (None,) * 5
    assert all(defect in part.reasons for part in parts(result))


def test_input_compatibility_and_cutoff(tmp_path):
    calendar, rows = owner_inputs()
    frozen = freeze(tmp_path / "normal", calendar, rows[:20])
    unsupported = freeze(tmp_path / "raw", calendar, rows[:20], adjustment="raw")
    assert all("INCOMPATIBLE_PRICE_BASIS" in part.reasons for part in parts(assess(unsupported)))
    packet = load_snapshot(frozen[0])
    weekly = replace_packet(
        tmp_path / "weekly.json",
        frozen,
        metadata=packet.metadata.model_copy(update={"timeframe": "weekly"}),
    )
    assert all("INCOMPATIBLE_IDENTITY_OR_FEED" in part.reasons for part in parts(assess(weekly)))
    proofs = frozen[1].publications
    deadline = frozen[-1] + timedelta(minutes=1)
    late = proofs[0].model_copy(update={"verified_at": deadline})
    delayed = revise_provenance(frozen, publications=(late, *proofs[1:]))
    assert all(part.reasons == ("INPUT_NOT_YET_AVAILABLE",) for part in parts(assess(delayed)))
    assert all(part.available_at == deadline for part in parts(assess(delayed, as_of=deadline)))
    unproven = assess(revise_provenance(frozen, publications=proofs[1:]))
    assert all(part.reasons == ("PUBLICATION_UNVERIFIED",) for part in parts(unproven))
    incomplete = assess(frozen, as_of=calendar.sessions[19].closes_at - timedelta(seconds=1))
    assert all("SESSION_INCOMPLETE" in part.reasons for part in parts(incomplete))


def test_append_correction_adjustment_and_proof_identity(tmp_path):
    calendar, rows = owner_inputs()
    frozen = freeze(tmp_path / "original", calendar, rows[:20])
    original = assess(frozen)
    append = assess(freeze(tmp_path / "append", calendar, rows))
    corrected_rows = [dict(row) for row in rows[:20]]
    corrected_rows[7]["close"] = "2"
    corrected_rows[8]["open"] = "2"
    correction = assess(freeze(tmp_path / "correction", calendar, corrected_rows))
    adjustment = assess(revise_provenance(frozen, adjustment_revision="split-v2"))
    audit = assess(revise_provenance(frozen, adjustment_verification_reference="synthetic://v2"))
    proofs = list(frozen[1].publications)
    proofs[7] = proofs[7].model_copy(update={"verification_reference": "synthetic://proof-v2"})
    publication = assess(revise_provenance(frozen, publications=tuple(proofs)))
    assert values(append) == values(original) == values(adjustment) == values(audit)
    assert values(publication) == values(original)
    assert values(correction) != values(original)
    assert (
        len({r.identity for r in (original, append, correction, adjustment, audit, publication)})
        == 6
    )
    for orig, appended, corrected, adjusted, audited, published in zip(
        parts(original),
        parts(append),
        parts(correction),
        parts(adjustment),
        parts(audit),
        parts(publication),
        strict=True,
    ):
        assert orig.available_at == appended.available_at
        assert orig.consumed_window_sha256 == appended.consumed_window_sha256
        assert (
            len(
                {
                    orig.consumed_window_sha256,
                    corrected.consumed_window_sha256,
                    adjusted.consumed_window_sha256,
                    audited.consumed_window_sha256,
                    published.consumed_window_sha256,
                }
            )
            == 5
        )

    replay = replay_bollinger(
        original, calendar, calculated_at=original.calculated_at + timedelta(days=1)
    )
    assert replay.semantic_bytes() == original.semantic_bytes()
    file = tmp_path / "bollinger.json"
    file.write_text(original.model_dump_json(), encoding="utf-8")
    sessions = json.dumps([session.model_dump(mode="json") for session in calendar.sessions])
    program = """
import json
import sys
from datetime import timedelta
from pathlib import Path

from stock_analyser.bollinger import BollingerObservation, replay_bollinger
from stock_analyser.calendars import CalendarSession
from stock_analyser.fixtures import FixtureSessionCalendar

original = BollingerObservation.model_validate_json(Path(sys.argv[1]).read_bytes())
sessions = tuple(CalendarSession.model_validate(row) for row in json.loads(sys.argv[2]))
calendar = FixtureSessionCalendar(original.series.market, sessions)
replay = replay_bollinger(
    original, calendar, calculated_at=original.calculated_at + timedelta(days=1)
)
sys.stdout.buffer.write(replay.semantic_bytes())
"""
    assert subprocess.check_output([sys.executable, "-c", program, str(file), sessions]) == (
        original.semantic_bytes()
    )
    changed = original.model_dump(mode="json")
    changed["bollinger_position"]["value"] = "0.76"
    forged = BollingerObservation.model_validate(changed)
    with pytest.raises(ValueError, match="differs from authenticated evidence replay"):
        replay_bollinger(forged, calendar, calculated_at=original.calculated_at)
    raw = Path(original.snapshot.metadata.sources[0].reference)
    raw.chmod(0o600)
    raw.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="hash mismatch"):
        replay_bollinger(original, calendar, calculated_at=original.calculated_at)
