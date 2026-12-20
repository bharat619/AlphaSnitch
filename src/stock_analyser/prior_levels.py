"""Versioned trailing extrema and strict wick pivots over retained daily evidence."""

import hashlib
from datetime import date, datetime
from decimal import Decimal, localcontext
from typing import Annotated, Literal, Self

from pydantic import (
    AwareDatetime,
    Field,
    PlainSerializer,
    TypeAdapter,
    field_validator,
    model_serializer,
    model_validator,
)

from stock_analyser.cache import digest
from stock_analyser.calendars import SessionCalendar
from stock_analyser.collection import encode
from stock_analyser.contracts import Contract, FeedCoverage, Instrument, MarketContext, Text
from stock_analyser.indicators import (
    BarReference,
    PriorLevelSpec,
    RollingPriceProvenance,
    RollingPriceSeries,
    _bounded_price_operand,
    _decimal_context,
    _observation_inputs,
    _ObservationInputs,
)
from stock_analyser.persistence.records import SnapshotReference


def _canonical_decimal(value: Decimal) -> str:
    with localcontext(_decimal_context()):
        return str(value)


Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
ExactDecimal = Annotated[
    Decimal, PlainSerializer(_canonical_decimal, return_type=str, when_used="json")
]
Price = Annotated[ExactDecimal, Field(gt=0, allow_inf_nan=False)]
Side = Literal["high", "low"]


class PriorLevelParameters(Contract):
    tolerance: Annotated[ExactDecimal, Field(ge=0, allow_inf_nan=False)] = Decimal(0)
    tolerance_units: Literal["split_adjusted_quote_currency"] = "split_adjusted_quote_currency"
    grouping_version: Literal["fixed-earliest-anchor-1"] = "fixed-earliest-anchor-1"
    left_bars: Literal[1] = 1
    right_bars: Literal[1] = 1
    minimum_touches: Literal[1] = 1

    @field_validator("tolerance", mode="before")
    @classmethod
    def exact_tolerance(cls, value):
        if isinstance(value, (bool, float)):
            raise ValueError("Tolerance must be an exact decimal, integer or decimal string")
        return value


class PriorLevelSeries(RollingPriceSeries):
    parameters: PriorLevelParameters = PriorLevelParameters()

    @model_serializer(mode="wrap", when_used="json")
    def canonical_json(self, handler):
        # The inherited series identity includes instrument precision fields.
        with localcontext(_decimal_context()):
            return handler(self)


def declare_prior_level_series(
    instrument: Instrument,
    market: MarketContext,
    provider: str,
    feed: FeedCoverage,
    calendar: SessionCalendar,
    parameters: PriorLevelParameters | None = None,
) -> PriorLevelSeries:
    return PriorLevelSeries(
        instrument=instrument,
        market=market,
        provider=provider,
        feed=feed,
        calendar_data_version=calendar.data_version(market, instrument.venue),
        parameters=parameters or PriorLevelParameters(),
    )


class WickInput(Contract):
    reference: BarReference
    high: Price
    low: Price


class TrailingExtremum(Contract):
    side: Side
    price: Price
    origins: tuple[date, ...]


class Pivot(Contract):
    side: Side
    price: Price
    left: BarReference
    origin: BarReference
    right: BarReference
    confirmation_close: AwareDatetime
    first_knowable_at: AwareDatetime


class PivotGroup(Contract):
    side: Side
    anchor_price: Price
    anchor_session: date
    members: tuple[Pivot, ...]
    touch_count: Annotated[int, Field(strict=True, gt=0)]
    assessed_session: date
    as_of: AwareDatetime

    @model_validator(mode="after")
    def consistent(self) -> Self:
        sessions = tuple(member.origin.session for member in self.members)
        if (
            self.touch_count != len(self.members)
            or not self.members
            or sessions != tuple(sorted(set(sessions)))
            or self.anchor_session != sessions[0]
            or self.anchor_price != self.members[0].price
            or any(
                member.side != self.side
                or member.first_knowable_at > self.as_of
                or member.right.session >= self.assessed_session
                for member in self.members
            )
        ):
            raise ValueError("Pivot group members differ from the stated anchor, touches or cutoff")
        return self


