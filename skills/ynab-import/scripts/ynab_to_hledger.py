#!/usr/bin/env python3
"""Convert a YNAB "Register" CSV export into hledger journal files.

Two subcommands:

  scan REGISTER.csv [--mapping-out PATH]
      Inventory the export (accounts, categories, date range, transfers,
      warnings) and optionally emit a mapping template JSON whose account
      and category targets are null, ready to be filled in.

  convert REGISTER.csv --mapping PATH --out DIR
      Deterministically convert the export into DIR/YYYY/MM.journal files
      using the completed mapping, and print a conversion report with
      per-account balances for cross-checking against hledger.

Python 3 standard library only. Journal comments use ';' exclusively.
"""

import argparse
import calendar
import csv
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

TRANSFER_PREFIX = "Transfer : "
STARTING_BALANCE_PAYEE = "Starting Balance"
ADJUSTMENT_PAYEE = "Reconciliation Balance Adjustment"
READY_TO_ASSIGN = "Inflow: Ready to Assign"
SPLIT_RE = re.compile(r"^Split \((\d+)/(\d+)\)\s*(.*)$", re.DOTALL)

DATE_FORMATS = ["%d/%m/%Y", "%m/%d/%Y", "%Y-%m-%d", "%d.%m.%Y", "%Y/%m/%d"]

REQUIRED_COLUMNS = [
    "Account", "Flag", "Date", "Payee",
    "Category Group/Category", "Memo", "Outflow", "Inflow", "Cleared",
]

DEFAULT_SETTINGS = {
    "currency": "EUR",
    "date_format": "%d/%m/%Y",
    # Rows dated on/after the cutoff are skipped (exclusive upper bound).
    # null = import everything.
    "cutoff": None,
    "opening_balances_account": "equity:opening-balances",
    "uncategorized_expense_account": "expenses:uncategorized",
    "uncategorized_income_account": "income:other",
    # Where "Inflow: Ready to Assign" rows go when no income_rule matches.
    "inflow_default_account": "income:other",
    # YNAB's automatic "Reconciliation Balance Adjustment" rows.
    "balance_adjustments_account": "equity:adjustments",
}


# ── CSV parsing ───────────────────────────────────────────────────────────────

def parse_amount(raw):
    """Parse a YNAB amount like '€1800.00', '$1,234.56' or '12,34' into Decimal."""
    s = re.sub(r"[^\d.,\-]", "", raw or "").strip()
    if not s or s in ("-",):
        return Decimal("0")
    if "." in s and "," in s:
        # The later separator is the decimal one; drop the other.
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        # A trailing ',dd' is a decimal comma; otherwise commas are thousands.
        if re.search(r",\d{1,2}$", s):
            s = s.replace(",", ".")
        else:
            s = s.replace(",", "")
    return Decimal(s)


def detect_date_format(values):
    """Pick the first format that parses every date in the export."""
    candidates = []
    for fmt in DATE_FORMATS:
        try:
            for v in values:
                datetime.strptime(v, fmt)
            candidates.append(fmt)
        except ValueError:
            continue
    if not candidates:
        raise SystemExit("error: could not detect the date format of the Date column")
    # When both %d/%m and %m/%d parse everything, the data is ambiguous;
    # prefer day-first and let the mapping override it.
    return candidates[0]


def clean(text):
    """Flatten a CSV field to one line — YNAB memos may embed newlines,
    which would leak unparseable lines into the journal."""
    return re.sub(r"\s*[\r\n]+\s*", " | ", (text or "").strip())


