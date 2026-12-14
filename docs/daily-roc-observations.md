# Rolling daily rate of change

`ROCSpec()` declares a descriptive 10-interval observation in percent. For an
explicit assessment session `t`, rate of change is
`100 × (close[t] / close[t−N] − 1)`. The two closes are `N` exchange-session
intervals apart. Production uses 11 completed split-adjusted daily closes,
including both endpoints, with zero extra warm-up.

The calendar resolves the expected sessions ending at `t` using the retained
snapshot’s history floor. Weekends and exchange holidays contribute no inputs.
Each expected session needs exactly one supported, valid bar with a proven
availability timestamp at or before the cutoff. Interior closes establish
continuity. The calculation itself uses the two endpoints. A gap or duplicate
blocks the observation while that session is in the window. The first
subsequent complete window can publish. The series has no lifetime anchor and
the daily history requirement is independent of weekly history.

## Worked example

With `ROCSpec(period=2)`, three consecutive completed closes establish two
exchange-session intervals.

| Completed closes | Calculation | Display |
| --- | --- | ---: |
| 100 → 105 → 110 | 100 × (110 ÷ 100 − 1) | +10.00% |
| 100 → 105 → 90 | 100 × (90 ÷ 100 − 1) | −10.00% |
| 100 → 105 → 100 | 100 × (100 ÷ 100 − 1) | 0.00% |

The versioned arithmetic uses the exact rational expression. It rounds the
canonical value once to 50 significant decimal digits using round-half-even.
The signed display rounds independently from the exact result to two decimal
places with the same rule. A displayed amount rounded to zero is `0.00%`.
An authenticated starting close of zero produces `ZERO_DENOMINATOR` and no
value. The shared positive OHLC validation applies to every input. Price
operands are bounded to 200 coefficient digits and absolute Decimal exponent
200. A missing or invalid volume field alone leaves ROC available.

## Observation and evidence

Use `declare_roc_series` to bind the instrument, provider, market configuration,
feed, calendar data version and specification. Pass
`series.specification.history_requirement` to the normal daily history
resolver. With a retained snapshot and a `ROCProvenance` containing its split
revision, audit reference and publication proofs, call `observe_roc` with the
explicit assessment session and cutoff.

The result retains the expected sessions, source and row identities,
publication proofs and first-proven timestamps. `start_reference` and
`end_reference` identify the endpoints in the contributor records. The
available result includes both endpoint closes. Its availability is the latest
of close, retrieval and verified publication across the whole window. If
inputs are missing, duplicated, unsupported, invalid, unverified or late, the
result is unavailable and lists the reasons.

Store the serialized `ROCObservation` and retain its snapshot and original
sources. `replay_roc` authenticates the retained chain against its hashes,
recalculates the result and compares the full semantic record. The calculation
timestamp can advance during replay. Future appends preserve the historical
value and consumed-window hash when the consumed rows, proofs and availability
are identical. The full observation identity still binds its particular
snapshot. A corrected endpoint, corrected interior row, or new adjustment
revision or proof changes the consumed-window identity while the original
remains reproducible.

The observation is descriptive. It has no strategy thresholds or
recommendation role.

```sh
uv run --locked pytest -q tests/test_roc_observations.py
```
