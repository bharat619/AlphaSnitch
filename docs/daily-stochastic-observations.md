# Daily slow stochastic oscillator

`daily_stochastic_specs()` declares three informational components on a
0–100 scale. They use completed, split-adjusted daily price bars. The
calendar counts exchange sessions, so weekends and holidays contribute no
bars. Daily and weekly history resolve independently.

| Component | Calculation | Minimum consecutive sessions |
| --- | --- | ---: |
| `stochastic_raw_k` | 100 × (assessed close − lowest low) ÷ (highest high − lowest low), using 14 sessions including the assessed session | 14 |
| `stochastic_slow_k` | Arithmetic mean of three consecutive raw %K values, including the current raw %K | 16 |
| `stochastic_slow_d` | Arithmetic mean of three consecutive slow %K values, including the current slow %K | 18 |

Each component resolves its own trailing window, with zero extra warm-up.
If an older input falls outside a shorter window, it cannot prevent the
shorter component from publishing. A positive range permits both endpoints
of the scale. A close at the lowest low gives 0, and a close at the highest
high gives 100. Equal extrema make raw %K unavailable with `ZERO_RANGE`.
A dependent smoothing window remains unavailable with that reason for as
long as one of its required values is unavailable for zero range. Each
smoothing calculation requires all three consecutive operands.

The formula version is `daily-stochastic-14-3-3-1` and the implementation
version is `daily-stochastic-1`. Calculations use exact rational arithmetic
and round each stage to 50 significant decimal digits, ties to even. Both
means use the canonical rounded values of their immediate operands.

## Approved worked example

All 18 bars open at 15, with high 20 and low 10. Bars 1–13 close at 15.
The 14th close is 18, so the first raw %K is 100 × (18 − 10) ÷ (20 − 10) = 80.

| Session | Close | Raw %K | Slow %K | Slow %D |
| ---: | ---: | ---: | ---: | ---: |
| 13 | 15 | — | — | — |
| 14 | 18 | 80 | — | — |
| 15 | 15 | 50 | — | — |
| 16 | 12 | 20 | 50 | — |
| 17 | 12 | 20 | 30 | — |
| 18 | 18 | 80 | 40 | 40 |

Slow %K on bar 16 averages 80, 50, and 20. Slow %D on bar 18 averages
50, 30, and 40. Each dash marks a component whose required session window
has yet to complete.

## Assessment and replay

Use `declare_stochastic_series` to bind the instrument, market configuration,
provider, feed, specifications, and calendar version. Each specification
provides its own `history_requirement` for the existing history resolver.
Call `observe_stochastic` with a retained snapshot, `StochasticProvenance`,
the calendar, an assessment session, and an explicit cutoff. The provenance
identifies the split-adjustment revision and audit reference and carries
the contributing session publication proofs.

Each expected session requires one authenticated, valid bar in source order.
The price checks use OHLC and continuity. Volume is immaterial. Missing
or duplicate sessions, an unsupported basis, invalid bar or series identity,
and unresolved publication or retrieval timing produce explicit reasons.
A component is available at the latest close, source retrieval, or
verified publication timestamp across its contributing bars. A timestamp
equal to the cutoff is eligible.

Each result records its window and original row references and hashes.
It also records the raw extrema, closes, and ordered operands used for
smoothing when the price window is valid. The consumed-window hash binds
the specification, cutoff, ordered row identities, and contributing proofs
and adjustment revision. Appending rows outside the consumed windows
preserves these hashes if the contributing rows and their availability
evidence stay identical. The full observation identity also binds the
snapshot and its source chain. Correcting a consumed row or revising a
contributing proof changes the evidence identity even when all three
numeric values are unchanged.

Retain the serialized observation, snapshot and original sources.
`replay_stochastic` authenticates the retained inputs, recalculates with the
compatible calendar, and compares the semantic record. Replay can use a
new calculation timestamp. The stochastic components are descriptive and
have no role in the `daily-breakout-1` gate decisions or recommendation.

```sh
uv run --locked pytest -q tests/test_stochastic_observations.py
```
