import json
from datetime import timedelta
from decimal import Decimal, localcontext

import pytest
from pydantic import ValidationError

from stock_analyser.fixtures import FixtureSessionCalendar
from stock_analyser.indicator_example import example_inputs, freeze_example
from stock_analyser.indicators import RollingPriceProvenance
from stock_analyser.prior_levels import declare_prior_level_series
from stock_analyser.pullback import PullbackObservation, observe_pullback, replay_pullback


def fixture():
    market, instrument, calendar, _ = example_inputs()
    first = calendar.sessions[0]
    sessions = tuple(
        first.model_copy(
            update={
                k: getattr(first, k) + timedelta(days=i + (i >= 201))
                for k in ("session", "opens_at", "closes_at")
            }
        )
        for i in range(204)
    )
    sessions = (
        *sessions[:201],
        sessions[201].model_copy(
            update={"closes_at": sessions[201].closes_at - timedelta(hours=2)}
        ),
        *sessions[202:],
    )
    calendar = FixtureSessionCalendar(market, sessions)
    rows = [
        dict(
            session=s.session.isoformat(),
            timestamp=s.closes_at.isoformat(),
            open=str(i + 101),
            close=str(i + 101),
            high=str(i + 102),
            low=str(i + 100),
            volume="100",
        )
        for i, s in enumerate(sessions)
    ]
    rows[200].update(open="300", high="302", low="281.40", close="299")
    rows[201].update(open="299", high="304", low="298", close="303")
    return market, instrument, calendar, rows


def assess(path, data, index, *, candidate=200, cutoff=None, **kwargs):
    market, instrument, calendar, rows = data
    at = calendar.sessions[index].closes_at + timedelta(hours=1)
    snapshot, publication, _, _ = freeze_example(
        path,
        calendar=calendar,
        rows=rows[: index + 1],
        minimum_bars=index + 1,
        as_of=at,
        market_instrument=(market, instrument),
        **kwargs,
    )
    provenance = RollingPriceProvenance(
        snapshot_sha256=snapshot.sha256,
        adjustment_revision="split-v1",
        adjustment_verification_reference="synthetic://split",
        publications=publication.publications,
    )
    route = market.route("prices")
    series = declare_prior_level_series(instrument, market, route.provider, route.feed, calendar)
    return observe_pullback(
        snapshot,
        series,
        provenance,
        calendar,
        calendar.sessions[candidate].session,
        calendar.sessions[index].session,
        as_of=cutoff or at,
        calculated_at=at,
    )


def test_walkthrough(tmp_path):
    data = fixture()
    waiting = assess(tmp_path / "waiting", data, 200)
    assert waiting.state == "WAITING_CONFIRMATION", waiting.reasons
    assert waiting.zone.level == 280
    assert waiting.zone.lower == Decimal("278.60") and waiting.zone.upper == Decimal("281.40")
    assert tuple(o.value for o in waiting.prior_trend.trend.observations) == (
        Decimal("275.5"),
        Decimal("200.5"),
        Decimal("265.5"),
    )
    confirmed = assess(tmp_path / "confirmed", data, 201)
    assert confirmed.state == "CONFIRMED", confirmed.reasons
    assert confirmed.transitions[-1].first_proven_at == confirmed.as_of
    restored = PullbackObservation.model_validate_json(confirmed.model_dump_json())
    assert (
        replay_pullback(
            restored, data[2], calculated_at=confirmed.as_of + timedelta(days=1)
        ).semantic_bytes()
        == confirmed.semantic_bytes()
    )
    data[3][202]["close"] = "bad"
    later = assess(tmp_path / "later", data, 203)
    assert later.state == "CONFIRMED", later.reasons
    assert later.transitions[-1].session == confirmed.transitions[-1].session
    assert replay_pullback(waiting, data[2], calculated_at=later.as_of).identity == waiting.identity


