# Advisory breakout position sizing

`stock_analyser.sizing.assess_sizing(inputs, calendar)` computes the capacity for
one hypothetical stock purchase at the proposed entry in a retained risk assessment.
It returns the exact share quantity, entry outlay, modeled loss, and the limit
that prevents the next share increment. Review the result alongside the risk
assessment's entry, stop, target and comparison evidence.

## Inputs and evidence

- Select an account and a decision time from the signal cutoff up to, but
  excluding, the intended session open. Supply its dated cash balance,
  uncommitted cash after commitments and excluding borrowing, liabilities still
  to deduct, and **all** current holdings. Mark balances and plans to one
  snapshot. Each mark also carries its own timestamp. Supply a maximum age in
  seconds for the manual snapshot, marks and candidate terms. Equality at the
  age limit passes. The source reference identifies the manual evidence.
- Use `RecordedHoldings.from_ledger(database, account_id=..., as_of=...)` on the
  selected account ledger. It reads positions, the revision and unresolved event
  IDs by instrument in one database snapshot. Attest that revision as of the
  account snapshot. For each instrument, the confirmed ledger quantity plus
  the explicitly declared external quantity must equal the broker holding.
  Declare an empty account or ledger explicitly. An unresolved corporate action
  on a held instrument blocks sizing, including when every share is held externally. A manual snapshot must
  supply the event map (empty if checked and clear). Older snapshots missing
  event coverage require a fresh ledger read before they can support sizing.
  Decompose a broker aggregate already net of liabilities into compatible balances.
- Each supported long stock or fund needs a current mark, a verified active
  protective exit and remaining exit costs per share. A mark at or below that
  exit or a triggered exit requires reconciliation. Use a versioned classification
  with provenance for each position. Version 1 accepts the source sector names
  in the repository's `yahoo-sector-map-1` vocabulary. A stock has one sector.
  A fund needs a supported, complete set of look-through fractions summing to one.
  The snapshot source attests that the plans and classifications are current.
- Supply a passing PR #49 risk assessment and fixed execution terms bound to
  its risk digest. The entry fee per share is the entry component already included
  in **both** fixed round-trip allowances. The explicit trading quantity increment
  must be a multiple of the instrument increment. Use the same currency for the
  account, all holdings and the candidate. FX and quantity-dependent fee models
  require a separate contract. Callers using those models must leave the fixed
  terms unavailable.
- Supply the per-trade risk, per-instrument exposure, aggregate open-risk and
  per-sector exposure caps as percentages. None has a default. Use explicit
  zero for a zero allowance. The example's percentages and freshness window
  apply only to its synthetic data.

## Calculation

Net equity is cash plus the marked value of all open holdings less liabilities
still to deduct. Existing open risk sums the positive part of each holding's
marked value less its protective-exit proceeds after remaining costs. Historical
entry fees and cost basis do not enter this calculation.

The calculation finds the largest permitted increment satisfying all five bounds.

1. New modeled loss fits the per-trade risk budget.
2. Entry notional plus entry fees fits uncommitted cash.
3. Marked same-instrument exposure plus entry notional fits the instrument cap.
4. Existing open risk plus the new modeled loss fits the portfolio risk cap.
5. Current exposure to the candidate's sector plus entry notional fits the sector cap.

Arithmetic uses exact fractions. Each constraint records its limit, existing
usage, usage per additional share, maximum increment-aligned quantity and final
usage. After rounding down, the calculation rechecks the inequalities and identifies
every constraint the next increment would exceed. Existing breaches are visible,
including sector breaches outside the candidate's sector. A complete assessment
with insufficient headroom returns `ZERO`. When net equity is zero or negative,
sizing returns zero shares and `NON_POSITIVE_NET_EQUITY` before evaluating
percentage limits or reporting breaches. Unavailable evidence returns
`UNAVAILABLE` with reasons and a null quantity. Malformed values fail validation.

Inputs and results round-trip through `SizingAssessment.model_validate_json`.
`replay_sizing` also authenticates the underlying breakout and ATR price evidence.
Account, ledger scope, fund weights and execution terms are retained caller
assertions. Reassess when the entry, balances, holdings, commitments or terms change.
Each candidate uses the whole dated snapshot independently. A quantity is an
advisory capacity, including when the stock is already held. Trade approval,
pyramiding decisions, cash reservations and fills belong outside this calculation.
Recommendation status remains `NOT_EVALUATED`.

## Synthetic walkthrough

Run from the implementation checkout with its locked Python environment.

```sh
python -m stock_analyser.sizing_example --output /path/to/sizing-example
```

The example uses the authenticated risk fixture with a $359.90 entry, a $357
protective stop and $0.10 per share in round-trip costs. Modeled loss is $3 per
share. Cash of $6,000 and a $4,000 external fund holding give $10,000 equity.
The fund is 70% technology and has $240 modeled open risk.

At a synthetic 32% sector cap, technology has $400 of headroom. One whole share
fits, costs $359.95 including the entry fee and takes aggregate modeled risk
to $243. Two shares exceed the sector cap. At 28%, the result is zero shares.
Omitting the cap yields an unavailable quantity. Each scenario writes a
replayable assessment beside the shared synthetic evidence.
