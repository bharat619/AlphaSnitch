import json
import subprocess
import sys
from datetime import date, timedelta
from decimal import MAX_EMAX, ROUND_UP, Decimal, Inexact, Rounded, localcontext
from pathlib import Path

import pytest
from pydantic import ValidationError

from stock_analyser.calendars import CutoffPolicy
from stock_analyser.collection import immutable_write
from stock_analyser.contracts import SymbolMapping
from stock_analyser.ema import (
    EMAObservation,
    EMAProvenance,
    canonical_ema,
    declare_ema_series,
    ema_history_requirement,
    observe_ema,
    replay_ema,
)
from stock_analyser.fixtures import FixtureSessionCalendar
from stock_analyser.indicator_example import example_inputs, freeze_example
from stock_analyser.indicators import EMASpec, daily_ema_specs
from stock_analyser.sma_example import sma_example_inputs


def inputs(closes=(1, 2, 3, 4)):
    calendar, rows = sma_example_inputs(len(closes))
    for i, (close, row) in enumerate(zip(closes, rows, strict=True)):
        opened = closes[max(i - 1, 0)]
        row.update(open=str(opened), high=str(max(opened, close)), low=str(min(opened, close)))
        row["close"] = str(close)
    return calendar, rows


def declared(calendar, *, period=3, anchor=0, market_instrument=None):
    market, instrument = market_instrument or example_inputs()[:2]
    route = market.route("prices")
    return declare_ema_series(
        instrument,
        market,
        route.provider,
        route.feed,
        calendar,
        EMASpec(period=period),
        anchor_session=calendar.sessions[anchor].session,
    )


def freeze(
    directory, calendar, rows, count, *, revision="split-v1", delay=0, minimum_bars=None, **kwargs
):
    session = calendar.sessions[count - 1]
    stamp = session.closes_at + timedelta(hours=1 + delay)
    snapshot, provenance, _, _ = freeze_example(
        directory,
        calendar=calendar,
        rows=rows,
        minimum_bars=count if minimum_bars is None else minimum_bars,
        as_of=stamp,
        **kwargs,
    )
    provenance = EMAProvenance(
        **provenance.model_dump(),
        adjustment_revision=revision,
        adjustment_verification_reference="synthetic://split-audit",
    )
    return snapshot, provenance, calendar, session.session, stamp


def calculate(frozen, *, series=None, as_of=None, calculated_at=None):
    snapshot, provenance, calendar, session, stamp = frozen
    return observe_ema(
        snapshot,
        series or declared(calendar),
        provenance,
        calendar,
        session,
        as_of=as_of or stamp,
        calculated_at=calculated_at or stamp,
    )


@pytest.mark.parametrize("count,value", [(1, None), (2, None), (3, Decimal(2)), (4, Decimal(3))])
def test_sma_seed_and_immediate_publication(tmp_path, count, value):
    calendar, rows = inputs()
    result = calculate(freeze(tmp_path, calendar, rows[:count], count))
    assert result.value == value
    assert EMAObservation.model_validate_json(result.model_dump_json()) == result
    assert result.constituent_evidence.window_sessions == tuple(
        session.session for session in calendar.sessions[:count]
    )
    if value is None:
        assert result.status == "UNAVAILABLE" and result.reasons == ("INSUFFICIENT_SEED_HISTORY",)
        assert result.seed_session is None and result.available_at is None
    else:
        assert result.status == "AVAILABLE" and result.reasons == ()
        assert result.seed_session == calendar.sessions[2].session
        assert result.available_at == result.as_of


@pytest.mark.parametrize("period", [True, 0, -1, 3.0, "3", None])
def test_period_requires_explicit_positive_integer(period):
    with pytest.raises(ValidationError):
        EMASpec(period=period)
    with pytest.raises(ValueError):
        canonical_ema((), period)


@pytest.mark.parametrize(
    "overrides",
    [
        {"timeframe": "weekly"},
        {"price_basis": "raw"},
        {"price_basis": "total_return"},
        {"warmup_bars": 1},
        {"numeric_version": "unversioned"},
    ],
)
def test_daily_spec_fixes_the_contract(overrides):
    with pytest.raises(ValidationError):
        EMASpec(period=3, **overrides)


