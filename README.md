# Costoscope

**A local-first cost ledger for AI coding agents.**

[![skills.sh](https://skills.sh/b/wsjz/costoscope)](https://skills.sh/wsjz/costoscope)

Costoscope turns the AI coding session logs already on your machine into an auditable cost report. It discovers the tools you actually use, prices their token usage with dated official rate cards, and shows where the money went — by day, week, month, model, session, feature/PR, commit, and module.

No account, no upload, no API key. Your logs and ledger stay local.

![Costoscope report with synthetic Atlas demo data](docs/screenshot.png)

*Synthetic “Atlas” demo data; no real logs or accounts are shown. Regenerate it with `python3 examples/make_demo.py`.*

**[Open the interactive demo report →](https://wsjz.github.io/costoscope/demo/report.html)**

## Install

### Claude Code

```text
/plugin marketplace add wsjz/costoscope
/plugin install costoscope@costoscope
```

### Skills CLI

```shell
npx skills add wsjz/costoscope --list
npx skills add wsjz/costoscope --skill costoscope
```

Then just ask:

> Use Costoscope to show what each feature cost this month, and where the unattributed spend is.

## Quick start

Point `COS` at the script, then run it from the project you want to measure:

```shell
COS=/path/to/costoscope/skills/costoscope/scripts/costoscope.py
python3 "$COS" scan --repo "$PWD"
python3 "$COS" work-items sync --repo "$PWD"
python3 "$COS" attribute auto --repo "$PWD"
python3 "$COS" report --repo "$PWD" --out costoscope-report.html
```

`scan` with no `--source` automatically looks for every supported local source and scans the ones it finds. `--source` is only an explicit filter.

## What it reads

| Source | Default log location |
|---|---|
| Claude Code | `~/.claude/projects/**/*.jsonl` |
| Kimi Code | `~/.kimi-code/sessions/*/session_*/agents/*/wire.jsonl` |
| DSH | `~/.dsh/sessions/**/session.v4.jsonl.zstd` |
| Codex CLI | `~/.codex/sessions/**/*.jsonl` |

Only usage metadata is read: token counters, model, timestamp, session, repository and branch. Prompt text, answers and tool-result bodies are never stored or sent anywhere.

## What the report shows

- day / week / month views
- token mix vs. API cost mix
- attribution to work items / PRs, with direct, inferred and unassigned amounts kept separate
- model and source breakdown
- sessions, including client and cost concentration
- units: average cost per feature, per 1k changed lines, and per 1M tokens
- data-quality coverage and attribution evidence
- invoice records and same-period reconciliation

The HTML report is a single self-contained file. It works offline and includes its fonts.

## How the numbers work

- **API list-price equivalent** = token usage × official published list prices (converted to CNY with the dated FX rate).
- **Actual spending** comes only from invoices or subscriptions you record separately. Costoscope never calls an estimate an invoice.
- Unpriced models are listed and excluded from amount totals; prices are never guessed.
- Direct attribution is linked by branch and merge time, or confirmed manually. `attribute infer` is an opt-in, low-confidence suggestion; inferred amounts are shown separately.
- `invoice reconcile` compares a recorded bill with the same-period API estimate. A difference is not automatically an error; subscriptions, discounts, cache and missing logs can all cause one.

The bundled rate cards are dated. DeepSeek Flash supports time-tiered pricing (Beijing-time peak / off-peak). Fields and rules are documented in [`references/data-and-pricing.md`](skills/costoscope/references/data-and-pricing.md).

## Requirements

Python 3.10+ with the standard library only. Optional: `git` for commit statistics and `gh` for PR metadata. DSH logs use zstd compression: Python 3.14 reads it natively; older versions need the `zstd` command.

Data is stored under your application data directory by default (macOS: `~/Library/Application Support/costoscope/`). Set `COSTOSCOPE_HOME` or pass `--data-dir`.

## Development

```shell
python3 -m unittest discover -s tests -p 'test_costoscope.py'
claude plugin validate --strict .
claude plugin validate --strict skills
python3 examples/make_demo.py /tmp/costoscope-demo
```

Issues and pull requests are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for good first contributions and what to run before opening a PR.

## License

MIT. The bundled Inter font is licensed under the SIL Open Font License 1.1; see [`skills/costoscope/assets/fonts/Inter-OFL.txt`](skills/costoscope/assets/fonts/Inter-OFL.txt).
