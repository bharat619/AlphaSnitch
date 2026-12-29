from datetime import date, timedelta
from decimal import Decimal, localcontext

import pytest

from stock_analyser.indicator_example import example_inputs, freeze_example
from stock_analyser.indicators import RollingPriceProvenance
from stock_analyser.reversal import (
    ReversalObservation,
    ReversalSeries,
    observe_reversal,
    replay_reversal,
)


def reversal_sequence():
    market, instrument, calendar, rows = example_inputs()
    prices = [
        (12, 13, 11, 12),
        (11, 12, 10, 11),
        (10, 11, 9, 10),
        (9, 11, 8, 9),
        (9, 11, 8.5, 11),
        (11, 12, 9, 11.5),
        (11, 12, 9, 11),
        (11, 13, 9, 12),
    ]
    rows = rows[: len(prices)]
    for row, price in zip(rows, prices, strict=True):
        row.update(zip(("open", "high", "low", "close"), map(str, price), strict=True))
        row.pop("volume")
    return market, instrument, calendar, rows


@pytest.fixture
def sequence():
    return reversal_sequence()


def assess(
    path,
    sequence,
    through,
    *,
    direction="bullish",
    origin=3,
    omitted=(),
    publications=None,
    **kwargs,
):
    market, instrument, calendar, rows = sequence
    at = calendar.sessions[through].closes_at + timedelta(hours=1)
    snapshot, provenance, _, _ = freeze_example(
        path,
        rows=[r for i, r in enumerate(rows[: through + 1]) if i not in omitted],
        calendar=calendar,
        minimum_bars=through + 1,
        as_of=at,
        market_instrument=(market, instrument),
        publication_sessions=publications,
        **kwargs,
    )
    route = market.route("prices")
    series = ReversalSeries(
        instrument=instrument,
        market=market,
        provider=route.provider,
        feed=route.feed,
        calendar_data_version=calendar.data_version(market, instrument.venue),
    )
    proof = RollingPriceProvenance(
        snapshot_sha256=snapshot.sha256,
        adjustment_revision="split-v1",
        adjustment_verification_reference="synthetic://split",
        publications=provenance.publications,
    )
    return observe_reversal(
        snapshot,
        series,
        proof,
        calendar,
        calendar.sessions[origin].session,
        calendar.sessions[through].session,
        direction,
        as_of=at,
        calculated_at=at,
    )


def assert_replay(result, calendar):
    restored = ReversalObservation.model_validate_json(result.model_dump_json())
    assert (
        replay_reversal(
            restored, calendar, calculated_at=result.as_of + timedelta(days=1)
        ).semantic_bytes()
        == result.semantic_bytes()
    )


@pytest.mark.parametrize("direction", ["bullish", "bearish"])
def test_witness_sequence(tmp_path, sequence, direction):
    if direction == "bearish":
        for row in sequence[3]:
            values = {k: Decimal(row[k]) for k in ("open", "high", "low", "close")}
            row.update(
                open=str(20 - values["open"]),
                close=str(20 - values["close"]),
                low=str(20 - values["high"]),
                high=str(20 - values["low"]),
            )
    candidate, pending, confirmed = [
        assess(tmp_path / str(i), sequence, i, direction=direction) for i in (3, 4, 5)
    ]
    assert [r.decision.status for r in (candidate, pending, confirmed)] == [
        "CANDIDATE",
        "PENDING",
        "CONFIRMED",
    ]
    assert candidate.decision.pivot is None
    assert pending.decision.pivot.origin.session == candidate.origin_session
    assert pending.decision.pivot.right.session == pending.through_session
    assert confirmed.decision.event_session == confirmed.through_session
    assert confirmed.decision.available_at == confirmed.as_of
    for result in (candidate, pending, confirmed):
        assert_replay(result, sequence[2])


@pytest.mark.parametrize(
    ("updates", "status"),
    [({"low": "8"}, "INVALIDATED"), ({"close": "11"}, "EXPIRED"), ({}, "CONFIRMED")],
)
def test_terminal_and_future(tmp_path, sequence, updates, status):
    sequence[3][5].update(updates)
    result = assess(tmp_path, sequence, 7)
    assert result.decision.status == status
    assert (
        result.decision.event_session
        == sequence[2].sessions[6 if status == "EXPIRED" else 5].session
    )
    assert len(result.bars) == (7 if status == "EXPIRED" else 6)
    assert_replay(result, sequence[2])


def test_missing_and_late_inputs(tmp_path, sequence):
    calendar = sequence[2]
    unavailable = assess(tmp_path / "missing", sequence, 7, omitted=(4,))
    assert unavailable.decision.status == "UNAVAILABLE"
    assert "MISSING_SESSION" in unavailable.reasons
    result = assess(
        tmp_path / "later", sequence, 7, omitted=(6,), publications=calendar.sessions[:6]
    )
    assert result.decision.status == "CONFIRMED"
    assert result.decision.event_session == calendar.sessions[5].session
    missing_proof = assess(
        tmp_path / "unproof",
        sequence,
        7,
        publications=calendar.sessions[:4] + calendar.sessions[5:],
    )
    assert missing_proof.decision.status == "UNAVAILABLE"
    assert "PUBLICATION_UNVERIFIED" in missing_proof.reasons
    assert_replay(unavailable, calendar)
    assert_replay(result, calendar)