@pytest.mark.parametrize("value", [Decimal("NaN"), Decimal("Infinity"), 1, "1"])
def test_canonical_arithmetic_rejects_unsupported_inputs(value):
    with pytest.raises(ValueError):
        canonical_ema((value,), 1)


def test_canonical_arithmetic_accepts_signed_finite_inputs():
    assert canonical_ema(tuple(map(Decimal, (-4, 0, 1, 4))), 3) == Decimal("1.5")
    assert canonical_ema((Decimal(-4), Decimal(-2)), 1) == Decimal(-2)
    assert canonical_ema((Decimal(0),) * 9, 9) == 0
    assert canonical_ema((Decimal(-1),), 9) is None


@pytest.mark.parametrize("text", ["1e1000000", "-1e1000000", "1e-1000050", "-1e-1000050"])
def test_period_one_keeps_extreme_finite_values(text):
    value = Decimal(text)
    with localcontext() as ctx:
        ctx.prec, ctx.rounding, ctx.Emin, ctx.Emax = 3, ROUND_UP, -2, 2
        ctx.traps[Inexact] = ctx.traps[Rounded] = True
        assert canonical_ema((value,), 1) == value
        assert canonical_ema((value, Decimal(3)), 1) == 3


def test_period_one_rounds_a_coefficient_wider_than_the_recurrence_limit():
    assert canonical_ema((Decimal("1." + "0" * 10_000 + "1"),), 1) == 1


def test_period_one_requires_length_without_testing_sequence_truthiness():
    class AmbiguousTruthSequence(tuple):
        def __bool__(self):
            raise ValueError("Sequence truthiness is ambiguous")

    assert canonical_ema(AmbiguousTruthSequence((Decimal(1), Decimal(2))), 1) == Decimal(2)
    assert canonical_ema(AmbiguousTruthSequence(), 1) is None


def test_final_ema_can_be_representable_when_rescaled_seed_is_out_of_range():
    near_max = Decimal((0, (9,) * 51, MAX_EMAX - 50))
    smaller = Decimal((0, (1,), MAX_EMAX))
    assert canonical_ema((near_max, near_max, smaller), 2) == Decimal((0, (4,), MAX_EMAX))


@pytest.mark.parametrize("scale,sign", [(1000000, ""), (-1000050, "-")])
def test_extreme_same_scale_retains_single_rounding_each_update(scale, sign):
    values = tuple(Decimal(f"{sign}{value}e{scale}") for value in (1, 1, 2, 2))
    expected = Decimal(f"{sign}1.{'6' * 49}e{scale}")
    with localcontext() as ctx:
        ctx.prec, ctx.rounding, ctx.Emin, ctx.Emax = 3, ROUND_UP, -2, 2
        ctx.traps[Inexact] = ctx.traps[Rounded] = True
        assert canonical_ema(values, 3) == expected


def test_impractically_wide_mixed_scales_fail_explicitly():
    inputs = (Decimal("1e1000000"), Decimal("1e-1000050"))
    with pytest.raises(ValueError, match="exponent span"):
        canonical_ema(inputs, 2)


def test_daily_presets_and_explicit_internal_periods_share_one_anchor(tmp_path):
    calendar, rows = inputs(tuple(range(1, 206)))
    frozen = freeze(tmp_path, calendar, rows, len(rows))
    specs = daily_ema_specs()
    assert tuple(spec.period for spec in specs) == (20, 50, 100, 200)
    identities = set()
    for period in (1, 12, 20, 26, 50, 100, 200):
        series = declared(calendar, period=period)
        req = series.specification.history_requirement
        assert (req.required_bars, req.warmup_bars, req.timeframe, req.adjustment) == (
            period,
            0,
            "daily",
            "split",
        )
        assert ema_history_requirement(series, calendar, frozen[3]).required_bars == len(rows)
        assert ema_history_requirement(series, calendar, calendar.sessions[0].session) == req
        result = calculate(frozen, series=series)
        assert result.status == "AVAILABLE"
        assert result.series.anchor_session == calendar.sessions[0].session
        assert result.seed_session == calendar.sessions[period - 1].session
        assert result.value == Decimal(205) - Decimal(period - 1) / 2
        identities.add(result.series_sha256)
    assert len(identities) == 7


