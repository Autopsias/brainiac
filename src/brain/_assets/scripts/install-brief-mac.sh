#!/usr/bin/env bash
# install-brief-mac.sh — install brain-daily-brief as a macOS launchd LaunchAgent (UX-02)
#
# Usage:
#   BRAIN_VAULT=/path/to/vault bash scripts/install-brief-mac.sh
#
# Prerequisites:
#   - brain binary must be on PATH, or named by $BRAIN_BIN (test: brain --version)
#   - the audit key file must exist: run `brain audit-key` (new host) or
#     `brain keystore migrate` (a host with a key in an older place), ADR-0017
#
# Uninstall (per-vault label — the script prints the exact paths on install):
#   launchctl unload ~/Library/LaunchAgents/com.brainiac.nightly.<id>.plist
#   rm ~/Library/LaunchAgents/com.brainiac.nightly.<id>.plist
set -euo pipefail

VAULT="${BRAIN_VAULT:?BRAIN_VAULT must be set (path to your brain vault)}"
SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLIST_SRC="$SCRIPTS/brain-brief-mac.plist"

# Per-vault launchd label (SINGLE SOURCE OF TRUTH: brain.config.nightly_label),
# so two registered vaults never install to one shared label and clobber each
# other's nightly job. Prefer the installed package; fall back to a shell
# reimplementation of vault_slug8 (sha256 of the resolved vault path, first 8).
LABEL=""
EXPLICIT_BRAIN_BIN="${BRAIN_BIN:-}"
BRAIN_BIN="${BRAIN_BIN:-$(command -v brain || true)}"
if [ -n "$BRAIN_BIN" ]; then
    VENV_PY="$(dirname "$BRAIN_BIN")/python3"
    [ -x "$VENV_PY" ] || VENV_PY="python3"
    LABEL="$(BRAIN_VAULT="$VAULT" "$VENV_PY" - <<'PY' 2>/dev/null || true
import os
from brain.config import nightly_label
print(nightly_label(os.environ["BRAIN_VAULT"]))
PY
)"
fi
if [ -z "$LABEL" ]; then
    _vr="$(python3 -c 'import os,sys; print(os.path.realpath(os.path.expanduser(sys.argv[1])))' "$VAULT" 2>/dev/null || echo "$VAULT")"
    _h="$(printf '%s' "$_vr" | shasum -a 256 | cut -c1-8)"
    LABEL="com.brainiac.nightly.$_h"
fi

# THE SAME override brain.config.nightly_plist_path reads. A test (or a
# sandboxed install) that redirects one must redirect both, or a test that
# merges a sweep dir reads, backs up and rewrites the developer's REAL plist --
# $HOME is not enough, because launchctl talks to the login domain by uid.
LAUNCH_AGENTS_DIR="${BRAIN_LAUNCH_AGENTS_DIR:-$HOME/Library/LaunchAgents}"
LEGACY_LABEL="com.profile-a-brain.daily-brief"
LEGACY_PLIST="$LAUNCH_AGENTS_DIR/$LEGACY_LABEL.plist"
PLIST_DST="$LAUNCH_AGENTS_DIR/$LABEL.plist"
LOGDIR="${BRAIN_LOG_DIR:-$HOME/.brain/logs}"

# The job sees none of this shell's environment. $BRAIN_APP_DATA_DIR moves the key
# folder, so the job must carry it; unset keeps what is installed.
if [ -z "${BRAIN_APP_DATA_DIR+set}" ] && [ -f "$PLIST_DST" ]; then
    if _installed="$(/usr/libexec/PlistBuddy -c \
            "Print :EnvironmentVariables:BRAIN_APP_DATA_DIR" "$PLIST_DST" 2>/dev/null)"; then
        BRAIN_APP_DATA_DIR="$_installed"
    fi
