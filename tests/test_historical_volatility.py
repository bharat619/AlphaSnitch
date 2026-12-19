import json
import subprocess
import sys
from datetime import timedelta
from decimal import ROUND_UP, Decimal, Inexact, Rounded, localcontext
from pathlib import Path

import pytest
from pydantic import ValidationError

from stock_analyser.calendars import HistoryResolver
from stock_analyser.contracts import HistoryRequirement
from stock_analyser.fixtures import FixtureSessionCalendar
from stock_analyser.historical_volatility import (
    VolatilityObservation,
    VolatilityProvenance,
    declare_historical_volatility_series,
    observe_historical_volatility,
    replay_historical_volatility,
)
from stock_analyser.indicator_example import example_inputs, freeze_example
from stock_analyser.indicators import (
    US_VOLATILITY_PROFILE,
    HistoricalVolatilitySpec,
    _decimal_context,
    daily_historical_volatility_spec,
)


def freeze(path, closes, *, bar=21, defect=None, adjustment="split", market_version="us-2"):
    market, instrument, calendar, rows = example_inputs()
    market = market.model_copy(
        update={
            "configuration_version": market_version,
            "strategy_profile": "us-swing-1",
        }
    )
    last = calendar.sessions[-1]
    future = last.model_copy(
        update={
            "session": last.session + timedelta(days=3),
            "opens_at": last.opens_at + timedelta(days=3),
            "closes_at": last.closes_at + timedelta(days=3),
        }
    )
    calendar = FixtureSessionCalendar(market, (*calendar.sessions, future))
    rows = [
        dict(
            rows[0],
            session=session.session.isoformat(),
            timestamp=session.closes_at.isoformat(),
            open=str(closes[max(0, i - 1)]),
            high=str(max(closes[max(0, i - 1)], close)),
            low=str(min(closes[max(0, i - 1)], close)),
            close=str(close),
        )
        for i, (session, close) in enumerate(zip(calendar.sessions, closes, strict=False))
    ]
    if defect == "MISSING_SESSION":
        rows.pop(5)
    elif defect == "DUPLICATE_SESSION":
        rows.insert(5, rows[5].copy())
    elif defect == "INVALID_OHLC":
        rows[5]["close"] = "0"
    session = calendar.sessions[bar - 1]
    cutoff = session.closes_at + timedelta(hours=1)
    snapshot, publication, _, _ = freeze_example(
        path,
        rows=rows,
        calendar=calendar,
        minimum_bars=bar,
        as_of=cutoff,
        market_instrument=(market, instrument),
        adjustment=adjustment,
    )
    provenance = VolatilityProvenance(
        snapshot_sha256=snapshot.sha256,
        adjustment_revision="split-v1",
        adjustment_verification_reference="synthetic://split-audit",
        publications=publication.publications,
    )
    return snapshot, provenance, calendar, session.session, cutoff


def assess(frozen, *, profile=US_VOLATILITY_PROFILE, as_of=None):
    snapshot, provenance, calendar, session, cutoff = frozen
    market, instrument = snapshot.metadata.market, snapshot.metadata.instrument
    route = market.route("prices")
    series = declare_historical_volatility_series(
        instrument,
        market,
        route.provider,
        route.feed,
        calendar,
        daily_historical_volatility_spec(profile),
    )
    return observe_historical_volatility(
        snapshot,
        series,
        provenance,
        calendar,
        session,
        as_of=as_of or cutoff,
        calculated_at=as_of or cutoff,
    )


ALTERNATING = [100, 110] * 10 + [100]


