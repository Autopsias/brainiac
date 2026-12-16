#!/usr/bin/env bash
# brain-daily-brief — THE single sanctioned host scheduled task (`brain-nightly`,
# routines/manifest.json THE LOCK). Runs the `brain maintain` umbrella, which is
# sync --publish + brief PLUS the date-gated branches (Mon=health, Tue=integrity,
# Sun=digest, 1st=graphify-documented-only) -- see src/brain/core/
# BrainCore.maintain + src/brain/maintenance/__init__.py maintain_branches.
#
# Invoked by macOS launchd (brain-brief-mac.plist) or Windows Task Scheduler
# (install-brief-windows.ps1). This script is the ONE sanctioned automated
# brain invocation and the guaranteed daily capture-drain FLOOR.
#
# Task name:    brain-daily-brief (per-vault launchd label com.brainiac.nightly.<id> /
#               Windows task brain-daily-brief-<id>) -- the manifest entry for this
#               task is routines/manifest.json id "brain-nightly". Stable IDs
#               are kept unchanged across this s07 script update so an existing
#               registration is NOT duplicated by the idempotent registrar
#               (scripts/register_tasks.py) -- only its invoked command changed.
# User context: current user (LaunchAgent / Task Scheduler user-level)
# Schedule:     daily 07:00 (see installer scripts); date-gated branches fire
#               INSIDE this one run -- see routines/manifest.json locked_counts.
# Logs:         $BRAIN_LOG_DIR/brief-YYYY-MM-DD.log  (30-day rotation)
# Uninstall:    see scripts/install-brief-mac.sh or install-brief-windows.ps1
#
# Security note: the audit signing key is resolved AT RUNTIME from the
# owner-only key file (ADR-0017). It is never stored in this file, the launchd
# plist or the Windows task action; a missing or refused key fails closed.
# Check it with `brain keystore status`.
#
# Threat model: see docs/operations/s09-evidence.md § Scheduled-task threat model.
#
# OBS-02 degradation alarm: `brain maintain` itself fires the macOS
# notification (src/brain/maintenance/__init__.py fire_notification, invoked from
# BrainCore.maintain) for any trend regression, tripped watchdog finding, or
# blocked>0 outcome — deduplicated per finding per day under
# .brain/notify-sent/. Set BRAIN_NOTIFY=off in this process's environment to
# disable; non-macOS hosts degrade to a log-only no-op automatically.
set -euo pipefail

LOGDIR="${BRAIN_LOG_DIR:-$HOME/.brain/logs}"
mkdir -p "$LOGDIR"
LOG="$LOGDIR/brief-$(date +%Y-%m-%d).log"

# Resolve the brain binary explicitly: launchd runs with a minimal PATH
# (/usr/bin:/bin:...) that does NOT include ~/.local/bin or the install venv,
# so a bare `brain` fails with "command not found" under the scheduled run.
# Prefer the canonical install venv; fall back to PATH for dev/manual runs.
BRAIN_BIN="${BRAIN_BIN:-}"
if [ -z "$BRAIN_BIN" ]; then
  if [ -x "$HOME/.brainiac/venv/bin/brain" ]; then
    BRAIN_BIN="$HOME/.brainiac/venv/bin/brain"
  else
    BRAIN_BIN="$(command -v brain || true)"
  fi
fi
if [ -z "$BRAIN_BIN" ]; then
  echo "brain-brief: no brain binary found (venv missing and not on PATH)" >> "$LOG"
  exit 1
fi

# Rotate logs older than 30 days.
find "$LOGDIR" -name 'brief-*.log' -mtime +30 -delete 2>/dev/null || true

# Per-vault record of the START time of the last successful scheduled run.
# `brain alerts` and scripts/register_tasks.py read it; install-brief-windows.ps1
# writes the same file on Windows.
RECORD=""
BUSY=""
if [ -n "${BRAIN_VAULT:-}" ]; then
  RECORD="$BRAIN_VAULT/.brain/scheduled-last-success.json"
  BUSY="$BRAIN_VAULT/.brain/scheduled-last-busy.json"
fi
START_EPOCH="$(date +%s)"
START_ISO="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

# RunAtLoad fires on every login and reload, so a catch-up after a restart or
# a missed fire happens at once. Return early only when the last successful run
# STARTED under 50 minutes ago: a 60-minute limit, or one counted from the end
# of a run, would skip every second hourly fire.
# A success counts only when it started at or after the current registration
# (src/brain/alerts/scheduled.py counted_success): an earlier install's success
# must not skip this job's first run.
if [ -n "$RECORD" ] && [ -f "$RECORD" ]; then
  LAST="$(sed -n 's/.*"started_epoch": *\([0-9][0-9]*\).*/\1/p' "$RECORD" | head -n 1)"
  REG="$(sed -n 's/.*"registered_epoch": *\([0-9][0-9]*\).*/\1/p' "$BRAIN_VAULT/.brain/scheduled-registration.json" 2>/dev/null | head -n 1 || true)"
  if [ -n "$LAST" ] && [ "$LAST" -ge "${REG:-0}" ] && [ $((START_EPOCH - LAST)) -ge 0 ] && [ $((START_EPOCH - LAST)) -lt 3000 ]; then
    echo "=== brain-nightly $START_ISO: last success started $((START_EPOCH - LAST))s ago, nothing to do ===" >> "$LOG"
    exit 75  # skipped, not a success (same code as busy/skipped below)
  fi
fi

OUT="$(mktemp "${TMPDIR:-/tmp}/brain-maintain.XXXXXX")"
trap 'rm -f "$OUT"' EXIT

