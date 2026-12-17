from __future__ import annotations

import base64
import collections
import datetime as dt
import html
from functools import lru_cache
from pathlib import Path

from .pricing import PriceBook, price_event
from .util import compact_money, local_date, money, parse_bound, utc_now


@lru_cache(maxsize=1)
def _inter_font_css() -> str:
    font_dir = Path(__file__).resolve().parents[2] / "assets" / "fonts"
    faces = []
    for weight in (400, 500, 600, 700):
        path = font_dir / f"inter-{weight}.woff2"
        if not path.is_file():
            continue
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        faces.append(
            "@font-face { font-family:'Inter'; font-style:normal; "
            f"font-weight:{weight}; font-display:swap; "
            f"src:url(data:font/woff2;base64,{encoded}) format('woff2'); }}"
        )
    return "\n".join(faces)


def _placeholders(count: int) -> str:
    return ",".join("?" for _ in range(count))



_PROVIDER_SOURCE_ALIASES = {
    "anthropic": "claude",
    "claude": "claude",
    "claude code": "claude",
    "kimi": "kimi",
    "kimi code": "kimi",
    "deepseek": "dsh",
    "dsh": "dsh",
    "openai": "codex",
    "codex": "codex",
}


def _invoice_sources(invoice: dict) -> list[str]:
    explicit = [part.strip() for part in (invoice.get("source") or "").split(",") if part.strip()]
    if explicit:
        return explicit
    provider = (invoice.get("provider") or "").strip().lower()
    alias = _PROVIDER_SOURCE_ALIASES.get(provider)
    return [alias] if alias else []


def _estimate_invoice_usage(
    connection,
    book: PriceBook,
    invoice: dict,
    *,
    repos: list[str] | None = None,
    sources: list[str] | None = None,
) -> tuple[float, int]:
    """Price usage in the invoice period, scoped to its source and repo when known."""
    clauses = ["occurred_at >= ?", "occurred_at < ?"]
    args = [parse_bound(invoice["period_start"]), parse_bound(invoice["period_end"], end=True)]
    match_sources = _invoice_sources(invoice)
    if match_sources:
        clauses.append("source IN (" + _placeholders(len(match_sources)) + ")")
        args.extend(match_sources)
    elif sources:
        clauses.append("source IN (" + _placeholders(len(sources)) + ")")
        args.extend(sources)
    if invoice.get("repo"):
        clauses.append("repo = ?")
        args.append(invoice["repo"])
    elif repos:
        clauses.append("repo IN (" + _placeholders(len(repos)) + ")")
        args.extend(repos)
    rows = connection.execute(
        "SELECT * FROM usage_event WHERE " + " AND ".join(clauses), args
    ).fetchall()
    total = 0.0
    paid_events = 0
    for row in rows:
        result = price_event(dict(row), book)
        if result["priced"]:
            total += float(result["amount_cny"])
            paid_events += 1
    return total, paid_events


def _invoice_amount_cny(invoice: dict, book: PriceBook) -> float | None:
    currency = (invoice.get("currency") or "CNY").upper()
    amount = float(invoice.get("amount") or 0.0)
    if currency == "CNY":
        return amount
    rate = book.fx.get(currency)
    return amount * float(rate) if rate is not None else None


