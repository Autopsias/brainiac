---
name: verify
description: Verify a change in this repo with one command (make check) plus the quality ratchets, and know which proof you ran. Use before saying a change works, or when asked to verify, check or prove a change.
---

# Verify a change

Run from the repo root. Report each command and its exit code. A step you did not run is not a pass.

## 1. Change-scoped proof (while you work)

```
make check
```

It runs ruff, the vault validator and the tests that `tools/select_tests.py` picks for your change
against `master` (committed, staged, unstaged and untracked files). The output names the selection.
`select fallback` means it ran the whole fast test set instead.

- It can take many minutes. Give the command a 600000 ms timeout, or run it in the background and wait.
- Do not pipe it through `tail` or `head`: that hides the exit code.
- A failure names the step (`check: FAILED at step ...`).
- "Machine busy" means the tests did not run. It is not a pass. `python3 tools/run_check.py --select`
  shows it as exit 75; `make` turns it into 2.
- `check: setup:` means nothing ran.

## 2. Quality ratchets (before a commit)

They judge staged files only, so stage your change first. With nothing staged they report `Skipped`,
which proves nothing.

```
pre-commit run file-size-ratchet
pre-commit run function-length-ratchet
pre-commit run complexity-ratchet
```

## 3. Full run (the merge gate)

```
make gate
```

It checks the committed `HEAD` with the full fast test set, not your uncommitted work. Use it for a
landing that the post-merge and post-commit hooks did not see. It takes far longer than step 1.
Step 1 passing does not mean this passes.

## What this does not see

- Windows-hosted CI: nothing here runs on Windows.
- Live launchd jobs: the installed scheduled jobs and their reloads are not exercised.
- Slow cleanroom wheel builds, and every other test marked `slow` (a few named guard controls do run).
- The live vault soak: the validator reads files, it does not run the engine against a live vault over time.
- In the change-scoped run: a test that depends on a changed file through data the selector cannot see.
  Only the full run finds that.

## Plan closeout reporting

This repo has no `journeys.json` beside this skill. When reporting `verify_skill` in a
plan closeout, leave the scenario-ID list empty (`[]`) and set `"coverage": "smoke_only"` (naming
what ran in `reason` and what went unchecked in `blind_spot`); `"coverage": "change_exercised"`
requires at least one entry in that list.
