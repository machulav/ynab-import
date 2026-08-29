---
name: ynab-import
description: Imports a YNAB (You Need A Budget) CSV export into the hledger ledger. Use when the user wants to migrate their YNAB history, mentions a YNAB export or Register CSV, or asks to bring past transactions from YNAB into their accounts. Handles account and category mapping, transfers, splits, and opening-balance reconciliation.
---

# YNAB Import

Migrate a YNAB Register CSV export into the ledger as regular journal files.
The heavy lifting is deterministic: `scripts/ynab_to_hledger.py` scans the
export and converts it. Run it with `uv run`, which the app bundles; the
first run downloads Python once and the script needs no packages. Your job
is the judgment around it — building the mapping with the user, wiring the
files in, and reconciling balances.

## Workflow

### 0. Explain the process

Before doing anything — before asking for files or touching the ledger —
give the user a short overview of how the import will go, so they know
what to expect and where their input is needed. In a few lines, in your
own words:

1. You export your budget from YNAB and point me at the Register CSV.
2. I scan it and show you what it contains.
3. Together we map your YNAB accounts, categories, and payees onto the
   ledger — nothing is converted until you approve the mapping.
4. I convert the history, wire it into the ledger, and reconcile it with
   your existing balances.
5. I verify everything with hledger and report what was imported.

Mention roughly how long their part takes (the mapping review is the only
step that needs real attention), then move to step 1.

### 1. Collect input from the user

Before touching any file, gather everything the import needs:

1. **The export file.** Tell the user exactly what you need — one file:

   > In YNAB: **Budget → Export budget data**. This downloads a zip with
   > two CSVs; the one needed is the **Register** file (named like
   > `<Budget> as of <date> - Register.csv`) — the full transaction list.

   Do not ask for anything else: the second file in the zip (`… - Plan.csv`,
   the budget/plan) is not used, and no other exports are required. If the
   user already pointed you at a file or folder, check whether the Register
   CSV is there before asking.

