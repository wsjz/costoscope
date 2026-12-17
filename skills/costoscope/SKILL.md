---
name: costoscope
description: Measure and explain AI coding costs. Automatically discovers local Claude Code, Kimi Code, DSH and Codex CLI logs, prices tokens with dated official rates (including time-tiered DeepSeek pricing), and aggregates by day/week/month, model, session, work item/PR, commit and module. Produces a self-contained offline HTML report with token and cost mix, attribution evidence, unit costs, concentration and invoice reconciliation, plus optional low-confidence inferred attribution. Use when the user asks what a feature, PR or commit cost; what this month's AI development cost was; how cost splits by model, session, module or time; or wants to record an invoice and reconcile it against the estimate.
---

# Costoscope

Costoscope turns the AI coding session logs already on this machine into a local ledger and a report by feature, commit and module. Amounts are an **API list-price equivalent**, not an invoice or the amount paid under a subscription. Record actual spending separately; never add it to the estimate and call the result actual.

`scripts/costoscope.py` is the command used below. Run it from the skill directory as `python3 scripts/costoscope.py ...`. It has no third-party Python dependencies. By default the ledger lives in the current user's application data directory (on macOS, `~/Library/Application Support/costoscope/`), not in a project. Set `COSTOSCOPE_HOME` or pass `--data-dir` to change that location.

## Choose the basis first

- The default view is **API list-price equivalent (estimated)**: tokens for each request × the official public unit price, converted to CNY at the price card's USD→CNY rate.
- **Actual spending** comes only from a bill or subscription the user provides; record it in the invoice table. If no invoice has been imported, say “there is no actual bill yet”. Never present an estimate as actual spending.
- A subscription fee does not automatically become per-feature cost. Do not invent a proportional allocation of a monthly fee and call it actual spending.
- **Models with no price** are not guessed into a number and are excluded from totals; the report lists them as unpriced. Never substitute another model's price.
- Usage without a clear attribution stays **unassigned** by default: do not guess by time window and do not split it evenly. Only when the user explicitly wants to explore fuller coverage, run `attribute infer`. Its results are tagged `inferred` and are not direct evidence. Keep direct, inferred and unassigned amounts separate in the report.

## Workflow

### 1. Collect usage

```shell
python3 scripts/costoscope.py scan --repo "$REPO"
```

`--repo` can be repeated for several working copies (main, mobile, desktop); omit it to include all projects on this machine. A repeat run reads only new log data and never double-counts. `--rescan` rereads all logs; existing events are deduplicated by id.

**Do not add `--source` by default.** Without `--source`, `scan` automatically checks the local directories for Claude Code, Kimi Code, DSH and Codex CLI, scans every one that exists, and skips missing tools. The report lists the sources it actually found. Pass `--source` only when the user asks for one source or wants a comparison on a restricted basis; when it is set, the report highlights “Source filter” at the top — never present that as the full total.

Only metadata is read: usage, model, timestamp, session, repository and branch. Prompts, answers and tool-result bodies are not read.

### 2. Build work items and gather evidence-based attribution

```shell
python3 scripts/costoscope.py work-items sync --repo "$REPO"
python3 scripts/costoscope.py attribute auto --repo "$REPO"
```

`work-items sync` creates a work item for each merged PR through its first-parent merge commit (with `gh`, it also loads the PR title, URL and head branch; offline or without `gh`, local git is enough) and stores the PR commits and file-change counts. For work without a merged PR:

```shell
python3 scripts/costoscope.py work-items add "Feature name" --repo "$REPO" [--branch branch-name] [--url URL]
```

`attribute auto` links usage only when it has **the exact same branch and occurred before that PR merged**, tagged `linked`. Reusing the branch later does not charge the old PR; usage after the merge stays unassigned by default.

To see what near-full coverage would look like, explicitly run the low-confidence inference. It fills only unassigned events, assigns each to the next PR merge after the event, and tags them `inferred` (method `next-merge-window`); this is not direct evidence:

```shell
python3 scripts/costoscope.py attribute infer --repo "$REPO" --max-hours 72
```

The default window is 72 hours. The report's first screen separates direct and inferred attribution and shows both amounts under Evidence split. Do not report inferred numbers as facts; get the user to confirm first.

### 3. Fill the remaining attribution manually

Start with the unassigned sessions and existing work items:

```shell
python3 scripts/costoscope.py sessions --repo "$REPO" --unassigned --limit 30
python3 scripts/costoscope.py work-items list --repo "$REPO"
```

Then attribute by session prefix:

```shell
python3 scripts/costoscope.py attribute add 33 --repo "$REPO" --session 3a3341c7
```