class Row:
    __slots__ = ("idx", "account", "flag", "date", "payee", "category",
                 "memo", "amount", "cleared", "split_i", "split_n", "split_memo")

    def __init__(self, idx, rec, date_fmt):
        self.idx = idx
        self.account = clean(rec["Account"])
        self.flag = clean(rec.get("Flag"))
        self.date = datetime.strptime(rec["Date"].strip(), date_fmt).date()
        self.payee = clean(rec.get("Payee"))
        self.category = clean(rec.get("Category Group/Category"))
        self.memo = clean(rec.get("Memo"))
        self.amount = parse_amount(rec.get("Inflow")) - parse_amount(rec.get("Outflow"))
        self.cleared = (rec.get("Cleared") or "").strip()
        m = SPLIT_RE.match(self.memo)
        if m:
            self.split_i, self.split_n = int(m.group(1)), int(m.group(2))
            self.split_memo = m.group(3).strip()
        else:
            self.split_i = self.split_n = None
            self.split_memo = None

    @property
    def is_transfer(self):
        return self.payee.startswith(TRANSFER_PREFIX)

    @property
    def transfer_target(self):
        return self.payee[len(TRANSFER_PREFIX):].strip() if self.is_transfer else None

    @property
    def is_starting_balance(self):
        return self.payee == STARTING_BALANCE_PAYEE


def read_rows(csv_path):
    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        records = list(csv.DictReader(f))
    if not records:
        raise SystemExit(f"error: no data rows in {csv_path}")
    missing = [c for c in REQUIRED_COLUMNS if c not in records[0]]
    if missing:
        raise SystemExit(
            "error: this does not look like a YNAB Register export — "
            f"missing columns: {', '.join(missing)}"
        )
    return records


def parse_rows(records, date_fmt):
    return [Row(i, rec, date_fmt) for i, rec in enumerate(records)]


# ── scan ──────────────────────────────────────────────────────────────────────

