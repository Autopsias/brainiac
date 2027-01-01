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

# Per-vault record paths. Mounted vault files are informational only;
# maintenance-skip and throttle checks MUST read ONLY host-owned completion
# evidence under <app_data_base>/autonomous-care/ (never mounted timestamps
# that a writable workspace could forge to force exit 75).
RECORD=""
BUSY=""
if [ -n "${BRAIN_VAULT:-}" ]; then
  RECORD="$BRAIN_VAULT/.brain/scheduled-last-success.json"
  BUSY="$BRAIN_VAULT/.brain/scheduled-last-busy.json"
fi
START_EPOCH="$(date +%s)"
START_ISO="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

# Single shared strict host-care Python helper (stdlib-only, isolated `-I`).
# Both throttle checks and record writes go through the exact same parser and
# multi-root mount containment rules (no duplicate JSON keys, no NaN/Infinity,
# no symlinks/FIFOs, bounded reads, NFC realpath + samestat overlap).
run_host_care_helper() {
  local mode="$1"
  shift
  command -v python3 >/dev/null 2>&1 || return 1
  python3 -I - "$mode" "$BRAIN_VAULT" "$@" <<'PY'
import contextlib, hashlib, json, math, os, stat, sys, tempfile, time, unicodedata
from pathlib import Path

MAX_BYTES = 65536
FUTURE_SLACK = 300
mode = sys.argv[1]
vault_raw = sys.argv[2]
if not vault_raw or "\x00" in vault_raw:
    sys.exit(2)
vault = Path(vault_raw).expanduser().resolve()
slug = hashlib.sha256(str(vault).encode("utf-8")).hexdigest()[:8]

def no_dup_pairs(pairs):
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("duplicate key in JSON object")
    return out

def reject_const(tok):
    raise ValueError(f"non-finite JSON constant: {tok}")

def finite_num(val):
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    try:
        n = float(val)
    except OverflowError:
        return None
    return n if math.isfinite(n) else None

def real_key(p: Path) -> Path:
    return Path(unicodedata.normalize("NFC", os.path.realpath(os.path.expanduser(str(p)))))

def same_tree(a: Path, b: Path) -> bool:
    try:
        bs = b.stat()
    except OSError:
        return False
    for part in (a, *a.parents):
        with contextlib.suppress(OSError):
            if os.path.samestat(part.stat(), bs):
                return True
    return False

def overlaps(a: Path, b: Path) -> bool:
    x, y = real_key(a), real_key(b)
    return x == y or x in y.parents or y in x.parents or same_tree(x, y) or same_tree(y, x)

def overlaps_any(a: Path, roots) -> bool:
    return any(overlaps(a, r) for r in roots)

def read_strict_json(path: Path):
    if not str(path) or "\x00" in str(path) or path.is_symlink():
        return None, "unsafe"
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "unreadable"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_BYTES:
            return None, "unsafe"
        with os.fdopen(fd, "rb", closefd=False) as fh:
            buf = fh.read(MAX_BYTES + 1)
        if len(buf) > MAX_BYTES:
            return None, "unsafe"
        data = json.loads(buf.decode("utf-8"), object_pairs_hook=no_dup_pairs, parse_constant=reject_const)
        return (data, None) if isinstance(data, dict) else (None, "malformed")
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None, "malformed"
    finally:
        os.close(fd)

def valid_abs(raw):
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        return None
    p = Path(raw.strip()).expanduser()
    return p if p.is_absolute() else None

def load_host_context():
    roots = [vault]
    for env_root in os.environ.get("BRAIN_WORKSPACE_ROOT", "").split(os.pathsep):
        if env_root.strip():
            rp = valid_abs(env_root)
            if rp is None:
                return None
            roots.append(rp)
    raw_rt = os.environ.get("BRAIN_RUNTIME_DIR", "").strip()
    if raw_rt:
        rtp = valid_abs(raw_rt)
        if rtp is None:
            return None
        roots.append(rtp)
    bhome_raw = os.environ.get("BRAINIAC_HOME", "").strip()
    bhome = valid_abs(bhome_raw) if bhome_raw else (Path.home() / ".brainiac")
    if bhome is None or not bhome.is_absolute() or bhome.is_symlink() or overlaps_any(bhome, roots):
        return None
    reg_doc, reg_err = read_strict_json(bhome / "workspaces.json")
    if reg_err not in (None, "missing"):
        return None
    if reg_doc is not None:
        entries = reg_doc.get("entries")
        if not isinstance(entries, list):
            return None
        for ent in entries:
            if not isinstance(ent, dict):
                return None
            found_path = False
            for key in ("vault_path", "workspace_path"):
                if key in ent:
                    ep = valid_abs(ent[key])
                    if ep is None:
                        return None
                    roots.append(ep)
                    found_path = True
            if not found_path:
                return None
    if overlaps_any(bhome, roots):
        return None
    ov = os.environ.get("BRAIN_APP_DATA_DIR", "").strip()
    if ov:
        base = valid_abs(ov)
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / "profile-a-brain"
    else:
        xdg = os.environ.get("XDG_DATA_HOME", "").strip()
        base = (valid_abs(xdg) if xdg else (Path.home() / ".local" / "share"))
        base = (base / "profile-a-brain") if base is not None else None
    if base is None or not base.is_absolute() or base.is_symlink() or overlaps_any(base, roots):
        return None
    care = base / "autonomous-care"
    if care.is_symlink() or overlaps_any(care, roots):
        return None
    return bhome, care, roots

def read_off_mount(path: Path, roots):
    if overlaps_any(path, roots):
        return None, "unsafe"
    return read_strict_json(path)

ctx = load_host_context()
if ctx is None:
    sys.exit(1 if mode == "throttle" else 2)
bhome, care, roots = ctx

if mode == "throttle":
    start_epoch = int(sys.argv[3])
    comp, cerr = read_off_mount(care / f"completion-{slug}.json", roots)
    if cerr is not None or comp is None:
        sys.exit(1)
    rc = comp.get("exit_code")
    if comp.get("status") != "completed" or isinstance(rc, bool) or not isinstance(rc, int) or rc != 0:
        sys.exit(1)
    last = finite_num(comp.get("started_epoch"))
    if last is None or last < 0 or last > start_epoch + FUTURE_SLACK:
        sys.exit(1)
    fin_raw = comp.get("finished_epoch", last)
    fin = finite_num(fin_raw)
    if fin is None or fin < last or fin > start_epoch + FUTURE_SLACK:
        sys.exit(1)
    last_int = int(last)
    floor = 0
    reg, rerr = read_off_mount(care / f"enrollment-{slug}.json", roots)
    if rerr not in (None, "missing"):
        sys.exit(1)
    if reg is not None and "registered_epoch" in reg:
        re_ep = finite_num(reg.get("registered_epoch"))
        if re_ep is None or re_ep < 0:
            sys.exit(1)
        floor = max(floor, int(re_ep))
    hoff, herr = read_off_mount(bhome / "repair-handoff.json", roots)
    if herr not in (None, "missing"):
        sys.exit(1)
    if hoff is not None:
        hst = hoff.get("state")
        if hst == "claimed":
            sys.exit(1)
        if hst == "applied":
            # STARTED, not finished: an old run still going when the repair is
            # applied ends after it, and must not stand in for the new job's
            # first run. Starts are whole seconds, so a run from the same second
            # reads as older and costs one extra run.
            ap = finite_num(hoff.get("applied_epoch"))
            if ap is None or last < ap:
                sys.exit(1)
    age = start_epoch - last_int
    if last_int >= floor and 0 <= age < 3000:
        print(age)
        sys.exit(0)
    sys.exit(1)

if mode == "write":
    kind, start_ep, start_iso = sys.argv[3], int(sys.argv[4]), sys.argv[5]
    fin_ep_arg, fin_iso, exit_code = int(sys.argv[6]), sys.argv[7], int(sys.argv[8])
    extra, out_path = sys.argv[9], sys.argv[10]
    real_now = time.time()
    fin_ep = round(real_now, 3) if abs(real_now - fin_ep_arg) < 5 else fin_ep_arg
    care.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(care, 0o700)
    if care.is_symlink() or overlaps_any(care, roots):
        sys.exit(2)

    def atomic_write(path: Path, payload: dict) -> None:
        if path.is_symlink() or path.is_dir() or overlaps_any(path, roots):
            sys.exit(2)
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(care))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, sort_keys=True) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except Exception:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    if kind == "busy":
        try:
            skips = json.loads(extra, parse_constant=reject_const) if extra else None
        except ValueError:
            skips = None
        atomic_write(care / f"busy-{slug}.json", {"epoch": fin_ep, "consecutive_skips": skips})
        sys.exit(0)

    out_doc, _ = read_strict_json(Path(out_path))
    out_doc = out_doc or {}
    results = out_doc.get("results") if isinstance(out_doc.get("results"), dict) else {}
    awake = results.get("awake_clock")
    comp_path = care / f"completion-{slug}.json"
    prev, _ = read_off_mount(comp_path, roots)
    prev = prev or {}

    if kind == "completed":
        payload = {
            "started_at": start_iso, "started_epoch": start_ep,
            "finished_at": fin_iso, "finished_epoch": fin_ep,
            "status": "completed", "exit_code": 0, "trigger": "scheduled",
            "awake_clock": awake, "last_completed_epoch": fin_ep,
            "last_completed_awake_clock": awake,
        }
        ver = results.get("engine_version") or out_doc.get("engine_version")
        if isinstance(ver, str) and ver.strip():
            payload["engine_version"] = ver.strip()
        atomic_write(comp_path, payload)
        sys.exit(0)

    if kind == "failed":
        prev_ok_ep, prev_ok_awake = None, None
        if prev:
            prc = prev.get("exit_code")
            if prev.get("status") == "completed" and not isinstance(prc, bool) and prc == 0:
                prev_ok_ep = prev.get("finished_epoch", prev.get("started_epoch"))
                prev_ok_awake = prev.get("awake_clock")
            elif "last_completed_epoch" in prev:
                prev_ok_ep = prev.get("last_completed_epoch")
                prev_ok_awake = prev.get("last_completed_awake_clock")
        payload = {
            "started_at": start_iso, "started_epoch": start_ep,
            "finished_at": fin_iso, "finished_epoch": fin_ep,
            "status": "failed", "exit_code": exit_code, "trigger": "scheduled",
            "detail": extra or "scheduled run failed",
        }
        if prev_ok_ep is not None:
            payload["last_completed_epoch"] = prev_ok_ep
            if prev_ok_awake is not None:
                payload["last_completed_awake_clock"] = prev_ok_awake
        atomic_write(comp_path, payload)
        sys.exit(0)
