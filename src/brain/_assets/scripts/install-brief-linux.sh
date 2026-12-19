#!/usr/bin/env bash
# install-brief-linux.sh — install brain-nightly as a systemd USER timer + service.
#
# Usage:
#   BRAIN_VAULT=/path/to/vault bash scripts/install-brief-linux.sh
#   BRAIN_VAULT=/path/to/vault bash scripts/install-brief-linux.sh --uninstall
#
# Same job as install-brief-mac.sh: run brain-brief.sh hourly for one vault.
#   - OnCalendar=hourly + Persistent=true: a start missed while the machine was
#     off runs once at the next boot/login (Persistent= works only with OnCalendar=).
#   - The service runs once at install, so the timer stamp and the first
#     success record exist (a timer with no stamp does not catch up).
#   - The user manager stops after the last logout unless lingering is on.
#     BRAIN_LINGER=on asks loginctl for it (may need an administrator), =off
#     keeps "runs only while you are logged in"; unset asks on a terminal, else off.
#   - A catch-up run can start before the network is up: a failed model download
#     or update check fails that run only, and the next hourly run retries.
#
# Exit codes: 0 done, 3 key refused (nothing changed), 4 no systemd user
# manager (unsupported, nothing changed), 2 usage.
# BRAIN_SYSTEMD_DRY_RUN=1 writes the unit files but never calls systemctl/loginctl.
set -euo pipefail

VAULT="${BRAIN_VAULT:?BRAIN_VAULT must be set (path to your brain vault)}"
SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MODE="${1:-install}"

VAULT_REAL="$(python3 -c 'import os,sys; print(os.path.realpath(os.path.expanduser(sys.argv[1])))' "$VAULT")"
VAULT="$VAULT_REAL"  # the service runs in $HOME with no ~ expansion: store the resolved path
SLUG="$(printf '%s' "$VAULT_REAL" | { sha256sum 2>/dev/null || shasum -a 256; } | cut -c1-8)"  # == brain.config.vault_slug8
UNIT="brainiac-nightly-$SLUG"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
STAMP="${XDG_DATA_HOME:-$HOME/.local/share}/systemd/timers/stamp-$UNIT.timer"
DRY="${BRAIN_SYSTEMD_DRY_RUN:-0}"

user_manager_ok() {
    [ "$DRY" = 1 ] && return 0
    command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1
}
sctl() { if [ "$DRY" = 1 ]; then echo "DRY-RUN: systemctl --user $*"; else systemctl --user "$@"; fi; }

if [ "$MODE" = "--uninstall" ]; then
    if ! user_manager_ok; then
        echo "error: systemctl --user does not answer, so $UNIT cannot be stopped — nothing was removed." >&2
        echo "  Run this as the vault's user in a normal login session (not su/sudo) and retry." >&2
        exit 4
    fi
    # Absent units make disable/stop fail: that is fine, the checks below decide.
    sctl disable --now "$UNIT.timer" >/dev/null 2>&1 || true
    sctl stop "$UNIT.service" >/dev/null 2>&1 || true
    rm -f "$UNIT_DIR/$UNIT.timer" "$UNIT_DIR/$UNIT.service" "$STAMP"
    sctl daemon-reload
    sctl reset-failed "$UNIT.service" >/dev/null 2>&1 || true
    if [ "$DRY" != 1 ]; then
        # Gone only on an explicit answer: a failed query proves nothing.
        for u in "$UNIT.timer" "$UNIT.service"; do
            ST="$(systemctl --user show -p LoadState -p ActiveState "$u")" || { echo "error: systemctl --user show $u failed — cannot prove removal." >&2; exit 1; }
            if ! printf '%s\n' "$ST" | grep -qx 'LoadState=not-found' || ! printf '%s\n' "$ST" | grep -qx 'ActiveState=inactive'; then
                echo "error: $u is still loaded or active after removal ($(printf '%s' "$ST" | tr '\n' ' '))." >&2
                exit 1
            fi
        done
    fi
    for f in "$UNIT_DIR/$UNIT.timer" "$UNIT_DIR/$UNIT.service" "$STAMP"; do
        [ ! -e "$f" ] || { echo "error: $f is still there." >&2; exit 1; }
    done
    if [ "$DRY" = 1 ]; then echo "DRY-RUN: unit files and stamp deleted; systemd was not asked, so the timer was not checked."
    else echo "✓ Removed: $UNIT.timer, $UNIT.service and the timer stamp (checked: inactive and gone)"; fi
    exit 0
elif [ "$MODE" != install ]; then
    echo "usage: BRAIN_VAULT=<vault> $0 [--uninstall]" >&2
    exit 2
fi

if ! user_manager_ok; then
    echo "unsupported: no systemd user service manager here (systemctl --user does not answer) — no job was installed." >&2
    echo "  Run 'brain maintain' yourself, or from your own scheduler, while this vault is in use." >&2
    exit 4
fi

BRAIN_BIN="${BRAIN_BIN:-}"
[ -n "$BRAIN_BIN" ] || { [ -x "$HOME/.brainiac/venv/bin/brain" ] && BRAIN_BIN="$HOME/.brainiac/venv/bin/brain"; } || true
[ -n "$BRAIN_BIN" ] || BRAIN_BIN="$(command -v brain || true)"
# Codex H7: recover installed app-data / index / brainiac-home dir BEFORE key checks so a
# custom folder is honoured by `audit-key`, `keystore status`, and care monitor wiring.
for _pre in BRAIN_APP_DATA_DIR BRAIN_INDEX_DIR BRAINIAC_HOME; do
    if [ -z "${!_pre+set}" ] && [ -f "$UNIT_DIR/$UNIT.service" ] && [ ! -L "$UNIT_DIR/$UNIT.service" ]; then
        _pre_line="$(grep -m1 "^Environment=\"$_pre=" "$UNIT_DIR/$UNIT.service" 2>/dev/null || true)"
        if [ -n "$_pre_line" ]; then
            _pre_val="$(python3 -I - "$_pre_line" "$_pre" <<'PY' 2>/dev/null || true
