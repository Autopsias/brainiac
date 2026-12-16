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
# Codex H7: recover installed app-data / index dir BEFORE key checks so a
# custom app-data folder is honoured by `audit-key` and `keystore status`.
for _pre in BRAIN_APP_DATA_DIR BRAIN_INDEX_DIR; do
    if [ -z "${!_pre+set}" ] && [ -f "$UNIT_DIR/$UNIT.service" ]; then
        _pre_line="$(grep -m1 "^Environment=\"$_pre=" "$UNIT_DIR/$UNIT.service" 2>/dev/null || true)"
        if [ -n "$_pre_line" ]; then
            _pre_val="${_pre_line#Environment=\"$_pre=}"
            _pre_val="${_pre_val%\"}"
            export "$_pre=$_pre_val"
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
if printf '%s' "$NEW_SERVICE" | cmp -s - "$UNIT_DIR/$UNIT.service" 2>/dev/null \
   && printf '%s' "$NEW_TIMER" | cmp -s - "$UNIT_DIR/$UNIT.timer" 2>/dev/null; then
    SAME=1
fi
WAS_DISABLED=0
if [ -f "$UNIT_DIR/$UNIT.timer" ] && [ "$(sctl is-enabled "$UNIT.timer" 2>/dev/null || true)" = "disabled" ]; then
    WAS_DISABLED=1
fi
printf '%s' "$NEW_SERVICE" > "$UNIT_DIR/$UNIT.service"
printf '%s' "$NEW_TIMER" > "$UNIT_DIR/$UNIT.timer"
# A reinstall of the same job keeps the first registration time (as on macOS).
if [ "$SAME" != 1 ] || [ ! -f "$REGISTRATION" ]; then
    TMP="$(mktemp "$REGISTRATION.XXXXXX")"
    printf '{"registered_at": "%s", "registered_epoch": %s, "label": "%s"}\n' \
        "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$(date +%s)" "$UNIT" > "$TMP"
    chmod 644 "$TMP"
    [ ! -L "$REGISTRATION" ] || rm -f "$REGISTRATION"
    mv -f "$TMP" "$REGISTRATION"
fi

sctl daemon-reload
if [ "$WAS_DISABLED" = 0 ]; then
    sctl enable --now "$UNIT.timer"
    # First run now (no wait): writes the first success record; the timer stamp
    # is written by the enable above.
    sctl start --no-block "$UNIT.service"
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