def test_history_and_example(tmp_path):
    short = assess(freeze(tmp_path / "short", ALTERNATING[:20], bar=20))
    assert short.value is None
    assert "INSUFFICIENT_HISTORY" in short.reasons
    result = assess(freeze(tmp_path / "complete", ALTERNATING))
    assert result.status == "AVAILABLE"
    assert result.series.specification.history_requirement == HistoryRequirement(
        timeframe="daily",
        minimum_bars=21,
    )
    assert result.series.specification.units == "fraction"
    assert len(result.contributors) == 21
    assert result.available_at == result.as_of
    with localcontext(_decimal_context(100)):
        expected = (Decimal(252 * 20) / 19).sqrt() * Decimal("1.1").ln()
        assert abs(result.value - expected) < Decimal("1e-45")
    calendar = freeze(tmp_path / "weekly", ALTERNATING)[2]
    weekly = HistoryResolver(calendar).resolve(
        result.series.market,
        result.series.instrument.venue,
        HistoryRequirement(timeframe="weekly", minimum_bars=21),
        result.as_of,
    )
    assert len(weekly.periods) < 21


def test_constant_returns(tmp_path):
    with localcontext(_decimal_context(100)):
        geometric = [Decimal("1.1") ** i for i in range(21)]
    for name, closes in (("flat", [100] * 21), ("geometric", geometric)):
        result = assess(freeze(tmp_path / name, closes))
        assert result.status == "AVAILABLE"
        assert result.value == 0


def test_tiny_dispersion_and_context(tmp_path):
    with localcontext(_decimal_context(512)):
        last = Decimal(1) + Decimal("1e-190")
        expected = last.ln() * (Decimal(252) / 20).sqrt()
    frozen = freeze(tmp_path / "tiny", [Decimal(1)] * 20 + [last])
    result = assess(frozen)
    assert result.value > 0
    with localcontext(_decimal_context(100)):
        assert abs(result.value / expected - 1) < Decimal("1e-48")
        scaled = [x * 10 for x in map(Decimal, ALTERNATING)]
    assert (
        assess(freeze(tmp_path / "scaled", scaled)).value
        == assess(freeze(tmp_path / "unscaled", ALTERNATING)).value
    )
    with localcontext() as ctx:
        ctx.prec, ctx.rounding, ctx.Emin, ctx.Emax, ctx.capitals = 3, ROUND_UP, -2, 2, 0
        ctx.traps[Inexact] = ctx.traps[Rounded] = True
        assert assess(frozen).identity == result.identity
        assert (
            VolatilityObservation.model_validate_json(result.model_dump_json()).value
            == result.value
        )


def test_distinct_ratios_near_numeric_envelope(tmp_path):
    # Adjacent arithmetic prices give nearly equal log returns with dispersion
    # around 1e-398, exercising cancellation at the 200-digit operand limit.
    closes = [10**199 + i for i in range(21)]
    result = assess(freeze(tmp_path, closes))
    with localcontext(_decimal_context(700)):
        returns = [
            (Decimal(end) / Decimal(start)).ln()
            for start, end in zip(closes, closes[1:], strict=False)
        ]
        mean = sum(returns) / 20
        expected = (252 * sum((value - mean) ** 2 for value in returns) / 19).sqrt()
        assert result.value > 0
        assert abs(result.value / expected - 1) < Decimal("1e-48")


@pytest.mark.parametrize("defect", ["MISSING_SESSION", "DUPLICATE_SESSION", "INVALID_OHLC"])
def test_session_defects(tmp_path, defect):
    result = assess(freeze(tmp_path, ALTERNATING, defect=defect))
    assert result.value is None
    assert defect in result.reasons