import sys
line, name = sys.argv[1], sys.argv[2]
prefix = f'Environment="{name}='
if line.startswith(prefix) and line.endswith('"'):
    raw = line[len(prefix):-1]
    raw = raw.replace("%%", "%").replace('\\"', '"').replace("\\\\", "\\")
    if "\x00" not in raw and "\n" not in raw and "\r" not in raw and raw.startswith("/"):
        print(raw, end="")
PY
)"
            if [ -n "$_pre_val" ]; then
                export "$_pre=$_pre_val"
            fi
        fi
    fi
done
# The same key checks as install-brief-mac.sh, with the engine the job runs.
if [ -z "$BRAIN_BIN" ] || ! "$BRAIN_BIN" --vault "$VAULT" audit-key >&2; then
    echo "error: the engine did not accept the audit key file — no job was installed or changed." >&2
    echo "  New host: run 'brain audit-key'. Run 'brain keystore status' to see why." >&2
    exit 3
fi
if ! "$BRAIN_BIN" --vault "$VAULT" keystore status --json >/dev/null; then
    echo "error: the job's engine $BRAIN_BIN does not know the key file (ADR-0017) — no job was installed or changed." >&2
    exit 3
fi

LOGDIR="$(python3 -c 'import os,sys; print(os.path.abspath(os.path.expanduser(sys.argv[1])))' "${BRAIN_LOG_DIR:-$HOME/.brain/logs}")"
# A line break in a value would add its own directive to the unit file.
for _v in BRAIN_VAULT VAULT SCRIPTS BRAIN_BIN LOGDIR BRAIN_WORKSPACE_SWEEP_DIRS BRAIN_APP_DATA_DIR BRAIN_INDEX_DIR BRAINIAC_HOME BRAIN_NOTIFY BRAIN_NO_AUTO_UPDATE BRAIN_EMBEDDER; do
    case "${!_v:-}" in *[[:cntrl:]]*) echo "error: $_v holds a control character — nothing was installed." >&2; exit 2 ;; esac
done
[ ! -L "$VAULT/.brain" ] || { echo "error: $VAULT/.brain is a link — nothing was installed." >&2; exit 2; }
if [ -L "$UNIT_DIR" ]; then
    echo "error: unit directory $UNIT_DIR is a symlink — refusing redirected scheduler path." >&2
    [ "${BRAIN_CARE_REPAIR:-0}" = "1" ] && exit 77
    exit 2
fi
mkdir -p "$UNIT_DIR" "$LOGDIR" "$VAULT/.brain"

# systemd Environment= quoting: wrap in "", escape \ and " and %.
q() { local v="${1//\\/\\\\}"; v="${v//\"/\\\"}"; v="${v//%/%%}"; printf '"%s=%s"' "$2" "$v"; }
# ExecStart= argument: the same quoting, and $ written as $$ (systemd expands it).
x() { local v="${1//\\/\\\\}"; v="${v//\"/\\\"}"; v="${v//%/%%}"; v="${v//\$/\$\$}"; printf '"%s"' "$v"; }
ENV_LINES="Environment=$(q "$VAULT" BRAIN_VAULT)
Environment=$(q "$BRAIN_BIN" BRAIN_BIN)
Environment=$(q "$LOGDIR" BRAIN_LOG_DIR)
Environment=$(q "$(dirname "$BRAIN_BIN"):/usr/local/bin:/usr/bin:/bin" PATH)"
# The installed service is the durable home of the sweep list: unset keeps it,
# an explicitly set value (even empty) replaces it (as install-brief-mac.sh).
if [ -n "${BRAIN_WORKSPACE_SWEEP_DIRS+set}" ]; then
    SWEEP_LINE="Environment=$(q "$BRAIN_WORKSPACE_SWEEP_DIRS" BRAIN_WORKSPACE_SWEEP_DIRS)"
else
    SWEEP_LINE="$(grep -m1 '^Environment="BRAIN_WORKSPACE_SWEEP_DIRS=' "$UNIT_DIR/$UNIT.service" 2>/dev/null || true)"
    [ -n "$SWEEP_LINE" ] || SWEEP_LINE='Environment="BRAIN_WORKSPACE_SWEEP_DIRS="'
fi
ENV_LINES="$ENV_LINES
$SWEEP_LINE"
abs_path() { python3 -c 'import os,sys; print(os.path.abspath(os.path.expanduser(sys.argv[1])))' "$1"; }
for _name in BRAIN_APP_DATA_DIR BRAIN_INDEX_DIR BRAINIAC_HOME BRAIN_NOTIFY BRAIN_NO_AUTO_UPDATE BRAIN_EMBEDDER; do
    if [ -z "${!_name+set}" ]; then
        # Unset keeps the installed service's own line (an engine update re-runs
        # this installer without them); an explicitly empty value clears it.
        _kept="$(grep -m1 "^Environment=\"$_name=" "$UNIT_DIR/$UNIT.service" 2>/dev/null || true)"
        [ -z "$_kept" ] || ENV_LINES="$ENV_LINES
