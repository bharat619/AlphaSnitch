# Causal reversal observations, version 1

`stock_analyser.reversal.observe_reversal(snapshot, series, provenance, calendar,
origin_session, through_session, direction, as_of=..., calculated_at=...)` returns
an immutable `ReversalObservation`. `ReversalSeries` declares the existing rolling
price identity (instrument, market, provider, feed and calendar data version).
Use `RollingPriceProvenance` bound to the snapshot SHA-256, with the adjustment
revision, audit reference and per-session verified publication evidence. Direction
is explicitly `bullish` or `bearish`. Both the origin and the through-session
must be expected sessions, with the assessment through-session completed by as-of.

The versioned rule `causal-reversal-1` uses three immediately preceding, strictly
descending closes and an origin wick strictly below the preceding low for a
bullish candidate. Bearish candidates mirror the rule: three strictly rising
closes and a wick strictly above the preceding high. Four valid expected daily
bars are needed to determine candidate formation. A failed strict trend or wick
returns `NO_CANDIDATE` with the reason. Missing, invalid, duplicated, late or
unproven indispensable evidence returns `UNAVAILABLE`.

After formation, on each of the next three expected sessions in sequence:

1. An extreme touch or crossing invalidates the candidate (low <= origin low for
   bullish, high >= origin high for bearish). This rule has priority over a
   same-session confirming close.
2. An origin wick held strictly on the first right-hand session establishes a
   strict pivot with the origin date, right-hand confirmation close and first
   proven knowledge time, matching the prior-level pivot convention.
3. A close strictly across the origin's opposite wick confirms the reversal
   (close > origin high for bullish, close < origin low for bearish). This can
   happen on the first right-hand session.
4. If still pending at the third expected follow-up session, expire. Equality
   with the confirmation threshold remains pending until expiry.

A `CANDIDATE` exists at the origin, `PENDING` after a valid follow-up with no
terminal event, and `INVALIDATED`, `CONFIRMED` or `EXPIRED` at the earliest terminal
follow-up. Each origin is evaluated independently, including overlapping origins.
Later rows beyond a terminal event do not contribute, so missing later rows
cannot erase a terminal state. The entire snapshot is authenticated first, and
packet-wide errors still apply. Missing bars cannot be replaced with older
sessions. Calendar holidays count as closed days and shortened completed sessions
are valid. Evidence is split-adjusted daily OHLC; volume is irrelevant.

## Worked example

For three prior closes 12, 11, 10 with the last low 9, the origin O has low 8,
high 11 and close 9. The following table shows individually assessable cutoffs.

| Expected session | Low | High | Close | Decision |
| --- | ---: | ---: | ---: | --- |
| O | 8 | 11 | 9 | CANDIDATE |
| O+1 | 8.5 | 11 | 11 | PENDING (strict low pivot established) |
| O+2 | 9 | 12 | 11.5 | CONFIRMED |

Alternatively, an O+2 low of 8 invalidates even if its close is 11.5. With all
follow-up lows above 8 and closes at or below 11, the candidate expires at O+3.
A close of 12 on O+4 cannot revive it. A bearish example reflects every price
around a common center, exchanging highs and lows; the state transitions mirror
these outcomes. An overlapping origin has its own three-close context and deadline.

## Retention and reproducibility

Each assessed prefix has a `ReversalSpec` with `followup_sessions` 0–3 and hence
4–7 expected bars. For available results the observation retains source row
references/hashes, exact OHLC, window sessions, threshold and extreme, the strict
pivot (when known), decision event date and close, and the first time all required
inputs were proven. The latter is bounded by exchange close, source retrieval
and verified publication. The snapshot/provenance, series and specification
hashes, calendar version, origin, through-session, as-of and calculation timestamp
are retained. Unavailable results retain the attempted prefix, input references
and reasons. The snapshot remains the authenticated evidence for that prefix.

Prices and comparisons use exact finite Decimal values, with up to 200 coefficient
digits and absolute stored exponent at most 200, consistent with prior levels.
Outside these bounds the observation is unavailable with `NUMERIC_RESOURCE_LIMIT`.
No tolerance, rounding or ambient decimal settings enter the comparisons.
JSON decimal strings, instrument precision and raw-row hashes use canonical
capitalization. The archive `identity` is SHA-256 of `semantic_bytes()`, excluding
only `calculated_at`. `replay_reversal(observation, calendar, calculated_at=...)`
re-evaluates the retained snapshot and rejects differences. A new corrected
snapshot yields a new archive without rewriting earlier candidate or terminal
observations. The retained history floor comes from the snapshot's calendar
resolution policy, including explicitly supported pre-1990 sessions.

This is descriptive technical analysis. The observation has no recommendation
or ledger mutation entry points. Existing report recommendation status remains
`NOT_EVALUATED`, including when an existing position is open.

Run the focused tests with locked dependencies:

```sh
uv run --locked pytest -q tests/test_reversal.py tests/test_prior_levels.py tests/test_sma_observations.py tests/test_breakout_observations.py tests/test_breakout_qualification.py
```

With a disposable PostgreSQL test URL, also run:

```sh
uv run --locked pytest -q tests/test_persistence.py::test_causal_reversal_does_not_change_ledger_or_report
```