def test_flat_series_and_deliberately_changed_anchor(tmp_path):
    calendar, rows = inputs((42,) * 6)
    frozen = freeze(tmp_path, calendar, rows, 6)
    original = calculate(frozen)
    reanchored = calculate(frozen, series=declared(calendar, anchor=1))
    assert original.value == reanchored.value == 42
    assert original.series.identity != reanchored.series.identity
    assert original.seed_session != reanchored.seed_session


def test_future_rows_and_older_prefix_do_not_move_the_seed(tmp_path):
    calendar, rows = inputs((50, 100, 1, 2, 3, 4, 95, 100))
    # The collection heuristic compares the anchor open to the excluded close.
    rows[2].update(open="1", high="1", low="1")
    series = declared(calendar, anchor=2)
    original = calculate(freeze(tmp_path / "original", calendar, rows[2:6], 6), series=series)
    extended = calculate(freeze(tmp_path / "extended", calendar, rows, 6), series=series)
    assert original.value == extended.value == 3
    assert original.seed_session == extended.seed_session
    assert original.consumed_prefix_sha256 == extended.consumed_prefix_sha256
    assert original.snapshot.sha256 != extended.snapshot.sha256


@pytest.mark.parametrize("include_volume", [True, False])
def test_discontinuity_uses_adjacent_consumed_closes(tmp_path, include_volume):
    calendar, rows = inputs((10, 10, 10, 10))
    rows[2].update(open="20", high="20")
    if not include_volume:
        rows[2].pop("volume")
    result = calculate(freeze(tmp_path, calendar, rows, 4))
    assert result.status == "UNAVAILABLE"
    assert result.reasons == ("CORPORATE_ACTION_DISCONTINUITY",)


def test_older_close_cannot_influence_window_with_missing_anchor_volume(tmp_path):
    calendar, rows = inputs((100, 10, 10, 10, 10))
    rows[1].update(open="10", high="10", low="10")
    rows[1].pop("volume")
    series = declared(calendar, anchor=1)
    original = calculate(freeze(tmp_path / "original", calendar, rows[1:], 5), series=series)
    extended = calculate(freeze(tmp_path / "extended", calendar, rows, 5), series=series)
    assert original.value == extended.value == 10
    assert original.consumed_prefix_sha256 == extended.consumed_prefix_sha256


def test_consumed_rows_must_be_covered_by_their_authenticated_source(tmp_path):
    calendar, rows = inputs((10, 10, 10, 10))
    frozen = freeze(tmp_path, calendar, rows, 4, minimum_bars=1)
    result = calculate(frozen)
    assert result.status == "UNAVAILABLE"
    assert result.reasons == ("SOURCE_SESSION_UNCOVERED",)


def test_consumed_source_symbol_must_be_effective_for_each_session(tmp_path):
    calendar, rows = inputs((10, 10, 10, 10))
    market, instrument, _, _ = example_inputs()
    provider = market.route("prices").provider
    symbol_start = calendar.sessions[-1].session
    instrument = instrument.model_copy(
        update={
            "provider_symbols": (
                SymbolMapping(
                    provider=provider,
                    symbol="OLD",
                    effective_from=calendar.sessions[0].session,
                    effective_to=symbol_start,
                ),
                SymbolMapping(provider=provider, symbol="NEW", effective_from=symbol_start),
            )
        }
    )
    market_instrument = (market, instrument)
    frozen = freeze(
        tmp_path, calendar, rows, 4, minimum_bars=1, market_instrument=market_instrument
    )
    series = declared(calendar, market_instrument=market_instrument)
    result = calculate(frozen, series=series)
    assert result.status == "UNAVAILABLE"
    assert set(result.reasons) == {"SOURCE_SESSION_UNCOVERED", "SYMBOL_MISMATCH"}
    one_day_series = declared(calendar, period=1, anchor=3, market_instrument=market_instrument)
    assert calculate(frozen, series=one_day_series).value == 10


