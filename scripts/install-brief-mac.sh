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
# The legacy key-store NAMES (never a key) the check above ran with: the jobs must
# resolve the key file with the same ones, or they refuse the file the check accepted.
for _name in BRAIN_NO_AUTO_UPDATE BRAIN_AUDIT_KEYCHAIN_SERVICE BRAIN_AUDIT_KEYCHAIN_ACCOUNT \
             BRAIN_ENCRYPTION_KEYCHAIN_SERVICE BRAIN_ENCRYPTION_KEYCHAIN_ACCOUNT; do
    if [ -n "${!_name:-}" ]; then
        APP_DATA_ENTRY="$APP_DATA_ENTRY<key>$_name</key><string>$(xml_sed_escape "${!_name}")</string>"
    fi
done

# Render the plist to a scratch file first so we can diff against whatever is
# already installed — the nightly-diff contract (docs/install/plugin-distribution.md
# §3): reinstall/reload iff the rendered body actually changed, otherwise report
# unchanged and touch nothing (idempotent re-runs, no needless launchctl churn).
PLIST_NEW="$(mktemp "${TMPDIR:-/tmp}/brain-brief-mac.plist.XXXXXX")"
trap 'rm -f "$PLIST_NEW"' EXIT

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
if [ "$LEGACY_PLIST" != "$PLIST_DST" ] && [ -f "$LEGACY_PLIST" ]; then
    if [ "${BRAIN_LAUNCHD_DRY_RUN:-0}" = "1" ]; then
        echo "migration DRY-RUN: would retire legacy shared label $LEGACY_LABEL"
    else
        launchctl unload "$LEGACY_PLIST" 2>/dev/null || true
        rm -f "$LEGACY_PLIST"
        echo "migrated: retired legacy shared nightly label $LEGACY_LABEL (now per-vault)"
    fi
fi

# Recorded before the early exit below, or a "no" on an unchanged nightly is lost.
SYNTH_NO="${BRAINIAC_HOME:-$HOME/.brainiac}/synthesis-declined"
case "${BRAIN_SYNTHESIS:-}" in
    off) mkdir -p "$(dirname "$SYNTH_NO")" && : > "$SYNTH_NO" ;;
    on)  rm -f "$SYNTH_NO" ;;
esac

# When this vault's job was registered. `brain alerts` reports a job with no
# successful run after two hours of use since then (src/brain/alerts/scheduled.py).
REGISTRATION="$VAULT/.brain/scheduled-registration.json"
record_registration() {
    mkdir -p "$VAULT/.brain"
    TMP="$(mktemp "$REGISTRATION.XXXXXX")"
    printf '{"registered_at": "%s", "registered_epoch": %s, "label": "%s"}\n' \
        "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$(date +%s)" "$LABEL" > "$TMP"
    chmod 644 "$TMP"
    [ ! -L "$REGISTRATION" ] || rm -f "$REGISTRATION"
    mv -f "$TMP" "$REGISTRATION"
}

# Loaded in launchd now? A dry run never loads, so it does not ask.
job_loaded() {
    [ "${BRAIN_LAUNCHD_DRY_RUN:-0}" = "1" ] || launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1
}
PLIST_SAME=0
[ -f "$PLIST_DST" ] && cmp -s "$PLIST_NEW" "$PLIST_DST" && PLIST_SAME=1

# An explicit BRAIN_SYNTHESIS=on still has to reach the synthesis block below.
# An unchanged plist whose job is not loaded (unloaded, or a failed load) is
# loaded again below, never reported as installed.
if [ "${BRAIN_SYNTHESIS:-}" != on ] && [ "$PLIST_SAME" = 1 ] && job_loaded; then
    # A job installed before this record existed gets one now.
    [ -f "$REGISTRATION" ] || record_registration
    echo "nightly: unchanged (label: $LABEL) — nothing to reload"
    echo "  Status: launchctl list $LABEL"
    exit 0
fi

cp "$PLIST_NEW" "$PLIST_DST"
chmod 600 "$PLIST_DST"
# A reload of the same job keeps the first registration time, so running setup
# again never pushes the never-ran alert back. A changed job is a new one.
{ [ "$PLIST_SAME" = 1 ] && [ -f "$REGISTRATION" ]; } || record_registration

if [ "${BRAIN_LAUNCHD_DRY_RUN:-0}" = "1" ]; then
    echo "DRY-RUN (sandboxed HOME or BRAIN_LAUNCHD_DRY_RUN=1) — plist written, launchd NOT reloaded. Would run:"
    echo "  launchctl unload '$PLIST_DST'"
    echo "  launchctl load -w '$PLIST_DST'"
    echo "  To load it for real, re-run this from a normal (non-sandboxed) terminal, or run the two commands above."
else
    # (Re)load the agent.
    launchctl unload "$PLIST_DST" 2>/dev/null || true
    launchctl load -w "$PLIST_DST"
fi

echo "✓ Installed: $LABEL (hourly umbrella, vault: $VAULT)"

# --- brain-synthesis (the SECOND sanctioned task; THE LOCK host=2) ---------
# One per HOST (label has no vault id): the script iterates every registered
# vault in ~/.brainiac/workspaces.json, so re-running this installer for a
# second vault just refreshes the same host-level agent. Weekly Sun 08:00.
SYNTH_SRC="$SCRIPTS/brain-synthesis-mac.plist"
SYNTH_DST="$LAUNCH_AGENTS_DIR/com.brainiac.synthesis.plist"
# Weekly synthesis runs a paid model, so a "no" must outlive this run: every
# later update re-runs this script. BRAIN_SYNTHESIS=off records it, =on clears
# it, unset obeys the record. A task already installed is left as it is.
if [ -f "$SYNTH_NO" ]; then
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
    if ! cmp -s "$SYNTH_NEW" "$SYNTH_DST" 2>/dev/null; then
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
echo "  Logs:      $LOGDIR/brief-YYYY-MM-DD.log"
echo "  Status:    launchctl list $LABEL"
echo "  Dry-run:   launchctl start $LABEL"
echo "  Uninstall: launchctl unload '$PLIST_DST' && rm '$PLIST_DST'"