$_kept"
        continue
    fi
    [ -n "${!_name}" ] || continue
    _val="${!_name}"
    # The service runs in $HOME: a relative folder would name another place there.
    case "$_name" in BRAIN_APP_DATA_DIR|BRAIN_INDEX_DIR|BRAINIAC_HOME) _val="$(abs_path "$_val")" ;; esac
    ENV_LINES="$ENV_LINES
Environment=$(q "$_val" "$_name")"
done

NEW_SERVICE="[Unit]
Description=Brainiac hourly care for one vault ($SLUG)

[Service]
Type=oneshot
ExecStart=/bin/bash $(x "$SCRIPTS/brain-brief.sh")
$ENV_LINES
"
NEW_TIMER="[Unit]
Description=Brainiac hourly care timer ($SLUG)

[Timer]
OnCalendar=hourly
Persistent=true
Unit=$UNIT.service

[Install]
WantedBy=timers.target
"

REGISTRATION="$VAULT/.brain/scheduled-registration.json"
SAME=0
if [ ! -L "$UNIT_DIR/$UNIT.service" ] && [ ! -L "$UNIT_DIR/$UNIT.timer" ] \
   && printf '%s' "$NEW_SERVICE" | cmp -s - "$UNIT_DIR/$UNIT.service" 2>/dev/null \
   && printf '%s' "$NEW_TIMER" | cmp -s - "$UNIT_DIR/$UNIT.timer" 2>/dev/null; then
    SAME=1
fi

# Reject redirected symlinks on unit files (except /dev/null masks, treated as disabled).
unit_is_masked() {
    [ -L "$1" ] && [ "$(readlink "$1" 2>/dev/null || true)" = "/dev/null" ]
}
check_unit_not_redirected() {
    local _p="$1"
    if [ -L "$_p" ] && ! unit_is_masked "$_p"; then
        echo "error: $_p is a symlink — refusing redirected unit path." >&2
        [ "${BRAIN_CARE_REPAIR:-0}" = "1" ] && exit 77
        exit 2
    fi
}
check_unit_not_redirected "$UNIT_DIR/$UNIT.timer"
check_unit_not_redirected "$UNIT_DIR/$UNIT.service"

# Inspect enabled state fail-closed: only explicit enabled / enabled-runtime proves enabled.
linux_timer_state() {
    local _u="$1"
    if unit_is_masked "$UNIT_DIR/$_u"; then
        echo "disabled"
        return
    fi
    if [ "$DRY" = 1 ]; then
        if [ "${BRAIN_CARE_REPAIR:-0}" = "1" ]; then
            local _w="$UNIT_DIR/timers.target.wants/$_u"
            if [ -L "$_w" ] && [ "$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$_w" 2>/dev/null || true)" = "$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$UNIT_DIR/$_u" 2>/dev/null || true)" ]; then
                echo "enabled"
            else
                echo "disabled"
            fi
        else
            echo "enabled"
        fi
        return
    fi
    local _en_rc=0 _en_state=""
    _en_state="$(systemctl --user is-enabled "$_u" 2>/dev/null)" || _en_rc=$?
    _en_state="$(printf '%s' "$_en_state" | tr -d '[:space:]')"
    if [ "$_en_rc" -eq 0 ] && { [ "$_en_state" = "enabled" ] || [ "$_en_state" = "enabled-runtime" ]; }; then
        echo "enabled"
    elif [ "$_en_state" = "disabled" ] || [ "$_en_state" = "masked" ] || [ "$_en_state" = "masked-runtime" ]; then
        echo "disabled"
    else
        echo "unknown"
    fi
}

stage_unit_file() {
    local _dst="$1" _body="$2" _tmp
    [ ! -L "$_dst" ] && [ ! -d "$_dst" ] || { echo "error: refusing symlink or directory write to $_dst" >&2; return 1; }
    _tmp="$(mktemp "$UNIT_DIR/.$(basename "$_dst").stage.XXXXXX")"
    if ! printf '%s' "$_body" > "$_tmp" || ! chmod 600 "$_tmp"; then
        rm -f "$_tmp" 2>/dev/null || true
        return 1
    fi
    printf '%s' "$_tmp"
}

restore_unit_file() {
    local _src="$1" _dst="$2" _had="$3" _tmp
    if [ -L "$UNIT_DIR" ] || [ -L "$_dst" ] || [ -d "$_dst" ]; then
        return 0
    fi
    if [ "$_had" = "1" ] && [ -n "$_src" ] && [ -f "$_src" ]; then
        _tmp="$(mktemp "$UNIT_DIR/.$(basename "$_dst").restore.XXXXXX" 2>/dev/null || true)"
        if [ -n "$_tmp" ] && cp "$_src" "$_tmp" && chmod 600 "$_tmp" && mv -f "$_tmp" "$_dst"; then
            return 0
        fi
        rm -f "${_tmp:-}" 2>/dev/null || true
    elif [ "$_had" = "0" ]; then
        rm -f "$_dst" 2>/dev/null || true
    fi
}

WAS_DISABLED=0
UNIT_STATE="absent"
if [ -e "$UNIT_DIR/$UNIT.timer" ] || [ -L "$UNIT_DIR/$UNIT.timer" ]; then
    UNIT_STATE="$(linux_timer_state "$UNIT.timer")"
    if [ "$UNIT_STATE" = "disabled" ] || [ "$UNIT_STATE" = "unknown" ]; then
        WAS_DISABLED=1
    fi
