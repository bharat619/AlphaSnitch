# Fixed-anchor daily EMA observations

`EMASpec` declares the daily EMA formula, implementation and numeric versions.
The input is a completed split-adjusted close and the output is in the
instrument's quote currency per share. `daily_ema_specs()` supplies periods 20,
50, 100 and 200. Call `EMASpec(period=12)` or `EMASpec(period=26)` for other
periods. A period must be an explicit positive integer.

## Seed, recurrence and publication

Declare the series with `declare_ema_series(..., anchor_session=...)` using
an expected exchange session as the first input. Choose the start before
inspecting outcomes. All periods can share that first input session. The
assessment can advance without moving the anchor. A different anchor defines a
different series and can change the EMA even when the recent closes match.

For period *N*, the seed is the arithmetic mean of the first *N* consecutive
completed closes starting at the anchor. For each later close, the next state is
`previous + (2 / (N + 1)) * (close - previous)`. The seed and each update use an
exact rational expression rounded once to 50 significant decimal digits with
round-half-even, using the same numeric convention as ATR. Each new update uses
the preceding canonical state. Process-wide Decimal settings and display
rounding do not enter the calculation. The pure `canonical_ema` helper accepts
signed finite Decimal inputs, including zero, for reuse with derived values.
It scales extreme magnitudes before exact arithmetic. For periods greater than
one, a span of more than 10,000 decimal places between the highest adjusted
exponent and lowest stored exponent among nonzero inputs raises `ValueError`.
The span limit bounds the integer calculation and does not depend on the
absolute magnitude of similarly scaled inputs.

The seed is computable on bar *N*, with zero extra warm-up bars. It is first
publishable when the exchange session has closed and there is retained
retrieval and verified publication evidence for every input. The latest of
those times is `available_at`. Fewer than *N* expected sessions gives
`INSUFFICIENT_SEED_HISTORY`, with no EMA value. The daily evidence path requires
valid positive OHLC throughout the consumed window and does not require volume.
Version 1 bounds the span to 150 years and 25,000 expected sessions, and bounds
each input price to 200 coefficient digits and a Decimal exponent from −200 to
200. An exceeded limit produces explicit unavailability.

## History and retained evidence

`EMASpec.history_requirement` declares *N* minimum daily split-adjusted bars.
`ema_history_requirement` expands the request to cover the entire anchor
through assessment span as it grows. The declared anchor is the inclusive
lower bound, including for historical series before 1990. Weekly history is
resolved independently. The engine checks the ordered labels against the declared calendar data version
and uses the shared daily price evidence checks for each expected session.
Weekends and exchange holidays do not introduce gaps. Shortened sessions are
eligible once complete. Missing or duplicate expected sessions block the
result. Each consumed session must fall within its retained source's declared
coverage and use the provider symbol effective for that instrument and session.
Older or future raw rows do not enter the recurrence. The discontinuity heuristic
compares each open to the previous expected close inside the consumed window,
including when a row lacks volume. Within-window discontinuities, unsupported
inputs, uncertain availability and packet-wide blockers yield explicit reasons.
Broken snapshot hash chains raise an integrity error.

The observation identifies the instrument, market configuration, provider,
feed, calendar version, formula, period, anchor, assessed session and cutoff.
`EMAProvenance` binds the split-adjustment revision, its audit reference, and
publication evidence to the retained snapshot. The shared price proof binds
every contributor to its source and row hashes, expected session and
availability. The consumed-prefix digest identifies the ordered inputs and
their publication and adjustment lineage. A snapshot with added rows can have
a new observation identity while preserving the original prefix and value.

A corrected snapshot is evaluated from the same anchor. It has a distinct
observation identity, and the original snapshot and observation remain
available for replay. Pass a retained `EMAObservation` and its calendar to
`replay_ema` to authenticate the original result offline. Replay uses the
original cutoff. The time of the replay is recorded separately and does not
change the observation's semantic identity. EMA observations are descriptive.

## Worked example

Each column assumes evidence is available for the assessed session. The anchor
is the first bar in all three cases.

| Bar | Original close | EMA(3) | First close corrected to 4 | Fourth close corrected to 6 |
| --- | ---: | ---: | ---: | ---: |
| 1 | 1 | Unavailable | Unavailable | Unavailable |
| 2 | 2 | Unavailable | Unavailable | Unavailable |
| 3 | 3 | 2 | 3 | 2 |
| 4 | 4 | 3 | 3.5 | 4 |

At bar 3, the original seed is `(1 + 2 + 3) / 3 = 2`. At bar 4, the
smoothing factor is `2 / (3 + 1) = 0.5`, so `2 + 0.5 * (4 - 2) = 3`.
The corrected results are publishable once their corrected evidence is
available. The original retained observation still replays to 3.

Run the focused checks from an installed checkout.

```sh
uv run --locked pytest -q tests/test_ema_observations.py tests/test_indicator_contracts.py tests/test_sma_observations.py tests/test_atr_observations.py tests/test_breakout_observations.py tests/test_breakout_qualification.py tests/test_weekly_context.py tests/test_calendars.py
```
