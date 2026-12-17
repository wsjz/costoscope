#!/usr/bin/env python3
"""Build a deterministic synthetic Costoscope report for screenshots and demos.

Usage: python3 examples/make_demo.py [output-dir]

The generated ledger is not real usage and is intended to be kept outside git.
"""

from __future__ import annotations

import datetime as dt
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "costoscope" / "scripts"))

from ai_cost.adapters import _event, _insert_events  # noqa: E402
from ai_cost.db import connect  # noqa: E402
from ai_cost.pricing import PriceBook  # noqa: E402
from ai_cost.report import build_report_data, render_html  # noqa: E402


REPO = "/demo/atlas"
SESSION_IDS = [
    "8a41c2d0-7bd1-4c09-a2f3-0e4dc7d0d101",
    "1d7f4b2a-4f72-46be-aec0-f11dc2a2c902",
    "b3f26d7c-9ece-4bc1-b813-0f8aae9ab303",
    "d4b8e1f2-2a05-4cb9-8e77-2f1e00a73c04",
    "69b4f7a1-3c6e-42dd-9fbb-7c5a1e2e0e05",
    "c2a8d3f4-5b79-43c1-bb26-8d4e0f6a9c06",
]

FEATURES = [
    # id, title, source, provider, model, first day, last day, events, module
    ("atlas#104", "Saved table views", "claude", "anthropic", "claude-opus-5-5", "2026-11-18", "2026-11-24", 68, "web"),
    ("atlas#118", "CSV import mapping", "kimi", "kimi", "kimi-code/k3.1-pro", "2026-11-25", "2026-12-02", 58, "imports"),
    ("atlas#127", "Search relevance tuning", "claude", "anthropic", "claude-opus-5-5", "2026-11-29", "2026-12-06", 48, "search"),
    ("atlas#139", "Chart load time", "kimi", "kimi", "kimi-code/k3.1-pro", "2026-12-03", "2026-12-08", 38, "charts"),
    ("atlas#146", "Onboarding checklist", "dsh", "deepseek-account", "deepseek-flash", "2026-12-07", "2026-12-11", 22, "web"),
    (None, "Unassigned", "claude", "anthropic", "claude-opus-5-5", "2026-12-10", "2026-12-15", 40, "web"),
]


def _day_range(first: str, last: str):
    start = dt.date.fromisoformat(first)
    end = dt.date.fromisoformat(last)
    while start <= end:
        yield start
        start += dt.timedelta(days=1)


def main() -> None:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/costoscope-demo")
    out.mkdir(parents=True, exist_ok=True)
    conn = connect(out / "data")
    rng = random.Random(20261217)
    events = []

    for n, (item_id, title, source, provider, model, first, last, count, module) in enumerate(FEATURES):
        days = list(_day_range(first, last))
        session_id = SESSION_IDS[n]
        for i in range(count):
            day = rng.choice(days)
            occurred = dt.datetime(
                day.year, day.month, day.day, rng.randrange(8, 20), rng.randrange(60),
                rng.randrange(60), tzinfo=dt.timezone.utc,
            )
            if source == "claude":
                inp = rng.randrange(2_000, 30_000)
                cache_read = rng.randrange(500_000, 2_500_000)
                cache_write = rng.randrange(20_000, 180_000)
                output = rng.randrange(1_500, 7_000)
            elif source == "kimi":
                inp = rng.randrange(4_000, 30_000)
                cache_read = rng.randrange(500_000, 2_500_000)
                cache_write = rng.randrange(0, 80_000)
                output = rng.randrange(1_000, 6_000)
            else:
                inp = rng.randrange(3_000, 20_000)
                cache_read = rng.randrange(300_000, 2_000_000)
                cache_write = 0
                output = rng.randrange(800, 4_000)
            events.append(
                _event(
                    event_id=f"demo-{n}-{i}",
                    source=source,
                    source_file=f"/demo/logs/{source}.jsonl",
                    source_line=i + 1,
                    occurred_at=occurred.isoformat().replace("+00:00", "Z"),
                    session_id=session_id,
                    request_id=f"demo-req-{n}-{i}",
                    provider=provider,
                    model=model,
                    repo=REPO,
                    branch="main",
                    input_tokens=inp,
                    output_tokens=output,
                    cache_read_tokens=cache_read,
                    cache_write_tokens=cache_write,
                    cache_write_5m_tokens=cache_write,
                    extra={"demo": True},
                )
            )

    _insert_events(conn, events)
    for n, (item_id, title, *_, module) in enumerate(FEATURES):
        if item_id is None:
            continue
        branch = "feat/" + title.lower().replace(" ", "-")
        conn.execute(
            "INSERT INTO work_item (id, repo, title, source_url, kind, branch, merged_at, merge_commit, created_at, updated_at) "
            "VALUES (?,?,?,?,'pr',?,?,?,?,?)",
            (item_id, REPO, title, f"https://github.com/northstar/atlas/pull/{item_id.split('#')[1]}", branch,
             "2026-12-16T00:00:00Z", f"demo{n:04x}", "2026-12-16T00:00:00Z", "2026-12-16T00:00:00Z"),
        )
        sha = f"demo{n:04x}abc"
        conn.execute(
            "INSERT INTO git_commit (repo, sha, work_item_id, authored_at, subject, additions, deletions) "
            "VALUES (?,?,?,?,?,?,?)",
            (REPO, sha, item_id, "2026-12-01T00:00:00Z", f"Implement {title.lower()}", 800 + 200 * n, 140 + 40 * n),
        )
        conn.execute(
            "INSERT INTO commit_file (repo, sha, path, additions, deletions, module) VALUES (?,?,?,?,?,?)",
            (REPO, sha, f"src/{module}/feature.py", 800 + 200 * n, 140 + 40 * n, module),
        )
        conn.execute(
            "INSERT INTO attribution (event_id, work_item_id, weight, method, confidence, evidence, created_at) "
            "SELECT id, ?, 1.0, 'branch', 'linked', 'demo fixture', '2026-12-16T00:00:00Z' "
            "FROM usage_event WHERE session_id = ?",
            (item_id, SESSION_IDS[n]),
        )
    conn.commit()

    book = PriceBook.load()
    data = build_report_data(conn, book, repos=[REPO])
    (out / "report.html").write_text(render_html(data), encoding="utf-8")
    print(f"report: {out / 'report.html'}")
    print(f"total: ¥{data['summary']['total_cny']:,.2f}; events: {data['summary']['event_count']:,}; sessions: {data['summary']['session_count']}")


if __name__ == "__main__":
    main()