def build_report_data(
    connection,
    book: PriceBook,
    *,
    repos: list[str] | None = None,
    since: str | None = None,
    until: str | None = None,
    sources: list[str] | None = None,
    generated_at: str | None = None,
) -> dict:
    """Aggregate the ledger into the single data object every view uses."""
    where = []
    arguments: list = []
    if repos:
        where.append(f"repo IN ({_placeholders(len(repos))})")
        arguments.extend(repos)
    if since:
        where.append("occurred_at >= ?")
        arguments.append(since)
    if until:
        where.append("occurred_at < ?")
        arguments.append(until)
    if sources:
        where.append(f"source IN ({_placeholders(len(sources))})")
        arguments.extend(sources)
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    rows = connection.execute(f"SELECT * FROM usage_event{where_sql}", arguments).fetchall()
    events = [dict(row) for row in rows]

    all_attributions = connection.execute(
        "SELECT event_id, work_item_id, weight, method, confidence FROM attribution"
    ).fetchall()
    attributions = collections.defaultdict(list)
    for row in all_attributions:
        attributions[row["event_id"]].append(dict(row))
    work_items = {
        row["id"]: dict(row)
        for row in connection.execute("SELECT * FROM work_item").fetchall()
    }

    feature_amount = collections.defaultdict(float)
    feature_events = collections.defaultdict(int)
    feature_sessions = collections.defaultdict(lambda: collections.defaultdict(float))
    day_amount = collections.defaultdict(float)
    source_amount = collections.defaultdict(float)
    source_events = collections.Counter()
    source_priced_events = collections.Counter()
    model_amount = collections.defaultdict(float)
    model_events = collections.Counter()
    model_tokens = collections.Counter()
    component_amount = collections.Counter()
    component_tokens = collections.Counter()
    session_amount = collections.defaultdict(float)
    session_events = collections.Counter()
    session_tokens = collections.Counter()
    session_models = collections.defaultdict(set)
    session_branches = collections.defaultdict(collections.Counter)
    session_first: dict = {}
    session_last: dict = {}
    unassigned_branch_amount = collections.defaultdict(float)
    unassigned_branch_events = collections.Counter()
    method_amount = collections.Counter()
    confidence_amount = collections.Counter()
    time_tier_amount = collections.defaultdict(float)
    time_tier_events = collections.Counter()
    time_tier_tokens = collections.Counter()
    unpriced_events = 0
    unpriced_models = collections.defaultdict(lambda: {"events": 0, "tokens": 0})
    attributed_amount = 0.0
    unassigned_amount = 0.0
    unassigned_events = 0
    over_allocated = 0
    priced_tokens = 0
    total_tokens = 0
    first_at = last_at = None

    def tokens_of(event: dict) -> int:
        return sum(
            int(event.get(name) or 0)
            for name in (
                "input_tokens",
                "output_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
            )
        )

    for event in events:
        occurred_at = event["occurred_at"]
        if first_at is None or occurred_at < first_at:
            first_at = occurred_at
        if last_at is None or occurred_at > last_at:
            last_at = occurred_at
        day = local_date(occurred_at)
        source = event["source"]
        source_events[source] += 1
        event_tokens = tokens_of(event)
        total_tokens += event_tokens
        component_tokens["input"] += int(event.get("input_tokens") or 0)
        component_tokens["output"] += int(event.get("output_tokens") or 0)
        component_tokens["cache_read"] += int(event.get("cache_read_tokens") or 0)
        component_tokens["cache_write"] += int(event.get("cache_write_tokens") or 0)
        session_key = (source, event["session_id"])
        session_events[session_key] += 1
        session_tokens[session_key] += event_tokens
        if session_key not in session_first or occurred_at < session_first[session_key]:
            session_first[session_key] = occurred_at
        if session_key not in session_last or occurred_at > session_last[session_key]:
            session_last[session_key] = occurred_at
        session_models[session_key].add(event["model"])
        session_branches[session_key][event.get("branch") or ""] += 1
        result = price_event(event, book)
        amount = 0.0
        if result["priced"]:
            amount = float(result["amount_cny"])
            priced_tokens += tokens_of(event)
            source_priced_events[source] += 1
            day_amount[day] += amount
            source_amount[source] += amount
            model = f"{event.get('provider') or '?'} / {event['model']}"
            model_amount[model] += amount
            model_events[model] += 1
            model_tokens[model] += event_tokens
            if result.get("time_tier"):
                time_tier_amount[result["time_tier"]] += amount
                time_tier_events[result["time_tier"]] += 1
                time_tier_tokens[result["time_tier"]] += event_tokens
            for key, value in result["parts_cny"].items():
                component_amount[key] += value
        else:
            unpriced_events += 1
            key = f"{event.get('provider') or '?'} / {event['model']}"
            info = unpriced_models[key]
            info["events"] += 1
            info["tokens"] += event_tokens

        session_amount[session_key] += amount
        allocations = attributions.get(event["id"], [])
        weight_total = sum(float(item["weight"]) for item in allocations)
        if weight_total > 1.000001:
            over_allocated += 1
        scale = 1.0 if weight_total <= 1 else 1.0 / weight_total
        if allocations and amount:
            for item in allocations:
                share = float(item["weight"]) * scale
                contribution = amount * share
                work_item_id = item["work_item_id"]
                feature_amount[work_item_id] += contribution
                feature_events[work_item_id] += 1
                feature_sessions[work_item_id][(event["source"], event["session_id"])] += contribution
                method_amount[item["method"]] += contribution
                confidence_amount[item.get("confidence") or "unknown"] += contribution
                attributed_amount += contribution
        if allocations and amount:
            remainder = amount * max(0.0, 1.0 - min(weight_total, 1.0))
        else:
            remainder = amount
        if remainder > 0.000001:
            unassigned_amount += remainder
            unassigned_events += 1
            unassigned_branch_amount[event.get("branch") or ""] += remainder
            unassigned_branch_events[event.get("branch") or ""] += 1
    features = []
    for work_item_id, amount in feature_amount.items():
        item = work_items.get(work_item_id) or {
            "id": work_item_id,
            "title": work_item_id,
            "kind": "unknown",
            "repo": "",
            "source_url": "",
        }
        sessions = [
            {"source": source, "session_id": session_id, "amount_cny": session_amount}
            for (source, session_id), session_amount in sorted(
                feature_sessions[work_item_id].items(), key=lambda pair: -pair[1]
            )
        ]
        features.append(
            {
                "id": work_item_id,
                "title": item["title"],
                "repo": item.get("repo", ""),
                "kind": item.get("kind", ""),
                "url": item.get("source_url") or "",
                "amount_cny": amount,
                "event_count": feature_events[work_item_id],
                "sessions": sessions,
            }
        )
    features.sort(key=lambda item: -item["amount_cny"])

    # Allocate each work item across its commits by changed lines, then roll up
    # those same commit shares into modules. The UI marks this allocation as an
    # estimate; the raw work-item total is authoritative.
    commit_rows = connection.execute(
        "SELECT c.work_item_id, c.sha, c.authored_at, c.subject, "
        "       c.additions + c.deletions AS changes "
        "FROM git_commit c WHERE c.work_item_id IS NOT NULL"
    ).fetchall()
    commits_by_item = collections.defaultdict(list)
    for row in commit_rows:
        commits_by_item[row["work_item_id"]].append(dict(row))
    module_rows = connection.execute(
        "SELECT c.work_item_id, cf.module, SUM(cf.additions + cf.deletions) AS changes "
        "FROM commit_file cf JOIN git_commit c ON c.repo=cf.repo AND c.sha=cf.sha "
        "WHERE c.work_item_id IS NOT NULL GROUP BY c.work_item_id, cf.module"
    ).fetchall()
    module_changes = collections.defaultdict(lambda: collections.defaultdict(float))
    for row in module_rows:
        module_changes[row["work_item_id"]][row["module"] or "unmapped"] += float(row["changes"] or 0)

    by_commit = []
    by_module = collections.defaultdict(float)
    for work_item_id, amount in feature_amount.items():
        commits = [entry for entry in commits_by_item.get(work_item_id, []) if entry["changes"] > 0]
        total_changes = sum(entry["changes"] for entry in commits)
        if total_changes:
            for entry in commits:
                by_commit.append(
                    {
                        "work_item_id": work_item_id,
                        "work_item_title": work_items.get(work_item_id, {}).get("title", work_item_id),
                        "sha": entry["sha"],
                        "short_sha": entry["sha"][:8],
                        "subject": entry["subject"],
                        "authored_at": entry["authored_at"],
                        "amount_cny": amount * entry["changes"] / total_changes,
                        "extra": entry["changes"],
                    }
                )
        weights = module_changes.get(work_item_id) or {}
        weight_sum = sum(weights.values())
        if weight_sum:
            for module, changes in weights.items():
                by_module[module] += amount * changes / weight_sum
        else:
            by_module["unmapped"] += amount
    by_commit.sort(key=lambda item: -item["amount_cny"])
    modules = [
        {"module": module, "amount_cny": amount}
        for module, amount in sorted(by_module.items(), key=lambda pair: -pair[1])
    ]

    by_model = [
        {"model": model, "amount_cny": amount, "event_count": model_events[model], "token_count": model_tokens[model]}
        for model, amount in sorted(model_amount.items(), key=lambda pair: -pair[1])
    ]
    by_source = [
        {
            "source": source,
            "amount_cny": source_amount.get(source, 0.0),
            "event_count": source_events[source],
            "priced_event_count": source_priced_events.get(source, 0),
        }
        for source in sorted(source_events)
    ]
    component_labels = {
        "input": "Uncached input",
        "output": "Output",
        "cache_read": "Cache read",
        "cache_write": "Cache write",
    }
    components = [
        {
            "key": key,
            "label": component_labels[key],
            "amount_cny": component_amount.get(key, 0.0),
            "token_count": component_tokens.get(key, 0),
        }
        for key in ("input", "output", "cache_read", "cache_write")
    ]
    sessions = [
        {
            "session_id": key[1],
            "source": key[0],
            "amount_cny": amount,
            "event_count": session_events[key],
            "token_count": session_tokens[key],
            "first_at": session_first.get(key),
            "last_at": session_last.get(key),
            "branch": session_branches[key].most_common(1)[0][0] if session_branches[key] else "",
            "models": sorted(session_models[key]),
        }
        for key, amount in sorted(session_amount.items(), key=lambda pair: -pair[1])
    ]
    unassigned_branches = [
        {"branch": branch, "amount_cny": amount, "event_count": unassigned_branch_events[branch]}
        for branch, amount in sorted(unassigned_branch_amount.items(), key=lambda pair: -pair[1])[:10]
    ]
    if repos:
        work_item_count = connection.execute(
            "SELECT COUNT(*) FROM work_item WHERE repo IN (" + _placeholders(len(repos)) + ")", repos
        ).fetchone()[0]
    else:
        work_item_count = connection.execute("SELECT COUNT(*) FROM work_item").fetchone()[0]

    invoices = []
    for row in connection.execute("SELECT * FROM invoice ORDER BY period_start, id").fetchall():
        invoice = dict(row)
        if repos and invoice.get("repo") and invoice["repo"] not in repos:
            continue
        invoices.append(invoice)
    for invoice in invoices:
        estimate, matched_events = _estimate_invoice_usage(
            connection, book, invoice, repos=repos, sources=sources
        )
        actual = _invoice_amount_cny(invoice, book)
        invoice["estimate_cny"] = estimate
        invoice["estimate_event_count"] = matched_events
        invoice["amount_cny"] = actual
        invoice["difference_cny"] = actual - estimate if actual is not None else None
        invoice["matched_sources"] = _invoice_sources(invoice) or ["all"]

    return {
        "meta": {
            "app": "costoscope",
            "generated_at": generated_at or utc_now(),
            "basis": "api_list_price",
            "currency": "CNY",
            "price_as_of": book.as_of,
            "fx": book.fx,
            "repos": list(repos or []),
            "sources": list(sources or []),
            "included_sources": sorted(source_events),
            "since": since,
            "until": until,
            "timezone": str(dt.datetime.now().astimezone().tzinfo),
        },
        "summary": {
            "total_cny": sum(component_amount.values()),
            "event_count": len(events),
            "priced_event_count": len(events) - unpriced_events,
            "unpriced_event_count": unpriced_events,
            "session_count": len({(event["source"], event["session_id"]) for event in events}),
            "attributed_cny": attributed_amount,
            "unassigned_cny": unassigned_amount,
            "unassigned_event_count": unassigned_events,
            "over_allocated_events": over_allocated,
            "first_at": first_at,
            "last_at": last_at,
            "priced_token_count": priced_tokens,
            "token_count": total_tokens,
        },
        "components": components,
        "by_feature": features,
        "by_day": [
            {"date": date, "amount_cny": amount}
            for date, amount in sorted(day_amount.items())
        ],
        "by_model": by_model,
        "by_source": by_source,
        "sessions": sessions,
        "unassigned_branches": unassigned_branches,
        "work_item_count": work_item_count,
        "by_module": modules,
        "by_commit": by_commit,
        "by_method": dict(method_amount),
        "by_confidence": dict(confidence_amount),
        "by_time_tier": [
            {
                "tier": tier,
                "amount_cny": amount,
                "event_count": time_tier_events[tier],
                "token_count": time_tier_tokens[tier],
            }
            for tier, amount in sorted(time_tier_amount.items(), key=lambda pair: -pair[1])
        ],
        "unpriced_models": [
            {"model": model, **info}
            for model, info in sorted(unpriced_models.items(), key=lambda pair: -pair[1]["events"])
        ],
        "invoices": invoices,
    }


def summary_text(data: dict) -> str:
    summary = data["summary"]
    meta = data["meta"]
    lines = [
        f"AI development cost · API list price estimate · prices as of {meta['price_as_of']}",
        f"Total: {money(summary['total_cny'])}  |  events: {summary['event_count']:,}  "
        f"| sessions: {summary['session_count']:,}",
        f"Attributed: {money(summary['attributed_cny'])}  |  unassigned: {money(summary['unassigned_cny'])}  "
        f"| unpriced events: {summary['unpriced_event_count']:,}",
    ]
    inferred = (data.get("by_confidence") or {}).get("inferred", 0.0)
    if inferred:
        lines.append(f"Inferred attribution: {money(inferred)} (confidence=inferred; not direct evidence).")
    if summary["over_allocated_events"]:
        lines.append(
            f"WARNING: {summary['over_allocated_events']} events were over-allocated and were scaled to 100%."
        )
    if data["by_feature"]:
        lines.append("")
        lines.append("Top work items:")
        for feature in data["by_feature"][:15]:
            share = feature["amount_cny"] / summary["total_cny"] * 100 if summary["total_cny"] else 0
            lines.append(
                f"  {compact_money(feature['amount_cny']):>10}  {share:5.1f}%  {feature['title']}  [{feature['id']}]"
            )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# HTML report
# ---------------------------------------------------------------------------


def _esc(value) -> str:
    return html.escape(str(value), quote=True)


SOURCE_LABELS = {
    "claude": "Claude Code",
    "kimi": "Kimi Code",
    "dsh": "DSH",
    "codex": "Codex CLI",
    "generic": "JSONL",
}


def _source_label(source: str) -> str:
    return SOURCE_LABELS.get(source, source or "unknown source")


def _short(text: str, limit: int = 110) -> str:
    text = str(text)
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _repo_label(path: str) -> str:
    name = Path(path).name
    return name[:1].upper() + name[1:] if name else name


def _display_range(meta: dict) -> str:
    since = meta.get("since")
    until = meta.get("until")
    if not since and not until:
        return "All time"
    start_text = local_date(since) if since else "earliest"
    if until:
        point = dt.datetime.fromisoformat(until.replace("Z", "+00:00")) - dt.timedelta(seconds=1)
        end_text = local_date(point.isoformat())
    else:
        end_text = "now"
    return f"{start_text} – {end_text}"