def test_consumed_row_symbol_must_match_its_source_if_present(tmp_path):
    calendar, rows = inputs()
    rows[1]["provider_symbol"] = "OTHER"
    result = calculate(freeze(tmp_path, calendar, rows, 4))
    assert result.status == "UNAVAILABLE" and result.reasons == ("SYMBOL_MISMATCH",)


def test_cutoff_includes_exchange_close_retrieval_and_publication(tmp_path):
    calendar, rows = inputs()
    frozen = freeze(tmp_path, calendar, rows, 4)
    session_close = calendar.sessions[3].closes_at
    early = calculate(frozen, as_of=session_close - timedelta(seconds=1))
    assert early.value is None and "SESSION_INCOMPLETE" in early.reasons
    unretrieved = calculate(frozen, as_of=session_close + timedelta(minutes=20))
    assert unretrieved.value is None and "INPUT_NOT_YET_AVAILABLE" in unretrieved.reasons

    snapshot, provenance, calendar, session, stamp = frozen
    verified_later = provenance.publications[0].model_copy(
        update={"verified_at": stamp + timedelta(minutes=1)}
    )
    publication_later = provenance.model_copy(
        update={"publications": (verified_later, *provenance.publications[1:])}
    )
    assert calculate((snapshot, publication_later, calendar, session, stamp)).value is None
    available = calculate(
        (snapshot, publication_later, calendar, session, stamp),
        as_of=verified_later.verified_at,
        calculated_at=verified_later.verified_at,
    )
    assert available.value == 3 and available.available_at == verified_later.verified_at


@pytest.mark.parametrize(
    "mutation,reason",
    [
        ("missing-anchor", "MISSING_SESSION"),
        ("missing-interior", "MISSING_SESSION"),
        ("duplicate", "DUPLICATE_SESSION"),
        ("invalid-close", "INVALID_OHLC"),
        ("missing-close", "INVALID_OHLC"),
        ("incomplete", "INVALID_BAR_PROVENANCE"),
        ("timestamp", "INVALID_BAR_PROVENANCE"),
        ("raw", "INCOMPATIBLE_PRICE_BASIS"),
        ("unverified", "PUBLICATION_UNVERIFIED"),
        ("numeric-limit", "NUMERIC_RESOURCE_LIMIT"),
        ("in-window-discontinuity", "CORPORATE_ACTION_DISCONTINUITY"),
        ("packet-discontinuity", "CORPORATE_ACTION_DISCONTINUITY"),
    ],
)
def test_missing_or_incompatible_expected_evidence(tmp_path, mutation, reason):
    calendar, rows = inputs()
    kwargs = {}
    if mutation == "missing-anchor":
        rows.pop(0)
    elif mutation == "missing-interior":
        rows.pop(1)
    elif mutation == "duplicate":
        rows.insert(1, dict(rows[0]))
    elif mutation == "invalid-close":
        rows[1]["close"] = "NaN"
    elif mutation == "missing-close":
        rows[1].pop("close")
    elif mutation == "incomplete":
        rows[1]["completed"] = False
    elif mutation == "timestamp":
        rows[1]["timestamp"] = rows[0]["timestamp"]
    elif mutation == "raw":
        kwargs["adjustment"] = "raw"
    elif mutation == "unverified":
        kwargs["publication_sessions"] = calendar.sessions[1:]
    elif mutation == "numeric-limit":
        rows[1]["high"] = "1e201"
    elif mutation == "in-window-discontinuity":
        rows[2].update(open="20", high="20", low="3")
    else:
        kwargs["flags"] = ("CORPORATE_ACTION_DISCONTINUITY",)
    result = calculate(freeze(tmp_path, calendar, rows, 4, **kwargs))
    assert result.status == "UNAVAILABLE" and reason in result.reasons
    assert result.value is None and result.consumed_prefix_sha256 is None