def test_cutoff_and_profiles(tmp_path):
    frozen = freeze(tmp_path / "complete", ALTERNATING)
    absent = assess(frozen, profile=None)
    unsupported = assess(frozen, profile=US_VOLATILITY_PROFILE.model_copy(update={"revision": "2"}))
    mismatch = assess(freeze(tmp_path / "wrong-market", ALTERNATING, market_version="us-3"))
    assert absent.reasons == ("MISSING_ANNUALIZATION_PROFILE",)
    assert unsupported.reasons == ("UNSUPPORTED_ANNUALIZATION_PROFILE",)
    assert mismatch.reasons == ("INCOMPATIBLE_ANNUALIZATION_PROFILE",)
    assert len({absent.identity, unsupported.identity, mismatch.identity}) == 3
    raw = assess(freeze(tmp_path / "raw", ALTERNATING, adjustment="raw"))
    assert "INCOMPATIBLE_PRICE_BASIS" in raw.reasons
    incomplete = assess(frozen, as_of=frozen[-1] - timedelta(hours=2))
    assert "SESSION_INCOMPLETE" in incomplete.reasons
    snapshot, provenance, *rest = frozen
    deadline = frozen[-1] + timedelta(minutes=1)
    proofs = provenance.publications
    late = proofs[0].model_copy(update={"verified_at": deadline})
    delayed = (snapshot, provenance.model_copy(update={"publications": (late, *proofs[1:])}), *rest)
    assert assess(delayed).reasons == ("INPUT_NOT_YET_AVAILABLE",)
    assert assess(delayed, as_of=deadline).available_at == deadline


def test_identity_and_replay(tmp_path):
    frozen = freeze(tmp_path / "complete", ALTERNATING)
    result = assess(frozen)
    appended = assess(freeze(tmp_path / "append", [*ALTERNATING, 105]))
    assert appended.value == result.value
    assert appended.available_at == result.available_at
    assert appended.consumed_window_sha256 == result.consumed_window_sha256
    corrected_closes = ALTERNATING.copy()
    corrected_closes[5] = 105
    corrected = assess(freeze(tmp_path / "corrected", corrected_closes))
    snapshot, provenance, *rest = frozen
    revised = assess(
        (snapshot, provenance.model_copy(update={"adjustment_revision": "split-v2"}), *rest)
    )
    assert corrected.value != result.value
    assert revised.value == result.value
    assert (
        len(
            {
                result.consumed_window_sha256,
                corrected.consumed_window_sha256,
                revised.consumed_window_sha256,
            }
        )
        == 3
    )
    restored = VolatilityObservation.model_validate_json(result.model_dump_json())
    replayed = replay_historical_volatility(
        restored, frozen[2], calculated_at=result.calculated_at + timedelta(days=1)
    )
    assert replayed.semantic_bytes() == result.semantic_bytes()
    file = tmp_path / "volatility.json"
    file.write_text(result.model_dump_json(), encoding="utf-8")
    sessions = json.dumps([session.model_dump(mode="json") for session in frozen[2].sessions])
    program = """
import json
import sys
from datetime import timedelta
from pathlib import Path

from stock_analyser.calendars import CalendarSession
from stock_analyser.fixtures import FixtureSessionCalendar
from stock_analyser.historical_volatility import (
    VolatilityObservation, replay_historical_volatility,
)

original = VolatilityObservation.model_validate_json(Path(sys.argv[1]).read_bytes())
sessions = tuple(CalendarSession.model_validate(row) for row in json.loads(sys.argv[2]))
calendar = FixtureSessionCalendar(original.series.market, sessions)
replay = replay_historical_volatility(
    original, calendar, calculated_at=original.calculated_at + timedelta(days=1)
)
sys.stdout.buffer.write(replay.semantic_bytes())
"""
    assert subprocess.check_output([sys.executable, "-c", program, str(file), sessions]) == (
        result.semantic_bytes()
    )
    forged = restored.model_copy(update={"value": Decimal("0")})
    with pytest.raises(ValueError, match="differs from authenticated evidence replay"):
        replay_historical_volatility(forged, frozen[2], calculated_at=result.calculated_at)
    raw = Path(result.snapshot.metadata.sources[0].reference)
    raw.chmod(0o600)
    raw.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="hash mismatch"):
        replay_historical_volatility(restored, frozen[2], calculated_at=result.calculated_at)


@pytest.mark.parametrize(
    "override",
    [
        {"period": 19},
        {"ddof": 0},
        {"warmup_bars": 1},
        {"timeframe": "weekly"},
        {"price_basis": "raw"},
        {"guard_digits": 50},
    ],
)
def test_immutable_contract(override):
    with pytest.raises(ValidationError):
        HistoricalVolatilitySpec(**override)