def cmd_scan(args):
    records = read_rows(args.register)
    date_fmt = detect_date_format([r["Date"].strip() for r in records])
    rows = parse_rows(records, date_fmt)

    accounts = Counter(r.account for r in rows)
    balances = defaultdict(Decimal)
    for r in rows:
        balances[r.account] += r.amount
    categories = Counter(r.category for r in rows if r.category)
    flags = Counter(r.flag for r in rows if r.flag)
    transfers = [r for r in rows if r.is_transfer]
    uncategorized = [r for r in rows if not r.category and not r.is_transfer and r.amount != 0]
    zero = sum(1 for r in rows if r.amount == 0)
    dates = sorted(r.date for r in rows)

    print(f"Register: {args.register}")
    print(f"Rows: {len(rows)}")
    print(f"Date range: {dates[0]} → {dates[-1]}  (format {date_fmt})")
    print(f"Transfers: {len(transfers)} rows ({sum(1 for r in transfers if r.amount < 0)} outflow / "
          f"{sum(1 for r in transfers if r.amount > 0)} inflow)")
    print(f"Split rows: {sum(1 for r in rows if r.split_n)}")
    print(f"Zero-amount rows: {zero}")
    print(f"Uncategorized non-transfer rows: {len(uncategorized)}")
    payee_count = len({r.payee for r in rows if r.payee and not r.is_transfer})
    print(f"Distinct payees: {payee_count} (listed in the mapping template for optional renaming)")
    print(f"\nAccounts ({len(accounts)}), with net balance over the whole export:")
    for name in sorted(accounts):
        print(f"  {name!r:60s} {accounts[name]:5d} rows   {balances[name]:>12.2f}")
    print(f"\nCategories ({len(categories)}):")
    for name in sorted(categories):
        print(f"  {name!r:60s} {categories[name]:5d} rows")
    if flags:
        print(f"\nFlags: {dict(flags)}")

    if args.mapping_out:
        settings = dict(DEFAULT_SETTINGS)
        settings["date_format"] = date_fmt
        payees = sorted({r.payee for r in rows if r.payee and not r.is_transfer
                         and r.payee not in (STARTING_BALANCE_PAYEE, ADJUSTMENT_PAYEE)})
        template = {
            "settings": settings,
            "accounts": {name: None for name in sorted(accounts)},
            "categories": {name: None for name in sorted(categories)
                           if name != READY_TO_ASSIGN},
            # Optional renames: null (or a missing key) keeps the payee as
            # exported. Use it to merge spelling variants and clean up names.
            "payees": {name: None for name in payees},
            # First matching rule wins; matched against "Inflow: Ready to
            # Assign" rows. Example:
            #   {"payee_contains": "ACME", "account": "income:acme:salary"}
            # Optional extra filter: "account_contains" (YNAB account name).
            "income_rules": [],
        }
        Path(args.mapping_out).write_text(
            json.dumps(template, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"\nMapping template written to {args.mapping_out}")
        print("Fill every null target, then run the convert subcommand.")


# ── mapping ───────────────────────────────────────────────────────────────────

def load_mapping(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    settings = dict(DEFAULT_SETTINGS)
    settings.update(data.get("settings") or {})
    accounts = {k.strip(): v for k, v in (data.get("accounts") or {}).items()}
    categories = {k.strip(): v for k, v in (data.get("categories") or {}).items()}
    # Payee renames are optional: a null value (or missing key) keeps the name.
    payees = {k: v for k, v in (data.get("payees") or {}).items() if v}
    rules = data.get("income_rules") or []
    return settings, accounts, categories, payees, rules


def validate_mapping(rows, settings, accounts, categories):
    """Every account and category present in the (pre-cutoff) data must map."""
    problems = []
    seen_accounts = {r.account for r in rows}
    seen_targets = {r.transfer_target for r in rows if r.is_transfer}
    for name in sorted(seen_accounts | seen_targets):
        if not accounts.get(name):
            problems.append(f"account not mapped: {name!r}")
    seen_categories = {r.category for r in rows if r.category and r.category != READY_TO_ASSIGN}
    for name in sorted(seen_categories):
        if not categories.get(name):
            problems.append(f"category not mapped: {name!r}")
    for key in ("opening_balances_account", "uncategorized_expense_account",
                "uncategorized_income_account", "inflow_default_account",
                "balance_adjustments_account"):
        if not settings.get(key):
            problems.append(f"settings.{key} is empty")
    if problems:
        sys.stderr.write("error: mapping is incomplete:\n")
        for p in problems:
            sys.stderr.write(f"  - {p}\n")
        raise SystemExit(1)


def route_income(row, rules, settings):
    for rule in rules:
        pc = rule.get("payee_contains")
        ac = rule.get("account_contains")
        if pc and pc.lower() not in row.payee.lower():
            continue
        if ac and ac.lower() not in row.account.lower():
            continue
        if rule.get("account"):
            return rule["account"]
    return settings["inflow_default_account"]


# ── conversion ────────────────────────────────────────────────────────────────

class Txn:
    """One journal transaction: (date, status, description, comments, postings).
    Postings are (account, amount-or-None, comment) tuples; amount None means
    hledger balances it implicitly (unused here — all amounts are explicit)."""

    def __init__(self, when, status, description, comments=None):
        self.date = when
        self.status = status
        self.description = description
        self.comments = comments or []
        self.postings = []
        self.order = 0

    def post(self, account, amount, comment=None):
        self.postings.append((account, amount, comment))


def txn_status(rows):
    return "*" if all(r.cleared in ("Reconciled", "Cleared") for r in rows) else "!"


def row_comments(row, include_memo=True):
    out = []
    memo = row.split_memo if row.split_n else row.memo
    if include_memo and memo:
        out.append(f"memo: {memo}")
    if row.flag:
        out.append(f"flag: {row.flag}")
    return out


def group_splits(rows):
    """Yield either a single Row or a list of Rows forming one split
    transaction. Split members are consecutive rows sharing account+date,
    numbered 1..n. A malformed group degrades to single rows (warned)."""
    warnings = []
    items = []
    i = 0
    while i < len(rows):
        row = rows[i]
        if row.split_n is None:
            items.append(row)
            i += 1
            continue
        group = [row]
        j = i + 1
        while (j < len(rows) and len(group) < row.split_n
               and rows[j].split_n == row.split_n
               and rows[j].account == row.account
               and rows[j].date == row.date):
            group.append(rows[j])
            j += 1
        indices = [r.split_i for r in group]
        if indices == list(range(indices[0], indices[0] + len(group))) and \
                indices[0] == 1 and len(group) == row.split_n:
            items.append(group)
        else:
            warnings.append(
                f"malformed split group at row {row.idx + 2} "
                f"({row.account}, {row.date}, {row.payee!r}) — kept as single rows")
            items.extend(group)
        i = j if len(group) > 1 else i + 1
    return items, warnings


class Converter:
    def __init__(self, settings, accounts, categories, payees, rules):
        self.settings = settings
        self.accounts = accounts
        self.categories = categories
        self.payees = payees
        self.rules = rules
        self.warnings = []
        self.txns = []
        self.stats = Counter()
        self.uncategorized = []

    def asset(self, ynab_name):
        return self.accounts[ynab_name]

    def payee(self, raw):
        return self.payees.get(raw, raw)

    def category_account(self, row):
        if row.category == READY_TO_ASSIGN:
            return route_income(row, self.rules, self.settings)
        if not row.category:
            self.uncategorized.append(row)
            return (self.settings["uncategorized_income_account"] if row.amount > 0
                    else self.settings["uncategorized_expense_account"])
        return self.categories[row.category]

    def convert(self, rows, cutoff):
        # 1. Group splits over the raw row stream (order matters).
        items, split_warnings = group_splits(rows)
        self.warnings.extend(split_warnings)

        # 2. Partition: standalone transfer rows join a pairing pool.
        pool = []       # unconsumed standalone transfer rows
        regular = []    # everything else, in original order
        for item in items:
            if isinstance(item, Row) and item.is_transfer:
                pool.append(item)
            else:
                regular.append(item)

        consumed = set()

        def consume_mirror(of_account, target, when, amount):
            """Find and consume the mirror row of a transfer: it lives in
            `target`, points back at `of_account`, same date, opposite amount."""
            for r in pool:
                if (r.idx not in consumed and r.account == target
                        and r.transfer_target == of_account
                        and r.date == when and r.amount == -amount):
                    consumed.add(r.idx)
                    return r
            return None

        # 3. Regular items first: a split may contain a transfer whose mirror
        # sits in the standalone pool — the split must consume it before the
        # pool is paired, or the mirror would be emitted twice.
        for item in regular:
            when = (item[0] if isinstance(item, list) else item).date
            if cutoff and when >= cutoff:
                continue
            if isinstance(item, list):
                self.emit_split(item, consume_mirror)
            elif item.amount == 0:
                self.stats["skipped_zero"] += 1
            elif item.is_starting_balance:
                self.emit_opening(item)
            elif item.payee == ADJUSTMENT_PAYEE:
                self.emit_adjustment(item)
            else:
                self.emit_simple(item)

        # 4. Pair and emit the remaining transfers from the outflow side
        # (deterministic direction).
        for r in pool:
            if r.idx in consumed or r.amount >= 0:
                continue
            if cutoff and r.date >= cutoff:
                continue
            mirror = consume_mirror(r.account, r.transfer_target, r.date, r.amount)
            consumed.add(r.idx)
            if mirror is None:
                self.warnings.append(
                    f"unpaired transfer at row {r.idx + 2}: {r.date} "
                    f"{r.account!r} → {r.transfer_target!r} {r.amount}; converted anyway")
            self.emit_transfer(r, mirror)

        # Whatever is left in the pool is an inflow-side row without an
        # outflow mirror (should not happen in a consistent export).
        for r in pool:
            if r.idx in consumed or (cutoff and r.date >= cutoff):
                continue
            consumed.add(r.idx)
            if r.amount == 0:
                self.stats["skipped_zero"] += 1
                continue
            self.warnings.append(
                f"unpaired transfer at row {r.idx + 2}: {r.date} "
                f"{r.account!r} ← {r.transfer_target!r} {r.amount}; converted anyway")
            self.emit_transfer(r, None)

    # -- emitters --------------------------------------------------------------

    def add(self, txn, order):
        txn.order = order
        self.txns.append(txn)
        self.stats["transactions"] += 1

    def emit_transfer(self, row, mirror):
        src = self.asset(row.account if row.amount < 0 else row.transfer_target)
        dst = self.asset(row.transfer_target if row.amount < 0 else row.account)
        amount = abs(row.amount)
        if src == dst:
            # Both YNAB accounts map to the same ledger account (e.g. an old
            # and a new YNAB account for the same bank account).
            self.stats["skipped_internal"] += 1
            return
        from_name = (row.account if row.amount < 0 else row.transfer_target)
        to_name = (row.transfer_target if row.amount < 0 else row.account)
        txn = Txn(row.date, txn_status([r for r in (row, mirror) if r]),
                  f"Transfer | {from_name} → {to_name}")
        txn.comments = row_comments(row) or (row_comments(mirror) if mirror else [])
        txn.post(src, -amount)
        txn.post(dst, amount)
        self.add(txn, row.idx)

    def emit_opening(self, row):
        txn = Txn(row.date, txn_status([row]), f"Opening Balance | {row.account}")
        txn.comments = row_comments(row, include_memo=False)
        txn.post(self.asset(row.account), row.amount)
        txn.post(self.settings["opening_balances_account"], -row.amount)
        self.add(txn, row.idx)

    def emit_adjustment(self, row):
        txn = Txn(row.date, txn_status([row]), f"{ADJUSTMENT_PAYEE} | {row.account}")
        txn.comments = row_comments(row)
        txn.post(self.asset(row.account), row.amount)
        txn.post(self.settings["balance_adjustments_account"], -row.amount)
        self.add(txn, row.idx)

    def emit_simple(self, row):
        txn = Txn(row.date, txn_status([row]), self.payee(row.payee) or "(no payee)")
        txn.comments = row_comments(row)
        txn.post(self.asset(row.account), row.amount)
        txn.post(self.category_account(row), -row.amount)
        self.add(txn, row.idx)

    def emit_split(self, group, consume_mirror):
        members = [r for r in group if r.amount != 0]
        self.stats["skipped_zero"] += len(group) - len(members)
        if not members:
            return
        total = sum(r.amount for r in members)
        payees = {r.payee for r in members}
        payee = (payees.pop() if len(payees) == 1
                 else max(members, key=lambda r: abs(r.amount)).payee)
        txn = Txn(members[0].date, txn_status(members), self.payee(payee) or "(no payee)")
        if members[0].flag:
            txn.comments.append(f"flag: {members[0].flag}")
        txn.post(self.asset(members[0].account), total)
        for r in members:
            note_parts = []
            if r.payee and len({m.payee for m in members}) > 1 and r.payee != payee:
                note_parts.append(self.payee(r.payee))
            if r.split_memo:
                note_parts.append(r.split_memo)
            note = " — ".join(note_parts) if note_parts else None
            if r.is_transfer:
                # A transfer nested in a split: post to the target account and
                # consume its standalone mirror row so it isn't emitted twice.
                target = self.asset(r.transfer_target)
                if consume_mirror(r.account, r.transfer_target, r.date, r.amount) is None:
                    self.warnings.append(
                        f"split transfer at row {r.idx + 2} has no mirror row")
                txn.post(target, -r.amount, note)
            else:
                txn.post(self.category_account(r), -r.amount, note)
        self.add(txn, members[0].idx)


# ── journal rendering ─────────────────────────────────────────────────────────

def format_amount(amount, currency):
    q = amount.quantize(Decimal("0.01"))
    return f"{q} {currency}"


def render_txn(txn, currency):
    lines = [f"{txn.date.isoformat()} {txn.status} {txn.description}"]
    for c in txn.comments:
        lines.append(f"    ; {c}")
    for account, amount, comment in txn.postings:
        amt = format_amount(amount, currency)
        pad = max(1, 64 - len(account) - 4)
        line = f"    {account}{' ' * pad}{amt:>14}"
        lines.append(line)
        if comment:
            lines.append(f"        ; {comment}")
    return "\n".join(lines)


def write_journals(txns, out_dir, currency):
    """Write DIR/YYYY/MM.journal files; returns the relative paths written."""
    by_month = defaultdict(list)
    for t in txns:
        by_month[(t.date.year, t.date.month)].append(t)
    written = []
    for (year, month) in sorted(by_month):
        # Newest-first exports get chronological order via -order (original
        # file position) as the tiebreaker within a day.
        month_txns = sorted(by_month[(year, month)], key=lambda t: (t.date, -t.order))
        rel = f"{year}/{month:02d}.journal"
        path = Path(out_dir) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        header = f"; {year} / {month:02d} — {calendar.month_name[month]}"
        body = "\n\n".join(render_txn(t, currency) for t in month_txns)
        path.write_text(f"{header}\n\n{body}\n", encoding="utf-8")
        written.append(rel)
    return written


# ── convert ───────────────────────────────────────────────────────────────────

def cmd_convert(args):
    settings, accounts, categories, payees, rules = load_mapping(args.mapping)
    records = read_rows(args.register)
    rows = parse_rows(records, settings["date_format"])
    cutoff = date.fromisoformat(settings["cutoff"]) if settings.get("cutoff") else None

    in_scope = [r for r in rows if not cutoff or r.date < cutoff]
    validate_mapping(in_scope, settings, accounts, categories)

    conv = Converter(settings, accounts, categories, payees, rules)
    conv.convert(rows, cutoff)
    written = write_journals(conv.txns, args.out, settings["currency"])

    # Expected balances at the cutoff, in the target account namespace —
    # cross-check these against `hledger bal` after including the files.
    expected = defaultdict(Decimal)
    for r in in_scope:
        expected[accounts[r.account]] += r.amount

    print("Conversion report")
    print("=================")
    print(f"Rows read:               {len(rows)}")
    print(f"Rows skipped (cutoff):   {len(rows) - len(in_scope)}")
    print(f"Rows skipped (zero):     {conv.stats['skipped_zero']}")
    print(f"Transactions written:    {conv.stats['transactions']}")
    print(f"Internal transfers dropped (same mapped account): {conv.stats['skipped_internal']}")
    print(f"Uncategorized rows routed to fallback accounts:   {len(conv.uncategorized)}")
    print(f"Files written under {args.out}:")
    for rel in written:
        print(f"  {rel}")
    print(f"\nExpected balances at cutoff ({settings.get('cutoff') or 'end of data'}) "
          f"in {settings['currency']} — compare with `hledger bal -e <cutoff>`:")
    for account in sorted(expected):
        if expected[account] != 0:
            print(f"  {account:55s} {expected[account]:>14.2f}")
    if conv.uncategorized:
        print(f"\nUncategorized rows ({len(conv.uncategorized)}, first 30):")
        for r in conv.uncategorized[:30]:
            print(f"  row {r.idx + 2}: {r.date} {r.account!r} {r.payee!r} {r.amount}")
    if conv.warnings:
        print(f"\nWarnings ({len(conv.warnings)}, first 50):")
        for w in conv.warnings[:50]:
            print(f"  - {w}")
    else:
        print("\nNo warnings.")


# ── entry point ───────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan", help="inventory the export, emit a mapping template")
    p_scan.add_argument("register", help="path to the YNAB Register CSV")
    p_scan.add_argument("--mapping-out", help="write a mapping template JSON here")
    p_scan.set_defaults(func=cmd_scan)

    p_conv = sub.add_parser("convert", help="convert the export to journal files")
    p_conv.add_argument("register", help="path to the YNAB Register CSV")
    p_conv.add_argument("--mapping", required=True, help="completed mapping JSON")
    p_conv.add_argument("--out", required=True, help="output directory for YYYY/MM.journal files")
    p_conv.set_defaults(func=cmd_convert)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
