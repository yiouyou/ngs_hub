# Phase 4: offline bank statement source switching

The daily statement adapter is usable only on an isolated, muted local QA bench with a synthetic account alias. It has no HTTP route, schedule, bank connection, or authorization credentials. The sample MDY CSV is a simulated daily format, not a claim about a real Chase export or feed.

Use the same physical account alias for manual and daily imports. The same bank ID, posting date, signed amount and currency is a replay across file formats; conflicting financial fields for the same bank ID reject the file. Different stable IDs alone are not merged just because the date and amount match. A bank ID is not globally unique across accounts.

If an already imported record lacks an ID and a later record with an ID overlaps on account, posting date, signed amount and currency, hold the later row for manual review. The reverse direction is also held. A held receipt is unavailable for verification and allocation. A held debit cannot be linked as a refund. Both are excluded from bank net until confirmed distinct; that confirmation does not verify a payer. A reviewer may link to an eligible original with matching financial fields and no conflicting bank IDs. Existing verification, allocation, memo and refund history is never rewritten.

The simulated daily adapter expects a nonempty stable ID for every incoming row. It does not infer matches across posting dates, edit existing receipts, or scan previously imported data for historical duplicates. Any real change of data source requires approved account mapping, the actual file/identifier contract, a cutover reconciliation of existing sparse rows, and explicit approval before connecting an endpoint.
