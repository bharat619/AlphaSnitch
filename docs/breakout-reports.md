# Phase 2 breakout reports

A breakout report covers one listing. It combines the frozen foundation report,
technical setup and observations, entry earnings, risk, advisory sizing, and
confirmed holdings. Each stage retains its own outcome and evidence reasons.
The recommendation is `NOT_EVALUATED`.

A report records the original entry cutoff, sizing cutoff and account ledger
revision, and the holding cutoff and ledger revision. For a later holding
assessment, pass the previous report ID and a fresh holding ledger snapshot.
The new report records changes to quantity, deadlines, and evidence. Earlier
reports keep their original quantities. The ledger accounts for confirmed executions,
corrections, and applicable corporate actions. A zero quantity can also result
from reversing an earlier purchase.

## Compose and replay

Use `ReportService.freeze(run_id)` for the foundation input and
`read_holding_ledger(database, instrument_id)` for the holding snapshot. Build
`BreakoutReportInputs` with those records, the sizing inputs and their
authenticated risk assessment, the entry earnings policy and references, and
the holding plans, prices, and earnings evidence. For an entry-only report, omit
the holding input. The foundation run and setup
must share an entry cutoff. The sizing and holding cutoffs may follow it.

Save the report with `BreakoutReportService.save(inputs, calendar)`, or serialize
the inputs using `inputs.model_dump_json()` and pass the file to the CLI. The
compose command uses the maintained exchange calendar and reads referenced
local evidence. It returns the saved report ID.

```sh
stock-analyser report breakout-compose inputs.json
stock-analyser report breakout-replay REPORT_ID
stock-analyser report breakout-replay REPORT_ID --json
```

Set `STOCK_ANALYSER_DATABASE_URL` to the local PostgreSQL database. Migration
`0009` adds immutable report records. Each record retains the assessment inputs,
versioned outcomes, source bytes read during composition, and the calendar
responses. Replay uses the saved record and its linked previous holding report.
It recalculates the assessments, checks them against the saved results, and
returns Markdown or JSON. The original evidence directory is unnecessary after
the report is saved.

## Synthetic walkthrough

```sh
python -m stock_analyser.breakout_report_example --output ./breakout-walkthrough
```

Use a disposable PostgreSQL database. The example produces eight report IDs and
matching Markdown and JSON exports. The normal entry passes technical
qualification, earnings, and risk, with synthetic advisory sizing. The blocked
entry combines missing earnings evidence with a failed reward-to-risk check.
Later holding reports show a due exit and missing earnings evidence together,
a confirmed sale from nine shares to five, an overdue deadline, and a final
confirmed close that preserves the overdue finding. Replay the due report by
ID to recover the earlier nine-share position.