fi
if unit_is_masked "$UNIT_DIR/$UNIT.service"; then
    WAS_DISABLED=1
    UNIT_STATE="disabled"
fi
if [ "${BRAIN_CARE_REPAIR:-0}" = "1" ]; then
    if [ ! -f "$UNIT_DIR/$UNIT.timer" ] || [ -L "$UNIT_DIR/$UNIT.timer" ]; then
        echo "repair: unit $UNIT.timer is absent or redirected — refusing to reconstruct" >&2
        exit 77
    fi
    if [ ! -f "$UNIT_DIR/$UNIT.service" ] || [ -L "$UNIT_DIR/$UNIT.service" ]; then
        echo "repair: unit $UNIT.service is absent or redirected — refusing to reconstruct" >&2
        exit 77
    fi
    if [ "$UNIT_STATE" != "enabled" ]; then
        echo "repair: unit $UNIT.timer state is '$UNIT_STATE' (not proven enabled) — keeping it off" >&2
        exit 77
    fi
fi

SVC_BAK=""
TMR_BAK=""
REG_BAK=""
HOST_REG_BAK=""
SVC_STAGE=""
TMR_STAGE=""
REG_TMP=""
HAD_SVC=0
HAD_TMR=0
HAD_REG=0
HOST_REG_HAD=0
WROTE_REG=0
HOST_REG_WROTE=0
ENABLED_NEW_TMR=0
UNIT_TX_PENDING=0

CARE_UNIT="brainiac-care"
CARE_SVC_BAK=""
CARE_TMR_BAK=""
CARE_SVC_STAGE=""
CARE_TMR_STAGE=""
CARE_HAD_SVC=0
CARE_HAD_TMR=0
CARE_ENABLED_NEW=0
CARE_TX_PENDING=0

restore_linux_units() {
    if [ "$HAD_TMR" = "0" ] && [ "${ENABLED_NEW_TMR:-0}" = "1" ]; then
        sctl disable --now "$UNIT.timer" >/dev/null 2>&1 || true
    fi
    restore_unit_file "$SVC_BAK" "$UNIT_DIR/$UNIT.service" "$HAD_SVC" || true
    restore_unit_file "$TMR_BAK" "$UNIT_DIR/$UNIT.timer" "$HAD_TMR" || true
    if [ "$HAD_REG" = "1" ] && [ -n "$REG_BAK" ] && [ -f "$REG_BAK" ] && [ ! -L "$REGISTRATION" ] && [ ! -d "$REGISTRATION" ]; then
        _rtmp="$(mktemp "$REGISTRATION.restore.XXXXXX" 2>/dev/null || true)"
        if [ -n "$_rtmp" ] && cp "$REG_BAK" "$_rtmp" && chmod 644 "$_rtmp" && mv -f "$_rtmp" "$REGISTRATION"; then
            :
        else
            rm -f "${_rtmp:-}" 2>/dev/null || true
        fi
    elif [ "$WROTE_REG" = "1" ] && [ "$HAD_REG" = "0" ] && [ ! -L "$REGISTRATION" ]; then
        rm -f "$REGISTRATION" 2>/dev/null || true
    fi
    if [ "${HOST_REG_WROTE:-0}" = "1" ]; then
        run_linux_care_helper restore-enrollment "${HOST_REG_HAD:-0}" "${HOST_REG_BAK:-}" 2>/dev/null || true
    fi
    sctl daemon-reload >/dev/null 2>&1 || true
    if [ "${BRAIN_CARE_REPAIR:-0}" = "1" ] && [ "$HAD_TMR" = "1" ] && [ "$WAS_DISABLED" = "0" ]; then
        sctl restart "$UNIT.timer" >/dev/null 2>&1 || true
    fi
}

restore_care_units() {
    if [ "$CARE_HAD_TMR" = "0" ] && [ "${CARE_ENABLED_NEW:-0}" = "1" ]; then
        sctl disable --now "$CARE_UNIT.timer" >/dev/null 2>&1 || true
    fi
    restore_unit_file "$CARE_SVC_BAK" "$UNIT_DIR/$CARE_UNIT.service" "$CARE_HAD_SVC" || true
    restore_unit_file "$CARE_TMR_BAK" "$UNIT_DIR/$CARE_UNIT.timer" "$CARE_HAD_TMR" || true
    sctl daemon-reload >/dev/null 2>&1 || true
}

cleanup_linux_tx() {
    local _rc=$?
    trap - EXIT
    if [ "${UNIT_TX_PENDING:-0}" = "1" ]; then
        restore_linux_units || true
    fi
    if [ "${CARE_TX_PENDING:-0}" = "1" ]; then
        restore_care_units || true
    fi
    rm -f "${SVC_BAK:-}" "${TMR_BAK:-}" "${REG_BAK:-}" "${HOST_REG_BAK:-}" \
          "${SVC_STAGE:-}" "${TMR_STAGE:-}" "${REG_TMP:-}" \
          "${CARE_SVC_BAK:-}" "${CARE_TMR_BAK:-}" \
          "${CARE_SVC_STAGE:-}" "${CARE_TMR_STAGE:-}" 2>/dev/null || true
    exit "$_rc"
}
trap cleanup_linux_tx EXIT