def _scope_meta(data: dict) -> tuple[str, str]:
    meta = data.get("meta", {})
    included = meta.get("included_sources") or [row["source"] for row in data.get("by_source", [])]
    labels = " · ".join(_source_label(source) for source in included) or "no sources"
    filtered = [source for source in (meta.get("sources") or []) if source]
    inline = (
        f'<span class="field"><span class="field-label">Time</span>{_esc(_display_range(meta))}</span>'
        f'<span class="field"><span class="field-label">Source</span>{_esc(labels)}</span>'
        f'<span class="field"><span class="field-label">Prices</span>{_esc(meta.get("price_as_of", "—"))}</span>'
        f'<span class="field"><span class="field-label">Basis</span>API list-price equivalent · not an invoice</span>'
    )
    if filtered:
        visible = " · ".join(_source_label(source) for source in filtered)
        alert = (
            '<div class="filter-alert"><strong>Source filter</strong>'
            f'<span>This report includes only <b>{_esc(visible)}</b>; sources outside the filter are not included in any amount'
            " (not zero — simply not queried).</span></div>"
        )
    else:
        alert = ""
    return inline, alert


def _findings(data: dict) -> str:
    summary = data["summary"]
    total = summary["total_cny"]
    bits: list[str] = []
    if data["by_feature"] and total:
        top = data["by_feature"][:3]
        top_amount = sum(item["amount_cny"] for item in top)
        names = ", ".join(_short(item["title"], 48) for item in top)
        bits.append(
            f'The 3 most expensive features total <strong>{money(top_amount)}</strong> ({top_amount / total * 100:.1f}%): {_esc(names)}.'
        )
    if total and data.get("sessions"):
        top_session = data["sessions"][0]
        session_share = top_session["amount_cny"] / total * 100
        if session_share >= 50:
            bits.append(
                f'The most expensive session accounts for <strong>{session_share:.1f}%</strong> of total'
                f' ({money(top_session["amount_cny"])}, {top_session["event_count"]:,} requests); see "By session" below.'
            )
    if summary["unassigned_cny"] > 0.01:
        share = summary["unassigned_cny"] / total * 100 if total else 0
        bits.append(
            f'<strong>{_esc(money(summary["unassigned_cny"]))}</strong> ({share:.1f}%) has no feature attribution yet.'
        )
    if summary["unpriced_event_count"]:
        bits.append(f'<strong>{summary["unpriced_event_count"]:,} requests are unpriced</strong>; they are not included in any amount.')
    if data["components"]:
        biggest = max(data["components"], key=lambda item: item["amount_cny"])
        if total and biggest["amount_cny"]:
            bits.append(
                f'The largest cost component is <strong>{_esc(biggest["label"])}</strong>, '
                f'{money(biggest["amount_cny"])} ({biggest["amount_cny"] / total * 100:.1f}%).'
            )
    inferred = (data.get("by_confidence") or {}).get("inferred", 0.0)
    if inferred:
        bits.append(
            f'<strong>{_esc(money(inferred))} is inferred attribution</strong> (confidence=inferred): '
            "read the evidence split under Data quality; do not treat it as direct evidence."
        )
    if not bits:
        return ""
    return '<div class="findings">' + "".join(f"<p>{bit}</p>" for bit in bits) + "</div>"


def _days_with_zero(data: dict) -> list[tuple[dt.date, float]]:
    by_day = {day["date"]: float(day["amount_cny"]) for day in data["by_day"]}
    if not by_day:
        return []
    first = dt.date.fromisoformat(min(by_day))
    last = dt.date.fromisoformat(max(by_day))
    days = []
    while first <= last:
        days.append((first, by_day.get(first.isoformat(), 0.0)))
        first += dt.timedelta(days=1)
    return days


def _bucket_days(days: list[tuple[dt.date, float]], grain: str) -> list[dict]:
    groups: dict[dt.date, dict] = {}
    for day, amount in days:
        if grain == "week":
            key = day - dt.timedelta(days=day.weekday())
        elif grain == "month":
            key = day.replace(day=1)
        else:
            key = day
        group = groups.setdefault(key, {"start": day, "end": day, "amount": 0.0})
        group["end"] = day
        group["amount"] += amount
    result = []
    for group in sorted(groups.values(), key=lambda entry: entry["start"]):
        start, end = group["start"], group["end"]
        if grain == "day":
            label = start.isoformat()[5:]
        elif grain == "week":
            label = f"{start:%m-%d}–{end:%m-%d}"
        else:
            label = f"{start.month} Month"
        result.append({"label": label, "start": start, "end": end, "amount": group["amount"]})
    return result


def _date_note(data: dict, grain: str) -> str:
    days = _days_with_zero(data)
    if not days:
        return "No usage in this range."
    total = sum(amount for _, amount in days)
    active = sum(1 for _, amount in days if amount > 0)
    entries = _bucket_days(days, grain)
    peak = max(entries, key=lambda entry: entry["amount"]) if entries else None
    if grain == "day":
        avg = total / active if active else 0
        head = f"{len(days)} days in range, {active} with spend; average per active day {money(avg)}"
        tail = f"Peak: {peak['label']} at {money(peak['amount'])}." if peak else ""
    elif grain == "week":
        avg = total / len(entries) if entries else 0
        head = f"{len(entries)} weeks; average per week {money(avg)}"
        tail = f"Peak: {peak['label']} at {money(peak['amount'])}." if peak else ""
    else:
        head = "; ".join(f"{entry['label']} {money(entry['amount'])}" for entry in entries)
        tail = ""
    return f"{head}. {tail}".strip()


def _date_chart(entries: list[dict], grain: str) -> str:
    if not entries:
        return '<p class="empty">No usage in this range.</p>'
    width, height = 1000, 280
    left, right, top, bottom = 54, 18, 26, 44
    plot_w, plot_h = width - left - right, height - top - bottom
    largest = max(entry["amount"] for entry in entries) or 1.0
    if grain == "day":
        count = len(entries)
        step = plot_w / max(count - 1, 1)
        coords = [
            (left + index * step, top + plot_h - entry["amount"] / largest * plot_h)
            for index, entry in enumerate(entries)
        ]
        line = "M " + " L ".join(f"{x:.1f} {y:.1f}" for x, y in coords)
        area = line + f" L {coords[-1][0]:.1f} {top + plot_h:.1f} L {coords[0][0]:.1f} {top + plot_h:.1f} Z"
        marks = "".join(
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3" class="chart-point"><title>{_esc(entry["label"])}: {money(entry["amount"])}</title></circle>'
            for entry, (x, y) in zip(entries, coords)
            if entry["amount"] > 0
        )
        shapes = f'<path d="{area}" class="chart-area"/><path d="{line}" class="chart-line"/>{marks}'
        label_positions = [(coords[index][0], coords[index][1]) for index in range(count)]
    else:
        slot = plot_w / len(entries)
        bar_width = min(108.0, slot * 0.56)
        shapes = ""
        label_positions = []
        for index, entry in enumerate(entries):
            bar_height = max(2.0, entry["amount"] / largest * plot_h)
            x = left + slot * index + (slot - bar_width) / 2
            y = top + plot_h - bar_height
            shapes += (
                f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_width:.1f}" height="{bar_height:.1f}" rx="3" class="chart-bar">'
                f'<title>{_esc(entry["label"])}: {money(entry["amount"])}</title></rect>'
            )
            label_positions.append((x + bar_width / 2, y))
    labels = []
    if grain == "day":
        if len(entries) >= 5:
            indices = sorted({round(index * (len(entries) - 1) / 4) for index in range(5)})
        else:
            indices = list(range(len(entries)))
    else:
        indices = list(range(len(entries)))
    for index in indices:
        x = label_positions[index][0] if label_positions else left
        labels.append(
            f'<text x="{x:.1f}" y="{height - 14}" text-anchor="middle" class="chart-axis">{_esc(entries[index]["label"])}</text>'
        )
    grid = "".join(
        f'<line x1="{left}" x2="{width - right}" y1="{top + plot_h * part:.1f}" '
        f'y2="{top + plot_h * part:.1f}" class="chart-grid"/>'
        for part in (0, 0.5, 1)
    )
    for part in (0, 1):
        grid += (
            f'<text x="{left - 10}" y="{top + plot_h * part + 4:.1f}" text-anchor="end" class="chart-axis">'
            f'¥{largest * (1 - part):,.0f}</text>'
        )
    return (
        f'<svg class="date-chart" viewBox="0 0 {width} {height}" role="img" aria-label="{_esc(grain)} spend chart">'
        f'{grid}{shapes}{"".join(labels)}</svg>'
    )


def _date_table(entries: list[dict], grain: str) -> str:
    if not entries:
        return '<p class="empty">No numbers.</p>'
    if grain == "day":
        heading, rows = "Day", [entry for entry in entries if entry["amount"] > 0]
    elif grain == "week":
        heading, rows = "Week", entries
    else:
        heading, rows = "Month", entries
    total = sum(row["amount"] for row in rows) or 1.0
    out = [f'<table class="simple-table"><thead><tr><th>{heading}</th><th class="num">Spend</th><th class="num">Share of range</th></tr></thead><tbody>']
    for row in rows:
        out.append(
            f'<tr><td>{_esc(row["label"])}</td><td class="num">{money(row["amount"])}</td>'
            f'<td class="num">{row["amount"] / total * 100:.1f}%</td></tr>'
        )
    out.append("</tbody></table>")
    return "".join(out)