def test_no_candidate_and_packet_blocker(tmp_path, sequence):
    sequence[3][3].update(low="9")
    result = assess(tmp_path / "no", sequence, 7, omitted=(4, 5, 6))
    assert result.decision.status == "NO_CANDIDATE"
    blocker = assess(tmp_path / "blocked", sequence, 7, flags=("PUBLICATION_UNVERIFIED",))
    assert blocker.decision.status == "UNAVAILABLE"
    assert "PUBLICATION_UNVERIFIED" in blocker.reasons


def test_correction_and_overlapping_origins(tmp_path, sequence):
    original = assess(tmp_path / "original", sequence, 5)
    sequence[3][5].update(low="8")
    corrected = assess(tmp_path / "corrected", sequence, 5)
    assert corrected.decision.status == "INVALIDATED"
    assert original.identity != corrected.identity
    assert_replay(original, sequence[2])
    overlapping = assess(tmp_path / "overlap", sequence, 5, origin=4)
    assert overlapping.decision.status == "NO_CANDIDATE"
    assert_replay(corrected, sequence[2])


def test_scientific_decimal_context(tmp_path, sequence):
    market, instrument, calendar, rows = sequence
    instrument = instrument.model_copy(update={"price_increment": Decimal("2e-8")})
    rows[3]["low"] = 1e-8
    rows[4]["low"] = "2e-8"
    sequence = market, instrument, calendar, rows
    with localcontext() as ctx:
        ctx.capitals = 0
        original = assess(tmp_path, sequence, 5)
        encoded = original.model_dump_json()
    with localcontext() as ctx:
        ctx.capitals = 1
        assert original.decision.status == "CONFIRMED"
        assert original.decision.extreme == Decimal("1e-8")
        assert original.model_dump_json() == encoded
        assert_replay(original, calendar)


def test_pre_1990_floor(tmp_path, sequence, monkeypatch):
    from stock_analyser.calendars import CutoffPolicy
    from stock_analyser.fixtures import FixtureSessionCalendar

    market, instrument, calendar, rows = sequence
    offset = date(1989, 10, 2) - calendar.sessions[0].session
    sessions = tuple(
        s.model_copy(
            update={k: getattr(s, k) + offset for k in ("session", "opens_at", "closes_at")}
        )
        for s in calendar.sessions
    )
    calendar = FixtureSessionCalendar(market, sessions)
    instrument = instrument.model_copy(
        update={
            "provider_symbols": tuple(
                m.model_copy(update={"effective_from": date(1980, 1, 1)})
                for m in instrument.provider_symbols
            )
        }
    )
    for row, session in zip(rows, sessions, strict=False):
        row.update(session=session.session.isoformat(), timestamp=session.closes_at.isoformat())
    sequence = market, instrument, calendar, rows

    def with_floor(name, floor):
        monkeypatch.setattr(
            "stock_analyser.indicator_example.CutoffPolicy",
            lambda **options: CutoffPolicy(earliest_session=floor, **options),
        )
        return assess(tmp_path / name, sequence, 5)

    result = with_floor("full", sessions[0].session)
    shifted = with_floor("shifted", sessions[1].session)
    assert result.decision.status == "CONFIRMED"
    assert shifted.decision.status == "UNAVAILABLE"
    assert "INSUFFICIENT_HISTORY" in shifted.reasons
    assert_replay(result, calendar)
    assert_replay(shifted, calendar)


@pytest.mark.parametrize(
    ("low", "status"),
    [("1e-200", "CONFIRMED"), ("1e-201", "UNAVAILABLE"), ("0." + "1" * 201, "UNAVAILABLE")],
)
def test_numeric_limits(tmp_path, sequence, low, status):
    sequence[3][3]["low"] = low
    result = assess(tmp_path, sequence, 5)
    assert result.decision.status == status
    if status == "UNAVAILABLE":
        assert "NUMERIC_RESOURCE_LIMIT" in result.reasons
    assert_replay(result, sequence[2])