fi
if [ -z "${BRAINIAC_HOME+set}" ] && [ -f "$PLIST_DST" ] && [ ! -L "$PLIST_DST" ]; then
    if _inst_bh="$(/usr/libexec/PlistBuddy -c \
            "Print :EnvironmentVariables:BRAINIAC_HOME" "$PLIST_DST" 2>/dev/null)"; then
        case "$_inst_bh" in /*) export BRAINIAC_HOME="$_inst_bh" ;; esac
    fi
fi
APP_DATA="${BRAIN_APP_DATA_DIR:-}"
case "$APP_DATA" in
    "") ;;
    /*) export BRAIN_APP_DATA_DIR="$APP_DATA" ;;
    *) echo "error: BRAIN_APP_DATA_DIR must be an absolute path — no job was installed or changed." >&2
       exit 3 ;;
esac
KEY_FILE="${APP_DATA:-$HOME/Library/Application Support/profile-a-brain}/keys/audit-signing-key.pem"
if [ ! -f "$KEY_FILE" ]; then
    echo "error: no audit key file at $KEY_FILE — no job was installed or changed." >&2
    echo "  New host: run 'brain audit-key'. Existing key elsewhere: run 'brain keystore migrate'." >&2
    exit 3
fi

# A file that merely exists may be unreadable, over-permissive or another key.
# The check runs the engine the JOB runs (brain-brief.sh: the install venv first),
# BEFORE any LaunchAgent changes. Exit 3 = key refused, nothing changed.
ENGINE="$HOME/.brainiac/venv/bin/brain"
[ -x "$ENGINE" ] || ENGINE="${BRAIN_BIN:-}"
if [ -z "$ENGINE" ] || ! "$ENGINE" --vault "$VAULT" audit-key >&2; then
    echo "error: the engine did not accept the audit key file — no job was installed or changed." >&2
    echo "  Run 'brain keystore status' to see why." >&2
    exit 3
fi
if ! "$ENGINE" --vault "$VAULT" keystore status --json >/dev/null; then
    echo "error: the job's engine $ENGINE does not know the key file (ADR-0017) — no job was installed or changed." >&2
    echo "  Update that engine, then run this again." >&2
    exit 3
fi

# The signing key is NOT written here: every job reads the key file at runtime
# (ADR-0017), so the plist carries no key material.
# `set -u` + an unset $USER is a hard abort, not a fallback: launchd, cron and
# any `env -i` caller hand this script an environment without USER, and both
# uses below took the script down at line 75 with "USER: unbound variable"
# BEFORE it could write a plist. Measured 2026-08-30 running
# `brain provision-local` end to end: wire 1 reported `init: exit 1`.
KEY_ACCOUNT="${USER:-$(id -un)}"

mkdir -p "$LOGDIR" "$LAUNCH_AGENTS_DIR"

# THE PLIST IS THE DURABLE HOME OF THE SWEEP LIST, for every caller.
# This script re-renders the whole body on every run and reinstalls when it
# differs, so an UNSET $BRAIN_WORKSPACE_SWEEP_DIRS used to bake an empty string
# -- and any `brain init --full --apply` from a bare shell (a reinstall, a
# second vault, an old doc, `brain update`) silently wiped a list somebody had
# configured. Unset now means "keep what is installed"; an explicitly SET value
# still wins, including an explicit empty one (the operator's intent).
if [ -n "${BRAIN_WORKSPACE_SWEEP_DIRS+set}" ]; then
    SWEEP_DIRS="$BRAIN_WORKSPACE_SWEEP_DIRS"
elif [ -f "$PLIST_DST" ]; then
    SWEEP_DIRS="$(/usr/libexec/PlistBuddy -c \
        "Print :EnvironmentVariables:BRAIN_WORKSPACE_SWEEP_DIRS" \
        "$PLIST_DST" 2>/dev/null || true)"
else
    SWEEP_DIRS=""
fi
# EVERY value substituted into the plist below goes through this, because each
# one is escaped TWICE over and both stages are load-bearing.
#
# 1. The value lands inside an XML <string>, so `&` and `<` in a folder name
#    would render a plist nothing can parse -- and the PlistBuddy round-trip
#    above reads the value back out unescaped, so it would corrupt a little
#    more on every run.
# 2. ...and THEN it becomes a sed REPLACEMENT, where `\`, `&` and the `|`
#    delimiter are metacharacters of their own. A bare `&` in a replacement
#    means "the whole match", so the `&` stage 1 just wrote as `&amp;`
#    re-inserts the literal placeholder text: probed 2026-08-30,
#    BRAIN_WORKSPACE_SWEEP_DIRS=/tmp/A&B<C rendered as
#    `/tmp/ASWEEP_DIRS_PLACEHOLDERamp;BSWEEP_DIRS_PLACEHOLDERlt;C`, and
#    VAULT=/tmp/A&B<C rendered `<string>/tmp/AVAULT_PATHB<C</string>` --- an
#    unparseable plist from an ORDINARY path (`R&D`, `Smith & Co`).
#
# It is a function because doing it for the sweep list alone left the two
# substitutions directly below it raw (probed 2026-08-30). $LABEL is
# `com.brainiac.nightly.<hex8>` by construction.
xml_sed_escape() {
    printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' \
                     | sed -e 's/[\\&|]/\\&/g'
}

SWEEP_DIRS_SED="$(xml_sed_escape "$SWEEP_DIRS")"
VAULT_SED="$(xml_sed_escape "$VAULT")"
HOME_SED="$(xml_sed_escape "$HOME")"
SCRIPTS_SED="$(xml_sed_escape "$SCRIPTS")"
APP_DATA_ENTRY=""
if [ -n "$APP_DATA" ]; then
    APP_DATA_SED="$(xml_sed_escape "$APP_DATA")"
    APP_DATA_ENTRY="<key>BRAIN_APP_DATA_DIR</key><string>${APP_DATA_SED}</string>"
fi
# Preserve opt-out, custom engine/home, and legacy key-store NAMES from the
# installed plist when unset in the caller's environment (never a key).
for _name in BRAIN_NO_AUTO_UPDATE BRAIN_AUDIT_KEYCHAIN_SERVICE BRAIN_AUDIT_KEYCHAIN_ACCOUNT \
             BRAIN_ENCRYPTION_KEYCHAIN_SERVICE BRAIN_ENCRYPTION_KEYCHAIN_ACCOUNT BRAINIAC_HOME; do
    _val=""
    if [ -n "${!_name+set}" ]; then
        _val="${!_name}"
    elif [ -f "$PLIST_DST" ]; then
        _val="$(/usr/libexec/PlistBuddy -c "Print :EnvironmentVariables:$_name" "$PLIST_DST" 2>/dev/null || true)"
    fi
    if [ -n "$_val" ]; then
        case "$_name" in
            BRAINIAC_HOME)
                case "$_val" in /*) ;; *) continue ;; esac ;;
        esac
        APP_DATA_ENTRY="$APP_DATA_ENTRY<key>$_name</key><string>$(xml_sed_escape "$_val")</string>"
    fi
done
# Carry explicit BRAIN_BIN (or keep an installed one) so launchd finds non-default
# install channels (uv tool, pipx, disposable test venvs) under its minimal PATH.
_BIN_CARRY=""
if [ -n "$EXPLICIT_BRAIN_BIN" ]; then
    _BIN_CARRY="$EXPLICIT_BRAIN_BIN"
elif [ -f "$PLIST_DST" ]; then
    _BIN_CARRY="$(/usr/libexec/PlistBuddy -c "Print :EnvironmentVariables:BRAIN_BIN" "$PLIST_DST" 2>/dev/null || true)"
fi
case "$_BIN_CARRY" in
    /*) APP_DATA_ENTRY="$APP_DATA_ENTRY<key>BRAIN_BIN</key><string>$(xml_sed_escape "$_BIN_CARRY")</string>" ;;
esac

# Render the plist to a scratch file first so we can diff against whatever is
# already installed — the nightly-diff contract (docs/install/plugin-distribution.md
# §3): reinstall/reload iff the rendered body actually changed, otherwise report
# unchanged and touch nothing (idempotent re-runs, no needless launchctl churn).
PLIST_NEW="$(mktemp "${TMPDIR:-/tmp}/brain-brief-mac.plist.XXXXXX")"
PLIST_BACKUP=""
_PLIST_STAGE=""
_RB_STAGE=""
SYNTH_NEW=""
CARE_NEW=""
CARE_BACKUP=""
_CARE_STAGE=""
MAC_TX_PENDING=0
MAC_TX_HAD_PLIST=0
MAC_TX_RELOAD=0
CARE_TX_PENDING=0
CARE_TX_HAD_PLIST=0
CARE_DST="$LAUNCH_AGENTS_DIR/com.brainiac.care.plist"

# `bootout` returns before launchd has stopped the job, and a load in that window
# fails with "5: Input/output error". Retry for up to 5 s, then show the error.
bootstrap_job() {
    local _try _err="" _rc=0
    for _try in 1 2 3 4 5 6 7 8 9 10; do
        _err="$(launchctl bootstrap "gui/$(id -u)" "$1" 2>&1)" && return 0 || _rc=$?
        [ "$_rc" = 5 ] || break
        sleep 0.5
    done
    echo "$_err" >&2
    return 1
}

restore_mac_plist() {
    local _dst="$1" _bak="$2" _had="$3" _lbl="$4" _reload="$5" _tmp
    if [ -L "$LAUNCH_AGENTS_DIR" ] || [ -L "$_dst" ]; then
        return 0
    fi
    if [ "$_had" = "1" ] && [ -n "$_bak" ] && [ -f "$_bak" ]; then
        _tmp="$(mktemp "$LAUNCH_AGENTS_DIR/.$_lbl.restore.XXXXXX" 2>/dev/null || true)"
        if [ -n "$_tmp" ] && cp "$_bak" "$_tmp" && chmod 600 "$_tmp" && mv -f "$_tmp" "$_dst"; then
            if [ "$_reload" = "1" ] && [ "${BRAIN_LAUNCHD_DRY_RUN:-0}" != "1" ]; then
                launchctl bootout "gui/$(id -u)/$_lbl" 2>/dev/null || true
                bootstrap_job "$_dst" 2>/dev/null || true
            fi
        else
            rm -f "${_tmp:-}" 2>/dev/null || true
        fi
    elif [ "$_had" = "0" ]; then
        if [ "$_reload" = "1" ] && [ "${BRAIN_LAUNCHD_DRY_RUN:-0}" != "1" ]; then
            launchctl bootout "gui/$(id -u)/$_lbl" 2>/dev/null || true
        fi
        rm -f "$_dst" 2>/dev/null || true
    fi
}

cleanup_mac_tx() {
    local _rc=$?
    trap - EXIT
    if [ "${MAC_TX_PENDING:-0}" = "1" ]; then
        restore_mac_plist "$PLIST_DST" "$PLIST_BACKUP" "$MAC_TX_HAD_PLIST" "$LABEL" "$MAC_TX_RELOAD" || true
    fi
    if [ "${CARE_TX_PENDING:-0}" = "1" ]; then
        restore_mac_plist "$CARE_DST" "$CARE_BACKUP" "$CARE_TX_HAD_PLIST" "com.brainiac.care" 1 || true
    fi
    rm -f "${PLIST_NEW:-}" "${PLIST_BACKUP:-}" "${_PLIST_STAGE:-}" "${_RB_STAGE:-}" \
          "${SYNTH_NEW:-}" "${CARE_NEW:-}" "${CARE_BACKUP:-}" "${_CARE_STAGE:-}" 2>/dev/null || true
    exit "$_rc"
}
trap cleanup_mac_tx EXIT

sed -e "s|LABEL_PLACEHOLDER|$LABEL|g" \
    -e "s|SCRIPTS_DIR|$SCRIPTS_SED|g" \
    -e "s|VAULT_PATH|$VAULT_SED|g" \
    -e "s|HOME_DIR|$HOME_SED|g" \
    -e "s|SWEEP_DIRS_PLACEHOLDER|$SWEEP_DIRS_SED|g" \
    -e "s|<!-- APP_DATA_ENTRY -->|$APP_DATA_ENTRY|g" \
    "$PLIST_SRC" > "$PLIST_NEW"

# ponytail: real launchctl talks to the login launchd domain by uid, not by
# $HOME — a sandboxed HOME does NOT sandbox launchctl. BRAIN_LAUNCHD_DRY_RUN=1
# (or a non-default HOME, detected below) skips the real bootstrap/load calls
# so test/sandbox runs never touch the real user's launchd domain.
if [ -z "${BRAIN_LAUNCHD_DRY_RUN:-}" ] && [ "$HOME" != "$(eval echo ~"$KEY_ACCOUNT")" ]; then
    BRAIN_LAUNCHD_DRY_RUN=1
fi

# One-time migration off the legacy SHARED label: if the old single-label plist
# exists (and isn't this vault's per-vault plist), unload + remove it so the two
# host vaults stop competing for one launchd job. Idempotent — absent after the
# first migrated install.
if [ "${BRAIN_CARE_REPAIR:-0}" != "1" ] && [ "$LEGACY_PLIST" != "$PLIST_DST" ] && [ -f "$LEGACY_PLIST" ]; then
    if [ "${BRAIN_LAUNCHD_DRY_RUN:-0}" = "1" ]; then
        echo "migration DRY-RUN: would retire legacy shared label $LEGACY_LABEL"
    else
        launchctl unload "$LEGACY_PLIST" 2>/dev/null || true
        rm -f "$LEGACY_PLIST"
        echo "migrated: retired legacy shared nightly label $LEGACY_LABEL (now per-vault)"
    fi
fi

# Recorded before the early exit below, or an opt-out/opt-in on an unchanged nightly is lost.
SYNTH_NO="${BRAINIAC_HOME:-$HOME/.brainiac}/synthesis-declined"
case "${BRAIN_SYNTHESIS:-}" in
    off) mkdir -p "$(dirname "$SYNTH_NO")" && : > "$SYNTH_NO" ;;
    on)  rm -f "$SYNTH_NO" ;;
esac
# Opt-in consent marker for the independent care monitor (brain-care / com.brainiac.care).
# Requires explicit BRAIN_CARE_MONITOR=on; existing installations without consent keep
# their current 2-task behavior. Never mutates opt-in state during BRAIN_CARE_REPAIR=1.
CARE_ENROLL="${BRAINIAC_HOME:-$HOME/.brainiac}/care-monitor-enrolled"
CARE_HOME_DIR="$(dirname "$CARE_ENROLL")"
if [ "${BRAIN_CARE_REPAIR:-0}" != "1" ]; then
    case "${BRAIN_CARE_MONITOR:-}" in
        on)
            [ ! -L "$CARE_HOME_DIR" ] || { echo "error: $CARE_HOME_DIR is a symlink — refusing care monitor enrollment" >&2; exit 2; }
            mkdir -p "$CARE_HOME_DIR"
            [ ! -L "$CARE_ENROLL" ] || { echo "error: $CARE_ENROLL is a symlink — refusing care monitor enrollment" >&2; exit 2; }
            (umask 077; : > "$CARE_ENROLL")
            ;;
        off)
            if [ ! -L "$CARE_HOME_DIR" ]; then
                rm -f "$CARE_ENROLL"
            fi
            ;;
    esac
fi

# Automated repair guard (BRAIN_CARE_REPAIR=1): never reconstruct a removed job
# and never re-enable a job the owner disabled in the plist or launchd.
label_is_disabled() {
    local _lbl="$1" _plist="$2" _fail_closed="${3:-0}"
    if [ -f "$_plist" ] && [ ! -L "$_plist" ]; then
        local _dis
        _dis="$(/usr/libexec/PlistBuddy -c "Print :Disabled" "$_plist" 2>/dev/null || true)"
        [ "$_dis" = "true" ] && return 0
    fi
    if [ "${BRAIN_LAUNCHD_DRY_RUN:-0}" != "1" ]; then
        local _pd_out
        if ! _pd_out="$(launchctl print-disabled "gui/$(id -u)" 2>/dev/null)"; then
            [ "$_fail_closed" = "1" ] && return 0
            return 1
        fi
        if [ "$_fail_closed" = "1" ] && ! printf '%s\n' "$_pd_out" | grep -qi "disabled services"; then
            return 0
        fi
        if printf '%s\n' "$_pd_out" | grep -Eiq "^[[:space:]]*\"$_lbl\"[[:space:]]*=>[[:space:]]*(disabled|true)[[:space:]]*$"; then
            return 0
        fi
    fi
    return 1
}
if [ "${BRAIN_CARE_REPAIR:-0}" = "1" ]; then
    if [ -L "$LAUNCH_AGENTS_DIR" ] || [ ! -f "$PLIST_DST" ] || [ -L "$PLIST_DST" ]; then
        echo "repair: job $LABEL is absent or redirected — refusing to reconstruct" >&2
        exit 77
    fi
    if label_is_disabled "$LABEL" "$PLIST_DST" 1; then
        echo "repair: job $LABEL is disabled/paused — keeping it off" >&2
        exit 77
    fi
fi

# When this vault's job was registered. `brain alerts` reports a job with no
# successful run after two hours of use since then (src/brain/alerts/scheduled.py).
# Also records a host-owned enrollment receipt under <app_data_base>/autonomous-care/
# so maintenance-skip checks never rely on mounted vault timestamps.
REGISTRATION="$VAULT/.brain/scheduled-registration.json"
record_host_enrollment() {
    local _reg_iso="$1" _reg_ep="$2" _bhome_eff="${BRAINIAC_HOME:-}"
    if [ -z "$_bhome_eff" ] && [ -f "$PLIST_DST" ]; then
        _bhome_eff="$(/usr/libexec/PlistBuddy -c "Print :EnvironmentVariables:BRAINIAC_HOME" "$PLIST_DST" 2>/dev/null || true)"
    fi
    command -v python3 >/dev/null 2>&1 || return 0
    python3 -I - "$VAULT" "$LABEL" "$_reg_iso" "$_reg_ep" "${APP_DATA:-}" "${_bhome_eff:-}" <<'PY' 2>/dev/null || true
import contextlib, hashlib, json, os, stat, sys, tempfile, unicodedata
from pathlib import Path
vault = Path(sys.argv[1]).expanduser().resolve()
label, reg_iso, reg_ep, app_data, bhome_arg = sys.argv[2], sys.argv[3], int(sys.argv[4]), sys.argv[5], sys.argv[6]
slug = hashlib.sha256(str(vault).encode("utf-8")).hexdigest()[:8]
def no_dup(pairs):
    d = dict(pairs)
    if len(d) != len(pairs):
        raise ValueError("dup")
    return d
def no_const(tok):
    raise ValueError(tok)
def rk(p):
    return Path(unicodedata.normalize("NFC", os.path.realpath(os.path.expanduser(str(p)))))
def same_tree(a, b):
    try:
        bs = b.stat()
    except OSError:
        return False
    for part in (a, *a.parents):
        with contextlib.suppress(OSError):
            if os.path.samestat(part.stat(), bs):
                return True
    return False
def overlaps(a, b):
    x, y = rk(a), rk(b)
    return x == y or x in y.parents or y in x.parents or same_tree(x, y) or same_tree(y, x)
def overlaps_any(a, rs):
    return any(overlaps(a, r) for r in rs)
def vabs(raw):
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        return None
    p = Path(raw.strip()).expanduser()
    return p if p.is_absolute() else None
roots = [vault]
for er in os.environ.get("BRAIN_WORKSPACE_ROOT", "").split(os.pathsep):
    if er.strip():
        rp = vabs(er)
        if rp is None:
            sys.exit(0)
        roots.append(rp)
if rt := os.environ.get("BRAIN_RUNTIME_DIR", "").strip():
    rtp = vabs(rt)
    if rtp is None:
        sys.exit(0)
    roots.append(rtp)
bhome = vabs(bhome_arg) if bhome_arg.strip() else (Path.home() / ".brainiac")
if bhome is None or bhome.is_symlink() or overlaps_any(bhome, roots):
    sys.exit(0)
ws = bhome / "workspaces.json"
if ws.is_symlink():
    sys.exit(0)
try:
    fd_ws = os.open(str(ws), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
except FileNotFoundError:
    fd_ws = None
except OSError:
    sys.exit(0)
if fd_ws is not None:
    try:
        st = os.fstat(fd_ws)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 65536:
            sys.exit(0)
        with os.fdopen(fd_ws, "rb", closefd=False) as fh:
            buf = fh.read(65537)
        if len(buf) > 65536:
            sys.exit(0)
        doc = json.loads(buf.decode("utf-8"), object_pairs_hook=no_dup, parse_constant=no_const)
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        sys.exit(0)
    finally:
        os.close(fd_ws)
    if not isinstance(doc, dict) or not isinstance(doc.get("entries"), list):
        sys.exit(0)
    for ent in doc["entries"]:
        if not isinstance(ent, dict):
            sys.exit(0)
        got = False
        for k in ("vault_path", "workspace_path"):
            if k in ent:
                ep = vabs(ent[k])
                if ep is None:
                    sys.exit(0)
                roots.append(ep)
                got = True
        if not got:
            sys.exit(0)
if overlaps_any(bhome, roots):
    sys.exit(0)
base = vabs(app_data) if app_data.strip() else (Path.home() / "Library" / "Application Support" / "profile-a-brain")
if base is None or base.is_symlink() or overlaps_any(base, roots):
    sys.exit(0)
care = base / "autonomous-care"
if care.is_symlink() or overlaps_any(care, roots):
    sys.exit(0)
care.mkdir(parents=True, exist_ok=True)
os.chmod(care, 0o700)
target = care / f"enrollment-{slug}.json"
if target.is_symlink() or target.is_dir() or overlaps_any(target, roots):
    sys.exit(0)
fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(care))
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"registered_at": reg_iso, "registered_epoch": reg_ep, "label": label, "status": "enrolled"}, sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, target)
except Exception:
    with contextlib.suppress(OSError):
        os.unlink(tmp)
PY
}
record_registration() {
    local _reg_iso="${1:-$(date -u +%Y-%m-%dT%H:%M:%SZ)}" _reg_ep="${2:-$(date +%s)}"
    mkdir -p "$VAULT/.brain"
    TMP="$(mktemp "$REGISTRATION.XXXXXX")"
    printf '{"registered_at": "%s", "registered_epoch": %s, "label": "%s"}\n' \
        "$_reg_iso" "$_reg_ep" "$LABEL" > "$TMP"
    chmod 644 "$TMP"
    [ ! -L "$REGISTRATION" ] || rm -f "$REGISTRATION"
    mv -f "$TMP" "$REGISTRATION"
    record_host_enrollment "$_reg_iso" "$_reg_ep"
}

# Loaded in launchd now? A dry run never loads, so it does not ask.
job_loaded() {
    [ "${BRAIN_LAUNCHD_DRY_RUN:-0}" = "1" ] || launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1
}
PLIST_SAME=0
[ -f "$PLIST_DST" ] && cmp -s "$PLIST_NEW" "$PLIST_DST" && PLIST_SAME=1

# Decouple the nightly job from secondary consent toggles (BRAIN_CARE_MONITOR,
# BRAIN_SYNTHESIS). Toggling a secondary task MUST NEVER reload or `load -w` a
# disabled or unchanged nightly job; it simply skips the nightly update and
# proceeds to the secondary blocks below.
NIGHTLY_SKIP_REASON=""
if [ "${BRAIN_CARE_REPAIR:-0}" != "1" ]; then
    if [ -f "$PLIST_DST" ] && [ "$PLIST_SAME" = 1 ] && job_loaded; then
        NIGHTLY_SKIP_REASON="unchanged"
    elif [ -f "$PLIST_DST" ] && { [ "${BRAIN_CARE_MONITOR:-}" = "on" ] || [ "${BRAIN_CARE_MONITOR:-}" = "off" ]; }; then
        if label_is_disabled "$LABEL" "$PLIST_DST" 1; then
            NIGHTLY_SKIP_REASON="disabled"
        elif [ "$PLIST_SAME" = 1 ]; then
            NIGHTLY_SKIP_REASON="unchanged"
        fi
    elif [ -f "$PLIST_DST" ] && [ "${BRAIN_SYNTHESIS:-}" = "on" ] && label_is_disabled "$LABEL" "$PLIST_DST" 1; then
        NIGHTLY_SKIP_REASON="disabled"
    elif [ -f "$PLIST_DST" ] && label_is_disabled "$LABEL" "$PLIST_DST" 0; then
        NIGHTLY_SKIP_REASON="disabled"
    fi
fi

if [ "$NIGHTLY_SKIP_REASON" = "unchanged" ]; then
    # A job installed before this record existed gets one now.
    [ -f "$REGISTRATION" ] || record_registration
    echo "nightly: unchanged (label: $LABEL) — nothing to reload"
elif [ "$NIGHTLY_SKIP_REASON" = "disabled" ]; then
    echo "nightly: disabled/paused (label: $LABEL) — leaving untouched"
else
    [ ! -L "$LAUNCH_AGENTS_DIR" ] || { echo "error: $LAUNCH_AGENTS_DIR is a symlink — refusing redirected LaunchAgents dir" >&2; exit 2; }
    [ ! -L "$PLIST_DST" ] || { echo "error: $PLIST_DST is a symlink — refusing redirected plist" >&2; exit 2; }
    if [ -f "$PLIST_DST" ]; then
        MAC_TX_HAD_PLIST=1
        PLIST_BACKUP="$(mktemp "${TMPDIR:-/tmp}/brain-brief-mac.plist.bak.XXXXXX")"
        chmod 600 "$PLIST_BACKUP"
        cp "$PLIST_DST" "$PLIST_BACKUP"
    fi
    _PLIST_STAGE="$(mktemp "$LAUNCH_AGENTS_DIR/.$LABEL.plist.XXXXXX")"
    cp "$PLIST_NEW" "$_PLIST_STAGE"
    chmod 600 "$_PLIST_STAGE"
    MAC_TX_PENDING=1
    mv -f "$_PLIST_STAGE" "$PLIST_DST"
    _PLIST_STAGE=""

    if [ "${BRAIN_LAUNCHD_DRY_RUN:-0}" = "1" ]; then
        # A reload of the same job keeps the first registration time, so running setup
        # again never pushes the never-ran alert back. A changed job is a new one.
        { [ "$PLIST_SAME" = 1 ] && [ -f "$REGISTRATION" ]; } || record_registration
        MAC_TX_PENDING=0
        echo "DRY-RUN (sandboxed HOME or BRAIN_LAUNCHD_DRY_RUN=1) — plist written, launchd NOT reloaded. Would run:"
        echo "  launchctl unload '$PLIST_DST'"
        echo "  launchctl load -w '$PLIST_DST'"
        echo "  To load it for real, re-run this from a normal (non-sandboxed) terminal, or run the two commands above."
    elif [ "${BRAIN_CARE_REPAIR:-0}" = "1" ]; then
        # Automated repair never uses `load -w` (which would clear an owner's disabled override).
        # If bootstrap or any subsequent step fails under `set -e`, cleanup_mac_tx restores
        # the prior plist bytes and re-bootstraps it.
        _mac_reg_iso="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
        _mac_reg_ep="$(date +%s)"
        MAC_TX_RELOAD=1
        launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
        if ! bootstrap_job "$PLIST_DST"; then
            echo "repair: bootstrap of $LABEL failed — restoring previous plist and reloading" >&2
            exit 1
        fi
        { [ "$PLIST_SAME" = 1 ] && [ -f "$REGISTRATION" ]; } || record_registration "$_mac_reg_iso" "$_mac_reg_ep"
        MAC_TX_PENDING=0
    else
        # Capture timestamp before loading, and record registration only after launchctl succeeds.
        _mac_reg_iso="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
        _mac_reg_ep="$(date +%s)"
        # (Re)load the agent.
        MAC_TX_RELOAD=1
        launchctl unload "$PLIST_DST" 2>/dev/null || true
        launchctl load -w "$PLIST_DST"
        { [ "$PLIST_SAME" = 1 ] && [ -f "$REGISTRATION" ]; } || record_registration "$_mac_reg_iso" "$_mac_reg_ep"
        MAC_TX_PENDING=0
    fi
    echo "✓ Installed: $LABEL (hourly umbrella, vault: $VAULT)"
fi

if [ "${BRAIN_CARE_REPAIR:-0}" = "1" ]; then
    exit 0
fi
if [ -n "$NIGHTLY_SKIP_REASON" ] && [ "${BRAIN_SYNTHESIS:-}" != on ] && [ "${BRAIN_CARE_MONITOR:-}" != on ] && [ "${BRAIN_CARE_MONITOR:-}" != off ]; then
    echo "  Status: launchctl list $LABEL"
    exit 0
fi

# --- brain-synthesis (the SECOND sanctioned task; THE LOCK host=2) ---------
# One per HOST (label has no vault id): the script iterates every registered
# vault in ~/.brainiac/workspaces.json, so re-running this installer for a
# second vault just refreshes the same host-level agent. Weekly Sun 08:00.
SYNTH_SRC="$SCRIPTS/brain-synthesis-mac.plist"
SYNTH_DST="$LAUNCH_AGENTS_DIR/com.brainiac.synthesis.plist"
# Weekly synthesis runs a paid model, so a "no" must outlive this run: every
# later update re-runs this script. BRAIN_SYNTHESIS=off records it, =on clears
# it, unset obeys the record. A task already installed is left as it is.
if [ "${BRAIN_SYNTHESIS:-}" != "on" ] && [ -n "$NIGHTLY_SKIP_REASON" ]; then
    : # Only care-monitor consent changed; leave synthesis untouched.
elif [ -f "$SYNTH_NO" ]; then
    if [ -f "$SYNTH_DST" ]; then
        echo "synthesis: declined, but com.brainiac.synthesis is already installed — left as it is"
    else
        echo "synthesis: declined — weekly task not installed (BRAIN_SYNTHESIS=on installs it)"
    fi
elif [ -f "$SYNTH_SRC" ]; then
    SYNTH_NEW="$(mktemp "${TMPDIR:-/tmp}/brain-synthesis-mac.plist.XXXXXX")"
    # Same two-stage escaping as the nightly block above: a raw $SCRIPTS or
    # $HOME carrying `&`, `<` or `|` corrupts this plist too (see the worked
    # example at the top of the nightly substitution).
    sed -e "s|SCRIPTS_DIR|$SCRIPTS_SED|g" -e "s|HOME_DIR|$HOME_SED|g" \
        -e "s|<!-- APP_DATA_ENTRY -->|$APP_DATA_ENTRY|g" \
        "$SYNTH_SRC" > "$SYNTH_NEW"
    if [ ! -L "$LAUNCH_AGENTS_DIR" ] && [ ! -L "$SYNTH_DST" ] && ! cmp -s "$SYNTH_NEW" "$SYNTH_DST" 2>/dev/null; then
        cp "$SYNTH_NEW" "$SYNTH_DST"
        chmod 600 "$SYNTH_DST"
        if [ "${BRAIN_LAUNCHD_DRY_RUN:-0}" = "1" ]; then
            echo "DRY-RUN — synthesis plist written, launchd NOT reloaded."
        else
            launchctl unload "$SYNTH_DST" 2>/dev/null || true
            launchctl load -w "$SYNTH_DST"
        fi
        echo "✓ Installed: com.brainiac.synthesis (weekly Sun 08:00, all registered vaults)"
    fi
    rm -f "$SYNTH_NEW"
fi

# --- brain-care (the THIRD sanctioned host task; THE LOCK host=3, OPT-IN) ----
# Distinct stdlib-only runtime outside the engine venv (owner ruling 2026-07-20).
# Installed ONLY with explicit fresh opt-in consent (BRAIN_CARE_MONITOR=on).
# An implicit reinstall with a retained care-monitor-enrolled marker only
# refreshes an already-present, non-disabled com.brainiac.care.plist. Existing
# installations without consent keep their current 2-task behavior.
CARE_SRC="$SCRIPTS/brain-care-mac.plist"
if [ "${BRAIN_CARE_MONITOR:-}" = "off" ]; then
    if [ ! -L "$LAUNCH_AGENTS_DIR" ] && { [ -e "$CARE_DST" ] || [ -L "$CARE_DST" ]; }; then
        if [ "${BRAIN_LAUNCHD_DRY_RUN:-0}" != "1" ]; then
            launchctl bootout "gui/$(id -u)/com.brainiac.care" 2>/dev/null || true
        fi
        rm -f "$CARE_DST"
        echo "care: opted out — removed com.brainiac.care"
    fi
elif [ -f "$CARE_ENROLL" ] && [ ! -L "$CARE_ENROLL" ] && [ -f "$CARE_SRC" ] && [ -f "$SCRIPTS/brainiac-care-check.py" ]; then
    if [ -L "$LAUNCH_AGENTS_DIR" ] || [ -L "$CARE_DST" ]; then
        echo "error: $CARE_DST is a symlink — refusing redirected care monitor plist" >&2
        exit 2
    fi
    CARE_SHOULD_APPLY=0
    if [ "${BRAIN_CARE_MONITOR:-}" = "on" ]; then
        CARE_SHOULD_APPLY=1
    elif [ -f "$CARE_DST" ] && [ ! -L "$CARE_DST" ] && ! label_is_disabled "com.brainiac.care" "$CARE_DST" 1; then
        CARE_SHOULD_APPLY=1
    fi
    if [ "$CARE_SHOULD_APPLY" = 1 ]; then
        CARE_NEW="$(mktemp "${TMPDIR:-/tmp}/brain-care-mac.plist.XXXXXX")"
        sed -e "s|SCRIPTS_DIR|$SCRIPTS_SED|g" -e "s|HOME_DIR|$HOME_SED|g" \
            -e "s|<!-- APP_DATA_ENTRY -->|$APP_DATA_ENTRY|g" \
            "$CARE_SRC" > "$CARE_NEW"
        _CARE_NEEDS_LOAD=0
        if ! cmp -s "$CARE_NEW" "$CARE_DST" 2>/dev/null; then
            _CARE_NEEDS_LOAD=1
        elif [ "${BRAIN_CARE_MONITOR:-}" = "on" ] && [ "${BRAIN_LAUNCHD_DRY_RUN:-0}" != "1" ] \
             && ! launchctl print "gui/$(id -u)/com.brainiac.care" >/dev/null 2>&1; then
            _CARE_NEEDS_LOAD=1
        fi
        if [ "$_CARE_NEEDS_LOAD" = 1 ]; then
            if [ -f "$CARE_DST" ]; then
                CARE_TX_HAD_PLIST=1
                CARE_BACKUP="$(mktemp "${TMPDIR:-/tmp}/brain-care-mac.plist.bak.XXXXXX")"
                chmod 600 "$CARE_BACKUP"
                cp "$CARE_DST" "$CARE_BACKUP"
            fi
            _CARE_STAGE="$(mktemp "$LAUNCH_AGENTS_DIR/.com.brainiac.care.plist.XXXXXX")"
            cp "$CARE_NEW" "$_CARE_STAGE"
            chmod 600 "$_CARE_STAGE"
            CARE_TX_PENDING=1
            mv -f "$_CARE_STAGE" "$CARE_DST"
            _CARE_STAGE=""
            if [ "${BRAIN_LAUNCHD_DRY_RUN:-0}" = "1" ]; then
                CARE_TX_PENDING=0
                echo "DRY-RUN — care monitor plist written, launchd NOT reloaded."
            else
                launchctl bootout "gui/$(id -u)/com.brainiac.care" 2>/dev/null || true
                if ! bootstrap_job "$CARE_DST"; then
                    echo "care: bootstrap of com.brainiac.care failed — restoring previous plist" >&2
                    exit 1
                fi
                CARE_TX_PENDING=0
            fi
            echo "✓ Installed: com.brainiac.care (opt-in care monitor & handoff runner, every 15 min)"
        fi
        rm -f "$CARE_NEW"
        CARE_NEW=""
    fi
fi
echo "  Logs:      $LOGDIR/brief-YYYY-MM-DD.log"
echo "  Status:    launchctl list $LABEL"
echo "  Dry-run:   launchctl start $LABEL"
echo "  Uninstall: launchctl unload '$PLIST_DST' && rm '$PLIST_DST'"