def _date_views(data: dict) -> str:
    days = _days_with_zero(data)
    if not days:
        return '<p class="empty">No usage in this range.</p>'
    labels = {"day": "daily", "week": "weekly", "month": "monthly"}
    tab_labels = {"day": ("Day", "DAY"), "week": ("Week", "WEEK"), "month": ("Month", "MONTH")}
    tabs = []
    panels = []
    for grain in ("day", "week", "month"):
        entries = _bucket_days(days, grain)
        active = "true" if grain == "day" else "false"
        zh, en = tab_labels[grain]
        tabs.append(
            f'<button type="button" role="tab" id="date-tab-{grain}" aria-controls="date-{grain}" '
            f'aria-selected="{active}" data-grain="{grain}" class="{ "active" if grain == "day" else "" }">'
            f'<span class="seg-zh">{zh}</span><span class="seg-en">{en}</span></button>'
        )
        panels.append(
            f'<div class="date-panel" id="date-{grain}" data-view="{grain}" role="tabpanel" '
            f'aria-labelledby="date-tab-{grain}"{"" if grain == "day" else " hidden"}>'
            f'<p class="date-note">{_esc(_date_note(data, grain))}</p>'
            f'{_date_chart(entries, grain)}'
            f'<details class="fold"><summary>View {labels[grain]} numbers</summary>{_date_table(entries, grain)}</details>'
            "</div>"
        )
    return (
        '<div class="date-head"><h2 id="date-heading">By date</h2>'
        '<div class="segmented" role="tablist" aria-label="Date view">' + "".join(tabs) + "</div></div>"
        '<p class="section-note">All three views aggregate the same requests; weeks start on Monday and months are calendar months.</p>'
        + "".join(panels)
    )


def _byline(parts: list[str]) -> str:
    return '<span class="dot">·</span>'.join(parts)


def _model_section(data: dict) -> str:
    total = data["summary"]["total_cny"] or 1.0
    largest = max((row["amount_cny"] for row in data["by_model"]), default=0.0) or 1.0
    rows = []
    for row in data["by_model"]:
        match = row["model"].split(" / ", 1)
        provider, model = (match[0], match[1]) if len(match) == 2 else ("", match[0])
        rows.append(
            f'<tr><td><span class="model-provider">{_esc(provider)}</span>'
            f'<span class="model-name">{_esc(model)}</span>'
            f'<span class="model-meta">{row["event_count"]:,} requests · {_compact_count(row.get("token_count", 0))} token · '
            f'¥{row["amount_cny"] / row["event_count"]:,.2f}/request · ¥{row["amount_cny"] / (row.get("token_count") or 1) * 1_000_000:,.2f}/M</span></td>'
            '<td class="share-cell"><div class="share-wrap"><span class="share-track">'
            f'<span class="share-bar" style="width:{max(1.0, row["amount_cny"] / largest * 100):.1f}%"></span></span>'
            f'<span class="share-pct">{row["amount_cny"] / total * 100:.1f}%</span></div></td>'
            f'<td class="num">{money(row["amount_cny"])}</td></tr>'
        )
    for row in data.get("unpriced_models", []):
        match = row["model"].split(" / ", 1)
        provider, model = (match[0], match[1]) if len(match) == 2 else ("", match[0])
        rows.append(
            f'<tr><td><span class="model-provider">{_esc(provider)}</span>'
            f'<span class="model-name">{_esc(model)}</span>'
            f'<span class="model-meta">{row["events"]:,} requests · {_compact_count(row["tokens"])} token · unpriced</span></td>'
            '<td class="share-cell"><span class="unpriced-note">unpriced</span></td>'
            '<td class="num muted">—</td></tr>'
        )
    models = (
        '<table class="simple-table model-table"><thead><tr><th>Model</th><th>share</th>'
        '<th class="num">spend</th></tr></thead><tbody>' + "".join(rows) + "</tbody></table>"
    )
    source_total = sum(row["amount_cny"] for row in data["by_source"]) or 1.0
    source_rows = ""
    for row in data["by_source"]:
        unpriced_count = row["event_count"] - row["priced_event_count"]
        unpriced_note = f'<br><span class="unpriced-note">{unpriced_count:,} unpriced</span>' if unpriced_count else ""
        source_rows += (
            f'<tr><td>{_esc(_source_label(row["source"]))}</td>'
            f'<td class="num">{money(row["amount_cny"])}</td>'
            f'<td class="num muted">{row["amount_cny"] / source_total * 100:.1f}%</td>'
            f'<td class="num muted">{row["event_count"]:,} requests{unpriced_note}</td></tr>'
        )
    sources = (
        '<table class="simple-table"><thead><tr><th>Source</th><th class="num">spend</th>'
        '<th class="num">Share</th><th class="num">Requests</th></tr></thead><tbody>'
        + source_rows + "</tbody></table>"
    )
    tier_note = ""
    if data.get("by_time_tier"):
        tier_names = {"peak": "peak", "off_peak": "off-peak"}
        tier_note = (
            '<p class="section-note">DeepSeek Flash official time-tiered prices:'
            + "; ".join(
                f'{tier_names.get(item["tier"], item["tier"])} {item["event_count"]:,} requests '
                f'{money(item["amount_cny"])}'
                for item in data["by_time_tier"]
            )
            + '. Beijing time, weekdays 09–12 and 14–18 are peak; no public-holiday exception applies to this period.</p>'
        )
    return (
        '<div class="split-head"><h2 id="model-heading">By model and source</h2>'
        '<p class="section-note">All discovered sources; models with prices are sorted by amount, and unpriced models are also listed. Model IDs keep their original values.</p></div>'
        '<div class="split-grid">'
        f'<div class="split-main"><h3>Models</h3>{models}{tier_note}</div>'
        f'<div class="split-side"><h3>Sources</h3>{sources}</div>'
        "</div>"
    )


def _feature_rows(data: dict) -> str:
    features = data["by_feature"]
    if not features:
        return '<p class="empty">No attributed features yet. Run work-items sync and attribute add first.</p>'
    total = data["summary"]["total_cny"] or 1.0
    largest = max((item["amount_cny"] for item in features), default=0.0) or 1.0
    out = ['<ol class="feature-list">']
    for index, item in enumerate(features, start=1):
        width = max(0.8, item["amount_cny"] / largest * 100)
        share = item["amount_cny"] / total * 100
        link = (
            f' <a href="{_esc(item["url"])}" target="_blank" rel="noreferrer">PR</a>'
            if item.get("url")
            else ""
        )
        out.append(
            '<li class="feature">'
            '<details><summary>'
            f'<span class="rank">{index}</span>'
            '<span class="feature-main">'
            f'<span class="feature-name">{_esc(item["title"])}</span>'
            f'<span class="feature-id">{_esc(item["id"])} {link}</span>'
            '</span>'
            f'<span class="feature-amount">{money(item["amount_cny"])}</span>'
            f'<span class="feature-share">{share:.1f}%</span>'
            '</summary>'
            f'<div class="feature-body"><div class="track"><div class="track-fill" style="width:{width:.1f}%"></div></div>'
            f'<p class="meta-line">{item["event_count"]:,} requests · {share:.1f}% of total</p>'
        )
        if item.get("sessions"):
            out.append('<table class="simple-table"><thead><tr><th>Session</th><th>Source</th><th class="num">amount</th></tr></thead><tbody>')
            for session in item["sessions"][:20]:
                out.append(
                    f'<tr><td><code>{_esc(session["session_id"])}</code></td>'
                    f'<td>{_esc(_source_label(session["source"]))}</td>'
                    f'<td class="num">{money(session["amount_cny"])}</td></tr>'
                )
            out.append("</tbody></table>")
        out.append("</div></details></li>")
    out.append("</ol>")
    return "".join(out)


def _components(data: dict) -> str:
    total = data["summary"]["total_cny"] or 1.0
    order = {"input": "c1", "output": "c2", "cache_read": "c3", "cache_write": "c4"}
    segments = []
    legend = []
    for item in data["components"]:
        share = item["amount_cny"] / total * 100
        segments.append(
            f'<span class="segment {order[item["key"]]}" style="width:{share:.3f}%" '
            f'title="{_esc(item["label"])}: {money(item["amount_cny"])}"></span>'
        )
        legend.append(
            f'<span><i class="swatch {order[item["key"]]}"></i>{_esc(item["label"])} '
            f'<b>{money(item["amount_cny"])}</b> <span class="muted">{share:.1f}%</span></span>'
        )
    return '<div class="stack">' + "".join(segments) + '</div><div class="legend">' + "".join(legend) + "</div>"


def _module_rows(data: dict) -> str:
    rows = data["by_module"]
    if not rows:
        return '<p class="empty">No module data.</p>'
    total = data["summary"]["total_cny"] or 1.0
    out = ['<table class="simple-table"><thead><tr><th>Module</th><th class="num">amount</th><th class="num">Share</th></tr></thead><tbody>']
    for row in rows[:30]:
        out.append(
            f'<tr><td><code>{_esc(row["module"])}</code></td>'
            f'<td class="num">{money(row["amount_cny"])}</td>'
            f'<td class="num muted">{row["amount_cny"] / total * 100:.1f}%</td></tr>'
        )
    out.append("</tbody></table>")
    return "".join(out)


def _commit_table(data: dict) -> str:
    rows = data["by_commit"]
    if not rows:
        return '<p class="empty">No commit data.</p>'
    out = [
        '<p class="section-note">Allocation estimate: work-item total × commit changed-line share; not a true per-request commit cost.</p>',
        '<table class="simple-table"><thead><tr><th>commit</th><th>Work item</th><th class="num">Allocated amount</th></tr></thead><tbody>',
    ]
    for row in rows[:25]:
        out.append(
            f'<tr><td><code>{_esc(row["short_sha"])}</code> <span class="commit-subject">{_esc(_short(row["subject"], 88))}</span></td>'
            f'<td>{_esc(_short(row["work_item_title"], 64))}</td>'
            f'<td class="num">{money(row["amount_cny"])}</td></tr>'
        )
    out.append("</tbody></table>")
    return "".join(out)


