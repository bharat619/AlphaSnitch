# Daily historical volatility observations

Owner-approved contract for issue #60. The annualized historical volatility
observation uses twenty consecutive close-to-close natural-log returns,
requiring 21 completed exchange sessions ending with the assessed session.
The prices must be positive, verified split-adjusted daily closes. There is
no additional warm-up, gap filling or substitution. The daily requirement
is independent of weekly history. The result is informational and expressed
as a fraction (0.20 represents 20% annualized volatility).

## Formula and numerical convention

For ordered closes C₀ through C₂₀, define rᵢ = ln(Cᵢ / Cᵢ₋₁),
with i from 1 through 20. Let μ = Σrᵢ / 20. The annualized sample
standard deviation is

    sqrt(A × Σ(rᵢ − μ)² / 19)

where ddof = 1 and A is the integer sessions-per-year from the explicit
annualization profile. The supported reference profile
`US_VOLATILITY_PROFILE` has market US, market configuration us-2,
strategy profile us-swing-1, annualization profile us-daily-volatility,
revision 1 and A = 252. The caller explicitly selects this profile.
Missing, unsupported and incompatible annualization profiles yield
`MISSING_ANNUALIZATION_PROFILE`, `UNSUPPORTED_ANNUALIZATION_PROFILE`
and `INCOMPATIBLE_ANNUALIZATION_PROFILE`, respectively.

The numeric version uses prices represented by at most 200 coefficient
digits and a Decimal exponent with absolute value at most 200. The ratio
of adjacent closes is formed exactly as a fraction. Equal rational ratios
give exact zero dispersion, including any exact geometric progression.
Otherwise each ratio is converted and its natural logarithm calculated in
an isolated 512-significant-digit half-even Decimal context. The canonical
guarded returns are converted to exact fractions for their mean, sample
variance and annualization. The square root of the annualized variance is
computed in the isolated 512-digit context. The published volatility is
rounded once to 50 significant digits, half-even. The guard precision
exceeds the approximately 400 digits needed to distinguish adjacent
ratios formed by cross-multiplying two 200-digit price coefficients, with
room for cancellation and the published precision. The ratio construction
also preserves scale invariance within the supported numeric envelope.

## Worked example

Closes 100, 110, 121 give equal natural-log returns of ln(1.1) and
therefore zero dispersion. The same is true of flat prices. The two-return
nonconstant example 100, 110, 100 has sample annualized volatility
sqrt(2A) × ln(1.1).

For the actual 20-return contract, use 21 closes alternating 100 and 110,
starting and ending at 100. There are ten returns of ln(1.1) and ten of
−ln(1.1), with mean zero. Annualized sample volatility is

    sqrt(252 × 20 / 19) × ln(1.1)
    = 1.55230750288311418396603817283643723…

The regression fixture checks the result against this expression with
absolute tolerance 1e-45. For twenty closes of 1 followed by 1 + 1e-190,
volatility remains strictly positive and equals ln(1 + 1e-190) ×
sqrt(252 / 20) at the specified numerical precision.

## API and evidence

`daily_historical_volatility_spec(profile)` declares the
`historical_volatility` feature, formula, implementation and numeric versions,
parameters, fraction units and history requirement. The retained configuration
includes the full annualization profile. Existing market contracts are
unchanged.

`stock_analyser.historical_volatility` supplies
`declare_historical_volatility_series`, `VolatilityProvenance`,
`observe_historical_volatility` and `replay_historical_volatility`.
The shared authenticated retained-window dependency path verifies the
snapshot, source, adjustment basis and revision, instrument, market, provider,
feed, calendar, ordered sessions, positive OHLC values and completion and
publication proofs. Missing or duplicate expected sessions, unsupported
evidence, nonpositive prices, late input, incompatible basis and incomplete
sessions remain unavailable with their specific reasons. The availability
of an available result is the latest first-proven time of its contributors.

The retained observation includes the declared series and its hash, snapshot
and provenance, cutoff, assessed session, ordered window and contributors,
value, status, reasons and availability. The consumed window hash binds
series configuration, adjustment revision and proof, cutoff and contributing
row and publication identities. Appending future rows preserves its consumed
hash, value and availability when the supporting evidence is identical.
Corrected rows, revised adjustment evidence and profile changes distinguish
assessment identities. Offline replay verifies the authenticated source
chain and compares all semantic bytes except calculation time.

This observation is descriptive and leaves the versioned breakout gates
and recommendation status in place.