# completed | busy | skipped | failed, read from the engine's JSON result. The
# engine exits 0 for a skipped run and for a run whose indexing raised
# (src/brain/folds/daily.py), so the exit code alone says nothing. Success is
# the engine's own `results.indexing` verdict (src/brain/folds/publish.py): it is
# set only when the daily block finished and the drop-zone import did not fail.
run_result() {
  if command -v plutil >/dev/null 2>&1; then
    if plutil -extract skipped raw -o /dev/null "$OUT" >/dev/null 2>&1; then echo skipped; return; fi
    case "$(plutil -extract status raw -o - "$OUT" 2>/dev/null || true)" in
      skipped-writer-busy) echo busy; return ;;
      skipped*) echo skipped; return ;;
    esac
    if [ "$(plutil -extract results.indexing raw -o - "$OUT" 2>/dev/null || true)" = completed ]; then
      echo completed
    else
      echo failed
    fi
  else
    # shortcut: non-macOS hosts parse with python3; no python3 reads as failed.
    python3 - "$OUT" <<'PY' 2>/dev/null || echo failed
import json, sys
r = json.load(open(sys.argv[1], encoding="utf-8"))
status = str(r.get("status", ""))
if status == "skipped-writer-busy":
    print("busy")
elif "skipped" in r or status.startswith("skipped"):
    print("skipped")
elif r.get("results", {}).get("indexing") == "completed":
    print("completed")
else:
    print("failed")
PY
  fi
}

# One JSON object or number from the result, or null.
json_value() {
  if command -v plutil >/dev/null 2>&1; then
    # plutil prints objects as JSON, numbers only as raw text.
    plutil -extract "$1" json -o - "$OUT" 2>/dev/null && return
    local v
    v="$(plutil -extract "$1" raw -o - "$OUT" 2>/dev/null || true)"
    case "$v" in ''|*[!0-9.]*) echo null ;; *) echo "$v" ;; esac
  else
    python3 - "$OUT" "$1" <<'PY' 2>/dev/null || echo null
import json, sys
v = json.load(open(sys.argv[1], encoding="utf-8"))
for k in sys.argv[2].split("."):
    v = v.get(k) if isinstance(v, dict) else None
print(json.dumps(v))
PY
  fi
}

# Write a record atomically; a failed write fails the task (74), so no reader
# ever sees a success the runner could not record.
write_record() {
  if ! { mkdir -p "$(dirname "$1")" && [ ! -d "$1" ] && TMP="$(mktemp "$1.XXXXXX")" && printf '%s\n' "$2" > "$TMP" && chmod 644 "$TMP" && { [ ! -L "$1" ] || rm -f "$1"; } && mv -f "$TMP" "$1"; }; then
    echo "=== brain-nightly: could not write $1 ===" >> "$LOG"
    exit 74
  fi
}

{
  echo "=== brain-daily-brief / brain-nightly $START_ISO ==="
  # maintain: sync --publish (drain pending captures + reconcile index +
  # republish snapshot) + brief, THEN whichever of health/integrity/digest is
  # due today (date-gated). graphify is documented-only (no build invoked --
  # the discovery graph stays separate tooling per task-disposition.md row 7).
  # BRAIN_AUTO_UPDATE=1 (ADR-0005 v2 amendment): opt IN to the unattended
  # engine auto-apply here in the SCHEDULED runner ONLY — a manual `brain
  # maintain` or a test never pip-upgrades the machine (the gate defaults off).
  # BRAIN_PROGRESS=1 (2026-08-27): stderr under launchd is a log file, never a
  # TTY, so `progress_enabled()` was False and a 9h45m rebuild on 2026-08-26
  # emitted NOTHING for its whole run. Three sessions read the silent,
  # CPU-burning process as a hang. Scoped to THIS command rather than set in
  # the plist: a plist-wide value is inherited by every subprocess maintain
  # spawns, and src/brain/runtime/progress.py warns that consumers parsing a captured
  # stderr would then see progress lines.
  set +e
  BRAIN_AUTO_UPDATE=1 BRAIN_PROGRESS=1 "$BRAIN_BIN" maintain --json > "$OUT"
  CODE=$?
  set -e
  cat "$OUT"
} >> "$LOG" 2>&1

# A nonzero engine exit is kept. A skipped run (75) or a run whose indexing did
# not complete (70) also fails the task, and neither records a success.
if [ "$CODE" -ne 0 ]; then
  echo "=== brain-nightly: engine exit $CODE, no success recorded ===" >> "$LOG"
  exit "$CODE"
fi
RESULT="$(run_result)"
if [ "$RESULT" != completed ]; then
  echo "=== brain-nightly: run $RESULT, no success recorded ===" >> "$LOG"
  # A writer-busy skip proves the job is alive; `brain alerts` waits for the
  # writer-busy alert (6 skips) instead of raising its own overdue alert.
  [ "$RESULT" = busy ] && [ -n "$RECORD" ] && write_record "$BUSY" \
    "{\"epoch\": $(date +%s), \"consecutive_skips\": $(json_value consecutive_skips)}"
  case "$RESULT" in busy|skipped) exit 75 ;; esac
  exit 70
fi
if [ -n "$RECORD" ]; then
  write_record "$RECORD" "{\"started_at\": \"$START_ISO\", \"started_epoch\": $START_EPOCH, \"finished_at\": \"$(date -u +%Y-%m-%dT%H:%M:%SZ)\", \"awake_clock\": $(json_value results.awake_clock | tr -d '\n')}"
fi
