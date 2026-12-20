import subprocess
import sys
from datetime import timedelta
from decimal import Decimal, Inexact, Rounded, localcontext

import pytest
from pydantic import ValidationError

from stock_analyser.cache import digest
from stock_analyser.fixtures import FixtureSessionCalendar
from stock_analyser.indicator_example import example_inputs, freeze_example
from stock_analyser.indicators import RollingPriceProvenance
from stock_analyser.prior_levels import (
    PriorLevelObservation,
    PriorLevelParameters,
    declare_prior_level_series,
    observe_prior_levels,
    replay_prior_levels,
)


def fixture():
    market, instrument, calendar, rows = example_inputs()
    last = calendar.sessions[-1]
    sessions = calendar.sessions + tuple(
        last.model_copy(
            update={
                k: getattr(last, k) + timedelta(days=i)
                for k in ("session", "opens_at", "closes_at")
            }
        )
        for i in range(1, 9)
    )
    calendar = FixtureSessionCalendar(market, sessions)
    rows = [
        dict(
            session=s.session.isoformat(),
            timestamp=s.closes_at.isoformat(),
            open="9",
            close="9",
            high="10",
            low="8",
            volume="100",
        )
        for s in sessions
    ]
    route = market.route("prices")
    return market, instrument, calendar, rows, route


def assess(path, fixture, index, *, tolerance="0", cutoff=None, **kwargs):
    market, instrument, calendar, rows, route = fixture
    at = calendar.sessions[index - 1].closes_at + timedelta(hours=1)
    snapshot, publication, _, _ = freeze_example(
        path, calendar=calendar, rows=rows[:index], minimum_bars=index, as_of=at, **kwargs
    )
    provenance = RollingPriceProvenance(
        snapshot_sha256=snapshot.sha256,
        adjustment_revision="split-v1",
        adjustment_verification_reference="synthetic://split",
        publications=publication.publications,
    )
    series = declare_prior_level_series(
        instrument,
        market,
        route.provider,
        route.feed,
        calendar,
        PriorLevelParameters(tolerance=tolerance),
    )
    return observe_prior_levels(
        snapshot,
        series,
        provenance,
        calendar,
        calendar.sessions[index].session,
        as_of=cutoff or at,
        calculated_at=at,
    )


def test_pivot_confirmation_and_warmup(tmp_path):
    data = fixture()
    calendar, rows = data[2:4]
    rows[1].update(high="12", low="6")
    rows[2].update(high="11", low="7")
    before = assess(tmp_path / "before", data, 2)
    assert before.latest_confirmed_pivots.status == "UNAVAILABLE"
    first = assess(tmp_path / "confirmed", data, 3)
    assert first.strict_pivots.status == "UNAVAILABLE"
    assert first.trailing_extrema.status == "UNAVAILABLE"
    assert [(p.side, p.price) for p in first.latest_confirmed_pivots.pivots] == [
        ("high", 12),
        ("low", 6),
    ]
    for pivot in first.latest_confirmed_pivots.pivots:
        assert pivot.origin.session == calendar.sessions[1].session
        assert pivot.confirmation_close == calendar.sessions[2].closes_at
        assert pivot.first_knowable_at == first.as_of
    assert assess(tmp_path / "20", data, 20).trailing_extrema.status == "AVAILABLE"
    full = assess(tmp_path / "21", data, 21)
    assert full.strict_pivots.status == "AVAILABLE"
    assert len(full.strict_pivots.pivots) == 2
    expired = assess(tmp_path / "22", data, 22)
    assert expired.strict_pivots.status == "AVAILABLE"
    assert expired.strict_pivots.pivots == ()
    assert len(full.trailing_extrema.window_sessions) == 20
    assert full.trailing_extrema.window_sessions[-1] == calendar.sessions[20].session


def test_ties_plateaus_and_assessed_exclusion(tmp_path):
    data = fixture()
    rows = data[3]
    rows[4].update(high="12", low="6")
    rows[5].update(high="12", low="6")
    rows[21].update(high="100", low="1")
    result = assess(tmp_path, data, 21)
    assert result.strict_pivots.pivots == ()
    assert result.strict_pivots.status == "AVAILABLE"
    assert [(e.price, e.origins) for e in result.trailing_extrema.extrema] == [
        (12, tuple(data[2].sessions[i].session for i in (4, 5))),
        (6, tuple(data[2].sessions[i].session for i in (4, 5))),
    ]


