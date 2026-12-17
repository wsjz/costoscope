from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / "skills" / "costoscope"
sys.path.insert(0, str(SKILL / "scripts"))

from ai_cost.adapters import _insert_events, _event, scan_roots  # noqa: E402
from ai_cost.db import connect  # noqa: E402
from ai_cost.pricing import PriceBook, price_event  # noqa: E402
from ai_cost.report import build_report_data, render_html  # noqa: E402
from ai_cost.workitems import (  # noqa: E402
    add_attribution,
    auto_assign_by_branch,
    infer_by_merge_window,
    create_work_item,
    module_for_path,
    sync_work_items,
)


class PriceTests(unittest.TestCase):
    def test_opus_cache_and_output_parts(self):
        book = PriceBook.load()
        event = {
            "provider": "anthropic",
            "model": "claude-opus-5-5",
            "input_tokens": 1_000_000,
            "output_tokens": 1_000_000,
            "cache_read_tokens": 1_000_000,
            "cache_write_5m_tokens": 1_000_000,
            "cache_write_1h_tokens": 1_000_000,
            "cache_write_tokens": 2_000_000,
        }
        result = price_event(event, book)
        self.assertTrue(result["priced"])
        usd = 4 + 20 + 0.2 + 5 + 8
        self.assertAlmostEqual(result["amount_cny"], usd * book.fx["USD"], places=6)
        self.assertAlmostEqual(result["parts_cny"]["cache_write"], (5 + 8) * book.fx["USD"], places=6)

    def test_haiku_prompt_tier_is_per_request(self):
        book = PriceBook.load()
        low = price_event(
            {"provider": "anthropic", "model": "claude-haiku-5-5", "input_tokens": 50_000},
            book,
        )
        high = price_event(
            {"provider": "anthropic", "model": "claude-haiku-5-5", "input_tokens": 100_001},
            book,
        )
        self.assertAlmostEqual(low["amount_cny"], 50_000 * 0.1 / 1_000_000 * book.fx["USD"])
        self.assertAlmostEqual(high["amount_cny"], 100_001 * 0.5 / 1_000_000 * book.fx["USD"])

    def test_deepseek_flash_uses_beijing_time_tiers(self):
        book = PriceBook.load()
        base = {"provider": "deepseek-account", "model": "deepseek-flash", "input_tokens": 1_000_000, "output_tokens": 1_000_000}
        peak = price_event({**base, "occurred_at": "2026-12-16T02:00:00Z"}, book)
        off_peak = price_event({**base, "occurred_at": "2026-12-15T05:00:00Z"}, book)
        weekend = price_event({**base, "occurred_at": "2026-12-19T02:00:00Z"}, book)
        missing_time = price_event(base, book)
        self.assertEqual(peak["time_tier"], "peak")
        self.assertEqual(off_peak["time_tier"], "off_peak")
        self.assertEqual(weekend["time_tier"], "off_peak")
        self.assertAlmostEqual(peak["amount_cny"], 10.0)
        self.assertAlmostEqual(off_peak["amount_cny"], 5.0)
        self.assertFalse(missing_time["priced"])

    def test_kimi_and_alias_and_unknown(self):
        book = PriceBook.load()
        kimi = price_event(
            {"provider": "kimi", "model": "kimi-code/k3.1-pro", "input_tokens": 1_000_000},
            book,
        )
        self.assertAlmostEqual(kimi["amount_cny"], 13.0)
        fast = price_event(
            {"provider": "kimi", "model": "kimi-code/k3.1-pro-highspeed", "output_tokens": 1_000_000},
            book,
        )
        self.assertAlmostEqual(fast["amount_cny"], 136.0)
        alias = price_event(
            {"provider": "kimi", "model": "kimi-code/kimi-for-coding", "input_tokens": 1_000_000},
            book,
        )
        self.assertTrue(alias["priced"])
        self.assertTrue(alias["alias"])
        self.assertFalse(price_event({"provider": "other", "model": "unknown"}, book)["priced"])


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.conn = connect(self.root / "data")

    def tearDown(self):
        self.conn.close()
        self.temp.cleanup()

    def test_claude_usage_deduplicates_message_ids(self):
        directory = self.root / "claude" / re.sub(r"[^A-Za-z0-9]", "-", str(self.repo.resolve()))
        directory.mkdir(parents=True)
        message = {
            "type": "assistant",
            "timestamp": "2026-11-17T10:00:00Z",
            "sessionId": "session-one",
            "cwd": str(self.repo),
            "gitBranch": "feat/one",
            "isSidechain": False,
            "message": {
                "id": "msg_1",
                "model": "claude-opus-5-5",
                "usage": {
                    "input_tokens": 2,
                    "output_tokens": 100,
                    "cache_read_input_tokens": 1000,
                    "cache_creation_input_tokens": 300,
                    "cache_creation": {
                        "ephemeral_5m_input_tokens": 300,
                        "ephemeral_1h_input_tokens": 0,
                    },
                    "speed": "standard",
                },
            },
        }
        lines = [message, message, {"type": "user", "message": {"content": "hi"}}]
        (directory / "one.jsonl").write_text(
            "\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8"
        )
        result = scan_roots(
            self.conn, roots={"claude": self.root / "claude"}, repos=[str(self.repo)], sources=["claude"]
        )
        self.assertEqual(result["claude"], 1)
        self.assertEqual(scan_roots(
            self.conn, roots={"claude": self.root / "claude"}, repos=[str(self.repo)], sources=["claude"]
        )["claude"], 0)
        row = self.conn.execute("SELECT * FROM usage_event").fetchone()
        self.assertEqual(row["input_tokens"], 2)
        self.assertEqual(row["cache_write_5m_tokens"], 300)
        self.assertEqual(row["branch"], "feat/one")
        self.assertEqual(row["repo"], str(self.repo.resolve()))

    def test_kimi_usage_records(self):
        directory = self.root / "kimi" / "wd_repo" / "session_kimi"
        wire = directory / "agents" / "main" / "wire.jsonl"
        wire.parent.mkdir(parents=True)
        (directory / "state.json").write_text(
            json.dumps({"id": "session_kimi", "cwd": str(self.repo)}), encoding="utf-8"
        )
        records = [
            {
                "type": "usage.record",
                "model": "kimi-code/k3.1-pro",
                "usage": {"inputOther": 100, "output": 20, "inputCacheRead": 1000, "inputCacheCreation": 0},
                "usageScope": "turn",
                "time": 1794393162324,
                "agentId": "main",
            }
        ]
        wire.write_text("\n".join(json.dumps(line) for line in records) + "\n", encoding="utf-8")
        result = scan_roots(
            self.conn, roots={"kimi": self.root / "kimi"}, repos=[str(self.repo)], sources=["kimi"]
        )
        self.assertEqual(result["kimi"], 1)
        row = self.conn.execute("SELECT * FROM usage_event").fetchone()
        self.assertEqual(row["provider"], "kimi")
        self.assertEqual(row["cache_read_tokens"], 1000)
        self.assertEqual(row["input_tokens"], 100)
        self.assertEqual(row["output_tokens"], 20)

    def test_dsh_usage_ignores_stream_duplicates(self):
        from compression import zstd

        directory = self.root / "dsh" / "wed" / "session_x"
        directory.mkdir(parents=True)
        lines = [
            {"type": "session", "id": "dsh-session", "cwd": str(self.repo)},
            {
                "type": "request/header",
                "data": {"header": {"config": {"provider": "deepseek-account", "model": "deepseek-flash"}}},
            },
            {
                "type": "assistant/message",
                "seq": 8,
                "time": 1797319444806,
                "data": {
                    "turn": 1,
                    "step": 1,
                    "message": {"source": {"provider": "deepseek-account", "model": "deepseek-flash"}},
                    "usage": {
                        "inputTokens": 100,
                        "outputTokens": 20,
                        "cacheReadTokens": 300,
                        "cacheWriteTokens": 0,
                    },
                    "stream": [{"chunk": {"usage": {"inputTokens": 999}}}],
                },
            },
        ]
        (directory / "session.v4.jsonl.zstd").write_bytes(
            zstd.compress(("\n".join(json.dumps(line) for line in lines) + "\n").encode())
        )
        result = scan_roots(
            self.conn, roots={"dsh": self.root / "dsh"}, repos=[str(self.repo)], sources=["dsh"]
        )
        self.assertEqual(result["dsh"], 1)
        row = self.conn.execute("SELECT * FROM usage_event").fetchone()
        self.assertEqual(row["input_tokens"], 100)
        self.assertEqual(row["seq"] if "seq" in row.keys() else 0, 0)
        self.assertEqual(row["cache_read_tokens"], 300)

    def test_codex_cached_tokens_are_not_double_counted(self):
        directory = self.root / "codex" / "2026" / "12"
        directory.mkdir(parents=True)
        lines = [
            {
                "timestamp": "2026-12-01T00:00:00Z",
                "type": "session_meta",
                "payload": {
                    "session_id": "codex-session",
                    "cwd": str(self.repo),
                    "model_provider": "kimi",
                    "base_instructions": {"provenance": {"model": "k3.1-pro"}},
                },
            },
            {
                "timestamp": "2026-12-01T00:00:01Z",
                "type": "turn_context",
                "payload": {"model": "k3.1-pro", "cwd": str(self.repo)},
            },
            {
                "timestamp": "2026-12-01T00:00:02Z",
                "type": "token_usage_record",
                "payload": {
                    "session_id": "codex-session",
                    "response_id": "resp_1",
                    "usage": {
                        "input_tokens": 41249,
                        "cached_input_tokens": 38490,
                        "cache_write_input_tokens": 0,
                        "output_tokens": 170,
                    },
                },
            },
        ]
        (directory / "rollout.jsonl").write_text(
            "\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8"
        )
        result = scan_roots(
            self.conn, roots={"codex": self.root / "codex"}, repos=[str(self.repo)], sources=["codex"]
        )
        self.assertEqual(result["codex"], 1)
        row = self.conn.execute("SELECT * FROM usage_event").fetchone()
        self.assertEqual(row["input_tokens"], 41249 - 38490)
        self.assertEqual(row["cache_read_tokens"], 38490)


class AttributionAndReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = str(self.root / "repo")
        self.conn = connect(self.root / "data")
        self.book = PriceBook.load()

    def tearDown(self):
        self.conn.close()
        self.temp.cleanup()

    def _add_work_item(self, identifier, title):
        self.conn.execute(
            "INSERT INTO work_item (id, repo, title, created_at, updated_at) VALUES (?,?,?,?,?)",
            (identifier, self.repo, title, "now", "now"),
        )

    def _add_event(self, identifier, **overrides):
        fields = dict(
            event_id=identifier,
            source="claude",
            source_file="fixture",
            source_line=1,
            occurred_at="2026-11-20T12:00:00Z",
            session_id="session-a",
            model="claude-opus-5-5",
            provider="anthropic",
            repo=self.repo,
            input_tokens=1_000_000,
            output_tokens=0,
        )
        fields.update(overrides)
        _insert_events(self.conn, [_event(**fields)])
        self.conn.commit()

    def test_report_splits_weights_and_keeps_unassigned_separate(self):
        self._add_work_item("oikome#1", "One feature")
        self._add_work_item("oikome#2", "Another feature")
        self._add_event("e1")
        self._add_event("e2", output_tokens=1_000_000, input_tokens=0)
        for work_item, weight in (("oikome#1", 0.6), ("oikome#2", 0.4)):
            self.conn.execute(
                "INSERT INTO attribution (event_id, work_item_id, weight, method, confidence, evidence, created_at) "
                "VALUES ('e1',?,?,'manual','explicit','fixture','now')",
                (work_item, weight),
            )
        self.conn.commit()
        data = build_report_data(self.conn, self.book, repos=[self.repo])
        self.assertEqual(data["summary"]["event_count"], 2)
        self.assertAlmostEqual(data["summary"]["total_cny"], (4 + 20) / 1_000_000 * 1_000_000 * self.book.fx["USD"], places=5)
        self.assertAlmostEqual(data["summary"]["unassigned_cny"], data["summary"]["total_cny"] - data["summary"]["attributed_cny"], places=6)
        self.assertEqual(len(data["by_feature"]), 2)
        self.assertAlmostEqual(
            sum(item["amount_cny"] for item in data["by_feature"]),
            data["summary"]["attributed_cny"],
        )

    def test_html_escapes_titles(self):
        self._add_work_item("oikome#1", "<script>alert('x')</script>")
        self._add_event("e1")
        self.conn.execute(
            "INSERT INTO attribution (event_id, work_item_id, weight, method, confidence, evidence, created_at) "
            "VALUES ('e1','oikome#1',1,'manual','explicit','fixture','now')"
        )
        self.conn.commit()
        data = build_report_data(self.conn, self.book, repos=[self.repo])
        page = render_html(data)
        self.assertNotIn("<script>alert('x')</script>", page)
        self.assertIn("&lt;script&gt;alert(&#x27;x&#x27;)&lt;/script&gt;", page)

    def test_source_filter_is_visible_and_all_models_survive(self):
        self._add_event("e1")
        self._add_event(
            "e2",
            source="kimi",
            provider="kimi",
            model="kimi-code/k3.1-pro",
            session_id="session-b",
        )
        all_data = build_report_data(self.conn, self.book, repos=[self.repo])
        self.assertEqual({row["model"] for row in all_data["by_model"]}, {"anthropic / claude-opus-5-5", "kimi / kimi-code/k3.1-pro"})
        page = render_html(all_data)
        self.assertIn("kimi-code/k3.1-pro", page)

        filtered = build_report_data(self.conn, self.book, repos=[self.repo], sources=["claude"])
        page = render_html(filtered)
        self.assertIn("Source filter", page)
        self.assertIn("This report includes only <b>Claude Code</b>", page)
        self.assertNotIn("kimi-code/k3.1-pro", page)

    def test_invoice_reconciliation_uses_invoice_scope_and_period(self):
        self._add_event("e1")
        self._add_event(
            "e2", source="kimi", provider="kimi", model="kimi-code/k3.1-pro", session_id="session-b"
        )
        self.conn.execute(
            "INSERT INTO invoice (provider, period_start, period_end, amount, currency, kind, label, source, repo, created_at) "
            "VALUES ('anthropic','2026-11-20','2026-11-20',20,'CNY','invoice','','','',?)",
            ("now",),
        )
        self.conn.commit()
        data = build_report_data(self.conn, self.book, repos=[self.repo])
        invoice = data["invoices"][0]
        claude_amount = next(row["amount_cny"] for row in data["by_source"] if row["source"] == "claude")
        self.assertEqual(invoice["matched_sources"], ["claude"])
        self.assertAlmostEqual(invoice["estimate_cny"], claude_amount, places=6)
        self.assertAlmostEqual(invoice["difference_cny"], 20 - claude_amount, places=6)
        self.assertIn("Same-period estimate", render_html(data))

    def test_report_adds_token_mix_sessions_concentration_and_unit_metrics(self):
        for index in range(1, 4):
            self._add_work_item(f"oikome#{index}", f"Feature {index}")
            self._add_event(f"e{index}", input_tokens=1_000_000 if index == 1 else 0, output_tokens=1_000_000 if index > 1 else 0, session_id=f"session-{index}")
            self.conn.execute(
                "INSERT INTO attribution (event_id, work_item_id, weight, method, confidence, evidence, created_at) "
                "VALUES (?,?,1,'manual','explicit','fixture','now')",
                (f"e{index}", f"oikome#{index}"),
            )
        self.conn.commit()
        data = build_report_data(self.conn, self.book, repos=[self.repo])
        self.assertEqual(data["summary"]["token_count"], 3_000_000)
        self.assertEqual(sum(item["token_count"] for item in data["components"]), 3_000_000)
        self.assertEqual(len(data["sessions"]), 3)
        self.assertEqual(data["work_item_count"], 3)
        page = render_html(data)
        for label in ("Token mix", "Cost concentration", "By session", "Per 1k changed lines", "Client"):
            self.assertIn(label, page)
        self.assertIn("Claude Code", page)

    def test_add_attribution_rejects_over_100_percent(self):
        self._add_work_item("oikome#1", "One feature")
        self._add_work_item("oikome#2", "Another feature")
        self._add_event("e1")
        result = add_attribution(self.conn, "oikome#1", repo=self.repo, session_prefix="session-", weight=0.5)
        self.assertEqual(result["assigned"], 1)
        result = add_attribution(self.conn, "oikome#2", repo=self.repo, session_prefix="session-", weight=0.6)
        self.assertEqual(result["skipped"], 1)

    def test_commit_and_module_allocations_reconcile_to_feature_total(self):
        self._add_work_item("oikome#1", "One feature")
        self._add_event("e1")
        self.conn.execute(
            "INSERT INTO attribution (event_id, work_item_id, weight, method, confidence, evidence, created_at) "
            "VALUES ('e1','oikome#1',1,'manual','explicit','fixture','now')"
        )
        self.conn.execute(
            "INSERT INTO git_commit (repo, sha, work_item_id, authored_at, subject, additions, deletions) "
            "VALUES (?,?,?,?,?,?,?)",
            (self.repo, "a" * 40, "oikome#1", "2026-11-20T00:00:00Z", "feat: one", 10, 0),
        )
        self.conn.execute(
            "INSERT INTO commit_file (repo, sha, path, additions, deletions, module) VALUES (?,?,?,?,?,?)",
            (self.repo, "a" * 40, "crates/one/src/lib.rs", 10, 0, "crate:one"),
        )
        self.conn.execute(
            "INSERT INTO git_commit (repo, sha, work_item_id, authored_at, subject, additions, deletions) "
            "VALUES (?,?,?,?,?,?,?)",
            (self.repo, "b" * 40, "oikome#1", "2026-11-20T01:00:00Z", "feat: two", 30, 0),
        )
        self.conn.execute(
            "INSERT INTO commit_file (repo, sha, path, additions, deletions, module) VALUES (?,?,?,?,?,?)",
            (self.repo, "b" * 40, "apps/web/src/app.tsx", 30, 0, "app:web"),
        )
        self.conn.commit()
        data = build_report_data(self.conn, self.book, repos=[self.repo])
        amount = data["summary"]["total_cny"]
        self.assertAlmostEqual(data["by_commit"][0]["amount_cny"], amount * 0.75, places=6)
        self.assertAlmostEqual(sum(row["amount_cny"] for row in data["by_commit"]), amount, places=6)
        self.assertAlmostEqual(sum(row["amount_cny"] for row in data["by_module"]), amount, places=6)
        self.assertEqual(data["by_module"][0]["module"], "app:web")
    def test_module_for_path(self):
        self.assertEqual(module_for_path("crates/oikome-api/src/lib.rs"), "crate:oikome-api")
        self.assertEqual(module_for_path("apps/web/src/app.tsx"), "app:web")
        self.assertEqual(module_for_path("docs/roadmap.md"), "docs")
        self.assertEqual(module_for_path("README.md"), "root")


class GitSyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "demo-repo"
        self.repo.mkdir()
        self.conn = connect(self.root / "data")

        def git(*args):
            subprocess.run(
                ["git", "-C", str(self.repo), *args], check=True, capture_output=True, text=True
            )

        git("init", "-q", "-b", "main")
        git("config", "user.name", "Tester")
        git("config", "user.email", "tester@example.com")
        (self.repo / "README.md").write_text("base\n", encoding="utf-8")
        git("add", ".")
        git("commit", "-q", "-m", "chore: seed")
        git("checkout", "-q", "-b", "feat/demo")
        (self.repo / "src").mkdir()
        (self.repo / "src" / "feature.py").write_text("value = 1\n", encoding="utf-8")
        git("add", ".")
        git("commit", "-q", "-m", "feat: demo")
        git("checkout", "-q", "main")
        git("merge", "-q", "--no-ff", "feat/demo", "-m", "Merge pull request #1 from tester/feat/demo")

    def tearDown(self):
        self.conn.close()
        self.temp.cleanup()

    def test_sync_creates_work_item_and_commits(self):
        result = sync_work_items(self.conn, str(self.repo), use_github=False)
        self.assertEqual(result["work_items"], 1)
        item = self.conn.execute("SELECT * FROM work_item").fetchone()
        self.assertEqual(item["branch"], "feat/demo")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM git_commit").fetchone()[0], 1)
        module = self.conn.execute("SELECT module FROM commit_file").fetchone()[0]
        self.assertEqual(module, "src")

    def test_create_task_work_item_is_idempotent(self):
        item = create_work_item(self.conn, str(self.repo), "A local feature", branch="feat/local")
        again = create_work_item(self.conn, str(self.repo), "A local feature", branch="feat/local")
        self.assertEqual(item["id"], again["id"])
        self.assertEqual(item["kind"], "task")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM work_item").fetchone()[0], 1)

    def test_auto_assign_by_branch_uses_merge_time(self):
        sync_work_items(self.conn, str(self.repo), use_github=False)
        self._event("e1", "2026-01-01T00:00:00Z")
        self._event("e2", "2099-01-01T00:00:00Z")
        self.conn.commit()
        self.assertEqual(auto_assign_by_branch(self.conn, str(self.repo.resolve())), 1)
        row = self.conn.execute(
            "SELECT event_id FROM attribution ORDER BY event_id"
        ).fetchone()
        self.assertEqual(row[0], "e1")

    def test_infer_uses_next_merge_within_window_and_marks_inferred(self):
        sync_work_items(self.conn, str(self.repo), use_github=False)
        self.conn.execute("UPDATE work_item SET merged_at = '2026-01-02T00:00:00Z'")
        self.conn.commit()
        self._event("near", "2026-01-01T00:00:00Z")
        self._event("far", "2025-12-20T00:00:00Z")
        self.assertEqual(infer_by_merge_window(self.conn, str(self.repo.resolve()), max_hours=72), 1)
        row = self.conn.execute(
            "SELECT event_id, method, confidence, evidence FROM attribution"
        ).fetchone()
        self.assertEqual(row["event_id"], "near")
        self.assertEqual(row["method"], "next-merge-window")
        self.assertEqual(row["confidence"], "inferred")
        self.assertIn("gap", row["evidence"])

    def _event(self, identifier, when):
        _insert_events(
            self.conn,
            [
                _event(
                    event_id=identifier,
                    source="claude",
                    source_file="fixture",
                    source_line=1,
                    occurred_at=when,
                    session_id="session-" + identifier,
                    model="claude-opus-5-5",
                    provider="anthropic",
                    repo=str(self.repo.resolve()),
                    branch="feat/demo",
                    input_tokens=1000,
                )
            ],
        )


if __name__ == "__main__":
    unittest.main()