def test_stale_calendar_and_observation_before_anchor_are_unavailable(tmp_path):
    calendar, rows = inputs()
    frozen = freeze(tmp_path, calendar, rows, 4)
    series = declared(calendar)
    wrong_calendar = series.model_copy(update={"calendar_data_version": "stale-version"})
    assert calculate(frozen, series=wrong_calendar).reasons == ("INVALID_ANCHOR_OR_CALENDAR",)
    early = calculate(freeze(tmp_path, calendar, rows[:3], 3), series=declared(calendar, anchor=3))
    assert early.reasons == ("INVALID_ANCHOR_OR_CALENDAR",)
    duplicate_calendar = FixtureSessionCalendar(
        series.market, (*calendar.sessions[:2], *calendar.sessions[1:])
    )
    snapshot, provenance, _, session, stamp = frozen
    assert calculate(
        (snapshot, provenance, duplicate_calendar, session, stamp),
        series=series,
    ).reasons == ("INVALID_ANCHOR_OR_CALENDAR",)


def test_nonterminating_steps_use_the_rounded_previous_state(tmp_path):
    calendar, rows = inputs((1, 1, 2, 2))
    frozen = freeze(tmp_path, calendar, rows, 4)
    result = calculate(frozen)
    # Rounding the infinite-precision 5/3 once would end with a 7.
    expected = Decimal("1." + "6" * 49)
    assert result.value == expected
    with localcontext() as ctx:
        ctx.prec, ctx.rounding, ctx.Emin, ctx.Emax = 3, ROUND_UP, -2, 2
        ctx.traps[Inexact] = ctx.traps[Rounded] = True
        assert calculate(frozen).semantic_bytes() == result.semantic_bytes()
        assert EMAObservation.model_validate_json(result.model_dump_json()) == result


@pytest.mark.parametrize(
    "corrected_closes,corrected_seed,corrected_final",
    [((4, 2, 3, 4), Decimal(3), Decimal("3.5")), ((1, 2, 3, 6), Decimal(2), Decimal(4))],
)
def test_corrections_recompute_from_anchor_and_keep_original_for_offline_replay(
    tmp_path, corrected_closes, corrected_seed, corrected_final
):
    calendar, rows = inputs()
    series = declared(calendar)
    original = calculate(freeze(tmp_path / "original", calendar, rows, 4), series=series)
    retained = tmp_path / "observation.json"
    immutable_write(retained, original.model_dump_json().encode())
    original_bytes = retained.read_bytes()
    _, corrected_rows = inputs(corrected_closes)
    for count, expected in ((3, corrected_seed), (4, corrected_final)):
        frozen = freeze(
            tmp_path / "corrected",
            calendar,
            corrected_rows[:count],
            count,
            revision="split-v2",
            delay=2,
        )
        corrected = calculate(frozen, series=series)
        assert corrected.value == expected
        assert corrected.series == original.series
        assert corrected.identity != original.identity
        assert corrected.consumed_prefix_sha256 != original.consumed_prefix_sha256
    later = replay_ema(original, calendar, calculated_at=original.calculated_at + timedelta(days=1))
    assert later.identity == original.identity and later.value == 3

    assert replay_in_subprocess(retained, calendar) == original.semantic_bytes()
    assert retained.read_bytes() == original_bytes


def replay_in_subprocess(retained, calendar):
    replay_script = """
import json
import sys
from datetime import timedelta
from pathlib import Path

from stock_analyser.calendars import CalendarSession
from stock_analyser.ema import EMAObservation, replay_ema
from stock_analyser.fixtures import FixtureSessionCalendar

original = EMAObservation.model_validate_json(Path(sys.argv[1]).read_bytes())
calendar = FixtureSessionCalendar(
    original.series.market,
    tuple(CalendarSession.model_validate(session) for session in json.loads(sys.argv[2])),
)
replay = replay_ema(original, calendar, calculated_at=original.calculated_at + timedelta(days=2))
sys.stdout.buffer.write(replay.semantic_bytes())
"""
    sessions = json.dumps([session.model_dump(mode="json") for session in calendar.sessions])
    return subprocess.check_output([sys.executable, "-c", replay_script, str(retained), sessions])