def test_final_day_and_open_through(tmp_path, sequence):
    from stock_analyser.fixtures import FixtureSessionCalendar

    market, instrument, calendar, rows = sequence
    rows[5]["close"] = "11"
    rows[6]["close"] = "11.5"
    sessions = list(calendar.sessions)
    sessions[4] = sessions[4].model_copy(
        update={"opens_at": sessions[4].opens_at + timedelta(hours=2)}
    )
    calendar = FixtureSessionCalendar(market, tuple(sessions))
    result = assess(tmp_path, (market, instrument, calendar, rows), 6)
    assert result.decision.status == "CONFIRMED"
    assert result.decision.event_session == sessions[6].session
    assert result.decision.pivot.right.session == sessions[4].session
    assert_replay(result, calendar)
    incomplete = observe_reversal(
        result.snapshot,
        result.series,
        result.provenance,
        calendar,
        result.origin_session,
        sessions[7].session,
        result.direction,
        as_of=result.as_of,
        calculated_at=result.as_of,
    )
    assert incomplete.decision.status == "UNAVAILABLE"
    assert "SESSION_INCOMPLETE" in incomplete.reasons


def test_delayed_publication_then_proven(tmp_path, sequence):
    calendar = sequence[2]
    result = assess(tmp_path, sequence, 5)
    proof = result.provenance.model_copy(
        update={
            "publications": tuple(
                p.model_copy(update={"verified_at": result.as_of + timedelta(hours=1)})
                if p.session == calendar.sessions[4].session
                else p
                for p in result.provenance.publications
            )
        }
    )

    def evaluate(cutoff):
        return observe_reversal(
            result.snapshot,
            result.series,
            proof,
            calendar,
            result.origin_session,
            result.through_session,
            result.direction,
            as_of=cutoff,
            calculated_at=cutoff,
        )

    early = evaluate(result.as_of)
    later = evaluate(result.as_of + timedelta(hours=1))
    assert early.decision.status == "UNAVAILABLE"
    assert "INPUT_NOT_YET_AVAILABLE" in early.reasons
    assert later.decision.status == "CONFIRMED"
    assert later.decision.available_at == later.as_of
    assert_replay(later, calendar)


def test_two_independent_candidates(tmp_path, sequence):
    sequence[3][4].update(low="7", close="9")
    sequence[3][5].update(open="9")
    first = assess(tmp_path / "first", sequence, 4)
    second = assess(tmp_path / "second", sequence, 4, origin=4)
    confirmed = assess(tmp_path / "follow", sequence, 5, origin=4)
    assert first.decision.status == "INVALIDATED"
    assert second.decision.status == "CANDIDATE"
    assert confirmed.decision.status == "CONFIRMED"
    assert_replay(first, sequence[2])
    assert_replay(second, sequence[2])


def test_first_right_hand_bar_and_no_pivot_on_touch(tmp_path, sequence):
    sequence[3][4].update(high="12", close="11.5")
    early = assess(tmp_path / "early", sequence, 4)
    assert early.decision.status == "CONFIRMED"
    sequence[3][4].update(low="8")
    invalid = assess(tmp_path / "invalid", sequence, 4)
    assert invalid.decision.status == "INVALIDATED"
    assert invalid.decision.pivot is None


def test_restore_rejects_changed_event(tmp_path, sequence):
    from pydantic import ValidationError

    result = assess(tmp_path, sequence, 5)
    payload = result.model_dump(mode="json")
    payload["decision"]["threshold"] = "11.01"
    with pytest.raises(ValidationError):
        ReversalObservation.model_validate(payload)


def test_terminal_through_close_without_later_prices(tmp_path, sequence):
    from pydantic import ValidationError

    calendar = sequence[2]
    confirmed = assess(tmp_path, sequence, 5)
    later = calendar.sessions[6]

    def through(cutoff):
        return observe_reversal(
            confirmed.snapshot,
            confirmed.series,
            confirmed.provenance,
            calendar,
            confirmed.origin_session,
            later.session,
            confirmed.direction,
            as_of=cutoff,
            calculated_at=cutoff,
        )

    open_session = through(later.closes_at - timedelta(seconds=1))
    assert open_session.decision.status == "UNAVAILABLE"
    assert "SESSION_INCOMPLETE" in open_session.reasons
    assert_replay(open_session, calendar)
    completed = through(later.closes_at)
    assert completed.decision == confirmed.decision
    assert completed.bars == confirmed.bars
    assert completed.through_close == later.closes_at
    assert_replay(completed, calendar)

    payload = confirmed.model_dump(mode="json")
    payload["through_session"] = later.session.isoformat()
    with pytest.raises(ValidationError, match="through-session"):
        ReversalObservation.model_validate(payload)
    payload["through_close"] = later.closes_at.isoformat()
    with pytest.raises(ValidationError, match="through-session"):
        ReversalObservation.model_validate(payload)
    payload["as_of"] = payload["calculated_at"] = open_session.as_of.isoformat()
    with pytest.raises(ValidationError, match="through-session"):
        ReversalObservation.model_validate(payload)
    payload = completed.model_dump(mode="json")
    payload["through_close"] = (later.closes_at - timedelta(minutes=1)).isoformat()
    with pytest.raises(ValueError, match="authenticated evidence replay"):
        replay_reversal(
            ReversalObservation.model_validate(payload), calendar, calculated_at=completed.as_of
        )