@pytest.mark.parametrize(
    ("updates", "index", "state", "reason"),
    [
        ({200: {"low": "281.41"}}, 200, "WAITING", "ZONE_MISSED"),
        ({200: {"low": "278.60", "close": "278.60"}}, 200, "WAITING_CONFIRMATION", "ZONE_TOUCHED"),
        ({200: {"low": "270", "close": "278.60"}}, 200, "WAITING_CONFIRMATION", "ZONE_TOUCHED"),
        ({200: {"low": "270", "close": "278.59"}}, 200, "WAITING", "TOUCH_CLOSE_BELOW_ZONE"),
        ({201: {"close": "302"}}, 201, "WAITING_CONFIRMATION", "CONFIRMATION_PENDING"),
        (
            {201: {"close": "302"}, 202: {"open": "302", "close": "302"}},
            202,
            "EXPIRED",
            "CONFIRMATION_DEADLINE",
        ),
        (
            {
                201: {"close": "302", "low": "280", "high": "310"},
                202: {"open": "302", "close": "303"},
            },
            202,
            "CONFIRMED",
            "CLOSE_ABOVE_TOUCH_HIGH",
        ),
        ({201: {"low": "275", "close": "278.59"}}, 201, "INVALIDATED", "CLOSE_BELOW_ZONE"),
        (
            {180: {"low": "250"}, 200: {"low": "249", "close": "270"}},
            200,
            "INVALIDATED",
            "TREND_BROKEN",
        ),
    ],
)
def test_boundaries(tmp_path, updates, index, state, reason):
    data = fixture()
    for i, update in updates.items():
        data[3][i].update(update)
    result = assess(tmp_path, data, index)
    assert (result.state, result.reasons) == (state, (reason,))


def test_missing_and_late(tmp_path):
    data = fixture()
    late = assess(tmp_path / "late", data, 201, cutoff=data[2].sessions[201].closes_at)
    assert late.state == "INSUFFICIENT_EVIDENCE"
    data[3][201]["close"] = "bad"
    result = assess(tmp_path / "missing", data, 201)
    assert result.state == "INSUFFICIENT_EVIDENCE"
    assert result.transitions[0].state == "WAITING_CONFIRMATION"
    assert "INVALID_OHLC" in result.reasons


def test_decimal_context(tmp_path):
    data = fixture()
    data[3][180]["low"] = "1e2"
    data[3][200].update(low="1.005e2")
    with localcontext() as context:
        context.capitals = 0
        result = assess(tmp_path, data, 200)
        encoded = result.model_dump_json()
    with localcontext() as context:
        context.capitals = 1
        restored = PullbackObservation.model_validate_json(encoded)
        assert (
            replay_pullback(restored, data[2], calculated_at=result.calculated_at).model_dump_json()
            == encoded
        )
    assert result.state == "WAITING_CONFIRMATION"


def test_historical_floor(tmp_path):
    from datetime import date

    from stock_analyser.calendars import CutoffPolicy

    market, instrument, calendar, rows = fixture()
    delta = date(1980, 1, 1) - calendar.sessions[0].session
    sessions = tuple(
        s.model_copy(
            update={k: getattr(s, k) + delta for k in ("session", "opens_at", "closes_at")}
        )
        for s in calendar.sessions
    )
    calendar = FixtureSessionCalendar(market, sessions)
    instrument = instrument.model_copy(
        update={
            "provider_symbols": tuple(
                m.model_copy(update={"effective_from": sessions[0].session})
                for m in instrument.provider_symbols
            )
        }
    )
    for row, session in zip(rows, sessions, strict=True):
        row.update(session=session.session.isoformat(), timestamp=session.closes_at.isoformat())
    data = market, instrument, calendar, rows
    for index, expected in ((0, "WAITING_CONFIRMATION"), (1, "INSUFFICIENT_EVIDENCE")):
        policy = CutoffPolicy(
            daily_grace_seconds=0,
            publication_timing="synthetic",
            earliest_session=sessions[index].session,
        )
        result = assess(tmp_path / str(index), data, 200, policy=policy)
        assert result.state == expected, result.reasons
        if index:
            assert "INSUFFICIENT_HISTORY" in result.reasons
        restored = PullbackObservation.model_validate_json(result.model_dump_json())
        assert (
            replay_pullback(restored, calendar, calculated_at=result.as_of).identity
            == result.identity
        )


