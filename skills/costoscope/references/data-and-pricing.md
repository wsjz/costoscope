# Ledger, attribution and pricing

## Where the private files live

| File | Contents |
|---|---|
| `ledger.sqlite` | Usage events, work items, commit stats, attributions, invoices |
| `reports/*.html` | Generated single-file reports |
| `assets/prices.json` | Price cards shipped with the skill (source, date, currency) |

Default data directory:

- macOS: `~/Library/Application Support/costoscope/`
- Linux: `${XDG_DATA_HOME:-~/.local/share}/costoscope/`
- Windows: `%LOCALAPPDATA%\costoscope\`

`COSTOSCOPE_HOME` or the top-level `--data-dir` overrides it. The ledger is private user data: it contains repository paths, session ids and spending. Do not commit it or a real report. The skill repository only contains the schema, code, rate cards and docs.

## Canonical usage event

Each token-bearing request is one immutable `usage_event`:

- identity: `id`, `source`, `source_file`, `source_line`, `occurred_at`, `session_id`, `parent_session_id`, `request_id`, `repo`, `branch`
- model: `provider`, `model`, `speed`
- tokens: `input_tokens` (uncached), `output_tokens`, `cache_read_tokens`, `cache_write_tokens`, `cache_write_5m_tokens`, `cache_write_1h_tokens`
- `extra_json` for source-specific metadata that is not priced, e.g. turn/step, reasoning tokens, cwd

IDs are deterministic so a repeated scan does not count the same request twice. The string fields are UTC ISO timestamps except `repo`, which is the resolved git worktree root.

### Source adapters

- **Claude Code** (`~/.claude/projects/**/*.jsonl`): every assistant record's `message.usage`; deduplicated by `message.id` because one response can span multiple streaming records. `cache_creation.ephemeral_*` supplies the 5-minute and 1-hour write buckets. Subagent transcripts are included when their cwd is in scope. Synthetic messages are skipped.
- **Kimi Code** (`~/.kimi-code/sessions/*/session_*/agents/*/wire.jsonl`): `usage.record` events, including `usageScope: turn` and `session` (compaction). `inputOther`, `output`, `inputCacheRead` and `inputCacheCreation` map to the canonical fields. Kimi does not record the git branch in these records, so branch auto-attribution cannot assign them.
- **DSH** (`~/.dsh/sessions/**/session.v4.jsonl.zstd`): `assistant/message.data.usage` (not the duplicate `chunk.usage` entries). Model/provider come from `message.source` or the preceding `request/header`. A zstd reader is available in Python 3.14's standard library; older Pythons use the `zstd` CLI.
- **Codex CLI** (`~/.codex/sessions/**/*.jsonl`): `token_usage_record.payload.usage`. `input_tokens` includes cached input in that format, so the canonical input field is `input_tokens - cached_input_tokens`; cached input goes to `cache_read_tokens`. The cumulative `event_msg.token_count` rows are ignored.

`scan` remembers per-file byte offsets for plain JSONL. Compressed files are re-read when size/mtime changes. `--rescan` re-reads from the beginning and re-inserts events with `INSERT OR IGNORE` (no duplicates).

### Generic JSONL ingest

`ingest-jsonl FILE [--source NAME] [--repo REPO]` accepts one object per line:

```json
{"occurred_at":"2026-12-01T10:00:00Z","session_id":"s1","request_id":"r1","model":"claude-opus-5-5","provider":"anthropic","input_tokens":1000,"output_tokens":200,"cache_read_tokens":5000,"cache_write_5m_tokens":300}
```

Required fields: `occurred_at` and `model`; everything else defaults to zero/empty. Optional: `id`, `parent_session_id`, `request_id`, `provider`, `speed`, `repo`, `branch`, `cache_write_tokens`, `cache_write_1h_tokens`, `cache_write_5m_tokens`, `extra`. This is the generic entry point for an OpenTelemetry collector or any other tool that can export usage counters.

## Work items and attribution

`work_item` = a feature or PR. `sync` creates one per merged PR (`<repo-slug>#<pr-number>`) from merged GitHub metadata and/or local git merges, with its head branch, URL, merge time, commits and file changes. `work-items add "title"` creates a task without a merged PR.