@pytest.mark.parametrize(
    ("values", "tolerance", "expected"),
    [
        (("10.00", "10.08", "10.16"), "0.10", (2, 1)),
        (("10.00", "10.20", "10.10"), "0.10", (2, 1)),
        (("10.00", "10.16", "10.09"), "0.10", (1, 2)),
        (("10.00", "10.09", "10.10", "10.11"), "0.10", (3, 1)),
        (("10.00", "10.00", "10.01"), "0", (2, 1)),
    ],
)
def test_exact_anchor_grouping(tmp_path, values, tolerance, expected):
    data = fixture()
    rows = data[3]
    for row in rows:
        row.update(high="9.5", low="8.5")
    for i, value in enumerate(values):
        rows[2 + i * 2].update(high=value, low=str(Decimal("18") - Decimal(value)))
    result = assess(tmp_path, data, 21, tolerance=tolerance)
    for side in ("high", "low"):
        groups = [g for g in result.strict_pivots.groups if g.side == side]
        assert tuple(g.touch_count for g in groups) == expected
        assert len({p.origin.session for g in groups for p in g.members}) == len(values)


@pytest.mark.parametrize("value", ["-0.1", "NaN", "Infinity", True, 0.1])
def test_invalid_tolerance(value):
    with pytest.raises(ValidationError):
        PriorLevelParameters(tolerance=value)


def test_quality_and_cutoff(tmp_path):
    data = fixture()
    rows = data[3]
    rows[5].pop("volume")
    assert assess(tmp_path / "volume", data, 21).strict_pivots.status == "AVAILABLE"
    at = data[2].sessions[20].closes_at + timedelta(minutes=59)
    early = assess(tmp_path / "early", data, 21, cutoff=at)
    assert "INPUT_NOT_YET_AVAILABLE" in early.strict_pivots.reasons
    rows[5]["high"] = "invalid"
    assert "INVALID_OHLC" in assess(tmp_path / "invalid", data, 21).strict_pivots.reasons


def test_replay_and_extension(tmp_path):
    data = fixture()
    rows = data[3]
    rows[5]["high"] = "12"
    original = assess(tmp_path / "original", data, 21)
    encoded = original.model_dump_json()
    restored = PriorLevelObservation.model_validate_json(encoded)
    assert (
        replay_prior_levels(
            restored, data[2], calculated_at=original.as_of + timedelta(days=1)
        ).semantic_bytes()
        == original.semantic_bytes()
    )
    extended = assess(tmp_path / "extended", data, 22)
    assert extended.identity != original.identity
    assert original.model_dump_json() == encoded
    altered = original.model_copy(
        update={"strict_pivots": original.strict_pivots.model_copy(update={"pivots": ()})}
    )
    with pytest.raises(ValueError, match="replay"):
        replay_prior_levels(altered, data[2], calculated_at=original.as_of)
    assert (
        subprocess.run(
            [
                sys.executable,
                "-c",
                "from stock_analyser.prior_levels import "
                "PriorLevelObservation, replay_prior_levels; "
                "import sys; sys.path.insert(0, 'tests'); "
                "from test_prior_levels import fixture; "
                "obs = PriorLevelObservation.model_validate_json(sys.stdin.read()); "
                "print(replay_prior_levels(obs, fixture()[2], calculated_at=obs.as_of).identity)",
            ],
            input=encoded,
            text=True,
            capture_output=True,
            check=True,
        ).stdout.strip()
        == original.identity
    )


def test_distinct_opposing_sides_and_regrouping(tmp_path):
    data = fixture()
    rows = data[3]
    # High pivots at indices 1, 3, 5. A later low pivot at the same
    # price is independent of the earlier high-side group.
    for i, price in ((1, "10.00"), (3, "10.08"), (5, "10.16")):
        rows[i]["high"] = price
    for i in (0, 2, 4, 6):
        rows[i]["high"] = "9.5"
    for i in (7, 8, 9):
        rows[i].update(open="11", close="11", high="12", low="10.5")
    rows[8]["low"] = "10.00"
    first = assess(tmp_path / "first", data, 21, tolerance="0.10")
    assert any(g.side == "high" and g.anchor_price == 10 for g in first.strict_pivots.groups)
    assert any(g.side == "low" and g.anchor_price == 10 for g in first.strict_pivots.groups)
    second = assess(tmp_path / "second", data, 22, tolerance="0.10")
    assert any(
        g.side == "high" and g.anchor_price == Decimal("10.08") and g.touch_count == 2
        for g in second.strict_pivots.groups
    )
    assert first.strict_pivots.groups != second.strict_pivots.groups