def _invoice_section(data: dict) -> str:
    rows = data["invoices"]
    if not rows:
        return (
            '<p class="empty">No actual invoices recorded. This page shows only API list-price equivalents, not actual charges. '
            "Use <code>invoice add</code> to record a bill, then <code>invoice reconcile</code> to compare same-period estimates and differences.</p>"
        )
    out = [
        '<p class="section-note">Actual amounts stay in their invoice currency; the same-period estimate covers only this bill’s dates, source and repository. '
        "When source is missing, common provider aliases are used; an unknown provider is not filtered by source.</p>",
        '<table class="simple-table"><thead><tr><th>Billing period</th><th>Provider / label</th><th>Kind</th><th>Match scope</th>'
        '<th class="num">Actual (CNY)</th><th class="num">Same-period estimate</th><th class="num">Difference</th></tr></thead><tbody>',
    ]
    for row in rows:
        actual = row.get("amount_cny")
        estimate = row.get("estimate_cny") or 0.0
        if actual is None:
            actual_text = f"{row.get('currency', '')} {row.get('amount', 0):,.2f}"
            diff_text = "—"
        else:
            difference = actual - estimate
            actual_text = money(actual)
            diff_text = f"{'+' if difference > 0 else ''}{money(difference)}"
        matched = ", ".join("all sources" if source == "all" else _source_label(source) for source in (row.get("matched_sources") or ["all"]))
        out.append(
            f'<tr><td>{_esc(row["period_start"])} → {_esc(row["period_end"])}</td>'
            f'<td>{_esc(row["provider"])}<br><span class="muted">{_esc(row["label"])}</span></td>'
            f'<td>{_esc(row["kind"])}</td><td>{_esc(matched)}</td>'
            f'<td class="num">{actual_text}</td>'
            f'<td class="num">{money(estimate)}<br><span class="muted">{row.get("estimate_event_count", 0):,} requests</span></td>'
            f'<td class="num">{diff_text}</td></tr>'
        )
    out.append("</tbody></table>")
    return "".join(out)


def _quality(data: dict) -> str:
    summary = data["summary"]
    total = summary["total_cny"] or 1.0
    direct = sum(amount for key, amount in (data.get("by_confidence") or {}).items() if key not in ("inferred", "unknown"))
    inferred = (data.get("by_confidence") or {}).get("inferred", 0.0)
    items = [
        ("Direct attribution", direct / total * 100, money(direct), "Linked by branch and merge time, or manually confirmed"),
        ("Inferred attribution", inferred / total * 100, money(inferred), "Time-window inference, for exploration only"),
        ("Unassigned", summary["unassigned_cny"] / total * 100, money(summary["unassigned_cny"]), "Kept outside feature amounts"),
        ("Unpriced", summary["unpriced_event_count"] / summary["event_count"] * 100 if summary["event_count"] else 0, f"{summary['unpriced_event_count']:,} requests", "Requests with no usable price are excluded from amounts"),
    ]
    cards = "".join(
        f'<div class="quality-cell"><span class="label">{label}</span>'
        f'<strong>{pct:.1f}%</strong><span class="quality-value">{value}</span>'
        f'<span class="quality-note">{note}</span></div>'
        for label, pct, value, note in items
    )
    unpriced = "".join(
        f'<li><code>{_esc(row["model"])}</code> — {row["events"]:,} requests</li>' for row in data["unpriced_models"][:12]
    )
    extra = f'<div class="notice"><strong>Some models have no usable price</strong><ul>{unpriced}</ul></div>' if unpriced else ""
    return (
        f'<div class="quality-grid">{cards}</div>{extra}'
        '<p class="section-note">Attribution methods (by amount): '
        + (_esc(", ".join(f"{key}: {money(value)}" for key, value in sorted(data["by_method"].items(), key=lambda pair: -pair[1])) or "none"))
        + ". Confidence: linked = branch and merge-time link, explicit = manual confirmation, inferred = time-window inference. "
        "Commit and module views are allocation estimates of attributed features.</p>"
    )


def _pct(part: float, total: float) -> float:
    return part / total * 100 if total else 0.0


def _compact_count(value: int | float) -> str:
    if value >= 1_000_000_000:
        return f"{value / 1_000_000_000:.2f}B"
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}K"
    return f"{value:,}"


def _composition_section(data: dict) -> str:
    rows = data["components"]
    token_total = data["summary"]["token_count"] or 1
    cost_total = data["summary"]["total_cny"] or 1
    token_segments = "".join(
        f'<span class="segment {("c1", "c2", "c3", "c4")[index]}" style="width:{_pct(row["token_count"], token_total):.3f}%" '
        f'title="{_esc(row["label"])}: {row["token_count"]:,} tokens"></span>'
        for index, row in enumerate(rows)
    )
    cost_segments = "".join(
        f'<span class="segment {("c1", "c2", "c3", "c4")[index]}" style="width:{_pct(row["amount_cny"], cost_total):.3f}%" '
        f'title="{_esc(row["label"])}: {money(row["amount_cny"])}"></span>'
        for index, row in enumerate(rows)
    )
    legend = "".join(
        f'<span><i class="swatch {("c1", "c2", "c3", "c4")[index]}"></i>{_esc(row["label"])} '
        f'<b>{_pct(row["token_count"], token_total):.1f}% token</b> · '
        f'{_pct(row["amount_cny"], cost_total):.1f}% amount</span>'
        for index, row in enumerate(rows)
    )
    biggest_tokens = max(rows, key=lambda row: row["token_count"])
    biggest_cost = max(rows, key=lambda row: row["amount_cny"])
    return (
        '<div class="split-head"><h2 id="mix-heading">Cost structure</h2>'
        '<p class="section-note">Token share and cost share are not the same line.</p></div>'
        '<div class="composition-grid">'
        f'<div><h3>Token mix · {_compact_count(token_total)}</h3><div class="stack">{token_segments}</div></div>'
        f'<div><h3>API cost mix · {money(cost_total)}</h3><div class="stack">{cost_segments}</div></div>'
        '</div>'
        f'<div class="legend">{legend}</div>'
        f'<p class="section-note">The largest token source is <strong>{_esc(biggest_tokens["label"])}</strong>: '
        f'{_pct(biggest_tokens["token_count"], token_total):.1f}% of tokens and '
        f'{_pct(biggest_tokens["amount_cny"], cost_total):.1f}% of spend. '
        f'The largest cost item is <strong>{_esc(biggest_cost["label"])}</strong>. '
        'Token totals include unpriced requests; amounts include priced requests only.</p>'
    )


def _efficiency_section(data: dict) -> str:
    features = data["by_feature"]
    if not features:
        return '<p class="empty">No attributed features yet; unit costs are unavailable.</p>'
    amounts = sorted(item["amount_cny"] for item in features)
    middle = len(amounts) // 2
    median = amounts[middle] if len(amounts) % 2 else (amounts[middle - 1] + amounts[middle]) / 2
    average = sum(amounts) / len(amounts)
    changes = sum(float(row.get("extra") or 0) for row in data.get("by_commit", []))
    per_thousand_lines = sum(amounts) / changes * 1000 if changes else 0.0
    summary = data["summary"]
    per_million_tokens = summary["total_cny"] / summary["priced_token_count"] * 1_000_000 if summary["priced_token_count"] else 0.0
    total_work_items = data.get("work_item_count") or 0
    feature_share = len(features) / total_work_items * 100 if total_work_items else 0.0
    return (
        '<div class="quality-grid efficiency-grid">'
        f'<div class="quality-cell"><span class="label">Attributed features</span><strong>{len(features)} / {total_work_items}</strong>'
        f'<span class="quality-value">feature coverage {feature_share:.1f}% · amount coverage {summary["attributed_cny"] / summary["total_cny"] * 100:.1f}%</span>'
        '<span class="quality-note">features with attributed amount / synced work items</span></div>'
        f'<div class="quality-cell"><span class="label">Average per feature</span><strong>{money(average)}</strong>'
        f'<span class="quality-value">median {money(median)}</span><span class="quality-note">attributed amount divided by attributed feature count</span></div>'
        f'<div class="quality-cell"><span class="label">Per 1k changed lines</span><strong>{money(per_thousand_lines)}</strong>'
        f'<span class="quality-value">{changes:,.0f} changed lines</span><span class="quality-note">allocated by commit changed lines for attributed features; estimate</span></div>'
        f'<div class="quality-cell"><span class="label">Per 1M tokens</span><strong>¥{per_million_tokens:,.2f}</strong>'
        f'<span class="quality-value">{_compact_count(summary["priced_token_count"])} priced tokens</span><span class="quality-note">blended average over all priced requests</span></div>'
        '</div>'
    )


