# Daily Bollinger observations

Approved contract for issue #59. The series is informational and uses the last
20 consecutive completed exchange sessions through the assessed session, with
split-adjusted daily closes and no additional warm-up. The five components have
the same daily history requirement (20 bars). Weekly history remains separately
resolved.

## Numerical convention

Let x₁ through x₂₀ be the ordered closes, including the assessed close x₂₀.

- Middle = arithmetic mean μ = Σxᵢ / 20.
- Population variance = Σ(xᵢ − μ)² / 20 (ddof = 0).
- σ = population standard deviation, the square root of variance.
- Lower = μ − 2σ and upper = μ + 2σ, in quote currency.
- Width = 4σ / μ, a dimensionless ratio.
- Position = (x₂₀ − (μ − 2σ)) / (4σ), a dimensionless ratio.

Mean and variance are evaluated as exact rational numbers. Variance is converted
to Decimal at 50 significant digits with half-even rounding. The square root
is evaluated in an isolated Decimal context at the same precision and rounding.
That canonical σ and the exact μ are used as rational operands for the band
and ratio calculations. Each published result is independently rounded to 50
significant digits, half-even. Ratios use these operands even when the rounded
published bands coincide. Position is unclamped and width and position are
unscaled. Negative lower bands and positions outside [0, 1] are permitted.

If μ is zero only width is unavailable (`ZERO_MIDDLE`); the strict input
contract requires positive closes, so a valid window cannot reach this case.
If σ is zero only position is unavailable (`ZERO_RANGE`). A positive flat
window has lower, middle and upper equal to its close, and width zero.

## Worked example

The owner-approved two-point example uses closes 1 and 3. The population mean
is 2, variance 1 and σ 1. To exercise the actual 20-session contract, use ten
closes of 1 followed by ten closes of 3. This preserves those statistics and
ends at 3.

| Component | Value |
|---|---:|
| Lower | 0 |
| Middle | 2 |
| Upper | 4 |
| Width | 2 |
| Position | 0.75 |

## API and evidence

`daily_bollinger_specs()` in `stock_analyser.indicators` declares
`bollinger_lower`, `bollinger_middle`, `bollinger_upper`,
`bollinger_width` and `bollinger_position` with formula, implementation and
numeric versions, fixed parameters, units and daily history requirements.

`stock_analyser.bollinger` provides `declare_bollinger_series` (instrument,
market, provider, feed and calendar), `BollingerProvenance` (snapshot hash,
adjustment revision, audit reference and publication proofs), and
`observe_bollinger` (snapshot, declared series, provenance, calendar,
assessed session, cutoff and calculation time). The retained source and
manifest are authenticated before the window is interpreted. The rolling
dependency validator checks ordered consecutive sessions, valid OHLC inputs,
split basis, source coverage, identity, calendar, completion and publication
availability. Missing, duplicate, invalid, unsupported or late evidence results
in explicit unavailability.

Each component retains its specification, session labels, contributors, value,
status, reasons and availability when available. Its consumed window hash binds
the series parameters, adjustment revision and audit reference, assessment
cutoff and ordered row and proof identities. An appended future row can change
the full snapshot identity while leaving consumed hashes, values and availability
intact when the consumed evidence and proofs are identical. Corrections and
adjustment revisions create distinct consumed evidence identities.

`replay_bollinger` recalculates against the retained source chain and supplied
calendar, verifying all semantic record bytes except calculation time.