def test_fixed_anchor_before_default_history_floor(tmp_path, monkeypatch):
    fixture, rows = inputs()
    days = (date(1989, 12, 28), date(1989, 12, 29), date(1990, 1, 2), date(1990, 1, 3))
    market, instrument, _, _ = example_inputs()
    instrument = instrument.model_copy(
        update={
            "provider_symbols": (
                instrument.provider_symbols[0].model_copy(update={"effective_from": days[0]}),
            )
        }
    )
    sessions = []
    for day, session, row in zip(days, fixture.sessions, rows, strict=True):
        shift = day - session.session
        historical = session.model_copy(
            update={
                "session": day,
                "closes_at": session.closes_at + shift,
                "opens_at": session.opens_at + shift,
            }
        )
        sessions.append(historical)
        row.update(session=day.isoformat(), timestamp=historical.closes_at.isoformat())
    calendar = FixtureSessionCalendar(market, tuple(sessions))
    series = declared(calendar, market_instrument=(market, instrument))
    assert ema_history_requirement(series, calendar, days[-1]).required_bars == 4
    monkeypatch.setattr(
        "stock_analyser.indicator_example.CutoffPolicy",
        lambda **options: CutoffPolicy(earliest_session=days[0], **options),
    )
    for count, value in ((2, None), (3, Decimal(2)), (4, Decimal(3))):
        frozen = freeze(
            tmp_path / str(count),
            calendar,
            rows[:count],
            count,
            minimum_bars=count,
            market_instrument=(market, instrument),
        )
        result = calculate(frozen, series=series)
        assert result.constituent_evidence.window_sessions == days[:count]
        assert result.value == value
        assert result.reasons == (("INSUFFICIENT_SEED_HISTORY",) if value is None else ())
    retained = tmp_path / "pre-1990.json"
    immutable_write(retained, result.model_dump_json().encode())
    assert replay_in_subprocess(retained, calendar) == result.semantic_bytes()


def test_replay_rejects_forged_value_and_snapshot_tampering(tmp_path):
    frozen = freeze(tmp_path, *inputs(), 4)
    original = calculate(frozen)
    changed = original.model_copy(update={"value": Decimal(99)})
    with pytest.raises(ValueError, match="differs from authenticated evidence replay"):
        replay_ema(changed, frozen[2], calculated_at=original.calculated_at)
    path = Path(original.snapshot.reference)
    path.chmod(0o600)
    path.write_text("{}")
    with pytest.raises(ValueError, match="hash mismatch"):
        replay_ema(original, frozen[2], calculated_at=original.calculated_at)


def test_available_lineage_binds_provider_feed_and_adjustment_revision(tmp_path):
    frozen = freeze(tmp_path, *inputs(), 4)
    original = calculate(frozen)
    wrong_provider = original.series.model_copy(update={"provider": "other"})
    assert calculate(frozen, series=wrong_provider).reasons == ("INCOMPATIBLE_SERIES_IDENTITY",)
    wrong_feed = original.series.feed.model_copy(update={"feed_id": "other"})
    changed_feed = original.series.model_copy(update={"feed": wrong_feed})
    assert calculate(frozen, series=changed_feed).reasons == ("INCOMPATIBLE_SERIES_IDENTITY",)
    snapshot, provenance, calendar, session, stamp = frozen
    wrong_snapshot = provenance.model_copy(update={"snapshot_sha256": "0" * 64})
    assert calculate((snapshot, wrong_snapshot, calendar, session, stamp)).reasons == (
        "INCOMPATIBLE_PROVENANCE",
    )
    revised = provenance.model_copy(update={"adjustment_revision": "split-v2"})
    result = calculate((snapshot, revised, calendar, session, stamp))
    assert result.value == original.value
    assert result.identity != original.identity
    assert result.consumed_prefix_sha256 != original.consumed_prefix_sha256