class PriorLevelComponent(Contract):
    specification: PriorLevelSpec
    specification_sha256: Hash
    window_sessions: tuple[date, ...]
    contributors: tuple[BarReference, ...]
    wicks: tuple[WickInput, ...] = ()
    extrema: tuple[TrailingExtremum, ...] = ()
    pivots: tuple[Pivot, ...] = ()
    groups: tuple[PivotGroup, ...] = ()
    status: Literal["AVAILABLE", "UNAVAILABLE"]
    available_at: AwareDatetime | None = None
    reasons: tuple[Text, ...] = ()

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.specification_sha256 != digest(self.specification.model_dump(mode="json")):
            raise ValueError("Prior-level specification hash mismatch")
        if self.status == "AVAILABLE":
            if self.reasons or self.available_at is None or not self.wicks:
                raise ValueError("Available prior-level window requires proven inputs")
            if (
                len(self.window_sessions) != self.specification.history_requirement.required_bars
                or self.window_sessions != tuple(sorted(set(self.window_sessions)))
                or tuple(wick.reference for wick in self.wicks) != self.contributors
                or tuple(ref.session for ref in self.contributors) != self.window_sessions
                or max(ref.first_proven_at for ref in self.contributors) != self.available_at
            ):
                raise ValueError("Inconsistent prior-level window")
            for wick in self.wicks:
                ref = wick.reference
                if (
                    wick.high < wick.low
                    or not all(
                        _bounded_price_operand(price, self.specification)
                        for price in (wick.high, wick.low)
                    )
                    or ref.publication is None
                    or ref.publication.session != ref.session
                    or ref.publication.verified_at is None
                    or ref.publication.verified_at < ref.closes_at
                    or ref.retrieved_at < ref.closes_at
                    or ref.first_proven_at
                    != max(ref.closes_at, ref.retrieved_at, ref.publication.verified_at)
                ):
                    raise ValueError("Invalid retained wick or publication proof")
            feature = self.specification.feature_id
            if feature == "trailing_extrema":
                if self.extrema != _extrema(self.wicks) or self.pivots or self.groups:
                    raise ValueError("Trailing extrema differ from retained wicks")
            elif (
                self.extrema
                or self.pivots != _pivots(self.wicks)
                or (feature == "latest_confirmed_pivots" and self.groups)
            ):
                raise ValueError("Strict pivot evidence differs from retained wicks")
            if feature == "strict_pivots":
                members = tuple(member for group in self.groups for member in group.members)
                if len(members) != len(self.pivots) or any(
                    members.count(pivot) != 1 for pivot in self.pivots
                ):
                    raise ValueError("Pivot groups must partition the eligible pivots")
        elif (
            not self.reasons
            or self.available_at is not None
            or any((self.wicks, self.extrema, self.pivots, self.groups))
        ):
            raise ValueError("Unavailable prior-level window requires reasons and no outputs")
        return self