def _feature_concentration(data: dict) -> str:
    features = data["by_feature"]
    amounts = [item["amount_cny"] for item in features]
    if len(amounts) < 3:
        return ""
    total = sum(amounts) or 1.0
    largest = max(amounts) or 1.0
    count = len(amounts)
    cumulative = []
    running = 0.0
    for amount in amounts:
        running += amount
        cumulative.append(running / total)
    width, height = 1000, 210
    left, right, top, bottom = 22, 44, 18, 28
    plot_w, plot_h = width - left - right, height - top - bottom
    slot = plot_w / count
    bar_width = max(2.0, slot * 0.42)
    bars = "".join(
        f'<rect x="{left + index * slot + (slot - bar_width) / 2:.1f}" '
        f'y="{top + plot_h - max(1.0, amount / largest * plot_h):.1f}" width="{bar_width:.1f}" '
        f'height="{max(1.0, amount / largest * plot_h):.1f}" class="conc-bar"/>'
        for index, amount in enumerate(amounts)
    )
    points = [(left + slot * (index + 0.5), top + plot_h * (1 - share)) for index, share in enumerate(cumulative)]
    line = "M " + " L ".join(f"{x:.1f} {y:.1f}" for x, y in points)
    dots = "".join(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="2.2" class="conc-dot"/>' for x, y in points)
    threshold = top + plot_h * 0.2
    grid = (
        f'<line x1="{left}" x2="{width - right}" y1="{threshold:.1f}" y2="{threshold:.1f}" class="conc-rule"/>'
        f'<text x="{width - right + 5}" y="{threshold + 4:.1f}" class="conc-axis">80%</text>'
        f'<line x1="{left}" x2="{width - right}" y1="{top + plot_h:.1f}" y2="{top + plot_h:.1f}" class="conc-rule"/>'
    )
    ticks = sorted({1, max(1, count // 2), count})
    labels = "".join(
        f'<text x="{left + (index - 1 + 0.5) * slot:.1f}" y="{height - 7}" text-anchor="middle" class="conc-axis">{index}</text>'
        for index in ticks
    )
    got80 = next((index + 1 for index, share in enumerate(cumulative) if share >= 0.8), None)
    milestones = []
    for rank in (3, 5, 10):
        if rank <= count:
            share = cumulative[rank - 1] * total
            milestones.append(f'top {rank}: {money(share)} ({cumulative[rank - 1] * 100:.1f}%)')
    caption = " · ".join(milestones)
    if got80:
        caption += f' · top {got80} reach 80%'
    return (
        '<div class="concentration">'
        '<div class="split-head"><h3>Cost concentration</h3>'
        f'<p class="section-note">Amounts cover attributed spend only: {money(total)}; bars show feature amounts, the line is cumulative share.</p></div>'
        f'<svg class="conc-svg" viewBox="0 0 {width} {height}" role="img" aria-label="Cumulative share of feature cost">'
        f'{bars}{line}{dots}{grid}{labels}</svg>'
        f'<p class="concentration-caption">{_esc(caption)}</p>'
        '</div>'
    )


def _short_session_id(session_id: str) -> str:
    if len(session_id) <= 22:
        return session_id
    return f"{session_id[:12]}…{session_id[-6:]}"


def _sessions_section(data: dict) -> str:
    sessions = data.get("sessions") or []
    if not sessions:
        return '<p class="empty">No session data.</p>'
    total = data["summary"]["total_cny"] or 1
    rows = "".join(
        f'<tr><td>{_esc(_source_label(session["source"]))}</td>'
        f'<td><code title="{_esc(session["session_id"])}">{_esc(_short_session_id(session["session_id"]))}</code></td>'
        f'<td>{_esc(local_date(session["first_at"]))} → {_esc(local_date(session["last_at"]))}</td>'
        f'<td class="num">{session["event_count"]:,}</td>'
        f'<td class="num">{_compact_count(session["token_count"])}</td>'
        f'<td class="num">{money(session["amount_cny"])}</td>'
        f'<td class="num muted">{_pct(session["amount_cny"], total):.1f}%</td></tr>'
        for session in sessions[:8]
    )
    share = _pct(sessions[0]["amount_cny"], total)
    return (
        '<div class="split-head"><h2 id="session-heading">By session</h2>'
        f'<p class="section-note">{len(sessions)} sessions; showing the most expensive {min(8, len(sessions))}. The top session is {share:.1f}% of total.</p></div>'
        '<div class="table-scroll"><table class="simple-table"><thead><tr><th>Client</th><th>Session</th><th>Dates</th><th class="num">Requests</th>'
        '<th class="num">Token</th><th class="num">Spend</th><th class="num">Share</th></tr></thead><tbody>'
        + rows + "</tbody></table></div>"
    )


def _unassigned_hotspots(data: dict) -> str:
    rows = data.get("unassigned_branches") or []
    if not rows:
        return ""
    out = ['<details class="fold"><summary>Top unassigned branches</summary><table class="simple-table"><thead><tr>'
           '<th>Branch</th><th class="num">Unassigned amount</th><th class="num">Requests</th></tr></thead><tbody>']
    for row in rows[:8]:
        out.append(
            f'<tr><td><code>{_esc(row["branch"] or "(no branch)")}</code></td>'
            f'<td class="num">{money(row["amount_cny"])}</td>'
            f'<td class="num">{row["event_count"]:,}</td></tr>'
        )
    out.append("</tbody></table></details>")
    return "".join(out)


def render_html(data: dict) -> str:
    summary = data["summary"]
    meta = data["meta"]
    labels = ", ".join(_repo_label(repo) for repo in meta["repos"]) or "All projects"
    total = summary["total_cny"]
    coverage = summary["attributed_cny"] / total * 100 if total else 0
    confidence_amount = data.get("by_confidence") or {}
    inferred_amount = confidence_amount.get("inferred", 0.0)
    direct_amount = sum(amount for key, amount in confidence_amount.items() if key not in ("inferred", "unknown"))
    direct_pct = direct_amount / total * 100 if total else 0
    inferred_pct = inferred_amount / total * 100 if total else 0
    inline_meta, filter_alert = _scope_meta(data)
    top_feature = data["by_feature"][0] if data["by_feature"] else None
    top_line = (
        f'Top feature <strong>{_esc(_short(top_feature["title"], 58))}</strong>'
        f' · {money(top_feature["amount_cny"])}'
        if top_feature
        else ""
    )
    included_sources = meta.get("included_sources") or [row["source"] for row in data.get("by_source", [])]
    eyebrow = " · ".join(
        [labels]
        + [_source_label(source) for source in included_sources]
        + [_display_range(meta).replace(" – ", " — ")]
    )
    font_faces = _inter_font_css()
    css = font_faces + """
:root { color-scheme:dark; --bg:#0e1014; --fg:#e8e9ef; --card:#16181f; --rail:#08090c;
  --muted:#8a8f9e; --faint:#72798a; --rule:rgba(232,233,239,.10); --soft:#1f222a;
  --accent:#7480e8; --accent-soft:rgba(116,128,232,.16); --warn:#e2b758; --warn-bg:rgba(226,183,88,.09);
  --good:#5ec2a8; --bar:rgba(232,233,239,.10); --rail-hover:rgba(255,255,255,.04); --rail-active:rgba(255,255,255,.06);
  --mono:"JetBrains Mono",ui-monospace,"SF Mono",Menlo,Consolas,monospace; --comp2:#5c67cc; --comp3:#343d85; --comp4:#1e2446; }
:root[data-theme=light] { color-scheme:light; --bg:#e7e5de; --fg:#15151a; --card:#f0eee7; --rail:#dcdad1;
  --muted:#6a6a66; --faint:#78776f; --rule:rgba(21,21,26,.12); --soft:#d8d6cd; --accent:#4a52a8;
  --accent-soft:rgba(74,82,168,.12); --warn:#855a15; --warn-bg:rgba(154,120,54,.12); --good:#3d7558;
  --bar:rgba(21,21,26,.10); --rail-hover:rgba(0,0,0,.05); --rail-active:rgba(0,0,0,.08);
  --comp2:#6870b4; --comp3:#9aa0cc; --comp4:#c5c9e0; }
* { box-sizing:border-box; }
html { scroll-behavior:smooth; }
body { margin:0; background:var(--bg); color:var(--fg); font-family:"Inter",-apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
  font-size:15px; line-height:1.5; -webkit-font-smoothing:antialiased; }
a { color:var(--accent); text-decoration:none; }
a:hover { text-decoration:underline; }
button { font:inherit; }
:focus-visible { outline:2px solid var(--accent); outline-offset:3px; }
.app { display:grid; grid-template-columns:246px minmax(0,1fr); min-height:100vh; }
.rail { background:var(--rail); padding:25px 14px 18px; display:flex; flex-direction:column; position:sticky; top:0; height:100vh; overflow-y:auto; }
.rail-brand { display:flex; align-items:flex-start; gap:10px; padding:0 11px; }
.brand-mark { color:var(--accent); font-size:29px; line-height:1; }
.brand-name { font-size:18px; line-height:1.1; font-weight:680; letter-spacing:-.015em; }
.brand-sub { color:var(--muted); font-size:11px; margin-top:3px; }
.rail-label { margin:45px 13px 8px; font:10px var(--mono); letter-spacing:.14em; color:var(--muted); text-transform:uppercase; }
.rail nav { display:flex; flex-direction:column; gap:2px; }
.rail nav a { display:block; color:var(--muted); border-radius:6px; padding:8px 13px 9px; font-size:14px; line-height:1.35; }
.rail nav a small { display:block; margin-top:1px; font:9px var(--mono); letter-spacing:.1em; color:var(--faint); text-transform:uppercase; }
.rail nav a:hover { background:var(--rail-hover); color:var(--fg); text-decoration:none; }
.rail nav a.active { background:var(--rail-active); color:var(--fg); }
.rail-foot { margin-top:auto; padding:14px 12px 0; color:var(--faint); font:10px var(--mono); letter-spacing:.09em; line-height:1.8; }
.rail-foot strong { color:var(--muted); font-weight:500; }
.content { padding:33px 50px 68px; min-width:0; }
.content-inner { max-width:1210px; margin:0 auto; }
.report-head { display:flex; align-items:flex-start; justify-content:space-between; gap:28px; }
.eyebrow { font:10px var(--mono); letter-spacing:.12em; text-transform:uppercase; color:var(--muted); margin:0 0 11px; }
h1 { display:block; margin:0 0 8px; font-size:clamp(38px,4vw,55px); line-height:1.05; letter-spacing:-.028em; font-weight:660; }
h1 .latin { color:var(--muted); font-weight:350; font-size:.82em; letter-spacing:-.035em; }
h1 .latin::before { content:"· "; }
.lede { margin:0; color:var(--muted); font-size:14px; }
.scope-line { display:flex; flex-wrap:wrap; gap:6px 24px; margin:19px 0 0; color:var(--muted); font-size:12px; }
.field { white-space:nowrap; }
.field-label { color:var(--faint); margin-right:6px; }
.tools { display:flex; gap:8px; flex:none; padding-top:20px; }
.control { border:1px solid var(--rule); background:transparent; color:var(--muted); border-radius:9px; padding:7px 13px; font-size:12px; cursor:pointer; }
.control:hover { color:var(--fg); border-color:var(--muted); }
.filter-alert { margin:22px 0 0; padding:10px 13px; border-left:3px solid var(--warn); border-radius:4px; background:var(--warn-bg); color:var(--warn); font-size:13px; }
.filter-alert strong { margin-right:12px; }
.filter-alert b { font-weight:650; }
.summary-band { margin-top:25px; display:grid; grid-template-columns:1.55fr repeat(4,minmax(0,1fr)); background:var(--card); border:1px solid var(--rule); border-radius:13px; overflow:hidden; }
.total-cell { padding:19px 22px 18px; }
.total-cell .label, .kpi .label { display:block; color:var(--muted); font:10px var(--mono); letter-spacing:.12em; text-transform:uppercase; }
.total-cell .label b, .kpi .label b { font-weight:400; color:var(--faint); }
.total-cell .amount { font-size:45px; line-height:1.13; letter-spacing:-.045em; font-weight:620; margin:4px 0 1px; font-variant-numeric:tabular-nums; }
.total-cell .sub, .kpi .sub { color:var(--muted); font-size:12px; }
.kpi { border-left:1px solid var(--rule); padding:20px 16px 17px; min-width:0; }
.kpi .value { font-size:25px; line-height:1.3; letter-spacing:-.025em; font-weight:560; font-variant-numeric:tabular-nums; }
.summary-foot { display:flex; flex-wrap:wrap; gap:4px 24px; margin:10px 0 0; color:var(--muted); font-size:12px; }
.findings { margin-top:20px; padding-top:16px; border-top:1px solid var(--rule); }
.findings p { margin:0 0 7px; font-size:15px; max-width:92ch; }
.findings p:last-child { margin-bottom:0; }
.findings strong { font-weight:650; color:var(--fg); }
section { margin-top:39px; }
h2 { font-size:19px; line-height:1.3; letter-spacing:-.015em; margin:0; font-weight:620; }
h3 { font-size:15px; margin:0 0 8px; font-weight:600; }
.section-note { margin:6px 0 13px; color:var(--muted); font-size:12px; }
.date-head, .split-head { display:flex; align-items:center; justify-content:space-between; gap:22px; border-bottom:1px solid var(--rule); padding-bottom:12px; }
.date-head .section-note, .split-head .section-note { margin:0; }
.segmented { display:inline-flex; gap:2px; padding:3px; border-radius:8px; background:var(--card); border:1px solid var(--rule); }
.segmented button { border:0; border-radius:5px; padding:4px 12px; background:transparent; color:var(--muted); cursor:pointer; font-size:13px; line-height:1.1; }
.segmented button .seg-zh { display:block; font-size:13px; }
.segmented button .seg-en { display:block; margin-top:1px; font:9px var(--mono); letter-spacing:.1em; }
.segmented button.active { background:var(--fg); color:var(--bg); font-weight:600; }
.segmented button.active .seg-en { color:var(--bg); opacity:.72; }
.date-panel { margin-top:13px; padding:17px 18px 11px; border:1px solid var(--rule); border-radius:12px; background:var(--card); }
.date-note { margin:0 0 8px; font-size:13px; color:var(--muted); }
.date-chart { width:100%; height:auto; display:block; }
.chart-grid { stroke:var(--rule); stroke-width:1; }
.chart-axis { fill:var(--muted); font-size:12px; }
.chart-area { fill:var(--accent-soft); }
.chart-line { fill:none; stroke:var(--accent); stroke-width:2.5; vector-effect:non-scaling-stroke; }
.chart-point { fill:var(--card); stroke:var(--accent); stroke-width:2; }
.chart-bar { fill:var(--accent); }
.fold { margin-top:8px; }
.fold summary { color:var(--accent); font-size:12px; cursor:pointer; }
.split-grid { display:grid; grid-template-columns:1.55fr 1fr; gap:48px; align-items:start; }
.split-main, .split-side { min-width:0; }
.simple-table { width:100%; border-collapse:collapse; font-size:13px; }
.simple-table th { text-align:left; font:10px var(--mono); font-weight:400; letter-spacing:.08em; text-transform:uppercase; color:var(--muted); padding:7px 8px; border-bottom:1px solid var(--rule); }
.simple-table td { padding:8px 8px; border-bottom:1px solid var(--rule); vertical-align:top; }
.simple-table .num { text-align:right; font-variant-numeric:tabular-nums; }
.table-scroll { overflow-x:auto; }
.table-scroll .simple-table { min-width:620px; }
.model-provider { display:block; color:var(--muted); font-size:10px; letter-spacing:.04em; }
.model-name { display:block; font-weight:500; }
.model-meta { display:block; margin-top:2px; color:var(--muted); font-size:11px; }
.unpriced-note { color:var(--warn); font-size:11px; }
.share-cell { width:34%; }
.share-wrap { display:flex; align-items:center; gap:10px; }
.share-track { flex:1; display:block; height:5px; background:var(--bar); }
.share-bar { display:block; height:5px; background:var(--accent); }
.share-pct { width:42px; text-align:right; color:var(--muted); font-size:12px; font-variant-numeric:tabular-nums; }
.muted { color:var(--muted); }
.feature-list { list-style:none; margin:0; padding:0; border-top:1px solid var(--rule); }
.feature { border-bottom:1px solid var(--rule); }
.feature details > summary { display:grid; grid-template-columns:22px minmax(0,1fr) auto auto; gap:12px; align-items:baseline; padding:11px 2px 13px; cursor:pointer; list-style:none; }
.feature details > summary::-webkit-details-marker { display:none; }
.rank { font-variant-numeric:tabular-nums; color:var(--muted); font-size:12px; }
.feature-main { min-width:0; display:flex; flex-direction:column; gap:2px; }
.feature-name { font-size:15px; font-weight:530; }
.feature-id { font-size:12px; color:var(--muted); }
.feature-amount { font-size:17px; font-variant-numeric:tabular-nums; font-weight:560; }
.feature-share { width:44px; text-align:right; color:var(--muted); font-size:12px; font-variant-numeric:tabular-nums; }
.feature-body { padding:0 2px 15px; }
.track { height:5px; background:var(--bar); width:100%; }
.track-fill { height:5px; background:var(--accent); }
.meta-line { color:var(--muted); font-size:12px; margin:6px 0 4px; }
.aux-details { border-top:1px solid var(--rule); padding-top:10px; }
.aux-details summary { cursor:pointer; font-weight:600; }
.aux-details p { margin:10px 0; }
.stack { display:flex; height:18px; border-radius:2px; overflow:hidden; border:1px solid var(--rule); }
.segment { min-width:2px; display:block; }
.c1 { background:var(--accent); } .c2 { background:var(--comp2); } .c3 { background:var(--comp3); } .c4 { background:var(--comp4); }
.legend { display:flex; flex-wrap:wrap; gap:6px 18px; font-size:12px; color:var(--muted); margin-top:9px; }
.legend b { color:var(--fg); font-weight:600; }
.swatch { display:inline-block; width:10px; height:10px; margin-right:5px; vertical-align:-1px; }
.quality-grid { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:0; border-top:1px solid var(--rule); border-bottom:1px solid var(--rule); }
.quality-cell { padding:15px 20px 15px 0; display:flex; flex-direction:column; gap:2px; }
.quality-cell + .quality-cell { border-left:1px solid var(--rule); padding-left:20px; }
.quality-cell .label { color:var(--muted); font-size:12px; }
.quality-cell strong { font-size:27px; line-height:1.2; letter-spacing:-.025em; font-weight:560; font-variant-numeric:tabular-nums; }
.quality-value { font-variant-numeric:tabular-nums; font-size:12px; }
.quality-note { color:var(--muted); font-size:11px; }
.notice { background:var(--warn-bg); color:var(--warn); border-left:3px solid var(--warn); padding:10px 13px; margin:14px 0; border-radius:3px; font-size:13px; }
.ok { color:var(--good); font-size:12px; }
.section-foot { margin:12px 0 0; color:var(--muted); font-size:12px; }
footer { margin-top:45px; padding-top:16px; border-top:1px solid var(--rule); color:var(--muted); font-size:12px; }
footer p { margin:0 0 5px; }
code { font-family:var(--mono); font-size:.9em; overflow-wrap:anywhere; }
.empty { color:var(--muted); font-size:13px; }

.composition-grid { display:grid; grid-template-columns:1fr 1fr; gap:28px; margin-top:10px; }
.composition-grid h3 { font-size:13px; font-weight:500; color:var(--muted); margin:0 0 8px; }
.composition-grid .stack { height:22px; }
.legend { line-height:1.8; }
.efficiency-grid { margin-top:18px; }
.concentration { margin-top:22px; padding-top:15px; border-top:1px solid var(--rule); }
.concentration .split-head { border-bottom:0; padding-bottom:0; }
.concentration .split-head h3 { margin:0; }
.conc-svg { width:100%; height:auto; display:block; margin-top:6px; }
.conc-bar { fill:var(--accent); opacity:.24; }
.conc-dot { fill:var(--card); stroke:var(--accent); stroke-width:1.6; }
.conc-rule { stroke:var(--rule); stroke-width:1; stroke-dasharray:3 4; }
.conc-axis { fill:var(--muted); font:11px var(--mono); }
.concentration-caption { margin:3px 0 0; color:var(--muted); font-size:12px; }
@media (max-width:900px) {
  .app { display:block; }
  .rail { position:relative; height:auto; padding:14px 18px; flex-direction:row; flex-wrap:wrap; align-items:center; gap:8px 18px; overflow:visible; }
  .rail-label { display:none; }
  .rail nav { flex-direction:row; flex-wrap:wrap; gap:2px; }
  .rail nav a small { display:none; }
  .rail nav a { padding:6px 10px; font-size:13px; }
  .rail-foot { display:none; }
  .content { padding:26px 24px 50px; }
  .report-head { flex-wrap:wrap; }
  .tools { padding-top:0; }
  .summary-band { grid-template-columns:1.3fr repeat(2,minmax(0,1fr)); }
  .total-cell { grid-column:1 / -1; }
  .kpi { border-left:1px solid var(--rule); border-top:1px solid var(--rule); padding:16px; }
  .kpi:nth-child(2), .kpi:nth-child(4) { border-left:0; }
  .kpi:nth-child(2), .kpi:nth-child(3) { border-top:0; }
  .split-grid { grid-template-columns:1fr; gap:27px; }
  .composition-grid { grid-template-columns:1fr; gap:18px; }
  .quality-grid { grid-template-columns:1fr 1fr; }
  .quality-cell:nth-child(3) { border-left:0; padding-left:0; }
  .quality-cell:nth-child(n+3) { border-top:1px solid var(--rule); }
  .date-head, .split-head { align-items:flex-start; flex-direction:column; gap:8px; }
}
@media (max-width:500px) {
  .rail-brand { flex-basis:100%; }
  h1 { font-size:37px; }
  h1 .latin { display:block; }
  h1 .latin::before { content:""; }
  .summary-band { grid-template-columns:1fr; }
  .kpi, .kpi:nth-child(2), .kpi:nth-child(4) { border-left:0; border-top:1px solid var(--rule); padding-left:0; }
  .kpi { padding-left:16px; }
  .quality-grid { grid-template-columns:1fr; }
  .quality-cell, .quality-cell + .quality-cell { padding-left:0; border-left:0; }
  .feature details > summary { grid-template-columns:20px minmax(0,1fr) auto; }
  .feature-share { display:none; }
  .total-cell .amount { font-size:41px; }
  .tools .control { padding:4px 8px; }
}
@media print { .rail,.tools { display:none; } .app { display:block; } .content { padding:0; } .date-panel,.summary-band { break-inside:avoid; } }
"""
    js = """
(function () {
  var root = document.documentElement;
  var themeButton = document.getElementById('theme-toggle');
  try { var saved = localStorage.getItem('costoscope-theme'); if (saved) root.dataset.theme = saved; } catch (e) {}
  function updateTheme() { themeButton.textContent = root.dataset.theme === 'dark' ? 'Light' : 'Dark'; }
  updateTheme();
  themeButton.addEventListener('click', function () {
    root.dataset.theme = root.dataset.theme === 'dark' ? 'light' : 'dark';
    try { localStorage.setItem('costoscope-theme', root.dataset.theme); } catch (e) {}
    updateTheme();
  });
  var tabs = Array.prototype.slice.call(document.querySelectorAll('[data-grain]'));
  var panels = Array.prototype.slice.call(document.querySelectorAll('.date-panel'));
  function selectGrain(grain) {
    tabs.forEach(function (tab) {
      var active = tab.dataset.grain === grain;
      tab.classList.toggle('active', active);
      tab.setAttribute('aria-selected', active ? 'true' : 'false');
    });
    panels.forEach(function (panel) { panel.hidden = panel.dataset.view !== grain; });
  }
  tabs.forEach(function (tab) { tab.addEventListener('click', function () { selectGrain(tab.dataset.grain); }); });
  tabs.forEach(function (button, index) {
    button.addEventListener('keydown', function (event) {
      if (event.key !== 'ArrowRight' && event.key !== 'ArrowLeft') return;
      var next = tabs[(index + (event.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length];
      next.focus(); selectGrain(next.dataset.grain);
    });
  });
})();
"""
    return f"""<!doctype html>
<html lang="zh-CN" data-theme="dark">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AI development cost · {_esc(labels)}</title>
<style>{css}</style>
<div class="app">
<aside class="rail">
  <div class="rail-brand"><span class="brand-mark">◈</span><div><div class="brand-name">Costoscope</div><div class="brand-sub">AI development cost</div></div></div>
  <div class="rail-label">Navigation</div>
  <nav aria-label="Report navigation">
    <a class="active" href="#top">Overview<small>Ledger</small></a>
    <a href="#date-heading">Dates<small>Dates</small></a>
    <a href="#mix-heading">Cost structure<small>Cost mix</small></a>
    <a href="#model-heading">Models & sources<small>Models</small></a>
    <a href="#session-heading">Sessions<small>Sessions</small></a>
    <a href="#feature-heading">Features<small>Features</small></a>
    <a href="#quality-heading">Data quality<small>Quality</small></a>
  </nav>
  <div class="rail-foot"><strong>COSTOSCOPE</strong><br>LOCAL LEDGER<br>{_esc(meta['generated_at'][:10])}</div>
</aside>
<main class="content" id="top"><div class="content-inner">
<header class="report-head">
  <div>
    <p class="eyebrow">{_esc(eyebrow)}</p>
    <h1>AI development cost <span class="latin">Cost Report</span></h1>
    <p class="lede">API list-price equivalent from your local ledger. Estimated — not an invoice.</p>
    <div class="scope-line">{inline_meta}</div>
  </div>
  <div class="tools"><button type="button" class="control" id="theme-toggle">Light</button>
    <button type="button" class="control" onclick="window.print()">Print</button></div>
</header>
{filter_alert}
<section aria-label="Totals and attribution">
  <div class="summary-band">
    <div class="total-cell"><div class="label">Total <b>TOTAL · API LIST-PRICE</b></div><div class="amount">{money(total)}</div>
      <div class="sub">{summary['event_count']:,} requests · {summary['session_count']:,} sessions · {_esc(_display_range(meta))}</div></div>
    <div class="kpi"><div class="label">Direct attribution <b>DIRECT</b></div><div class="value">{direct_pct:.1f}%</div><div class="sub">{money(direct_amount)}</div></div>
    <div class="kpi"><div class="label">Inferred attribution <b>INFERRED</b></div><div class="value">{inferred_pct:.1f}%</div><div class="sub">{money(inferred_amount)}</div></div>
    <div class="kpi"><div class="label">Unassigned <b>UNASSIGNED</b></div><div class="value">{money(summary['unassigned_cny'])}</div><div class="sub">{summary['unassigned_event_count']:,} requests</div></div>
    <div class="kpi"><div class="label">Unpriced <b>UNPRICED</b></div><div class="value">{summary['unpriced_event_count']:,}</div><div class="sub">requests excluded from amounts</div></div>
  </div>
  <div class="summary-foot"><span>{top_line}</span><span>Attributed total {coverage:.1f}%</span></div>
  {_findings(data)}
</section>
<section aria-labelledby="date-heading">
{_date_views(data)}
</section>
<section aria-labelledby="mix-heading">
{_composition_section(data)}
</section>
<section aria-labelledby="model-heading">
{_model_section(data)}
</section>
<section aria-labelledby="session-heading">
{_sessions_section(data)}
</section>
<section aria-labelledby="feature-heading">
<div class="split-head"><h2 id="feature-heading">By feature</h2><p class="section-note">Sorted by attributed amount. Covers only {coverage:.1f}% of total spend; this is not a ranking of all spend.</p></div>
{_efficiency_section(data)}
{_feature_concentration(data)}
{_feature_rows(data)}
</section>
<section>
<details class="aux-details"><summary>By module (allocation)</summary>{_module_rows(data)}</details>
<details class="aux-details"><summary>By commit (allocation)</summary>{_commit_table(data)}</details>
</section>
<section aria-labelledby="quality-heading">
<div class="split-head"><h2 id="quality-heading">Data quality</h2><p class="section-note">Which amounts are attributed, which are not, and why.</p></div>
{_quality(data)}
{_unassigned_hotspots(data)}
</section>
<section>
<h2>Actual invoices</h2>
{_invoice_section(data)}
</section>
<footer>
<p>Generated {_esc(meta['generated_at'])} . Amounts are token usage × published list prices; not a vendor invoice, subscription charge or refund.</p>
<p>Prices: <a href="https://platform.claude.com/docs/en/about-claude/pricing" target="_blank" rel="noreferrer">Anthropic</a> / <a href="https://www.kimi.com/resources/kimi-k3-1-pro-pricing" target="_blank" rel="noreferrer">Kimi</a> / <a href="https://api-docs.deepseek.com/zh-cn/quick_start/pricing/" target="_blank" rel="noreferrer">DeepSeek</a> (official time-tiered pricing) public prices, as of {_esc(meta['price_as_of'])} . Exchange rate: 1 USD = {meta['fx'].get('USD', 0):g} CNY.</p>
<p>Per-request details stay in the local ledger; this HTML contains no prompts, answers or file contents. Coverage, evidence tiers and methods are described under Data quality above.</p>
</footer>
</div></main>
</div>
<script>{js}</script>
</html>"""


def write_report(connection, book: PriceBook, out_path: Path, **kwargs) -> tuple[dict, Path]:
    data = build_report_data(connection, book, **kwargs)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_html(data), encoding="utf-8")
    return data, out_path
