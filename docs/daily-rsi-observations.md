# Fixed-anchor daily RSI14 observations

Issue #55 approves a descriptive Wilder RSI14 over completed, split-adjusted
daily closes. `RSISpec` records the period, timeframe, price basis, units, and
formula, implementation, and arithmetic versions. The specification describes
the fixed-anchor calculation. Results from providers or charting applications
can differ when they use another initialization or rounding convention.

## Calculation and availability

Call `declare_rsi_series(..., anchor_session=...)` before inspecting prices or
outcomes. The anchor is the first expected exchange session and its close is the
reference for the first change. Moving the anchor changes the series identity.
The indicator uses every expected session from that reference close through
assessment.

For each change `close[t] − close[t−1]`, the gain is its positive part and the
loss is the magnitude of its negative part. Seed the gain and loss states with
the arithmetic means of the first 14 gains and losses, including zeros. This
takes 15 consecutive closes, with zero additional warm-up. Beginning with close
16, independently update each average as `((N − 1) × previous + current) / N`,
where `N = 14`.

Compute each seed, each update, and the final `100 × gain / (gain + loss)` as
an exact rational expression with a single round to 50 significant digits
using round-half-even. Updates use the previous canonical decimal state. The
final expression uses both canonical states directly.

Positive gain with zero loss yields 100. Zero gain with positive loss yields
0. Two zero states yield a null value and the reason `FLAT_NO_MOVEMENT`.
The zero states are retained through later flat closes. The first subsequent
move updates those states from the original anchor. A flat close after movement
decays each nonzero average by `(N − 1) / N`.

The first defined value is eligible on bar 15. The availability timestamp is
the latest scheduled close, retrieval time, or verified publication time
across the whole consumed prefix. Each must be at or before the assessment
cutoff. The shared fixed daily price evidence checks the exact session window,
source coverage, instrument and feed identity, split-price basis, valid OHLC,
and completion. Missing sessions, duplicates, invalid prices, and evidence
that arrives after the cutoff have explicit unavailability reasons. Later
good prices leave an earlier gap in place.

## Worked example

For an illustrative period of 3, the closes 10, 12, 11, 12 give the changes
+2, −1, +1. The mean gain is 1 and the mean loss is the canonical rounding of
1/3, giving RSI 75. Append a close of 11 and the change is −1. The gain
updates to approximately 2/3 and the loss to approximately 5/9. The new RSI is
approximately 600/11, or 54.54545.

## History and replay

Pass the `rsi_history_requirement` result to the existing history resolver to
collect daily evidence. It requests at least 15 split-adjusted bars and
expands to the full anchor-through-assessment prefix. Resolve weekly history
independently.

`observe_rsi` records the value, availability, or reason, the seed session and
canonical gain/loss states when seeded, and the ordered consumed-prefix hash.
It binds the specification, instrument, market configuration, feed, calendar,
session, cutoff, retained snapshot, and publication proofs. The shared
snapshot-bound price provenance also carries the split-adjustment revision and
its audit reference.

Retain the serialized `RSIObservation`, the snapshot and original sources,
and the calendar for offline `replay_rsi`. Replay authenticates the retained
inputs, recalculates the states and value, and compares the semantic record.
The calculation timestamp can advance during replay. Appending future rows
preserves the original value and consumed-prefix hash when the consumed
price and publication evidence is unchanged. The observation is bound to
its particular snapshot. Corrected rows or revised adjustment or publication
proofs produce a distinct consumed-prefix hash.