@pytest.mark.parametrize("exponent", [200, 201, -198, -199, -201])
def test_numeric_range(tmp_path, exponent):
    data = fixture()
    # Scale every OHLC equally; the coefficient and exponent limits are explicit.
    for row in data[3]:
        for key in ("open", "high", "low", "close"):
            row[key] = f"{row[key]}e{exponent}"
    result = assess(tmp_path, data, 200)
    # 281.40 has two fractional digits, so the negative boundary here is -198.
    if exponent in (200, -198):
        assert result.state == "WAITING_CONFIRMATION", result.reasons
    else:
        assert result.state == "INSUFFICIENT_EVIDENCE"
        assert "NUMERIC_RESOURCE_LIMIT" in result.reasons
    restored = PullbackObservation.model_validate_json(result.model_dump_json())
    assert (
        replay_pullback(restored, data[2], calculated_at=result.as_of).identity == result.identity
    )


@pytest.mark.parametrize("mutation", ["missing", "duplicate", "identity", "publication"])
def test_required_session_failures(tmp_path, mutation):
    data = fixture()
    kwargs = {}
    if mutation == "missing":
        data[3][201].pop("open")
    elif mutation == "duplicate":
        data[3][201] = data[3][200].copy()
    elif mutation == "identity":
        data[3][201]["provider_symbol"] = "OTHER"
    else:
        kwargs["publication_sessions"] = data[2].sessions[:201]
    result = assess(tmp_path, data, 201, **kwargs)
    assert result.state == "INSUFFICIENT_EVIDENCE"
    restored = PullbackObservation.model_validate_json(result.model_dump_json())
    assert (
        replay_pullback(restored, data[2], calculated_at=result.as_of).identity == result.identity
    )
    if mutation != "duplicate":
        assert result.transitions[0].state == "WAITING_CONFIRMATION"
    else:
        assert "DUPLICATE_SESSION" in result.reasons


def test_correction_and_tampering(tmp_path):
    from pathlib import Path

    data = fixture()
    original = assess(tmp_path / "original", data, 201)
    data[3][201]["close"] = "302"
    corrected = assess(tmp_path / "corrected", data, 201)
    assert original.state == "CONFIRMED" and corrected.state == "WAITING_CONFIRMATION"
    assert corrected.snapshot.sha256 != original.snapshot.sha256
    assert (
        replay_pullback(original, data[2], calculated_at=original.as_of).identity
        == original.identity
    )
    payload = original.model_dump(mode="json")
    payload["transitions"][-1]["state"] = "EXPIRED"
    with pytest.raises(ValidationError):
        PullbackObservation.model_validate(payload)
    with pytest.raises(ValueError):
        observe_pullback(
            original.snapshot,
            original.series,
            original.provenance,
            data[2],
            original.assessed_session,
            original.candidate_session,
            as_of=original.as_of,
            calculated_at=original.as_of,
        )
    path = Path(original.snapshot.metadata.sources[0].reference)
    path.chmod(0o644)
    path.write_text("{}")
    with pytest.raises(ValueError):
        replay_pullback(original, data[2], calculated_at=original.as_of)


@pytest.mark.parametrize("capitals", [0, 1])
def test_scientific_notation_identity(tmp_path, capitals):
    market, instrument, calendar, rows = fixture()
    instrument = instrument.model_copy(update={"price_increment": Decimal("2e-8")})
    for row in rows:
        for key in ("open", "high", "low", "close"):
            row[key] = f"{row[key]}e-12"
    with localcontext() as context:
        context.capitals = capitals
        # Canonical fixture creation mirrors the canonical source packet serialization.
        result = assess(tmp_path, (market, instrument, calendar, rows), 200)
        encoded = result.model_dump_json()
    assert result.state == "WAITING_CONFIRMATION"
    with localcontext() as context:
        context.capitals = 1 - capitals
        restored = PullbackObservation.model_validate_json(encoded)
        replay = replay_pullback(restored, calendar, calculated_at=result.calculated_at)
        assert replay.model_dump_json() == encoded
        assert result.identity == replay.identity


@pytest.mark.parametrize("digits", [200, 201])
def test_significand_limit(tmp_path, digits):
    data = fixture()
    # The wick remains a valid positive OHLC operand with a supported exponent.
    data[3][180]["low"] = "1." + "0" * (digits - 2) + "1"
    result = assess(tmp_path, data, 200)
    if digits == 200:
        assert result.state == "WAITING"
        assert result.reasons == ("ZONE_MISSED",)
    else:
        assert result.state == "INSUFFICIENT_EVIDENCE"
        assert "NUMERIC_RESOURCE_LIMIT" in result.reasons