class PriorLevelObservation(Contract):
    series: PriorLevelSeries
    series_sha256: Hash
    parameters_sha256: Hash
    snapshot: SnapshotReference
    provenance: RollingPriceProvenance
    provenance_sha256: Hash
    calendar_data_version: Text
    observed_session: date
    as_of: AwareDatetime
    calculated_at: AwareDatetime
    trailing_extrema: PriorLevelComponent
    strict_pivots: PriorLevelComponent
    latest_confirmed_pivots: PriorLevelComponent

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.series_sha256 != self.series.identity:
            raise ValueError("Prior-level series hash mismatch")
        if self.parameters_sha256 != digest(self.series.parameters.model_dump(mode="json")):
            raise ValueError("Prior-level parameter hash mismatch")
        if self.provenance_sha256 != digest(self.provenance.model_dump(mode="json")):
            raise ValueError("Prior-level provenance hash mismatch")
        if self.calculated_at < self.as_of:
            raise ValueError("Calculation precedes cutoff")
        publications = {proof.session: proof for proof in self.provenance.publications}
        metadata = self.snapshot.metadata
        sources = {(source.sha256, source.retrieved_at): source for source in metadata.sources}
        available_windows: list[tuple[WickInput, ...]] = []
        for name in ("trailing_extrema", "strict_pivots", "latest_confirmed_pivots"):
            part = getattr(self, name)
            if part.specification.feature_id != name:
                raise ValueError("Prior-level component specification mismatch")
            if part.status != "AVAILABLE":
                continue
            if (
                part.available_at > self.as_of
                or part.window_sessions[-1] >= self.observed_session
                or not self.series.matches(metadata)
                or metadata.timeframe != part.specification.timeframe
                or metadata.adjustment != part.specification.price_basis
                or self.provenance.snapshot_sha256 != self.snapshot.sha256
                or self.calendar_data_version != self.series.calendar_data_version
            ):
                raise ValueError("Incompatible prior-level evidence")
            row_identities = set()
            for ref in part.contributors:
                source = sources.get((ref.source_sha256, ref.retrieved_at))
                row_identity = (ref.source_sha256, ref.source_row)
                if (
                    ref.publication != publications.get(ref.session)
                    or source is None
                    or source.session_start is None
                    or source.session_end is None
                    or not source.session_start <= ref.session <= source.session_end
                    or ref.source_row < 0
                    or row_identity in row_identities
                ):
                    raise ValueError("Prior-level contributor differs from retained provenance")
                row_identities.add(row_identity)
            if name == "strict_pivots" and part.groups != _groups(
                part.pivots, self.series.parameters.tolerance, self.observed_session, self.as_of
            ):
                raise ValueError("Pivot groups differ from retained pivots and parameters")
            for previous in available_windows:
                common = min(len(previous), len(part.wicks))
                if previous[-common:] != part.wicks[-common:]:
                    raise ValueError("Prior-level windows disagree on common trailing evidence")
            available_windows.append(part.wicks)
        return self

    @model_serializer(mode="wrap", when_used="json")
    def canonical_json(self, handler):
        # Snapshot metadata also embeds the instrument, including precision fields.
        with localcontext(_decimal_context()):
            return handler(self)

    def semantic_bytes(self) -> bytes:
        return encode(self.model_dump(mode="json", exclude={"calculated_at"}))

    @property
    def identity(self) -> str:
        return hashlib.sha256(self.semantic_bytes()).hexdigest()


def _wicks(inputs: _ObservationInputs) -> tuple[WickInput, ...]:
    return tuple(
        WickInput(
            reference=ref, high=inputs.prices[ref.session].high, low=inputs.prices[ref.session].low
        )
        for ref in inputs.contributors
    )


def _extrema(wicks: tuple[WickInput, ...]) -> tuple[TrailingExtremum, ...]:
    high = max(wick.high for wick in wicks)
    low = min(wick.low for wick in wicks)
    return (
        TrailingExtremum(
            side="high",
            price=high,
            origins=tuple(w.reference.session for w in wicks if w.high == high),
        ),
        TrailingExtremum(
            side="low", price=low, origins=tuple(w.reference.session for w in wicks if w.low == low)
        ),
    )


def _pivots(wicks: tuple[WickInput, ...]) -> tuple[Pivot, ...]:
    pivots = []
    for left, origin, right in zip(wicks, wicks[1:], wicks[2:], strict=False):
        for side, qualifies in (
            ("high", origin.high > max(left.high, right.high)),
            ("low", origin.low < min(left.low, right.low)),
        ):
            if qualifies:
                pivots.append(
                    Pivot(
                        side=side,
                        price=getattr(origin, side),
                        left=left.reference,
                        origin=origin.reference,
                        right=right.reference,
                        confirmation_close=right.reference.closes_at,
                        first_knowable_at=max(
                            w.reference.first_proven_at for w in (left, origin, right)
                        ),
                    )
                )
    return tuple(pivots)