# Single shared strict host-care helper (stdlib-only, isolated -I).
# Serves enrollment backup/write/restore, care-home verification, and
# independent monitor Python selection using one fail-closed root loader.
run_linux_care_helper() {
    local _mode="$1"
    shift
    python3 -I - "$_mode" "$VAULT" "$UNIT" "${BRAIN_APP_DATA_DIR:-}" "${BRAINIAC_HOME:-}" "$@" <<'PY'
import contextlib, hashlib, json, os, stat, sys, tempfile, unicodedata
from pathlib import Path

MAX_BYTES = 65536
mode, vault_arg, unit, app_data, bhome_arg = sys.argv[1:6]
extra = sys.argv[6:]
vault = Path(vault_arg).expanduser().resolve()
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

def read_strict_bytes(path):
    if path.is_symlink():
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
        return None, "unsafe"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_BYTES:
            return None, "unsafe"
        with os.fdopen(fd, "rb", closefd=False) as fh:
            buf = fh.read(MAX_BYTES + 1)
        if len(buf) > MAX_BYTES:
            return None, "unsafe"
        return buf, None
    except OSError:
        return None, "unsafe"
    finally:
        os.close(fd)

def load_forbidden_roots():
    roots = [vault]
    for er in os.environ.get("BRAIN_WORKSPACE_ROOT", "").split(os.pathsep):
        if er.strip():
            rp = vabs(er)
            if rp is None:
                return None
            roots.append(rp)
    rt = os.environ.get("BRAIN_RUNTIME_DIR", "").strip()
    if rt:
        rtp = vabs(rt)
        if rtp is None:
            return None
        roots.append(rtp)
    bhome = vabs(bhome_arg) if bhome_arg.strip() else (Path.home() / ".brainiac")
    if bhome is None or bhome.is_symlink() or overlaps_any(bhome, roots):
        return None
    ws_buf, ws_err = read_strict_bytes(bhome / "workspaces.json")
    if ws_err not in (None, "missing"):
        return None
    if ws_buf is not None:
        try:
            doc = json.loads(ws_buf.decode("utf-8"), object_pairs_hook=no_dup, parse_constant=no_const)
        except (UnicodeDecodeError, ValueError, RecursionError):
            return None
        if not isinstance(doc, dict) or not isinstance(doc.get("entries"), list):
            return None
        for ent in doc["entries"]:
            if not isinstance(ent, dict):
                return None
            got = False
            for k in ("vault_path", "workspace_path"):
                if k in ent:
                    ep = vabs(ent[k])
                    if ep is None:
                        return None
                    roots.append(ep)
                    got = True
            if not got:
                return None
    if overlaps_any(bhome, roots):
        return None
    return bhome, roots

def resolve_care_dir(roots):
    if app_data.strip():
        base = vabs(app_data)
    else:
        xdg = os.environ.get("XDG_DATA_HOME", "").strip()
        xb = vabs(xdg) if xdg else (Path.home() / ".local" / "share")
        base = (xb / "profile-a-brain") if xb is not None else None
    if base is None or base.is_symlink() or overlaps_any(base, roots):
        return None
    care = base / "autonomous-care"
    if care.is_symlink() or overlaps_any(care, roots):
        return None
    return care

def atomic_write_bytes(care, target, data, *, mode_bits=0o600):
    if care.is_symlink() or target.is_symlink() or target.is_dir():
        return False
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(care))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode_bits)
        os.replace(tmp, target)
        return True
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        return False

ctx = load_forbidden_roots()
if ctx is None:
    sys.exit(1)
bhome, roots = ctx

if mode == "check-care-home":
    enroll = bhome / "care-monitor-enrolled"
    if enroll.is_symlink() or enroll.is_dir() or overlaps_any(enroll, roots):
        sys.exit(1)
    sys.exit(0)

if mode == "select-python":
    brain_bin = Path(extra[0]).expanduser() if extra and extra[0] else None
    forbidden = list(roots) + [bhome]
    for raw in extra[1:]:
        if raw:
            forbidden.append(Path(os.path.realpath(os.path.expanduser(raw))))
    if brain_bin is not None:
        for probe_b in (brain_bin, Path(os.path.realpath(str(brain_bin)))):
            bparent = Path(os.path.realpath(str(probe_b.parent)))
            forbidden.append(bparent)
            if (bparent.parent / "pyvenv.cfg").exists() or (bparent / "pyvenv.cfg").exists():
                forbidden.append(bparent.parent)
    uid = os.getuid()
    def dir_safe(d):
        try:
            st = os.stat(os.path.realpath(str(d)))
        except OSError:
            return False
        return stat.S_ISDIR(st.st_mode) and st.st_uid in (0, uid) and not (st.st_mode & 0o022)
    def is_forbidden(p):
        real_p = Path(os.path.realpath(str(p)))
        if overlaps_any(p, forbidden) or overlaps_any(real_p, forbidden):
            return True
        for probe in (p, real_p):
            if (probe.parent / "pyvenv.cfg").exists() or (probe.parent.parent / "pyvenv.cfg").exists():
                return True
        try:
            st = os.stat(str(real_p))
        except OSError:
            return True
        if not stat.S_ISREG(st.st_mode) or st.st_uid not in (0, uid) or (st.st_mode & 0o022):
            return True
        if not dir_safe(p.parent) or not dir_safe(real_p.parent):
            return True
        return False
    cands = [Path("/usr/bin/python3"), Path("/bin/python3"), Path("/usr/local/bin/python3")]
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if entry.strip():
            cands.append(Path(entry.strip()) / "python3")
    seen = set()
    for cand in cands:
        key = str(cand)
        if key in seen:
            continue
        seen.add(key)
        if not cand.is_file() or not os.access(cand, os.X_OK):
            continue
        if is_forbidden(cand):
            continue
        print(key)
        sys.exit(0)
    sys.exit(1)

