from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import sys
from pathlib import Path

from .adapters import ingest_jsonl, scan_roots
from .db import connect
from .pricing import PriceBook
from .report import build_report_data, summary_text, write_report
from .util import (
    app_data_dir,
    parse_bound,
    repository_root,
    utc_now,
)
from .workitems import (
    GitError,
    add_attribution,
    create_work_item,
    auto_assign_by_branch,
    clear_attribution,
    infer_by_merge_window,
    list_work_items,
    resolve_work_item,
    session_summary,
    sync_work_items,
)


def _repos(values) -> list[str]:
    return [repository_root(str(Path(value).expanduser().resolve())) for value in (values or [])]


def _sources(value) -> list[str] | None:
    if not value:
        return None
    return [part.strip() for part in value.split(",") if part.strip()]


def _bounds(since: str | None, until: str | None):
    return (
        parse_bound(since, end=False) if since else None,
        parse_bound(until, end=True) if until else None,
    )


def _add_filter_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo", action="append", help="repository root; repeat for several")
    parser.add_argument("--since", metavar="DATE", help="first local day, inclusive")
    parser.add_argument("--until", metavar="DATE", help="last local day, inclusive")
    parser.add_argument("--source", help="optional filter; omit for all locally detected sources: claude,kimi,dsh,codex")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="costoscope")
    parser.add_argument("--data-dir", help="private data directory; defaults to the per-user application data directory")
    commands = parser.add_subparsers(dest="command", required=True)

    scan = commands.add_parser("scan", help="read new local usage records")
    scan.add_argument("--repo", action="append", help="limit scanning to a repository; repeat for several")
    scan.add_argument("--source", help="optional filter; omit to scan every detected local source")
    scan.add_argument("--rescan", action="store_true")
    scan.add_argument("--json", action="store_true")
    scan.set_defaults(func=cmd_scan)

    work_items = commands.add_parser("work-items", help="list or build work items from merged PRs")
    work_commands = work_items.add_subparsers(dest="work_command", required=True)
    work_sync = work_commands.add_parser("sync", help="create work items and commit stats from git and GitHub")
    work_sync.add_argument("--repo", default=".")
    work_sync.add_argument("--no-github", action="store_true")
    work_sync.set_defaults(func=cmd_work_items_sync)
    work_add = work_commands.add_parser("add", help="create a work item for work without a merged PR")
    work_add.add_argument("title")
    work_add.add_argument("--repo", default=".")
    work_add.add_argument("--branch")
    work_add.add_argument("--url")
    work_add.set_defaults(func=cmd_work_items_add)
    work_list = work_commands.add_parser("list", help="list work items")
    work_list.add_argument("--repo")
    work_list.add_argument("--json", action="store_true")
    work_list.set_defaults(func=cmd_work_items_list)

    attribute = commands.add_parser("attribute", help="attach usage to work items")
    attribute_commands = attribute.add_subparsers(dest="attribute_command", required=True)
    attribute_add = attribute_commands.add_parser("add", help="assign matching usage to a work item")
    attribute_add.add_argument("work_item")
    attribute_add.add_argument("--repo")
    attribute_add.add_argument("--session", help="session id or prefix")
    attribute_add.add_argument("--branch")
    attribute_add.add_argument("--source")
    attribute_add.add_argument("--since", metavar="DATE")
    attribute_add.add_argument("--until", metavar="DATE")
    attribute_add.add_argument("--weight", type=float, default=1.0)
    attribute_add.set_defaults(func=cmd_attribute_add)
    attribute_auto = attribute_commands.add_parser("auto", help="link branch usage before each PR merged")
    attribute_auto.add_argument("--repo")
    attribute_auto.add_argument("--json", action="store_true")
    attribute_auto.set_defaults(func=cmd_attribute_auto)
    attribute_infer = attribute_commands.add_parser(
        "infer", help="low-confidence fallback: attach unassigned usage to the next PR merge within a time window"
    )
    attribute_infer.add_argument("--repo")
    attribute_infer.add_argument("--max-hours", type=float, default=72.0)
    attribute_infer.set_defaults(func=cmd_attribute_infer)
    attribute_clear = attribute_commands.add_parser("clear", help="remove manual or automatic attributions")
    attribute_clear.add_argument("--work-item")
    attribute_clear.add_argument("--session")
    attribute_clear.add_argument("--branch")
    attribute_clear.set_defaults(func=cmd_attribute_clear)

    sessions = commands.add_parser("sessions", help="list sessions for attribution and drill-down")
    sessions.add_argument("--repo")
    sessions.add_argument("--unassigned", action="store_true")
    sessions.add_argument("--limit", type=int, default=30)
    sessions.add_argument("--json", action="store_true")
    sessions.set_defaults(func=cmd_sessions)

    summary = commands.add_parser("summary", help="print a concise cost summary")
    _add_filter_arguments(summary)
    summary.add_argument("--json", action="store_true")
    summary.set_defaults(func=cmd_summary)

    report = commands.add_parser("report", help="write a single-file offline HTML report")
    _add_filter_arguments(report)
    report.add_argument("--out", help="output HTML path")
    report.add_argument("--json", action="store_true", help="also print the report data as JSON")
    report.set_defaults(func=cmd_report)

    invoice = commands.add_parser("invoice", help="record and import actual bills")
    invoice_commands = invoice.add_subparsers(dest="invoice_command", required=True)
    invoice_add = invoice_commands.add_parser("add", help="record one bill or subscription")
    invoice_add.add_argument("--provider", required=True)
    invoice_add.add_argument("--start", required=True, help="billing period start, YYYY-MM-DD")
    invoice_add.add_argument("--end", required=True, help="billing period end, YYYY-MM-DD")
    invoice_add.add_argument("--amount", type=float, required=True)
    invoice_add.add_argument("--currency", default="CNY")
    invoice_add.add_argument("--kind", choices=["invoice", "subscription"], default="invoice")
    invoice_add.add_argument("--label", default="")
    invoice_add.add_argument("--source", default="")
    invoice_add.add_argument("--repo")
    invoice_add.set_defaults(func=cmd_invoice_add)
    invoice_list = invoice_commands.add_parser("list", help="list recorded bills")
    invoice_list.add_argument("--json", action="store_true")
    invoice_list.set_defaults(func=cmd_invoice_list)
    invoice_reconcile = invoice_commands.add_parser(
        "reconcile", help="compare recorded bills with same-period API list-price estimates"
    )
    invoice_reconcile.add_argument("--json", action="store_true")
    invoice_reconcile.set_defaults(func=cmd_invoice_reconcile)
    invoice_import = invoice_commands.add_parser("import-csv", help="import a CSV with provider,start,end,amount,currency[,kind,label,source,repo]")
    invoice_import.add_argument("path")
    invoice_import.add_argument("--json", action="store_true")
    invoice_import.set_defaults(func=cmd_invoice_import)

    ingest = commands.add_parser("ingest-jsonl", help="import normalised usage records from JSONL")
    ingest.add_argument("path")
    ingest.add_argument("--source", default="generic")
    ingest.add_argument("--repo")
    ingest.set_defaults(func=cmd_ingest)

    prices = commands.add_parser("prices", help="show the bundled API price cards")
    prices.add_argument("--json", action="store_true")
    prices.set_defaults(func=cmd_prices)

    return parser


