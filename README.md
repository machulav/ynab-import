# ynab-import

An [Accountant24](https://accountant24.ai) plugin that migrates a YNAB (You Need A Budget)
Register CSV export into an hledger ledger.

## What it does

- Scans your YNAB **Register** CSV and shows what it contains (accounts, categories, payees, date range).
- Builds an account/category mapping together with you — nothing is converted until you approve it.
- Converts the history with a deterministic Python 3 script (no dependencies), handling transfers and split transactions.
- Wires the generated journal files into the ledger and reconciles opening balances.
- Verifies the result with hledger and reports what was imported.

## Install

Settings → Plugins → install from the marketplace, or clone this repository into
`~/.accountant24/plugins/ynab-import`.

## Use

Type `/` in the message box and pick `ynab-import:ynab-import`, or just ask:

> Import my YNAB export into my ledger.

## License

MIT