care = resolve_care_dir(roots)
if care is None:
    sys.exit(1)
target = care / f"enrollment-{slug}.json"
if target.is_symlink() or target.is_dir() or overlaps_any(target, roots):
    sys.exit(1)

if mode == "backup-enrollment":
    bak_path = extra[0] if extra else ""
    if not bak_path:
        sys.exit(1)
    buf, err = read_strict_bytes(target)
    if err == "missing":
        print("missing")
        sys.exit(0)
    if err is not None or buf is None:
        sys.exit(1)
    with open(bak_path, "wb") as fh:
        fh.write(buf)
    os.chmod(bak_path, 0o600)
    print("present")
    sys.exit(0)

if mode == "write-enrollment":
    reg_iso, reg_ep = extra[0], int(extra[1])
    care.mkdir(parents=True, exist_ok=True)
    os.chmod(care, 0o700)
    if care.is_symlink() or target.is_symlink() or target.is_dir() or overlaps_any(target, roots):
        sys.exit(1)
    payload = (json.dumps({"registered_at": reg_iso, "registered_epoch": reg_ep, "label": unit, "status": "enrolled"}, sort_keys=True) + "\n").encode("utf-8")
    sys.exit(0 if atomic_write_bytes(care, target, payload) else 1)

if mode == "restore-enrollment":
    had, bak_path = extra[0], extra[1] if len(extra) > 1 else ""
    if had == "1":
        if not bak_path or not os.path.isfile(bak_path):
            sys.exit(1)
        care.mkdir(parents=True, exist_ok=True)
        os.chmod(care, 0o700)
        with open(bak_path, "rb") as fh:
            data = fh.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            sys.exit(1)
        sys.exit(0 if atomic_write_bytes(care, target, data) else 1)
    with contextlib.suppress(FileNotFoundError):
        os.unlink(target)
    sys.exit(0)

sys.exit(2)
PY
}

record_host_enrollment_linux() {
    if run_linux_care_helper write-enrollment "$1" "$2" 2>/dev/null; then
        HOST_REG_WROTE=1
    fi
    return 0
}

# Decouple secondary monitor consent toggles from an already-installed disabled
# or unchanged nightly timer.
SKIP_NIGHTLY=0
if [ "${BRAIN_CARE_REPAIR:-0}" != "1" ] && { [ "${BRAIN_CARE_MONITOR:-}" = "on" ] || [ "${BRAIN_CARE_MONITOR:-}" = "off" ]; } \
   && { [ -e "$UNIT_DIR/$UNIT.timer" ] || [ -L "$UNIT_DIR/$UNIT.timer" ]; } \
   && { [ "$WAS_DISABLED" = "1" ] || [ "$SAME" = "1" ]; }; then
    SKIP_NIGHTLY=1
fi

if [ "$SKIP_NIGHTLY" = "0" ]; then
    [ ! -d "$UNIT_DIR/$UNIT.service" ] || { echo "error: $UNIT_DIR/$UNIT.service is a directory — refusing to overwrite" >&2; exit 2; }
    [ ! -d "$UNIT_DIR/$UNIT.timer" ] || { echo "error: $UNIT_DIR/$UNIT.timer is a directory — refusing to overwrite" >&2; exit 2; }
    if [ -f "$UNIT_DIR/$UNIT.service" ] && [ ! -L "$UNIT_DIR/$UNIT.service" ]; then
        HAD_SVC=1
        SVC_BAK="$(mktemp "${TMPDIR:-/tmp}/brain-unit-svc.bak.XXXXXX")"
        chmod 600 "$SVC_BAK"
        cp "$UNIT_DIR/$UNIT.service" "$SVC_BAK"
    fi
    if [ -f "$UNIT_DIR/$UNIT.timer" ] && [ ! -L "$UNIT_DIR/$UNIT.timer" ]; then
        HAD_TMR=1
        TMR_BAK="$(mktemp "${TMPDIR:-/tmp}/brain-unit-tmr.bak.XXXXXX")"
        chmod 600 "$TMR_BAK"
        cp "$UNIT_DIR/$UNIT.timer" "$TMR_BAK"
    fi
    if [ -f "$REGISTRATION" ] && [ ! -L "$REGISTRATION" ]; then
        HAD_REG=1
        REG_BAK="$(mktemp "${TMPDIR:-/tmp}/brain-unit-reg.bak.XXXXXX")"
        chmod 600 "$REG_BAK"
        cp "$REGISTRATION" "$REG_BAK"
    fi

    # A reinstall of the same job keeps the first registration time (as on macOS).
    # Capture the timestamp before activation, but write registration and host
    # enrollment ONLY after daemon-reload, timer activation, and service start succeed.
    NEED_REG=0
    if [ "$SAME" != 1 ] || [ ! -f "$REGISTRATION" ]; then
        [ ! -d "$REGISTRATION" ] || { echo "error: $REGISTRATION is a directory — cannot record registration" >&2; exit 1; }
        NEED_REG=1
        _reg_iso="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
        _reg_ep="$(date +%s)"
        HOST_REG_BAK="$(mktemp "${TMPDIR:-/tmp}/brain-unit-hreg.bak.XXXXXX")"
        chmod 600 "$HOST_REG_BAK"
        if _hreg_st="$(run_linux_care_helper backup-enrollment "$HOST_REG_BAK" 2>/dev/null)" && [ "$_hreg_st" = "present" ]; then
            HOST_REG_HAD=1
        fi
    fi

    # Stage BOTH units before moving either into place; cleanup_linux_tx rolls
    # back every touched file and reloads systemd if ANY step fails under set -e.
    SVC_STAGE="$(stage_unit_file "$UNIT_DIR/$UNIT.service" "$NEW_SERVICE")"
    TMR_STAGE="$(stage_unit_file "$UNIT_DIR/$UNIT.timer" "$NEW_TIMER")"

    UNIT_TX_PENDING=1
    mv -f "$SVC_STAGE" "$UNIT_DIR/$UNIT.service"
    SVC_STAGE=""
    mv -f "$TMR_STAGE" "$UNIT_DIR/$UNIT.timer"
    TMR_STAGE=""

    sctl daemon-reload
    if [ "$WAS_DISABLED" = 0 ]; then
        if [ "${BRAIN_CARE_REPAIR:-0}" = "1" ]; then
            sctl restart "$UNIT.timer"
            sctl start --no-block "$UNIT.service"
        else
            sctl enable --now "$UNIT.timer"
            ENABLED_NEW_TMR=1
            # First run now (no wait): writes the first success record; the timer stamp
            # is written by the enable above.
            sctl start --no-block "$UNIT.service"
        fi
    fi

    if [ "$NEED_REG" = 1 ]; then
        [ ! -d "$REGISTRATION" ] || { echo "error: $REGISTRATION is a directory — cannot record registration" >&2; exit 1; }
        REG_TMP="$(mktemp "$REGISTRATION.XXXXXX")"
        printf '{"registered_at": "%s", "registered_epoch": %s, "label": "%s"}\n' \
            "$_reg_iso" "$_reg_ep" "$UNIT" > "$REG_TMP"
        chmod 644 "$REG_TMP"
        [ ! -L "$REGISTRATION" ] || rm -f "$REGISTRATION"
        mv -f "$REG_TMP" "$REGISTRATION"
        REG_TMP=""
        WROTE_REG=1
        record_host_enrollment_linux "$_reg_iso" "$_reg_ep"
    fi
    UNIT_TX_PENDING=0