def _open(args):
    return connect(app_data_dir(args.data_dir))


def cmd_scan(args):
    connection = _open(args)
    result = scan_roots(connection, repos=_repos(args.repo), sources=_sources(args.source), rescan=args.rescan)
    total = connection.execute("SELECT COUNT(*) AS n FROM usage_event").fetchone()["n"]
    if args.json:
        print(json.dumps({"new": result, "total": total}, ensure_ascii=False))
    else:
        print("New usage records:", ", ".join(f"{key}={value}" for key, value in result.items()) or "none")
        print(f"Ledger now holds {total:,} usage records.")
    connection.close()


def cmd_work_items_sync(args):
    connection = _open(args)
    repo = _repos([args.repo])[0]
    result = sync_work_items(connection, repo, use_github=not args.no_github)
    print(
        f"Work items: {result['work_items']} merged PRs in {result['repo']} "
        f"(GitHub metadata: {'yes' if result['github'] else 'no'})."
    )
    print("Next: costoscope.py attribute auto --repo <path>")
    connection.close()


def cmd_work_items_add(args):
    connection = _open(args)
    repo = _repos([args.repo])[0]
    item = create_work_item(connection, repo, args.title, branch=args.branch, source_url=args.url)
    print(f"Work item {item['id']}: {item['title']}")
    connection.close()


def cmd_work_items_list(args):
    connection = _open(args)
    rows = list_work_items(connection, _repos([args.repo])[0] if args.repo else None)
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        for row in rows:
            print(f"{row['id']:<24} {row.get('merged_at','')[:10]:<10} {row['title']}")
    connection.close()