sys.exit(2)
PY
}

# Fails closed (does not skip) if python3 is absent, host paths overlap any
# registered workspace, workspaces.json is malformed/has duplicate keys, or host
# completion evidence is absent/failed/older than registration or an applied handoff.
host_should_throttle() {
  [ -n "${BRAIN_VAULT:-}" ] || return 1
  run_host_care_helper throttle "$START_EPOCH" 2>/dev/null
}

# RunAtLoad fires on every login and reload, so a catch-up after a restart or
# a missed fire happens at once. Return early only when the last host-recorded
# successful run STARTED under 50 minutes ago and at or after the current host
# registration and any applied repair handoff.
if THROTTLE_AGE="$(host_should_throttle)"; then
  echo "=== brain-nightly $START_ISO: last host-verified success started ${THROTTLE_AGE}s ago, nothing to do ===" >> "$LOG"
  exit 75  # skipped, not a success (same code as busy/skipped below)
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
    python3 -I - "$OUT" <<'PY' 2>/dev/null || echo failed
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
    python3 -I - "$OUT" "$1" <<'PY' 2>/dev/null || echo null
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
# The Cowork sandbox can write <vault>/.brain/, so no step goes by that path:
# .brain is opened without following a link, and the temp file is created and
# written through one handle that a swapped name cannot redirect.
write_record() {
  if ! python3 -I - "$BRAIN_VAULT" "${1##*/}" "$2" 2>> "$LOG" <<'PY'
import os, secrets, sys
vault, name, text = sys.argv[1:4]
folder = os.O_RDONLY | os.O_DIRECTORY
os.makedirs(vault, exist_ok=True)
root = os.open(vault, folder)
try:
    os.mkdir(".brain", 0o755, dir_fd=root)
except FileExistsError:
    pass
brain = os.open(".brain", folder | os.O_NOFOLLOW, dir_fd=root)
tmp = f"{name}.{secrets.token_hex(8)}"
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=brain)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        os.fchmod(out.fileno(), 0o644)
        out.write(text + "\n")
    os.replace(tmp, name, src_dir_fd=brain, dst_dir_fd=brain)  # replaces a link, never follows it