def test_early_terminal_preserves_evidence_on_same_packet(tmp_path):
    data = fixture()
    data[3][202].update(close="bad")
    later = assess(tmp_path, data, 203)
    earlier = observe_pullback(
        later.snapshot,
        later.series,
        later.provenance,
        data[2],
        later.candidate_session,
        data[2].sessions[201].session,
        as_of=later.as_of,
        calculated_at=later.calculated_at,
    )
    assert earlier.state == later.state == "CONFIRMED"
    assert earlier.transitions == later.transitions
    assert earlier.steps == later.steps


def test_failed_prerequisite_stops_at_prior_close(tmp_path):
    data = fixture()
    data[3][199].update(close="270", low="269")
    data[3][200]["close"] = "bad"
    result = assess(tmp_path, data, 201)
    assert result.state == "WAITING"
    assert result.reasons == ("TREND_PREREQUISITE_FAILED",)
    assert result.transitions[0].session == data[2].sessions[199].session
    assert not result.steps


def test_independent_touch_candidates(tmp_path):
    data = fixture()
    data[3][201].update(low="281.40", close="303")
    first = assess(tmp_path / "first", data, 201)
    second = assess(tmp_path / "second", data, 201, candidate=201)
    assert first.state == "CONFIRMED"
    assert second.state == "WAITING_CONFIRMATION"
    assert first.steps[0].bar.high == 302
    assert second.steps[0].bar.high == 304


@pytest.mark.parametrize("prior", ["failed", "unavailable"])
def test_closed_dates_rejected_before_prerequisite_exit(tmp_path, prior):
    data = fixture()
    if prior == "failed":
        data[3][199].update(close="270", low="269")
    else:
        data[3][199]["close"] = "bad"
    result = assess(tmp_path, data, 201)
    holiday = result.candidate_session + timedelta(days=1)
    for candidate, assessment in (
        (result.candidate_session, holiday),
        (holiday, result.assessed_session),
    ):
        with pytest.raises(ValueError, match="exchange sessions"):
            observe_pullback(
                result.snapshot,
                result.series,
                result.provenance,
                data[2],
                candidate,
                assessment,
                as_of=result.as_of,
                calculated_at=result.as_of,
            )


@pytest.mark.parametrize("blocked", [False, True])
def test_retained_trend_integrity(tmp_path, blocked):
    data = fixture()
    if blocked:
        data[3][201]["close"] = "bad"
    result = assess(tmp_path, data, 201)
    assert result.state == ("INSUFFICIENT_EVIDENCE" if blocked else "CONFIRMED")
    restored = PullbackObservation.model_validate_json(result.model_dump_json())
    assert (
        replay_pullback(restored, data[2], calculated_at=result.as_of).identity == result.identity
    )

    def reject(change):
        payload = result.model_dump(mode="json")
        change(payload["steps"][-1])
        with pytest.raises(ValidationError):
            PullbackObservation.model_validate_json(json.dumps(payload))

    def slow(step):
        return step["trend"]["observations"][1]

    if not blocked:
        reject(lambda step: slow(step).update(assessment_close="1"))
        reject(lambda step: step["bar"].update(session=result.candidate_session.isoformat()))
    reject(lambda step: slow(step)["contributors"][-1].update(source_row=-7))
    reject(lambda step: slow(step)["contributors"][-1].update(row_sha256="0" * 64))
    reject(lambda step: slow(step)["contributors"][0].update(source_row=1))
    reject(lambda step: slow(step).update(available_at=step["closes_at"]))
    reject(lambda step: step.update(closes_at=result.as_of.isoformat()))

    def change_provider(step):
        for observation in step["trend"]["observations"]:
            observation["provider"] = "absent"

    reject(change_provider)
    reject(lambda step: slow(step).update(price_basis="raw"))
    reject(lambda step: slow(step).update(provenance_sha256="0" * 64))
    reject(lambda step: slow(step)["contributors"][-1].update(first_proven_at=step["closes_at"]))
    reject(lambda step: slow(step)["contributors"][-1].update(session="1900-01-01"))
    reject(lambda step: slow(step).update(prior_sessions=[]))