fi

if [ "${BRAIN_CARE_REPAIR:-0}" = "1" ]; then
    echo "✓ Repaired: $UNIT.timer (vault: $VAULT)"
    exit 0
fi

# Opt-in independent care monitor (brainiac-care.timer, host budget = 3).
# Fresh BRAIN_CARE_MONITOR=on installs and enables it; an implicit reinstall with
# a retained marker only refreshes an already-present, proven-enabled monitor.
CARE_ENROLL="${BRAINIAC_HOME:-$HOME/.brainiac}/care-monitor-enrolled"
CARE_HOME_DIR="$(dirname "$CARE_ENROLL")"
if [ "${BRAIN_CARE_REPAIR:-0}" != "1" ]; then
    case "${BRAIN_CARE_MONITOR:-}" in
        on)
            if ! run_linux_care_helper check-care-home 2>/dev/null; then
                echo "error: unsafe BRAINIAC_HOME or invalid workspaces.json — refusing care monitor enrollment" >&2
                exit 2
            fi
            mkdir -p "$CARE_HOME_DIR"
            [ ! -L "$CARE_ENROLL" ] && [ ! -d "$CARE_ENROLL" ] || { echo "error: $CARE_ENROLL is a symlink or directory — refusing care monitor enrollment" >&2; exit 2; }
            (umask 077; : > "$CARE_ENROLL")
            ;;
        off)
            if [ ! -L "$CARE_HOME_DIR" ]; then
                rm -f "$CARE_ENROLL"
            fi
            if [ -e "$UNIT_DIR/$CARE_UNIT.timer" ] || [ -L "$UNIT_DIR/$CARE_UNIT.timer" ] \
               || [ -e "$UNIT_DIR/$CARE_UNIT.service" ] || [ -L "$UNIT_DIR/$CARE_UNIT.service" ]; then
                sctl disable --now "$CARE_UNIT.timer" >/dev/null 2>&1 || true
                sctl stop "$CARE_UNIT.service" >/dev/null 2>&1 || true
                rm -f "$UNIT_DIR/$CARE_UNIT.timer" "$UNIT_DIR/$CARE_UNIT.service"
                sctl daemon-reload >/dev/null 2>&1 || true
            fi
            ;;
    esac
fi

select_independent_python() {
    run_linux_care_helper select-python "$BRAIN_BIN" "$HOME/.brainiac" "${VIRTUAL_ENV:-}" 2>/dev/null
}

