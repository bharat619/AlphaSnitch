# Daily pullback observations

`daily-pullback-1` is a descriptive long-side detector. The caller explicitly names an exchange session T as the candidate and an assessment session S at or after T. The aware assessment cutoff controls which completed inputs are proven. Weekly context remains informational. No breakout eligibility or sizing rule consumes this observation.

## Contract

Use split-adjusted daily OHLC, authenticated source and publication proofs, the configured exchange calendar and its historical floor, and a snapshot-bound adjustment revision. At T−1, all three daily-trend-1 comparisons must be true (close > SMA50, SMA50 > SMA200, SMA50 > its value ten sessions earlier). This requires at least 200 completed sessions before T. No volume is required. The previous 20 sessions' lowest wick L from prior-levels-1 is frozen for T, including every tied origin session. The inclusive zone is [L × 0.995, L × 1.005] in split-adjusted quote currency, computed exactly. Price operands permit at most 200 coefficient digits and absolute exponent at most 200.

A candidate opens at T when its range intersects the zone, its close is at or above the lower edge, and the daily trend remains true. A missed zone, failed trend prerequisite, or touch closing below the band produces WAITING with a specific reason. An actual touch with broken trend invalidates. The original T high is retained. At each of T+1 and T+2, the completed session must be proven and its trend and OHLC available. A false trend or close below the lower edge invalidates. Otherwise a close strictly above the original T high confirms. Equality does not confirm. The second subsequent exchange session expires an unconfirmed setup. Repeated touches and wick-through recovery are allowed and do not reset the high or deadline. Confirmation cannot occur on T. Exchange sessions, including shortened sessions, determine the deadline. Closed dates do not count.

Missing or contradictory required evidence returns INSUFFICIENT_EVIDENCE. A hash-chain failure raises an integrity error. A missed/failed prerequisite or terminal CONFIRMED, INVALIDATED or EXPIRED transition ends traversal at its decisive session. Later sessions do not affect that outcome for the same authenticated evidence, subject to packet-wide blockers. Earlier stages are retained if proven. Proof time is the latest required close, retrieval or verified publication time; the observation retains transition session, close, proof time, S, cutoff and run time separately. A new correction or retrieval has new snapshot/provenance lineage. Historical claims require the original snapshot, never a backdated retrieval.

## Reproducible walkthrough

The offline fixture in `tests/test_pullback.py` uses 200 prior daily closes 101 through 300, with high close + 1 and low close − 1. The prior SMA50, SMA200 and lagged SMA50 are 275.5, 200.5 and 265.5. L = 280 and the inclusive zone is [278.60, 281.40].

| Cutoff | OHLC | Expected state |
| --- | --- | --- |
| T, after proof | 300 / 302 / 281.40 / 299 | WAITING_CONFIRMATION |
| T+1, after proof | 299 / 304 / 298 / 303 | CONFIRMED |

The fixture uses separate authenticated prefix snapshots at each cutoff, with an omitted holiday and shortened T+1 session. Run `pytest tests/test_pullback.py` to exercise the normal observation and replay APIs. `observe_pullback(snapshot, series, provenance, calendar, candidate_session, assessed_session, as_of=..., calculated_at=...)` returns a `PullbackObservation`. Archive using `model_dump_json()` and restore using `PullbackObservation.model_validate_json()`. `replay_pullback` authenticates the retained manifest and source bytes and recomputes the observation using the retained scope. It compares semantic bytes, excluding run timestamps, and rejects differences. Retain the archived manifest/source files and calendar data alongside the observation to replay offline.
