#!/usr/bin/env bash
# cowork_session_bootstrap.sh — SOURCE this at the start of each Cowork VM
# session (INT-02). The VM filesystem persists but the shell env does not, so
# PATH + role + model-cache must be re-exported every session.
#
#   source tools/cowork_session_bootstrap.sh        # run from the workspace root
#
# Sets the VM (read+draft-only) role, points fastembed at the bundled model,
# and puts the staged `brain` launcher on PATH.
export BRAIN_VAULT="${BRAIN_VAULT:-$PWD/vault}"
export BRAIN_ROLE=vm
export BRAIN_RUNTIME_DIR="${BRAIN_RUNTIME_DIR:-$BRAIN_VAULT/.brain}"
export BRAIN_MODEL_CACHE="${BRAIN_MODEL_CACHE:-$BRAIN_RUNTIME_DIR/model}"

# OPTIONAL per-vault VM egress ceiling (owner ruling 2026-08-17; VULN-3386,
# external pentest 2026-08: the session's own shell could export
# $BRAIN_VM_MAX_EGRESS_TIER and raise its own cap, and the old unsigned
# `vm-egress-tier` mount file had the same hole — its own comment said it
# "RECORDS an owner decision, it does not ENFORCE one"). The ceiling a VM
# session actually enforces now comes ONLY from the HOST-SIGNED
# `vm-egress-tier.signed` file in the runtime dir, verified against the
# pinned anchor staged at install. The engine reads it directly — nothing to
# export here — and this script deliberately no longer exports a ceiling:
# env values are attacker-settable inside the session and are ignored for
# raising a VM cap. Raise it from the HOST with:
#   brain vm-egress-tier Restricted     # (host-broker; signs tier + vault_id)
# and drop back to the shipped Internal cap with `brain vm-egress-tier`.
# STATED LIMIT (A-13, 2026-09-05): the pinned anchor sits in this same runtime
# dir, which the session can write, so a session can mint its own key and
# raise its own clamp. The ceiling records a host preference; the boundary
# is that the vault and snapshot are off the mount (A-05), not this file.

# The launcher must be the file that tools/cowork_workspace_install.sh writes. Up to
# 0.28.3 this script replaced it with a link to a compiled program that cannot start on
# the Cowork VM (it needs glibc 2.38, the VM has 2.35), so a link means an old workspace.
if [ -L "$BRAIN_RUNTIME_DIR/brain" ] || [ ! -f "$BRAIN_RUNTIME_DIR/brain" ] \
   || [ ! -x "$BRAIN_RUNTIME_DIR/brain" ]; then
  echo "[cowork] REFUSING: $BRAIN_RUNTIME_DIR/brain is not the Brainiac launcher." \
       "Re-stage this workspace on the host with 'brain update'" \
       "(or tools/cowork_workspace_install.sh)." >&2
  return 1 2>/dev/null || exit 1
fi
export PATH="$BRAIN_RUNTIME_DIR:$PATH"
echo "[cowork] role=$BRAIN_ROLE vault=$BRAIN_VAULT arch=$(uname -m)"
brain status 2>/dev/null || echo "[cowork] no snapshot yet — host must publish one"