@pytest.mark.parametrize("blocked", [False, True])
def test_archive_requires_intermediate_session(tmp_path, blocked):
    data = fixture()
    data[3][201].update(close="302", high="310", low="280")
    data[3][202].update(open="302", close="bad" if blocked else "303")
    result = assess(tmp_path, data, 202)
    assert result.state == ("INSUFFICIENT_EVIDENCE" if blocked else "CONFIRMED")
    payload = result.model_dump(mode="json")
    del payload["steps"][1]
    del payload["transitions"][1]
    with pytest.raises(ValidationError):
        PullbackObservation.model_validate_json(json.dumps(payload))


def test_contradictory_archived_outcomes(tmp_path):
    result = assess(tmp_path, fixture(), 201)
    assert result.state == "CONFIRMED"

    def reject(payload):
        with pytest.raises(ValidationError):
            PullbackObservation.model_validate_json(json.dumps(payload))

    payload = result.model_dump(mode="json")
    last = payload["steps"][-1]
    last.update(bar=None, reference=None, reasons=["MISSING_SESSION"])
    payload["transitions"][-1].update(
        state="INSUFFICIENT_EVIDENCE", reasons=last["reasons"], first_proven_at=None
    )
    reject(payload)

    payload = result.model_dump(mode="json")
    payload["zone_component"].update(
        status="UNAVAILABLE", reasons=["MISSING_SESSION"], wicks=[], extrema=[], available_at=None
    )
    payload.update(
        zone=None,
        steps=[],
        transitions=[
            dict(
                state="INSUFFICIENT_EVIDENCE",
                reasons=["MISSING_SESSION"],
                session=payload["candidate_session"],
            )
        ],
    )
    reject(payload)

    payload = result.model_dump(mode="json")
    fast = payload["steps"][-1]["trend"]["observations"][0]
    fast.update(exact_sum=dict(numerator="1", denominator="1"), value="0.02")
    payload["transitions"][-1].update(state="INVALIDATED", reasons=["TREND_BROKEN"])
    reject(payload)

    # A positive slow average can still imply a negative sum for the other 150 days.
    payload = result.model_dump(mode="json")
    slow = payload["steps"][-1]["trend"]["observations"][1]
    slow.update(exact_sum=dict(numerator="10000", denominator="1"), value="50")
    reject(payload)


@pytest.mark.parametrize("mutation", ["hash", "order"])
def test_consistent_but_impossible_row_claims(tmp_path, mutation):
    payload = assess(tmp_path, fixture(), 201).model_dump(mode="json")
    for step in [payload["prior_trend"], *payload["steps"]]:
        for observation in step["trend"]["observations"]:
            for ref in observation["contributors"]:
                if mutation == "hash" and ref["source_row"] == 170:
                    ref["row_sha256"] = "x"
                if mutation == "order" and ref["source_row"] in (170, 171):
                    ref["source_row"] = 341 - ref["source_row"]
    with pytest.raises(ValidationError):
        PullbackObservation.model_validate_json(json.dumps(payload))


def test_archive_disallows_steps_after_failed_prerequisite(tmp_path):
    data = fixture()
    data[3][199].update(close="270", low="269")
    failed = assess(tmp_path, data, 201)
    assert failed.state == "WAITING" and not failed.steps
    next_candidate = observe_pullback(
        failed.snapshot,
        failed.series,
        failed.provenance,
        data[2],
        failed.assessed_session,
        failed.assessed_session,
        as_of=failed.as_of,
        calculated_at=failed.as_of,
    )
    payload = failed.model_dump(mode="json")
    payload["steps"].append(next_candidate.prior_trend.model_dump(mode="json"))
    with pytest.raises(ValidationError):
        PullbackObservation.model_validate_json(json.dumps(payload))


def test_independent_zone_blocker_round_trip(tmp_path):
    data = fixture()
    original = assess(tmp_path, data, 201)
    series = original.series.model_copy(update={"calendar_data_version": "other"})
    blocked = observe_pullback(
        original.snapshot,
        series,
        original.provenance,
        data[2],
        original.candidate_session,
        original.assessed_session,
        as_of=original.as_of,
        calculated_at=original.as_of,
    )
    assert blocked.prior_trend.trend.confirmed
    assert blocked.reasons == ("INCOMPATIBLE_CALENDAR_VERSION",)
    restored = PullbackObservation.model_validate_json(blocked.model_dump_json())
    assert (
        replay_pullback(restored, data[2], calculated_at=blocked.as_of).identity == blocked.identity
    )