2. **How the import should meet the existing ledger.** If the ledger
   already has transactions, confirm the cutoff with the user (default:
   import only rows before the ledger's first entry) and that opening
   balances should be reconciled per step 9. If the ledger is empty, no
   cutoff is needed.

Only move on to scanning once both are settled.

### 2. Scan the export

Inventory the file before mapping anything. Run it from the workspace with
the bash tool (`<skill>` is this skill's own folder; quote the CSV path —
YNAB file names contain spaces):

```
uv run "<skill>/scripts/ynab_to_hledger.py" scan "<register.csv>" --mapping-out ynab-mapping.json
```

The scan prints one JSON object — `date_range` with the detected format,
row and transfer/split counts, `accounts` with their net balance,
`categories`, `flags` — and writes `ynab-mapping.json`, a template with
every target set to `null`, into the current directory (keep it out of
`ledger/`). On a bad file it prints the reason on stderr and exits non-zero.

Before going further:

- **Sanity-check the date range.** If it looks wrong (e.g. months and days
  swapped), the date format was misdetected — set `settings.date_format`
  in the mapping and ignore the scan's guess.
- **Tell the user what was found** in a few lines: the period covered, how
  many transactions, the accounts and their balances, anything odd (huge
  uncategorized count, unfamiliar accounts). Don't dump the raw scan output.

### 3. Build the accounts mapping (YNAB accounts → ledger accounts)

Fill the template's `accounts` section: every YNAB account → a ledger
asset/liability account, matched against the existing chart of accounts in
`ledger/accounts.journal`.

- Multiple YNAB accounts may map to one ledger account (e.g. an old and a
  new YNAB account for the same bank) — transfers between them are dropped
  automatically.
- For YNAB accounts with no counterpart, propose new account names
  following the ledger's existing naming conventions.

### 4. Build the categories mapping (YNAB categories → ledger accounts)

Fill the template's `categories` section: every YNAB `Group: Category` →
an expense (or income) account. `Inflow: Ready to Assign` is handled
separately — leave it out of `categories` and route it with
`income_rules` instead: income accounts by payee, first match wins:
`{"payee_contains": "ACME", "account": "income:acme:salary"}`
(optional extra filter: `"account_contains"`). Unmatched inflows go to
`settings.inflow_default_account`.

Also settle the `settings` here:

- `settings.cutoff`: if the ledger already has transactions, set this to
  the date the ledger starts — rows on or after it are skipped. Otherwise
  null.
- Other defaults are usually right; adjust only if the ledger uses
  different equity/fallback accounts.

### 5. Build the payees mapping (YNAB payees → ledger payees)

The template's `payees` section lists every distinct payee, all `null`.
Renaming is optional — `null` keeps the name as exported — so map only
what improves the ledger:

- Merge spelling variants of the same payee ("NETFLIX.COM", "Netflix.com
  Amsterdam" → "Netflix").
- Replace raw bank strings with the recognizable name the user would say.
- Leave already-clean names untouched — don't rename for the sake of it.

### 6. Review and approval

Present the three mappings to the user as tables — accounts, categories,
and the payee renames (only the non-null ones) — plus the chosen settings.
Iterate until the user explicitly approves. Never silently guess an
ambiguous name, and **do not start converting without approval**.

### 7. Convert

```
uv run "<skill>/scripts/ynab_to_hledger.py" convert "<register.csv>" --mapping ynab-mapping.json --out <tmpdir>
```

Convert into a temporary directory first, not straight into `ledger/`. The
JSON report lists `files` written, `expected_balances` per account,
`uncategorized` rows, and `warnings`. If the mapping has gaps, the
converter lists them on stderr and exits non-zero.

What it does deterministically:

- Transfers (payee `Transfer : <account>`) are paired across their two rows
  and emitted once; splits (`Split (i/n)` memos) become one transaction with
  one posting per part; YNAB's `Starting Balance` rows post against
  `equity:opening-balances` and `Reconciliation Balance Adjustment` rows
  against `equity:adjustments`.
- Memos and flags are preserved as `;` comments. Reconciled/Cleared rows get
  `*`, Uncleared get `!`.
- Output mirrors the ledger's standard structure: one month = one
  `MM.journal` file inside a `YYYY/` year folder, with the same month
  header comment and posting layout as natively recorded months.

### 8. Wire into the ledger

The imported months must be structurally indistinguishable from the months
already in the ledger. Look at how the existing ledger is organized before
wiring anything in, and follow that — same folder layout, same include
style, same declaration placement. With the standard layout:

1. Add any new `account` declarations to `ledger/accounts.journal`, in the
   matching sections (assets with assets, expenses with expenses, …).
2. Move the generated `YYYY/` folders into `ledger/`, next to the existing
   year folders — never as a separate "import" area.
3. Add one `include YYYY/MM.journal` line per generated file to
   `ledger/main.journal`, keeping the whole include list in chronological
   order, in the same style as the existing lines.

If the ledger deviates from this layout, match the ledger — not this list.

### 9. Reconcile opening balances

Only needed when the imported history predates an existing ledger:

1. Note each existing opening-balance amount (the `equity:opening-balances`
   transactions at the ledger start), then compare with what the imported
   history produces: `hledger bal assets liabilities -e <ledger start> --flat`.
2. Remove the now-redundant opening-balance transactions — history now
   provides those balances.
3. For each account where history disagrees with the old opening balance,
   post the difference in a single transaction dated the day before the
   ledger start, against `equity:adjustments`, so every balance from the
   ledger start onward is exactly what it was before the import.
4. If the two agree everywhere, no adjustment transaction is needed.

### 10. Verify and report

- `hledger check` on the main journal must pass.
- Compare `hledger bal assets -e <cutoff> --flat` against
  `expected_balances` in the conversion report — they must match to the cent.
- Confirm balances after the ledger start are unchanged from before the
  import (same numbers the user saw yesterday).
- Report: transactions imported, date range, files added, adjustments made,
  uncategorized count, and any warnings. Suggest the user spot-check a few
  months they remember.

## Boundaries

- Never guess an ambiguous account or category mapping — ask.
- Convert into a temp directory; touch `ledger/` only after the mapping is
  approved and the conversion is warning-free (or warnings are accepted).
- The only existing entries you may remove are the opening-balance
  transactions superseded by imported history.
- If `hledger check` fails at any point, stop and report — do not improvise
  fixes to generated files by hand.
