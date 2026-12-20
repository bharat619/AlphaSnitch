# Prior-level observations, version 1

Issue #61 introduces descriptive split-adjusted daily wick references. Call
`declare_prior_level_series` and `observe_prior_levels` in
`stock_analyser.prior_levels` with a snapshot, snapshot-bound
`RollingPriceProvenance`, calendar, explicit assessment session t, cutoff and
calculation time. `PriorLevelParameters` defaults to exact zero tolerance in the
instrument's split-adjusted quote currency. Decimal, integer and decimal-string
tolerances are accepted if finite and nonnegative. No volume input is required.

The three independently available components are:

- `trailing_extrema`: exact maximum high and minimum low over the preceding
  twenty expected exchange sessions, with every attaining date retained.
- `strict_pivots`: the eligible confirmed individual high and low pivots and
  dated same-side groups. The eligible origin window is the preceding twenty
  expected exchange sessions. A complete group view requires twenty-one prior
  bars because the earliest eligible origin needs its left neighbor. The final
  preceding session cannot be an origin until its right neighbor completes.
- `latest_confirmed_pivots`: individual events from the last three preceding
  sessions. This independent component provides early confirmation evidence
  while the twenty-session universe is still warming up. An empty available
  component means no strict pivot qualified in the valid input window.

The assessment bar itself is excluded. Before or after its close, only input
bars through t−1 are used. A pivot high is strictly greater than both neighboring
highs, and a pivot low strictly less than both neighboring lows. Equality with
either neighbor prevents confirmation. Each pivot retains the left, origin and
right bar references, origin session and price, original right-bar close and
first knowable time. First knowable time is the maximum of the three contributing
bars' exchange closes, verified publications and source retrieval. The complete
view is available when all required bars are proven at the evaluation cutoff.

Groups are built in chronological origin order independently per side. A pivot
joins an anchor if its exact absolute price difference is at most the tolerance.
The nearest eligible anchor wins, with the earliest anchor breaking equal
distances. Anchors retain their original prices and origins. Each member counts
as one touch; one unique origin suffices. Crossings do not invalidate any origin.
Rebuild groups on each assessment from eligible origins, expiring an origin as
soon as it is outside the twenty expected sessions. Previously retained views
remain immutable. Trailing extrema use exact equality independently of group
tolerance; opposite pivot sides remain distinct even at equal price.

## Worked examples

For highs 10, 12, 11 and lows 8, 6, 7, the middle session is both a high pivot
at 12 and low pivot at 6. After the third close and sufficient publication and
retrieval proof, both become visible in the latest confirmed component for
session four. Their confirmation close remains session three's close, even if
the evidence is retrieved an hour later. Highs 10, 12, 12, 11 produce no strict
high pivot. Flat input produces an available empty pivot component once warmed
up. Repeated extrema retain both dates. With tolerance 0.10, chronological high
pivots 10.00, 10.08, 10.16 form two groups anchored at 10.00 and 10.16. A pivot
10.10 can join 10.00 exactly at the boundary; 10.11 cannot. Where 10.00 and 10.20
are existing anchors, 10.10 joins 10.00. The calculations use a bounded exact Decimal subtraction for price distances,
independent of the caller’s Decimal context. Even compact tolerances with very
large positive or negative exponents are compared directly as Decimals.

## Persistence and scope

The returned frozen contract serializes through `model_dump_json` and can be
restored with `PriorLevelObservation.model_validate_json`. Retained snapshot,
provenance, specification, parameters, series, row identities, wicks, roles and
available/evaluation/calculation times are explicit. `semantic_bytes()` and
`identity` include all assessment evidence except calculation-run time. Decimal
JSON strings use uppercase exponent notation consistently, including tolerance,
wick prices, instrument precision and numeric row-reference hashing, independent
of the calling process’s Decimal context.
`replay_prior_levels` authenticates retained source bytes and verifies equality
against a recalculation. Restoration also verifies derived extrema, strict pivots,
group membership, parameters and the consistency of retained proof across windows.
Corrected or extended snapshots have different lineage.
Availability reasons distinguish missing, duplicate, invalid and unproven inputs.
Known packet publication blockers continue to block; verified assertions are
bound to the exact snapshot. Calendar holidays are skipped by the expected
session schedule, missing sessions are not replaced with older observations.

The #43 prior-high and #47 technical qualification retain their existing exact
comparisons. This detector does not add a qualification condition, recommendation
or report/schema integration. Recommendation status remains `NOT_EVALUATED` in
technical qualification.

Run the worked fixtures and regression checks with the locked environment:

```sh
uv run --locked pytest -q tests/test_prior_levels.py tests/test_breakout_observations.py tests/test_breakout_qualification.py
uv run --locked ruff check src tests scripts
uv run --locked ruff format --check src tests scripts
```

The initial local verification passed 21 detector cases and the 120 existing
breakout observation and qualification cases, including strict high-equality
failure. The shared input-window regression passed 170 indicator, SMA, ROC,
stochastic and Bollinger cases. Lint, formatting and whitespace checks passed.