if [ "${BRAIN_CARE_REPAIR:-0}" != "1" ] && [ -f "$CARE_ENROLL" ] && [ ! -L "$CARE_ENROLL" ] \
   && [ "${BRAIN_CARE_MONITOR:-}" != "off" ] && [ -f "$SCRIPTS/brainiac-care-check.py" ]; then
    check_unit_not_redirected "$UNIT_DIR/$CARE_UNIT.timer"
    check_unit_not_redirected "$UNIT_DIR/$CARE_UNIT.service"
    CARE_SHOULD_APPLY=0
    if [ "${BRAIN_CARE_MONITOR:-}" = "on" ]; then
        CARE_SHOULD_APPLY=1
    elif run_linux_care_helper check-care-home 2>/dev/null \
         && [ -f "$UNIT_DIR/$CARE_UNIT.timer" ] && [ ! -L "$UNIT_DIR/$CARE_UNIT.timer" ] \
         && [ -f "$UNIT_DIR/$CARE_UNIT.service" ] && [ ! -L "$UNIT_DIR/$CARE_UNIT.service" ] \
         && ! unit_is_masked "$UNIT_DIR/$CARE_UNIT.service" \
         && [ "$(linux_timer_state "$CARE_UNIT.timer")" = "enabled" ]; then
        CARE_SHOULD_APPLY=1
    fi
    if [ "$CARE_SHOULD_APPLY" = 1 ]; then
        if CARE_PY="$(select_independent_python)" && [ -n "$CARE_PY" ]; then
            CARE_ENV="Environment=$(q "$LOGDIR" BRAIN_LOG_DIR)"
            for _cname in BRAIN_APP_DATA_DIR BRAINIAC_HOME BRAIN_NO_AUTO_UPDATE; do
                if [ -n "${!_cname:-}" ]; then
                    _cval="${!_cname}"
                    case "$_cname" in BRAIN_APP_DATA_DIR|BRAINIAC_HOME) _cval="$(abs_path "$_cval")" ;; esac
                    CARE_ENV="$CARE_ENV
Environment=$(q "$_cval" "$_cname")"
                fi
            done
            CARE_SVC_BODY="$(printf '[Unit]\nDescription=Brainiac opt-in independent care monitor and repair handoff\n\n[Service]\nType=oneshot\nExecStart=%s -I %s --trigger scheduled --consume-handoff --json\n%s\n' \
                "$(x "$CARE_PY")" "$(x "$SCRIPTS/brainiac-care-check.py")" "$CARE_ENV")"
            CARE_TMR_BODY="$(printf '[Unit]\nDescription=Brainiac opt-in independent care monitor timer\n\n[Timer]\nOnBootSec=2m\nOnUnitActiveSec=15m\nPersistent=true\nUnit=%s.service\n\n[Install]\nWantedBy=timers.target\n' \
                "$CARE_UNIT")"
            if [ -f "$UNIT_DIR/$CARE_UNIT.service" ] && [ ! -L "$UNIT_DIR/$CARE_UNIT.service" ]; then
                CARE_HAD_SVC=1
                CARE_SVC_BAK="$(mktemp "${TMPDIR:-/tmp}/brain-care-svc.bak.XXXXXX")"
                chmod 600 "$CARE_SVC_BAK"
                cp "$UNIT_DIR/$CARE_UNIT.service" "$CARE_SVC_BAK"
            fi
            if [ -f "$UNIT_DIR/$CARE_UNIT.timer" ] && [ ! -L "$UNIT_DIR/$CARE_UNIT.timer" ]; then
                CARE_HAD_TMR=1
                CARE_TMR_BAK="$(mktemp "${TMPDIR:-/tmp}/brain-care-tmr.bak.XXXXXX")"
                chmod 600 "$CARE_TMR_BAK"
                cp "$UNIT_DIR/$CARE_UNIT.timer" "$CARE_TMR_BAK"
            fi
            CARE_SVC_STAGE="$(stage_unit_file "$UNIT_DIR/$CARE_UNIT.service" "$CARE_SVC_BODY")"
            CARE_TMR_STAGE="$(stage_unit_file "$UNIT_DIR/$CARE_UNIT.timer" "$CARE_TMR_BODY")"
            CARE_TX_PENDING=1
            mv -f "$CARE_SVC_STAGE" "$UNIT_DIR/$CARE_UNIT.service"
            CARE_SVC_STAGE=""
            mv -f "$CARE_TMR_STAGE" "$UNIT_DIR/$CARE_UNIT.timer"
            CARE_TMR_STAGE=""
            sctl daemon-reload
            if [ "${BRAIN_CARE_MONITOR:-}" = "on" ]; then
                sctl enable --now "$CARE_UNIT.timer"
                CARE_ENABLED_NEW=1
            else
                sctl restart "$CARE_UNIT.timer"
            fi
            CARE_TX_PENDING=0
        else
            echo "warning: no independent system python3 outside engine venv and mounted workspaces found — care monitor not installed" >&2
        fi
    fi
fi

# Lingering keeps the timer running after logout. Consent first: it can need
# an administrator, and a "no" only limits care to logged-in time.
LINGER="${BRAIN_LINGER:-}"
if [ -z "$LINGER" ] && [ -t 0 ]; then
    read -r -p "Keep Brainiac care running when you are logged out (lingering, may ask for an admin password)? [y/N] " _a || _a=""
    case "$_a" in [yY]*) LINGER=on ;; *) LINGER=off ;; esac
fi
if [ "$DRY" = 1 ]; then
    echo "DRY-RUN: lingering not changed (BRAIN_LINGER=${LINGER:-off})"
elif [ "$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null || echo no)" = yes ]; then
    echo "  lingering: on — care runs while you are logged out"
elif [ "$LINGER" = on ] && loginctl enable-linger "$(id -un)" 2>/dev/null; then
    echo "  lingering: turned on — care runs while you are logged out"
else
    echo "  limit: lingering is off — care runs only while you are logged in (turn on: loginctl enable-linger $(id -un))"
fi

echo "✓ Installed: $UNIT.timer (hourly, catches up after a stop; vault: $VAULT)"
echo "  Status:    systemctl --user list-timers $UNIT.timer"
echo "  Logs:      $LOGDIR/brief-YYYY-MM-DD.log"
echo "  Uninstall: BRAIN_VAULT='$VAULT' bash '$SCRIPTS/install-brief-linux.sh' --uninstall"