@pytest.mark.parametrize("kind", ["missing", "duplicate", "unpublished", "tampered"])
def test_input_failures(tmp_path, kind):
    data = fixture()
    rows = data[3]
    if kind == "missing":
        rows.pop(5)
    if kind == "duplicate":
        rows[5] = rows[4].copy()
    kwargs = {"publication_sessions": data[2].sessions[6:]} if kind == "unpublished" else {}
    result = assess(tmp_path, data, 21, **kwargs)
    if kind == "tampered":
        from pathlib import Path

        source = Path(result.snapshot.metadata.sources[0].reference)
        source.chmod(0o644)
        source.write_text("{}")
        with pytest.raises(ValueError):
            replay_prior_levels(result, data[2], calculated_at=result.as_of)
    else:
        assert result.strict_pivots.status == "UNAVAILABLE"
        assert result.strict_pivots.pivots == ()
        assert {
            "missing": "MISSING_SESSION",
            "duplicate": "DUPLICATE_SESSION",
            "unpublished": "PUBLICATION_UNVERIFIED",
        }[kind] in result.strict_pivots.reasons


def test_extended_snapshot_excludes_assessment_bar_and_keeps_archive(tmp_path):
    data = fixture()
    market, instrument, calendar, rows, route = data
    original = assess(tmp_path / "original", data, 21)
    from pathlib import Path

    paths = [
        Path(original.snapshot.reference),
        Path(original.snapshot.metadata.sources[0].reference),
    ]
    archived = {path: path.read_bytes() for path in paths}
    rows[21].update(high="100", low="1")
    later = assess(tmp_path / "extended", data, 22)
    view = observe_prior_levels(
        later.snapshot,
        later.series,
        later.provenance,
        calendar,
        calendar.sessions[21].session,
        as_of=later.as_of,
        calculated_at=later.as_of,
    )
    assert view.trailing_extrema.extrema == original.trailing_extrema.extrema
    assert view.strict_pivots.pivots == original.strict_pivots.pivots == ()
    assert view.snapshot.sha256 != original.snapshot.sha256
    assert all(path.read_bytes() == content for path, content in archived.items())
    assert (
        replay_prior_levels(original, calendar, calculated_at=later.as_of).semantic_bytes()
        == original.semantic_bytes()
    )


def test_left_context_is_independent_of_trailing_extrema(tmp_path):
    data = fixture()
    data[3][0]["high"] = "bad"
    result = assess(tmp_path, data, 21)
    assert result.trailing_extrema.status == "AVAILABLE"
    assert result.strict_pivots.status == "UNAVAILABLE"
    assert "INVALID_OHLC" in result.strict_pivots.reasons


@pytest.mark.parametrize(
    ("tolerance", "counts"), [("1e100000000", (3,)), ("1e-100000000", (2, 1)), ("0.10", (3,))]
)
def test_compact_extreme_tolerance_under_hostile_context(tmp_path, tolerance, counts):
    data = fixture()
    for index, high in ((2, "10.00"), (4, "10.00"), (6, "10.10")):
        data[3][index]["high"] = high
    for index in (1, 3, 5, 7):
        data[3][index]["high"] = "9.5"
    with localcontext() as context:
        context.prec = 1
        context.Emax = 1
        context.Emin = -1
        context.traps[Inexact] = True
        context.traps[Rounded] = True
        result = assess(tmp_path, data, 21, tolerance=tolerance)
        restored = PriorLevelObservation.model_validate_json(result.model_dump_json())
    assert tuple(g.touch_count for g in restored.strict_pivots.groups if g.side == "high") == counts