def _groups(
    pivots: tuple[Pivot, ...], tolerance: Decimal, session: date, as_of: datetime
) -> tuple[PivotGroup, ...]:
    groups: list[list[Pivot]] = []
    for pivot in pivots:
        eligible = []
        for index, members in enumerate(groups):
            anchor = members[0]
            if pivot.side != anchor.side:
                continue
            # Validated prices have at most 200 digits and exponent magnitude 200.
            # Their subtraction needs at most 600 digits, independent of tolerance.
            with localcontext(_decimal_context(600)):
                distance = (pivot.price - anchor.price).copy_abs()
            if distance <= tolerance:
                eligible.append((distance, anchor.origin.session, index))
        if eligible:
            groups[min(eligible)[2]].append(pivot)
        else:
            groups.append([pivot])
    return tuple(
        PivotGroup(
            side=members[0].side,
            anchor_price=members[0].price,
            anchor_session=members[0].origin.session,
            members=tuple(members),
            touch_count=len(members),
            assessed_session=session,
            as_of=as_of,
        )
        for members in groups
    )


def observe_prior_levels(
    snapshot: SnapshotReference,
    series: PriorLevelSeries,
    provenance: RollingPriceProvenance,
    calendar: SessionCalendar,
    observed_session: date,
    *,
    as_of: datetime,
    calculated_at: datetime,
) -> PriorLevelObservation:
    """Evaluate prior windows ending at the session immediately before assessment."""
    as_of = TypeAdapter(AwareDatetime).validate_python(as_of)
    calculated_at = TypeAdapter(AwareDatetime).validate_python(calculated_at)
    parts = {}
    for feature in ("trailing_extrema", "strict_pivots", "latest_confirmed_pivots"):
        spec = PriorLevelSpec(feature_id=feature)
        # Raw numeric JSON fields are parsed to Decimal by the shared validator.
        # Keep their row-reference hashes canonical without changing older detectors.
        with localcontext(_decimal_context()):
            inputs = _observation_inputs(
                snapshot, spec, provenance, calendar, observed_session, as_of=as_of
            )
        reasons = inputs.reasons
        if not series.matches(snapshot.metadata):
            reasons.append("INCOMPATIBLE_SERIES_IDENTITY")
        if inputs.calendar_data_version != series.calendar_data_version:
            reasons.append("INCOMPATIBLE_CALENDAR_VERSION")
        wicks = extrema = pivots = groups = ()
        if not reasons:
            wicks = _wicks(inputs)
            if feature == "trailing_extrema":
                extrema = _extrema(wicks)
            else:
                pivots = _pivots(wicks)
                if feature == "strict_pivots":
                    groups = _groups(pivots, series.parameters.tolerance, observed_session, as_of)
        parts[feature] = PriorLevelComponent(
            specification=spec,
            specification_sha256=digest(spec.model_dump(mode="json")),
            window_sessions=inputs.window_sessions,
            contributors=inputs.contributors,
            wicks=wicks,
            extrema=extrema,
            pivots=pivots,
            groups=groups,
            status="UNAVAILABLE" if reasons else "AVAILABLE",
            reasons=tuple(dict.fromkeys(reasons)),
            available_at=None if reasons else inputs.available_at,
        )
    return PriorLevelObservation(
        series=series,
        series_sha256=series.identity,
        parameters_sha256=digest(series.parameters.model_dump(mode="json")),
        snapshot=snapshot,
        provenance=provenance,
        provenance_sha256=digest(provenance.model_dump(mode="json")),
        calendar_data_version=inputs.calendar_data_version,
        observed_session=observed_session,
        as_of=as_of,
        calculated_at=calculated_at,
        **parts,
    )


def replay_prior_levels(
    observation: PriorLevelObservation, calendar: SessionCalendar, *, calculated_at: datetime
) -> PriorLevelObservation:
    replay = observe_prior_levels(
        observation.snapshot,
        observation.series,
        observation.provenance,
        calendar,
        observation.observed_session,
        as_of=observation.as_of,
        calculated_at=calculated_at,
    )
    if replay.semantic_bytes() != observation.semantic_bytes():
        raise ValueError("Prior-level observation differs from authenticated evidence replay")
    return replay
