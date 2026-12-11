# Fixed-anchor daily MACD observations

Issue #56 approves a signed 12/26/9 MACD over completed, split-adjusted daily
closes. `daily_macd_specs()` declares the `macd`, `macd_signal`, and
`macd_histogram` features. Each specification records its daily timeframe,
split price basis, quote currency per share, periods, and formula,
implementation, and arithmetic versions. All three observations are descriptive.

## Calculation and first availability

Call `declare_macd_series(..., anchor_session=...)` before inspecting outcomes.
The anchor is the first expected exchange session for both close EMAs. Each EMA
starts with the arithmetic mean of its first *N* consecutive values. Later
updates use `previous + (2 / (N + 1)) × (input − previous)`. The seed and each
update use an exact rational expression rounded once to 50 significant decimal
digits with round-half-even. Each subsequent update uses the previous
canonical value. Each difference is also rounded once, with the same rule.

| Component | Calculation | First eligible bar |
| --- | --- | ---: |
| MACD line | EMA12 of closes minus EMA26 of closes | 26 |
| Signal line | EMA9 of consecutive canonical MACD line values | 34 |
| Histogram | MACD line minus signal line | 34 |

Extra warm-up is zero. Bar 26 supplies the first signal input, including the
slow EMA seed on that bar. The signal seed is the mean of MACD values from
bars 26 through 34 inclusive. Bars 26 through 33 can publish only the MACD
line. Bar 35 supplies the first recursive update of the signal. Zero is a
valid value for each component.

All expected sessions from the anchor through assessment must have exactly one
supported input available at the cutoff. The shared EMA evidence path checks
valid positive OHLC, completed closes, split adjustment and instrument identity,
point-in-time retrieval, and verified publication. Each line value is available
at the latest of the close, retrieval, and verified publication times across
its whole price prefix. Signal and histogram at the current session have the
same availability as the current line because their dependencies include that
prefix. Missing sessions, duplicates, unsupported inputs, and early cutoffs
have explicit reasons. Later good prices leave an anchored gap in place. Correct
the retained evidence or declare a new anchor with its own series identity.
EMA version 1's input bounds apply to the close calculations.

## Worked examples

For periods 2/3/2 and closes 1, 2, 3, 4, the sequence is:

| Bar | Close | Fast EMA | Slow EMA | MACD | Signal | Histogram |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 3 | 3 | 2.5 | 2 | 0.5 | — | — |
| 4 | 4 | 3.5 | 3 | 0.5 | 0.5 | 0 |

With 34 closes of 100, all three components are zero at bar 34. A bar 35
close of 103.51 gives fast and slow EMA values of 100.54 and 100.26. MACD is
0.28. The signal update is `0 + (2 / 10) × 0.28 = 0.056` and the histogram is
0.224. A bar 35 close of 96.49 gives −0.28, −0.056, and −0.224, respectively.
If the jump to 103.51 occurs on bar 34 after 33 flat closes, the signal is the
rounded mean of eight zero MACDs and 0.28. It is approximately 0.031111, with
a histogram of approximately 0.248889.

## History and replay

`macd_history_requirement` exposes the component's daily split-adjusted minimum
of 26 or 34 bars. The request expands with the full anchor-through-assessment
prefix. The default covers all three components. Pass the requirement to the
existing history resolver and collect the corresponding daily evidence. Resolve
weekly history separately.

`observe_macd` returns the status, value, reasons, and availability of each
component. The line retains its two EMA states and their seed sessions. The
signal retains the ordered MACD inputs with their sessions and availability.
The histogram retains its current line and signal operands. The shared price
evidence binds the instrument, market configuration, feed, calendar,
assessment, cutoff, retained snapshot, source and row hashes, and publication
proofs. The provenance assertion also binds the adjustment revision and its
verification reference to the snapshot.

Store the serialized `MACDObservation` with its retained inputs for offline
`replay_macd`. Replay authenticates the original snapshot and sources,
recalculates the components, and compares the full semantic record. The
calculation timestamp can advance during replay. Appending future rows preserves
the original values and consumed-prefix hash when the original price and
publication evidence are unchanged. The observation remains bound to its
particular snapshot, so a new snapshot has a distinct observation identity.
Corrected price evidence or an adjustment revision also gives a distinct
consumed-prefix hash.