@pytest.mark.parametrize(
    "mutation",
    [
        "touch_count",
        "knowable",
        "extrema",
        "pivot_role",
        "group_anchor",
        "group_cutoff",
        "proof",
        "overlap",
        "parameters",
    ],
)
def test_restore_rejects_inconsistent_derived_evidence(tmp_path, mutation):
    data = fixture()
    data[3][5]["high"] = "12"
    data[3][10]["high"] = "12.08"
    original = assess(tmp_path, data, 21, tolerance="0.10")
    payload = original.model_dump(mode="json")
    pivots = payload["strict_pivots"]
    extrema = payload["trailing_extrema"]
    if mutation == "touch_count":
        pivots["groups"][0]["touch_count"] = -17
    elif mutation == "knowable":
        pivots["pivots"][0]["first_knowable_at"] = "1970-01-01T00:00:00Z"
    elif mutation == "extrema":
        extrema["extrema"] = []
    elif mutation == "pivot_role":
        pivots["pivots"][0]["left"] = pivots["pivots"][0]["right"]
    elif mutation == "group_anchor":
        pivots["groups"][0]["anchor_price"] = "12.08"
    elif mutation == "group_cutoff":
        pivots["groups"][0]["as_of"] = "1970-01-01T00:00:00Z"
    elif mutation == "proof":
        extrema["contributors"][0]["publication"] = None
        extrema["wicks"][0]["reference"]["publication"] = None
    elif mutation == "overlap":
        # Alter a non-extreme wick so the trailing component alone remains internally valid.
        extrema["wicks"][0]["high"] = "10.01"
    else:
        payload["series"]["parameters"]["tolerance"] = "0"
        payload["parameters_sha256"] = digest(payload["series"]["parameters"])
        payload["series_sha256"] = digest(payload["series"])
    with pytest.raises(ValidationError):
        PriorLevelObservation.model_validate(payload)


@pytest.mark.parametrize("creation_capitals", [0, 1])
def test_decimal_serialization_is_context_independent(tmp_path, creation_capitals):
    market, instrument, calendar, rows, route = fixture()
    instrument = instrument.model_copy(
        update={"price_increment": Decimal("2e-8"), "quantity_increment": Decimal("1e-7")}
    )
    # Numeric JSON (not just decimal strings) must give stable input-row hashes.
    rows[5].update(high="12", low=1e-8)
    rows[10].update(high="12.00000001", low=2e-8)
    rows[19].update(high="13", low="3e-8")
    data = market, instrument, calendar, rows, route
    with localcontext() as context:
        context.capitals = creation_capitals
        original = assess(
            tmp_path, data, 21, tolerance="1e-8", market_instrument=(market, instrument)
        )
        assert all(
            component.status == "AVAILABLE"
            for component in (
                original.trailing_extrema,
                original.strict_pivots,
                original.latest_confirmed_pivots,
            )
        )
        assert original.strict_pivots.wicks[5].low == Decimal("1e-8")
        assert any(pivot.price == Decimal("1e-8") for pivot in original.strict_pivots.pivots)
        encoded = original.model_dump_json()
        semantic = original.semantic_bytes()
        identity = original.identity
        series_identity = original.series.identity
        parameter_bytes = original.series.parameters.model_dump_json()
        component_bytes = original.strict_pivots.model_dump_json()
    with localcontext() as context:
        context.capitals = 1 - creation_capitals
        restored = PriorLevelObservation.model_validate_json(encoded)
        replay = replay_prior_levels(restored, calendar, calculated_at=original.calculated_at)
        assert restored.model_dump_json() == replay.model_dump_json() == encoded
        assert original.semantic_bytes() == replay.semantic_bytes() == semantic
        assert original.identity == replay.identity == identity
        assert original.series.identity == replay.series.identity == series_identity
        assert restored.series.parameters.model_dump_json() == parameter_bytes
        assert restored.strict_pivots.model_dump_json() == component_bytes
    assert "1E-8" in encoded and "2E-8" in encoded
    assert (
        subprocess.run(
            [
                sys.executable,
                "-c",
                "from stock_analyser.prior_levels import "
                "PriorLevelObservation, replay_prior_levels; "
                "import sys; sys.path.insert(0, 'tests'); "
                "from test_prior_levels import fixture; "
                "obs = PriorLevelObservation.model_validate_json(sys.stdin.read()); "
                "print(replay_prior_levels(obs, fixture()[2], calculated_at=obs.as_of).identity)",
            ],
            input=encoded,
            text=True,
            capture_output=True,
            check=True,
        ).stdout.strip()
        == identity
    )