When a long session spans several features, slice it by time (`--until` is exclusive; dates are local calendar days and include the whole day):

```shell
python3 scripts/costoscope.py attribute add 33 --repo "$REPO" --session 3a3341c7 --since "2026-11-26 17:00" --until "2026-11-27 05:02"
```

You can also add a time range to a branch, or divide one session between two features (weights per event cannot exceed 1):

```shell
python3 scripts/costoscope.py attribute add 44 --repo "$REPO" --branch feat/notion-source
python3 scripts/costoscope.py attribute add 45 --repo "$REPO" --session 3a3341c7 --weight 0.25
```

Use the feature name, PR number, branch name or context the user just gave to decide attribution. If you cannot tell, ask the user or leave it unassigned. Remove a wrong link with `attribute clear --work-item ...`, `--session ...` or `--branch ...`.

### 4. Produce a summary or report

```shell
python3 scripts/costoscope.py summary --repo "$REPO" --since 2026-11-10 --until 2026-12-15
python3 scripts/costoscope.py report --repo "$REPO" --since 2026-11-10 --until 2026-12-15
python3 scripts/costoscope.py report --repo "$REPO" --out /path/to/report.html
```

`--since` / `--until` are local dates inclusive on both ends (ISO timestamps with a time also work; then `--until` is exclusive). Omit them for all time. `report` writes a self-contained offline HTML file to `reports/` in the data directory by default and prints a clickable path; use `--out` for another path. The report includes the data scope (an active source filter is highlighted), day/week/month views, token and amount mix, feature ranking, sessions, modules, commits, models and sources, and data quality. Direct and inferred attribution are shown separately. It also shows concentration, unit costs and work-item coverage.

When answering, state the amount and the evidence boundary, for example:

> The AI development cost of these 41 PRs is about ¥18,143 (API list-price equivalent, estimated, not actual spending); ¥11,364 is still unassigned. Full report: …

If `summary` shows unassigned or unpriced usage, tell the user about that limitation. Do not describe the total as the project's actual spend, and do not call the commit/module allocations exact.

For machine-readable output use `--json`. `summary --json` has `summary`, `by_feature`, `by_module`, `by_commit`, `by_model`, `by_source`, `by_day`, `by_method`, `by_confidence`, `unpriced_models`, `invoices`, `sessions`, `unassigned_branches` and `work_item_count`; `components` and `by_model` carry `token_count`.

### 5. Record actual invoices

```shell
python3 scripts/costoscope.py invoice add --provider anthropic --start 2026-12-01 --end 2026-12-31 --amount 20 --currency USD --kind subscription --label "Claude Max"
python3 scripts/costoscope.py invoice import-csv bills.csv
```

CSV columns: `provider,start,end,amount,currency`, with optional `kind,label,source,repo`. `kind` is `invoice` or `subscription`. The report's Actual invoices section shows these records separately. Invoices usually cover an account and a period, not individual features; do not force an allocation without evidence, and do not remove the “API list-price equivalent” label from the report.

Reconciliation:

```shell
python3 scripts/costoscope.py invoice reconcile
python3 scripts/costoscope.py invoice reconcile --json
```

It filters usage by each invoice's dates, `source` (or a common provider alias such as anthropic → claude) and `repo`, then gives the same-period API estimate and “actual − estimate” difference; the report's invoice section also shows that estimate and difference. A difference is not automatically a billing error: it may come from a subscription, cache, discount, unpriced models or missing logs. Do not call the difference waste or an error without checking.

## How to answer common questions

- “What did this PR / feature cost?” Use `by_feature` from `summary --json`; first check it is not listed as unassigned.
- “What did this commit cost?” Use `by_commit`. This is a feature total allocated by commit changed-line share, not a true per-request commit attribution.
- “By module?” Use `by_module`, allocated from the feature total by commit changes in the same way.
- “By model / source?” Use `by_model` and `by_source`; the cost components are in `components`.
- “This month / this week?” Use local dates for `--since` / `--until`; the report is generated for that date window from the current ledger.
- “What was actually spent?” Check for an invoice first. If there is none, say so; never call an estimate an actual bill. Do not add different currencies together directly.
- Need a new model price? Edit `assets/prices.json`; also write `as_of`, `source`/`sources` and the rates. Models without a price stay unpriced. Field and pricing rules are in `references/data-and-pricing.md`.

## Data and privacy

The ledger, invoices and exported reports stay in the user's local data directory; **do not put them in a code repository or commit them**. A report contains feature titles, repository paths, session ids and cost; generate and share it only when the user asks. Never put `ledger.sqlite` or a real report in the skill repository or a PR.
