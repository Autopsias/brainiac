# Local First-Month Report (`brain health-report --days 30`)

This command measures the first 30 days after installation using local counts only. It never reads or transmits personal content.

## Command

```bash
brain health-report --days 30
brain health-report --days 30 --json
```

Omitting `--days` keeps the default snapshot health report (`.brain/brief/health-latest.html`). Passing `--days 30` writes `.brain/brief/health-report-30d.html` and prints a local count summary.

## What the report counts

- **Observation window:** observed days, missing days, elapsed days, and whether the full window is complete (`empty`, `incomplete`, or `complete`). Only a complete window can substantiate a field claim. Zero observations stay separate from zero incidents.
- **Background work and repairs:** expected daily runs, recorded runs, successful background runs, verified repairs, and unresolved faults.
- **Technical rescues vs user decisions:** manual or assistant rescues (`rebuild`, `update`, `restore`, `maintain`, or `repair` started outside the scheduler and not a dry run) are counted separately from user decisions (`brain inbox --answer`). Intervention records store only the command class and the day.
- **Alert outcomes:** evaluated from the check that raised the alert, before the notification router hides anything:
  - **Useful:** a keyed action for that alert ran and a later check of the same fault was clear.
  - **Unnecessary:** a later check was clear and records show no relevant action ran.
  - **Unknown:** the action had no key, the finding was hidden, a check was skipped, or a record was missing.
  - **Usefulness:** `useful / (useful + unnecessary)`, or `not applicable` when no alert has a known outcome. Unknown outcomes are always shown separately.
- **Missed critical faults:** a critical fault is missed only when no alert channel showed it. A fault listed by `brain alerts` is not missed when desktop notices are off.
- **Filter visibility:** counts of reviews held back by relevance filtering (s11) and decisions marked unconfirmed (s14), with a sudden-rise flag when the trailing 7 days jump above the earlier baseline.

## Privacy boundary

The report and its local logs (`interventions.jsonl`, `alert-events.jsonl`, `filter-counts.jsonl`) exclude note contents, titles, note IDs, file paths, vault paths, prompts, names, and answers. Results stay local and are never sent off the machine.

## Archive lookback

The default history reader stops at 14 days. The `--days N` report expands the archive window to include rotated `health-history-*.jsonl` segments older than 14 days and excludes days outside the requested window.