`attribution` has one or more rows per event: `(event_id, work_item_id, weight, method, confidence, evidence)`.

- The weights of one event must sum to at most **1.0**. The UI scales over-allocated events back to 100% and reports the number.
- Any remainder is shown as **unassigned**. It is outside every feature's amount.
- `method` is `branch` (auto; only on the branch before its PR merged), `manual` (explicit selector), or `next-merge-window` (low-confidence `attribute infer`, off by default). Bad manual links are removed with `attribute clear`.
- `confidence` is `linked` for branch links, `explicit` for manual links, and `inferred` for time-window links. `by_confidence` in report data keeps direct and inferred amounts separate; inferred is a suggestion, not evidence. Anything derived from lines changed (commit/module views) is an estimate of an already attributed feature total.

Attribution is at event granularity so a long session can be split by time, branch, source or weight. Use `sessions` to find the session id and `work-items list` to find the work item.

### Commit and module views

A feature's total is authoritative. Its commit and module views are allocations:

- per commit: feature amount × commit `(additions + deletions)` / total changes of that feature's commits
- per module: feature amount × module changed lines / total changed lines

`module_for_path` maps `crates/<name>` and `packages/<name>` and `apps/<name>` to `crate:<name>`, `package:<name>`, `app:<name>`; otherwise the first path segment (`docs`, `root`, …). An item without commits goes to `unmapped`. Commit-level cost is not observable from agent logs: label it an estimate whenever you quote it.

## Price calculation

`assets/prices.json` holds dated cards and FX rates:

- `as_of`, `sources` (read at date + URL), `fx` (e.g. `USD: 6.701737` for CNY per 1 USD)
- `models[]`: `provider`, `model`, `currency`, and rates per 1,000,000 tokens: `input`, `output`, `cache_read`, `cache_write_5m`, `cache_write_1h`. A model may have `tiers[]` with `prompt_tokens_up_to` (null = no upper bound), and a `fast` object with the same rate fields. `assumed: true` marks an alias priced from a published sibling (currently `kimi-for-coding` → `k3.1-pro`).

Per event:

```
prompt_tokens = input_tokens + cache_read_tokens + cache_write_tokens
cost = input_tokens × input
     + output_tokens × output
     + cache_read_tokens × cache_read
     + cache_write_5m_tokens × cache_write_5m
     + cache_write_1h_tokens × cache_write_1h
       (all divided by 1,000,000, then converted to CNY)
```

The tier is chosen for each request from `prompt_tokens` (Haiku's 100k boundary is a per-request boundary, not an aggregate). If a card has only a generic cache-write bucket, the five-minute rate is used; if a model/speed/tier has no card, the event is **unpriced** and its amount is excluded from the total. The bundled rates were read from the official Anthropic and Kimi pricing pages on 2026-12-15 and DeepSeek on 2026-12-16. Always update `as_of` and the source URL when editing a card.

A card may add `time_tiers`: `timezone`, `windows` (each with `days` 0=Monday…6=Sunday, `start`, `end` local HH:MM, end exclusive), `peak`, `off_peak` (complete rate objects with the required keys), and optional `holidays` (ISO dates treated as off-peak). The rate is chosen per event from `occurred_at`; a missing timestamp makes the event unpriced. `deepseek-flash` uses DeepSeek's Beijing-time peak windows and half-price off-peak rates. The card does not contain a full Chinese public-holiday calendar: add dates to `holidays` when a span crosses one, or report the assumption. `price_event()` returns `time_tier` (`peak`/`off_peak`) for aggregation.

## Invoices

`invoice add` fields: provider, start, end (YYYY-MM-DD), amount, currency, kind (`invoice` or `subscription`), label, source, repo. `invoice import-csv` accepts those columns plus optional `kind`, `label`, `source`, `repo`. Amounts are stored in their original currency and shown separately in the report. The report's headline remains API-list-price-equivalent; the invoice section is the actual bill that has been entered. `invoice reconcile` (and each invoice row in the report) compares it with same-period usage, scoped by invoice repo/source (or a recognized provider alias such as anthropic → claude): it adds `amount_cny`, `estimate_cny`, `estimate_event_count`, `difference_cny`, and `matched_sources`. A nonzero difference is not by itself a billing error.