def cmd_attribute_add(args):
    connection = _open(args)
    repo = _repos([args.repo])[0] if args.repo else None
    item = resolve_work_item(connection, args.work_item, repo)
    since, until = _bounds(args.since, args.until)
    result = add_attribution(
        connection,
        item["id"],
        repo=repo,
        session_prefix=args.session,
        branch=args.branch,
        source=args.source,
        since=since,
        until=until,
        weight=args.weight,
    )
    print(
        f"{item['title']} [{item['id']}]: matched {result['matched']}, "
        f"assigned {result['assigned']}, skipped {result['skipped']} (over 100%)."
    )
    connection.close()


def cmd_attribute_auto(args):
    connection = _open(args)
    repos = _repos([args.repo]) if args.repo else [None]
    total = 0
    per_repo = {}
    for repo in repos:
        count = auto_assign_by_branch(connection, repo)
        if repo is not None:
            per_repo[repo] = count
        total += count
    if args.json:
        print(json.dumps({"assigned": total, "repos": per_repo}, ensure_ascii=False))
    else:
        print(f"Assigned {total:,} usage events by branch → merged PR.")
    connection.close()


def cmd_attribute_infer(args):
    connection = _open(args)
    repo = _repos([args.repo])[0] if args.repo else None
    assigned = infer_by_merge_window(connection, repo, max_hours=args.max_hours)
    print(
        f"Inferred {assigned:,} unassigned usage events from the next PR merge "
        f"(max gap {args.max_hours:g}h). They are marked confidence=inferred, not linked."
    )
    connection.close()


def cmd_attribute_clear(args):
    connection = _open(args)
    work_item = resolve_work_item(connection, args.work_item)["id"] if args.work_item else None
    removed = clear_attribution(
        connection, work_item_id=work_item, session_prefix=args.session, branch=args.branch
    )
    print(f"Removed {removed:,} attribution rows.")
    connection.close()


def cmd_sessions(args):
    connection = _open(args)
    repo = _repos([args.repo])[0] if args.repo else None
    rows = session_summary(connection, repo, unassigned_only=args.unassigned)[: args.limit]
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        print(f"{'source':<8} {'last (UTC)':<20} {'events':>6} {'unassigned':>10}  session / branch")
        for row in rows:
            branches = row.get("branches") or ""
            branch = f"  [{branches}]" if branches else ""
            print(
                f"{row['source']:<8} {row['last_at'][:19]:<20} {row['events']:>6} {row['unassigned']:>10}  "
                f"{row['session_id']}{branch}"
            )
    connection.close()


def _report_inputs(connection, args, book):
    repos = _repos(args.repo) if args.repo else None
    since, until = _bounds(args.since, args.until)
    return dict(repos=repos, since=since, until=until, sources=_sources(args.source)), book


def cmd_summary(args):
    connection = _open(args)
    book = PriceBook.load()
    kwargs, book = _report_inputs(connection, args, book)
    data = build_report_data(connection, book, **kwargs)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(summary_text(data))
    connection.close()


def cmd_report(args):
    connection = _open(args)
    book = PriceBook.load()
    kwargs, book = _report_inputs(connection, args, book)
    if args.out:
        out = Path(args.out).expanduser().resolve()
    else:
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        out = app_data_dir(args.data_dir) / "reports" / f"costoscope-{stamp}.html"
    data, path = write_report(connection, book, out, **kwargs)
    print(f"HTML report: {path}")
    print(summary_text(data))
    if args.json:
        print(json.dumps(data, ensure_ascii=False))
    connection.close()


def _insert_invoice(connection, *, provider, start, end, amount, currency, kind, label, source, repo):
    try:
        parsed_start = dt.date.fromisoformat(start)
        parsed_end = dt.date.fromisoformat(end)
    except ValueError as error:
        raise ValueError(f"invalid billing date: {error}") from error
    if parsed_end < parsed_start:
        raise ValueError("billing period end is before its start")
    if amount < 0:
        raise ValueError("invoice amount cannot be negative")
    cursor = connection.execute(
        "INSERT INTO invoice (provider, period_start, period_end, amount, currency, kind, label, source, repo, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            provider.strip().lower(),
            parsed_start.isoformat(),
            parsed_end.isoformat(),
            float(amount),
            currency.strip().upper(),
            kind,
            label or "",
            source or "",
            repo,
            utc_now(),
        ),
    )
    connection.commit()
    return cursor.lastrowid