except BaseException:
    os.unlink(tmp, dir_fd=brain)
    raise
PY
  then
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

# Write host-owned care receipt atomically under <app_data_base>/autonomous-care/.
# Reuses run_host_care_helper so containment and strict JSON rules stay identical.
write_host_care_record() {
  [ -n "${BRAIN_VAULT:-}" ] || return 0
  local kind="$1" exit_code="$2" extra="${3:-}"
  local finish_epoch finish_iso
  finish_epoch="$(date +%s)"
  finish_iso="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  run_host_care_helper write "$kind" "$START_EPOCH" "$START_ISO" "$finish_epoch" "$finish_iso" "$exit_code" "$extra" "$OUT"
}

# A nonzero engine exit is kept. A skipped run (75) or a run whose indexing did
# not complete (70) also fails the task, and neither records a success.
if [ "$CODE" -ne 0 ]; then
  echo "=== brain-nightly: engine exit $CODE, no success recorded ===" >> "$LOG"
  write_host_care_record failed "$CODE" "engine exit $CODE" || true
  exit "$CODE"
fi
RESULT="$(run_result)"
if [ "$RESULT" != completed ]; then
  echo "=== brain-nightly: run $RESULT, no success recorded ===" >> "$LOG"
  # A writer-busy skip proves the job is alive; `brain alerts` waits for the
  # writer-busy alert (6 skips) instead of raising its own overdue alert.
  if [ "$RESULT" = busy ] && [ -n "$RECORD" ]; then
    SKIPS="$(json_value consecutive_skips)"
    write_record "$BUSY" "{\"epoch\": $(date +%s), \"consecutive_skips\": $SKIPS}"
    write_host_care_record busy 75 "$SKIPS" || true
  elif [ "$RESULT" = failed ]; then
    write_host_care_record failed 70 "indexing did not complete" || true
  fi
  case "$RESULT" in busy|skipped) exit 75 ;; esac
  exit 70
fi
if [ -n "$RECORD" ]; then
  write_record "$RECORD" "{\"started_at\": \"$START_ISO\", \"started_epoch\": $START_EPOCH, \"finished_at\": \"$(date -u +%Y-%m-%dT%H:%M:%SZ)\", \"awake_clock\": $(json_value results.awake_clock | tr -d '\n')}"
  if ! write_host_care_record completed 0 ""; then
    echo "=== brain-nightly: could not write host care completion record ===" >> "$LOG"
    exit 74
  fi
fi