def cmd_invoice_add(args):
    connection = _open(args)
    repo = _repos([args.repo])[0] if args.repo else None
    invoice_id = _insert_invoice(
        connection,
        provider=args.provider,
        start=args.start,
        end=args.end,
        amount=args.amount,
        currency=args.currency,
        kind=args.kind,
        label=args.label,
        source=args.source,
        repo=repo,
    )
    print(f"Recorded invoice #{invoice_id}.")
    connection.close()


def cmd_invoice_list(args):
    connection = _open(args)
    rows = [dict(row) for row in connection.execute("SELECT * FROM invoice ORDER BY period_start, id").fetchall()]
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        for row in rows:
            print(
                f"#{row['id']} {row['period_start']}..{row['period_end']} {row['provider']} "
                f"{row['kind']} {row['amount']:,.2f} {row['currency']} {row['label']}"
            )
    connection.close()


def cmd_invoice_reconcile(args):
    connection = _open(args)
    data = build_report_data(connection, PriceBook.load())
    rows = data["invoices"]
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    elif not rows:
        print("No invoices recorded. Add one with: costoscope.py invoice add ...")
    else:
        print(f"{'id':>3}  {'period':<25} {'provider':<14} {'actual CNY':>12} {'estimate':>12} {'difference':>12}")
        for row in rows:
            actual = row.get("amount_cny")
            estimate = row.get("estimate_cny") or 0.0
            actual_text = f"{actual:,.2f}" if actual is not None else f"{row['currency']} {row['amount']:,.2f}"
            difference = f"{actual - estimate:+,.2f}" if actual is not None else "no fx rate"
            print(
                f"{row['id']:>3}  {row['period_start']}..{row['period_end']}  "
                f"{row['provider']:<14} {actual_text:>12} {estimate:>12,.2f} {difference:>12}"
            )
        print("Estimate is same-period API list-price usage, not actual billing. "
              "A nonzero difference does not by itself imply an error.")
    connection.close()


def cmd_invoice_import(args):
    connection = _open(args)
    added = 0
    with open(args.path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        required = {"provider", "start", "end", "amount", "currency"}
        if not reader.fieldnames or not required.issubset({name.strip() for name in reader.fieldnames}):
            raise ValueError(f"CSV needs columns: {', '.join(sorted(required))}")
        for line, row in enumerate(reader, start=2):
            row = {key.strip(): (value or "").strip() for key, value in row.items() if key}
            try:
                _insert_invoice(
                    connection,
                    provider=row["provider"],
                    start=row["start"],
                    end=row["end"],
                    amount=float(row["amount"]),
                    currency=row["currency"],
                    kind=row.get("kind") or "invoice",
                    label=row.get("label", ""),
                    source=row.get("source", ""),
                    repo=row.get("repo") or None,
                )
            except (ValueError, KeyError) as error:
                raise ValueError(f"CSV line {line}: {error}") from error
            added += 1
    if args.json:
        print(json.dumps({"imported": added}, ensure_ascii=False))
    else:
        print(f"Imported {added} invoice rows.")
    connection.close()


def cmd_ingest(args):
    connection = _open(args)
    repo = _repos([args.repo])[0] if args.repo else None
    inserted = ingest_jsonl(connection, Path(args.path), source=args.source, repo=repo)
    print(f"Ingested {inserted:,} new usage records.")
    connection.close()


def cmd_prices(args):
    book = PriceBook.load()
    rows = []
    for entry in book.models:
        rows.append(
            {
                "provider": entry.get("provider"),
                "model": entry.get("model"),
                "currency": entry.get("currency"),
                "input": entry.get("input", "tiered"),
                "output": entry.get("output", "tiered"),
                "assumed": bool(entry.get("assumed", False)),
            }
        )
    if args.json:
        print(json.dumps({"as_of": book.as_of, "fx": book.fx, "models": rows}, ensure_ascii=False, indent=2))
    else:
        print(f"Price cards as of {book.as_of}; USD→CNY {book.fx.get('USD', 0):g}")
        for row in rows:
            print(
                f"{row['provider']:<10} {row['model']:<24} {row['currency']} "
                f"in={row['input']} out={row['output']} {'(assumed)' if row['assumed'] else ''}"
            )


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except (ValueError, GitError, FileNotFoundError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
