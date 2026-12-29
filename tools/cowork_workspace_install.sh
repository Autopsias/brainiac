#!/usr/bin/env bash
# cowork_workspace_install.sh — assemble the VM-readable runtime into the
# workspace (INT-02 + INS-01). Run on the HOST. Idempotent: re-run to refresh
# binaries + republish the snapshot. The Markdown in <vault> stays the single
# source of truth; everything under <vault>/.brain/ is rebuildable from it.
#
# ONE install flow lands the full operational layer (INS-01):
#   (a) the engine        — Python source into .brain/engine/ + the .brain/brain launcher
#   (b) the model cache   — bundled bge-m3-int8 model into .brain/model/
#   (c) the host index    — reconciled (sync when current, full rebuild only on
#                            schema/embedder mismatch or an absent/corrupt index)
#                            + published as the read-only .brain/snapshot/
#   (d) the SKILL payload  — dist/cowork-skills/*.skill into .brain/skills/,
#                            REBUILT at the current version on every run and
#                            version-verified against the engine (s08, cw-02)
#   (e) the task manifest — routines/manifest.json into .brain/routines/ (s07)
#   (f) brain init --full — detect client (VM), scaffold+validate the overlay,
#                           and emit the Cowork task paste-prompt (INS-02)
#
# Egress (PF-02): every artifact landed carries the engine's deny-by-default
# egress + classification + signed-audit posture; the snapshot published in (c)
# IS the immutable dated export record the export-egress gate requires
# (docs/operations/egress-provider-posture.md Leg 3).
#
# Usage:
#   tools/cowork_workspace_install.sh <vault-dir> <model-cache-dir> [dist-dir] [workspace-dir]
#
#   <vault-dir>        THE VAULT — the directory that holds brain/ and raw/.
#                      This is what $1 has always meant; what changed (closed
#                      stacks s07) is that it is no longer assumed to LIVE in
#                      the attached workspace. Pass the vault wherever it is.
#   <model-cache-dir>  a staged bge-m3-int8 snapshot (model_int8.onnx + tokenizer/config);
#                      copied into the staging root's model/
#   [dist-dir]         not used any more (it held the compiled Linux program up to
#                      0.28.3); kept so that <workspace-dir> stays the 4th argument
#   [workspace-dir]    the folder a Cowork sandbox ATTACHES. Defaults to
#                      "$VAULT/.." — which is what this script derived
#                      unconditionally until s07, and is correct only while the
#                      vault sits one level inside the workspace. Once the vault
#                      moves off the mount (VULN-3385) the two are different
#                      places and BOTH must be passed: the notes live off the
#                      mount, the engine the VM executes stays on it.
set -euo pipefail
# Every python call below (-m, -c, stdin) would otherwise put the current
# folder first on the import path, and the owner may run this from the
# VM-writable workspace. package_clients.py adds its own folder itself.
# Python < 3.11 ignores it, so the script also leaves that folder below.
export PYTHONSAFEPATH=1

REPO="$(cd "$(dirname "$0")/.." && pwd)"
VAULT="${1:?usage: cowork_workspace_install.sh <vault-dir> <model-cache-dir> [dist-dir] [workspace-dir]}"
MODEL_SRC="${2:?missing <model-cache-dir>}"
WORKSPACE_ARG="${4:-}"

# The current folder becomes the engine source, which every call below trusts
# already. A relative path of the caller must keep its meaning.
_absolute() { case "$1" in ''|/*|?:[/\\]*) printf '%s' "$1" ;; *) printf '%s' "$PWD/$1" ;; esac; }
VAULT="$(_absolute "$VAULT")"
MODEL_SRC="$(_absolute "$MODEL_SRC")"
WORKSPACE_ARG="$(_absolute "$WORKSPACE_ARG")"
for _name in ${!BRAIN@}; do
  case "$_name=${!_name}" in
    BRAIN_SNAPSHOT_DIR=?*) ;;
    *=|*'=~'*) continue ;;  # the engine expands a `~` itself
    *_DIR=*|*_HOME=*|*_ROOT=*|BRAIN_VAULT=*) ;;
    *) continue ;;
  esac
  export "$_name=$(_absolute "${!_name}")"
done
# Only a path is relative to a folder; `python3` and `py -3` are commands.
case "${BRAIN_HOST_PY:-}" in */*) BRAIN_HOST_PY="$(_absolute "$BRAIN_HOST_PY")" ;; esac
cd "$REPO/src"
# A path runs as one word, so its folder may have a space; `py -3` is two.
_run_py() { local cmd="$1"; shift; if [ -f "$cmd" ]; then "$cmd" "$@"; else $cmd "$@"; fi; }

# `-P`, not the bare `pwd`: `Path(...).resolve()` on the Python side (every
# `cowork_staging.staging_root` call, including `stage_pin`/`publish_summary`
# below) is PHYSICAL. A `VAULT` that is itself a symlink kept its logical
# spelling here until MED-09's second reviewer pass, so the co-located
# fallback below (`$VAULT/..`) computed the symlink's OWN parent instead of
# its target's real parent -- `staging_root` then judged the two unrelated
# and staged the pin under a THIRD directory neither side ever reads
# (measured: pin at `.../a/vault/.brain`, reader at
# `.../real/vault/.brain`, `load_pinned` -> None).
VAULT="$(cd "$VAULT" && pwd -P)"

# The staging root, and the refusal, both come from brain.cowork_staging --- the
# ONE relocation-aware resolver, shared with src/brain/update/channels.py. A
# guard that lived only here would be walked straight past by /brainiac-update,
# which reaches the Python staging path directly.
#
# When no <workspace-dir> is given the layout is the historical co-located one
# and the answer is byte-identical to the "$VAULT/.brain" this script hardcoded,
# so the common invocation neither changes behaviour nor gains an interpreter
# dependency at this point in the run (HOST_PY is not resolved until much later).
if [ -n "$WORKSPACE_ARG" ]; then
  WORKSPACE_ROOT="$(cd "$WORKSPACE_ARG" && pwd -P)"
  _STAGING_PY="${BRAIN_HOST_PY:-python3}"
  if ! BRAIN_DIR="$(PYTHONPATH="$REPO/src" _run_py "$_STAGING_PY" -m brain.cowork_staging \
        --vault "$VAULT" --workspace "$WORKSPACE_ROOT")"; then
    echo "[install] REFUSED: staging into $WORKSPACE_ROOT would leave note bodies" >&2
    echo "          inside a folder a Cowork sandbox reads with ordinary file tools." >&2
    exit 2
  fi
else
  # `$VAULT` is already physical (see above), so `$VAULT/..` is the vault's
  # REAL parent even when the caller's original path went through a symlink.
  WORKSPACE_ROOT="$(cd "$VAULT/.." && pwd -P)"
  BRAIN_DIR="$VAULT/.brain"
fi

# No key file may be in, or be copied into, the folder Cowork attaches (ADR-0017
# §4.12). Both layouts, before the first write; names only, no file is read.
_key_hit="$( { find "$WORKSPACE_ROOT" "$VAULT" \( -iname audit-signing-key.pem -o -iname encryption-key.b64 -o -iname '.keystore-staging-*' \) -print
              find -L "$MODEL_SRC" \( -iname audit-signing-key.pem -o -iname encryption-key.b64 -o -iname '.keystore-staging-*' \) -print
              # the model copy follows links, so the target name of a link counts too
              find -L "$MODEL_SRC" -type f -print0 | while IFS= read -r -d '' _f; do
                if [ -L "$_f" ]; then readlink -f "$_f"; fi
              done | grep -i -E '/(audit-signing-key\.pem|encryption-key\.b64|\.keystore-staging-[^/]*)$'
            } 2>/dev/null | head -n 1 || true)"
if [ -n "$_key_hit" ]; then
  echo "[install] REFUSED: a key file would be on the Cowork mount: $_key_hit" >&2
  echo "          Move the key folder out of that tree and re-run." >&2
  exit 2
fi

# Where the read-only snapshot is published. Co-located: unchanged, inside the
# staging root. RELOCATED: the snapshot is a full note-body corpus (measured on
# the live mount 2026-08-29: 3105 notes carry a non-empty body, recoverable with
# `strings` alone), so publishing it under the attached folder would re-open
# VULN-3385 on the same day the vault left. $BRAIN_SNAPSHOT_DIR already exists
# as config.snapshot_dir()'s override; require it rather than inventing a path.
SNAPSHOT_DEST="${BRAIN_SNAPSHOT_DIR:-$VAULT/.brain/snapshot}"

# THE GUARD IS ON THE PROPERTY, NOT ON THE CEREMONY. Until 2026-08-29 the
# relocated branch made an UNSET $BRAIN_SNAPSHOT_DIR fatal and treated any SET
# value as safe. Both halves were wrong, and in the same direction:
#
#   - unset is the SAFE case. config.snapshot_dir() already defaults to
#     <vault>/.brain/snapshot, and once the vault is off the mount that path is
#     off the mount too. Demanding the operator name it again bought nothing,
#     and a required incantation the documented setup route never mentions is a
#     step that gets skipped -- which is how the vault came back last time.
#   - set was the UNSAFE case nobody checked. `BRAIN_SNAPSHOT_DIR=$WS/snap`
#     passed the old test and published 3105 note bodies onto the mount.
#
# So: default to the engine's own default, then assert the ONE thing that must
# be true either way -- the snapshot is not inside the folder a Cowork sandbox
# attaches. The check is a canonicalised prefix test on the DEEPEST EXISTING
# ancestor, because the destination usually does not exist yet and `cd` into a
# missing directory tells you nothing.
# THE WHOLE DESTINATION, INCLUDING THE PART THAT DOES NOT EXIST YET. Until
# 2026-08-30 this loop walked up to the deepest existing ancestor and then
# compared THAT, throwing the unresolved suffix away. So
# `BRAIN_SNAPSHOT_DIR=<tmp>/missing/../ws/snap` stopped the probe at `<tmp>`,
# compared clean, and `mkdir -p` then created the snapshot at `<tmp>/ws/snap` --
# inside the attached workspace, which is the one thing this guard exists to
# prevent. Reproduced 2026-08-30.
#
# So: resolve the existing prefix PHYSICALLY (symlinks and all, which is why
# `pwd -P` is still here), then replay the missing tail component by component,
# applying `..` lexically -- which is exactly what `mkdir -p` will do with it.
_snap_probe="$SNAPSHOT_DEST"
case "$_snap_probe" in /*) : ;; *) _snap_probe="$PWD/$_snap_probe" ;; esac
_snap_tail=""
while [ ! -d "$_snap_probe" ] && [ "$_snap_probe" != "/" ] && [ -n "$_snap_probe" ]; do
  _snap_tail="$(basename "$_snap_probe")${_snap_tail:+/$_snap_tail}"
  _snap_probe="$(dirname "$_snap_probe")"
done
# `pwd -P` on BOTH sides, deliberately. A logical prefix test is bypassed by
# any symlink: `--workspace /tmp/x` with `BRAIN_SNAPSHOT_DIR=/private/tmp/x/snap`
# is the same directory and compares as two different ones. Physical on both
# sides is the only form of this test that cannot be talked around.
_snap_real="$(cd "$_snap_probe" && pwd -P)"
# Replay the tail. IFS field-splitting rather than `tr`+word-splitting, so a
# path component containing a space does not become two components.
if [ -n "$_snap_tail" ]; then
  _oldifs="$IFS"; IFS='/'
  for _comp in $_snap_tail; do
    case "$_comp" in
      ''|.) ;;
      ..) _snap_real="$(dirname "$_snap_real")" ;;
      *)  _snap_real="$_snap_real/$_comp" ;;
    esac
  done
  IFS="$_oldifs"
fi
_ws_real="$(cd "$WORKSPACE_ROOT" && pwd -P)"
_vault_real="$(cd "$VAULT" && pwd -P)"

# WHICH LAYOUT IS THIS? The refusal protects a RELOCATED vault: notes off the
# mount, engine on it. In the CO-LOCATED layout the vault itself lives inside
# the attached folder, so every note body is already on the mount by
# construction and refusing the snapshot closes nothing --- it only breaks the
# historical two-argument install, which is the layout every existing
# deployment still runs. Until 2026-08-30 the case below ran unconditionally,
# so `cowork_workspace_install.sh <vault> <model>` exited 1 on the FATAL block
# for every co-located install; the installer's own comment, the evidence
# document and all six shipped setup documents said the opposite. Reproduced,
# then fixed by testing the property that actually distinguishes the two:
# is the vault inside the workspace?
_colocated=no
case "$_vault_real/" in
  "$_ws_real"/*|"$_ws_real/") _colocated=yes ;;
esac

case "$_snap_real/" in
  "$_ws_real"/*|"$_ws_real/")
    if [ "$_colocated" = yes ]; then
      : # co-located: the vault is on the mount already; nothing to protect.
    else
      echo "[install] FATAL: the published snapshot would land at" >&2
      echo "            $SNAPSHOT_DEST" >&2
      echo "          which resolves inside the attached Cowork workspace" >&2
      echo "            $WORKSPACE_ROOT" >&2
      echo "          The snapshot carries every note body (measured on the live" >&2
      echo "          reference mount 2026-08-29: 3105 non-empty bodies, recoverable" >&2
      echo "          with \`strings\` alone). Point \$BRAIN_SNAPSHOT_DIR at a" >&2
      echo "          host-only directory and re-run." >&2
      exit 1
    fi ;;
esac

# The interpreter is resolved BEFORE the first write: every write below goes
# through it (the staging writer), and a host with no `python3` (a python.org
# install on Windows has `python`/`py` only) must still find one.
# Resolve a SEMANTIC-CAPABLE interpreter, or stop. The old version hardcoded
# `python3` with a warning-and-continue fallback, which on Windows picked nothing
# at all: a python.org install provides `python`/`py`, never `python3`, and a
# `pip --user` install has no ~/.brainiac/venv either. Continuing past that bakes
# HASH (non-semantic) vectors into the published snapshot, so VM search quality
# silently becomes random -- a failure nobody notices until retrieval is useless.
# Each candidate reports its own sys.executable so a two-word launcher (`py -3`)
# still resolves to a single path. Override with $BRAIN_HOST_PY.
# `|| true` on both is load-bearing: this script runs under `set -euo pipefail`,
# so a missing candidate would make the pipeline (and then the assignment below)
# fail and abort the whole run silently, before any diagnostic could print.
_probe_py() {  # $1 = candidate command line; prints its sys.executable
  { _run_py "$1" -c 'import sys; print(sys.executable)' 2>/dev/null || true; } | head -1
}
_can_embed() { ORT_DISABLE_TELEMETRY=1 "$1" -c 'import onnxruntime, tokenizers' >/dev/null 2>&1; }

HOST_PY=""
HOST_PY_FALLBACK=""
for _cand in "${BRAIN_HOST_PY:-}" "$HOME/.brainiac/venv/bin/python3" \
             "$HOME/.brainiac/venv/Scripts/python.exe" python3 python "py -3"; do
  [ -n "$_cand" ] || continue
  _resolved="$(_probe_py "$_cand" || true)"
  [ -n "$_resolved" ] && [ -x "$_resolved" ] || continue
  [ -n "$HOST_PY_FALLBACK" ] || HOST_PY_FALLBACK="$_resolved"
  if _can_embed "$_resolved"; then HOST_PY="$_resolved"; break; fi
done

if [ -z "$HOST_PY" ]; then
  if [ -z "$HOST_PY_FALLBACK" ]; then
    echo "[install] FATAL: no usable Python found (tried \$BRAIN_HOST_PY," >&2
    echo "          ~/.brainiac/venv, python3, python, 'py -3')." >&2
    echo "          Install Python 3.9+ and re-run, or set \$BRAIN_HOST_PY." >&2
    exit 1
  fi
  if [ "${BRAIN_ALLOW_HASH_SNAPSHOT:-0}" != "1" ]; then
    echo "[install] FATAL: $HOST_PY_FALLBACK cannot import onnxruntime/tokenizers, so the" >&2
    echo "          published snapshot would carry HASH (non-semantic) vectors and VM" >&2
    echo "          search quality would be effectively random -- silently." >&2
    echo "          Fix: install the engine's semantic extras into that interpreter" >&2
    echo "          (pip install 'brainiac-cli[corporate]'), or point \$BRAIN_HOST_PY at" >&2
    echo "          an interpreter that has them. To proceed anyway with a lexical-only" >&2
    echo "          snapshot, set BRAIN_ALLOW_HASH_SNAPSHOT=1 deliberately." >&2
    exit 1
  fi
  HOST_PY="$HOST_PY_FALLBACK"
  echo "[install] WARNING: BRAIN_ALLOW_HASH_SNAPSHOT=1 -- building a NON-SEMANTIC" >&2
  echo "          snapshot with $HOST_PY. VM search will be lexical-only." >&2
fi
echo "[install] host interpreter: $HOST_PY"

# EVERY WRITE INTO THE STAGING ROOT GOES THROUGH _stage (F1, F6). $BRAIN_DIR is
# on the mount the Cowork VM can write, so a write by path there (`cat >`,
# `cp -f`, `rm -rf`, `mkdir -p`, `mktemp`) follows a link the VM planted, at the
# leaf name or at any folder on the way (.brain, bin, engine, model, routines,
# snapshot, ...), and writes, truncates, chmods or deletes a HOST file. Checking
# first does not help: the VM swaps a folder for a link between check and write.
# brain._support.staging_writer walks from the physical $WORKSPACE_ROOT, which
# the VM cannot rename, one folder at a time without following links, and
# renames a fresh O_EXCL file over each name. It prints "[install] REFUSED" and
# exits 1 on any planted link, so `set -e` stops the install there.
_stage() {
  PYTHONPATH="$REPO/src" "$HOST_PY" -m brain._support.staging_writer \
    "$WORKSPACE_ROOT" "$BRAIN_DIR" "$@"
}
_stage mkdirs bin model capture-inbox skills routines docs

# The snapshot folder. Co-located it is inside the attached folder, so it goes
# through the writer from the workspace root too. Relocated, the guard above
# proved it is off the mount (host-only), where `mkdir -p` by path is safe.
# The SPELLED path decides first: `_snap_real` went through `pwd -P`, so a link
# the VM planted at `.brain/snapshot` would make it look like a host folder.
_snap_abs="$SNAPSHOT_DEST"
case "$_snap_abs" in /*) : ;; *) _snap_abs="$PWD/$_snap_abs" ;; esac
_snap_target=""
for _cand in "$_snap_abs" "$_snap_real"; do
  case "$_cand/" in
    "$_ws_real"/*|"$_ws_real/") _snap_target="$_cand"; break ;;
  esac
done
if [ -n "$_snap_target" ]; then
  _SNAP_ROOT="$_ws_real"
else
  mkdir -p "$SNAPSHOT_DEST"
  _SNAP_ROOT="$(cd "$SNAPSHOT_DEST" && pwd -P)"
  _snap_target="$_SNAP_ROOT"
fi
_stage_snap() {
  PYTHONPATH="$REPO/src" "$HOST_PY" -m brain._support.staging_writer \
    "$_SNAP_ROOT" "$_snap_target" "$@"
}
_stage_snap mkdirs

# AND AGAIN, NOW THAT IT EXISTS. The check above reasons about a path; this one
# reads the filesystem. They can disagree -- a symlink anywhere in the tail, a
# component created by `mkdir -p` itself -- and if they do, the directory that
# now exists is the authority. Nothing has been published into it yet.
if [ "$_colocated" != yes ]; then
  _snap_after="$(cd "$SNAPSHOT_DEST" && pwd -P)"
  case "$_snap_after/" in
    "$_ws_real"/*|"$_ws_real/")
      echo "[install] FATAL: the snapshot directory just created at" >&2
      echo "            $_snap_after" >&2
      echo "          resolves inside the attached Cowork workspace" >&2
      echo "            $_ws_real" >&2
      echo "          Nothing was published into it. Remove it, point" >&2
      echo "          \$BRAIN_SNAPSHOT_DIR at a host-only directory, re-run." >&2
      exit 1 ;;
  esac
fi

# (a) the engine, ZERO-INSTALL by default: the brain package is pure Python
# with stdlib-only graceful degradation, so the VM runs it STRAIGHT FROM a
# staged source copy (the launcher below) — nothing is installed in the VM.
# Dense query embedding needs the VENDORED wheels this installer stages below
# via tools/vendor_semantic_deps.py (onnxruntime/numpy/tokenizers/sqlite-vec,
# pinned to the VM's Python 3.10 ABI — the VM has NO network and the base
# image ships none of them; in-VM pip is not a thing). Without them the read
# verbs run lexical-first (BM25/grep/frontmatter), which is the design.
echo "[install] engine source -> $BRAIN_DIR/engine/brain/"
_stage rm engine
_stage tree "$REPO/src/brain" engine/brain   # skips __pycache__
# Same text as SHIM_CONTENT in src/brain/_support/vendor_semantic_deps.py (tested).
_stage put - brain 755 <<'SHIM'
#!/bin/sh
# zero-install shim: run the staged brain engine from source, with the ENGINE
# first on the path and the vendored semantic deps (tokenizers/sqlite-vec)
# AFTER it, so real query embedding works offline in the VM (DV-04) while an
# untrusted vendored wheel cannot shadow the brain engine (codex 2026-07-19).
# -I: Python files in the current folder and in PYTHONPATH are never loaded.
DIR="$(cd "$(dirname "$0")" && pwd)"
ARCH="$(uname -m)"
exec python3 -X utf8 -I -c '
import runpy, site
from sys import argv, path
path[:0] = [argv[1] + "/engine", argv[1] + "/vendor/" + argv[2]]
site.addsitedir(site.getusersitepackages())
del argv[1:3]
runpy.run_module("brain.cli", run_name="__main__", alter_sys=True)
' "$DIR" "$ARCH" "$@"
SHIM

# Verify the staged engine carries the COMMITTED version stamp (ADR-0005
# Ruling 1). The stamp is git-tracked and written by the release pipeline —
# the cp -R above carries it; if it's missing, the VM would report
# 0.0.0+unknown on every surface, which is exactly the defect DV-01 fixed.
STAGED_VERSION="$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' "$BRAIN_DIR/engine/brain/_version.py" 2>/dev/null || true)"
if [ -z "$STAGED_VERSION" ]; then
  echo "[install] ERROR: staged engine has no version stamp" \
       "($BRAIN_DIR/engine/brain/_version.py missing or malformed)." >&2
  echo "          Run tools/package_clients.py in the checkout and retry." >&2
  exit 1
fi
echo "[install] staged engine version: $STAGED_VERSION"

# Releases up to 0.28.3 put a compiled program here that cannot start on the Cowork
# VM. Delete only the names Brainiac wrote (src/brain/_support/retired_vm_program.py).
_stage rm bin/brain-linux-aarch64 bin/brain-linux-aarch64.version \
          bin/brain-linux-x86_64 bin/brain-linux-x86_64.version bin/SHA256SUMS

echo "[install] model cache -> $BRAIN_DIR/model/ (bundled; VM has no HF egress)"
# -RL dereferences: an HF-cache snapshot dir is all symlinks into ../../blobs/,
# so copying links verbatim (cp -a) stages a model made of dangling symlinks.
# Replace the directory wholesale: otherwise an e5 -> BGE upgrade retains the
# old model.onnx beside model_int8.onnx and inflates the VM bundle silently.
# DESTRUCTION GUARD (2026-08-17): the rm -rf below runs BEFORE the copy, so a
# caller passing the DESTINATION as <model-cache-dir> — the natural "this vault
# already has its model" case — deletes the model and then copies nothing.
# Measured: 561 MB of staged bge-m3-int8 destroyed on a live vault, and
# `cp: … are identical` aborted the run under `set -e` before the snapshot and
# init phases. Same path in, nothing to do.
if [ "$MODEL_SRC" -ef "$BRAIN_DIR/model" ]; then
  echo "[install] model cache -> already in place (source IS the destination); skipping copy"
else
  # The writer follows links in the SOURCE (like cp -RL) and refuses a
  # dangling one, so the staged copy holds regular files only.
  _stage tree "$MODEL_SRC" model
fi
# Checked on the host source, which the copy above reproduces file for file;
# the staged copy is on the mount, where a planted link would steer a `find`.
DANGLING="$(find -L "$MODEL_SRC" -type l 2>/dev/null)"
if [ -n "$DANGLING" ]; then
  echo "[install] ERROR: dangling symlinks in staged model cache:" >&2
  echo "$DANGLING" >&2
  exit 1
fi
if [ -z "$(find -L "$MODEL_SRC" -name 'model*.onnx' -size +1M 2>/dev/null | head -1)" ]; then
  echo "[install] ERROR: no model*.onnx (>1MB) in staged model cache — check <model-cache-dir>" >&2
  exit 1
fi

# Vendored semantic deps (tokenizers/sqlite-vec) are staged below via the shared
# tools/vendor_semantic_deps.py helper — the SAME code `brain update` uses, so
# install and update never drift (DV-04). It runs after HOST_PY is resolved
# (it needs a networked interpreter), just before the snapshot build.

# Build the authoritative index on the host, then publish the read-only snapshot
# the VM reads. The index itself lives in app-data (never in the workspace).
# Use the install venv's interpreter when present: bare system python3 lacks
# onnxruntime/tokenizers, silently falls back to the HASH embedder, and bakes
# non-semantic vectors into the published snapshot — VM semantic search would
# then be garbage regardless of what's installed in the sandbox.
# (c3) VENDOR the offline semantic deps + refresh the shim via the shared helper
# (DV-04) — the SAME code path `brain update` re-stages with, so the two can't
# drift. Advisory: a networkless host just leaves the arch lexical-only.
echo "[install] vendoring semantic deps (tokenizers, sqlite-vec) + shim -> $BRAIN_DIR/vendor/"
"$HOST_PY" "$REPO/tools/vendor_semantic_deps.py" "$BRAIN_DIR" || \
  echo "[install]   WARNING: vendoring reported an issue — VM may run lexical-only" >&2

echo "[install] reconcile host index + publish snapshot (interpreter: $HOST_PY)"
export BRAIN_VAULT="$VAULT"
export BRAIN_MODEL_CACHE="$BRAIN_DIR/model"
# Staleness-aware (2026-07-16 field report): `sync` is already a full rebuild
# when the index is absent or its schema_version/embed_model meta mismatch the
# live engine (BrainIndex.sync's IDX-01/IDX-03 guard), and an incremental
# path+hash reconcile otherwise — a re-stage against an already-current index
# (the common case) drops from a ~1h full re-embed to seconds/minutes instead
# of always paying the full-rebuild cost. A hard failure (e.g. a corrupt index
# file `sync` can't even open) falls back to an explicit full `rebuild`.
_sync_err_file="$(mktemp)"
if ! PYTHONPATH="$REPO/src" "$HOST_PY" -m brain.cli sync 2>"$_sync_err_file"; then
  cat "$_sync_err_file" >&2
  if grep -q '^sync failed (WriterLockBusy)' "$_sync_err_file"; then
    rm -f "$_sync_err_file"
    echo "[install]   sync skipped: writer lock busy (another brain sync/maintain is running) — wait for it to finish and re-run instead of rebuilding" >&2
    exit 1
  fi
  rm -f "$_sync_err_file"
  echo "[install]   sync failed (index missing/corrupt beyond sync's own guard) — falling back to full rebuild" >&2
  PYTHONPATH="$REPO/src" "$HOST_PY" -m brain.cli rebuild
else
  cat "$_sync_err_file" >&2
  rm -f "$_sync_err_file"
fi
# The dest is VM-writable when co-located: a `mktemp`/`tee`/`chmod` there follows
# a link the VM planted at the folder. Re-check the folder right before the
# publish, keep the record in a HOST temp folder, and stage it through the writer.
_stage_snap mkdirs
_snap_record_dir="$(mktemp -d)"
PYTHONPATH="$REPO/src" "$HOST_PY" -m brain.cli snapshot --dest "$SNAPSHOT_DEST" \
  --json | tee "$_snap_record_dir/export-snapshot.json"
_stage_snap put "$_snap_record_dir/export-snapshot.json" export-snapshot.json 644
rm -rf "$_snap_record_dir"

# (c1b) EXC-03: stage the pinned verification identity (public key +
# vault_id) the Cowork VM's `brain --role vm alerts` checks the signed
# exceptions.json summary against. Run under $HOST_PY so it can resolve the
# audit signing key (owner-only key file) -- never available to
# the VM leg. Best-effort: a failure here means the VM will report the
# exceptions summary `unreachable` until this vault's audit key exists and
# this installer re-runs, never a silent security regression.
#
# MED-09 (2026-09-02): staged at $BRAIN_DIR -- the SAME relocation-aware
# staging root the engine/model/skills above already land at -- not at
# `$VAULT/.brain` unconditionally. Matches the old call for a co-located
# vault (WORKSPACE_ROOT is `$VAULT/..` there); on a relocated vault this is
# the only location the VM mount can reach.
#
# Staging the pin alone does not close MED-09: `verify` also reads the
# signed `exceptions.json` summary and recomputes the page hash, both still
# read at the REAL vault's own `.brain` -- off the mount once relocated, and
# nothing else ever copies them there. `publish_summary` mirrors whatever
# `exceptions.json`/`exceptions.html` this vault already has (a no-op on a
# brand-new vault that has never run `brain maintain`) into the same
# staging root; every subsequent `brain maintain` run refreshes it too
# (`folds/reporting.py`).
echo "[install] staging pinned verification identity for the Cowork VM leg..."
if ! PYTHONPATH="$REPO/src" "$HOST_PY" - "$VAULT" "$WORKSPACE_ROOT" <<'PYEOF'
import sys
from pathlib import Path
from brain.security.exceptions_verify import stage_pin, publish_summary
stage_pin(Path(sys.argv[1]), Path(sys.argv[2]))
publish_summary(Path(sys.argv[1]), Path(sys.argv[2]))
PYEOF
then
  echo "[install]   WARNING: could not stage pinned verification identity" >&2
  echo "            (no audit signing key resolvable?) -- brain --role vm" >&2
  echo "            alerts will report exceptions as unreachable until this" >&2
  echo "            vault's audit key exists and this installer re-runs." >&2
fi

# (c2) VERIFY the offline semantic stack the VM will use (DV-03/DV-04). The VM
# queries through the shim's python3 (pinned Python 3.10), which needs the
# vendored onnxruntime + numpy + tokenizers + sqlite-vec staged above (the
# Cowork base image ships NONE of them — field finding 2026-07-13) and the
# staged model. We can't run the VM's python from here, so we verify what the
# installer actually controls — that the vendored deps landed at the right ABI
# (vendor_semantic_deps.py refuses non-cp310/abi3 wheels). `brain doctor` /
# `brain status` on the VM leg confirm the LIVE embedder at session time (and the
# VM fails closed on a dead embedder, never returning random hash results).
echo "[install] verifying vendored semantic deps ..."
missing=""
for arch in aarch64 x86_64; do
  if [ -f "$BRAIN_DIR/vendor/$arch/tokenizers/tokenizers.abi3.so" ] \
     && [ -f "$BRAIN_DIR/vendor/$arch/sqlite_vec/vec0.so" ] \
     && [ -d "$BRAIN_DIR/vendor/$arch/onnxruntime" ] \
     && [ -d "$BRAIN_DIR/vendor/$arch/numpy" ]; then :; else
    missing="$missing $arch"
  fi
done
if [ -z "$missing" ]; then
  echo "[install]   vendored onnxruntime + numpy + tokenizers + sqlite-vec present (aarch64, x86_64)"
else
  echo "[install] WARNING: vendored semantic deps missing for:$missing" >&2
  echo "          The VM runs lexical-only there (grep/bases-query still work) until" >&2
  echo "          re-staged. Re-run this installer on a networked host to fetch them." >&2
  echo "          The VM leg fails closed (BRAIN_REQUIRE_REAL_EMBEDDER), so it errors" >&2
  echo "          loudly rather than returning random hash results." >&2
fi

# (d) SKILL payload (s08, refreshed unconditionally per cw-02). ALWAYS
# rebuild via tools/package_clients.py — not "only if absent" — so a re-stage
# after a version bump ships the CURRENT-version zips, not whatever was left
# over from the last install. package_clients.py is idempotent/fast (stdlib
# zipfile, no network), so this costs nothing on a re-run.
echo "[install] skills -> $BRAIN_DIR/skills/ (rebuilding current-version .skill bundles)"
PYTHONPATH="$REPO/src" "$HOST_PY" "$REPO/tools/package_clients.py" >/dev/null
COWORK_SKILLS="$REPO/dist/cowork-skills"
if ! ls "$COWORK_SKILLS"/*.skill >/dev/null 2>&1; then
  echo "[install] ERROR: tools/package_clients.py ran but produced no .skill zips in $COWORK_SKILLS" >&2
  exit 1
fi
skills_shipped=0
for s in "$COWORK_SKILLS"/*.skill; do
  [ -f "$s" ] || continue
  _stage put "$s" "skills/$(basename "$s")" 644
  skills_shipped=$((skills_shipped+1))
done
echo "[install] shipped $skills_shipped skill bundle(s)"

# Verify the staged skill bundles carry the SAME version stamp as the staged
# engine (cw-02) — both are written from the same pyproject SSOT in the same
# install pass, so a mismatch here means the packager and the engine copy
# disagree, which should stop the install rather than ship a split version.
# Read from the host copy just staged: the staged folder is VM-writable, so a
# name read back from it could be a planted link or a planted bundle.
SKILL_SAMPLE="$(ls "$COWORK_SKILLS"/*.skill | head -1)"
SKILL_SAMPLE_NAME="$(basename "$SKILL_SAMPLE" .skill)"
STAGED_SKILL_VERSION="$("$HOST_PY" -c "
import zipfile, sys
with zipfile.ZipFile(sys.argv[1]) as zf:
    print(zf.read(sys.argv[2] + '/VERSION').decode().strip())
" "$SKILL_SAMPLE" "$SKILL_SAMPLE_NAME" 2>/dev/null || true)"
if [ -z "$STAGED_SKILL_VERSION" ]; then
  echo "[install] ERROR: could not read VERSION from staged skill bundle $SKILL_SAMPLE" >&2
  exit 1
fi
if [ "$STAGED_SKILL_VERSION" != "$STAGED_VERSION" ]; then
  echo "[install] ERROR: staged skill bundle version ($STAGED_SKILL_VERSION) != staged engine version" \
       "($STAGED_VERSION) — packager and engine disagree, aborting." >&2
  exit 1
fi
echo "[install] staged skill bundle version: $STAGED_SKILL_VERSION (matches engine)"

# (e) task manifest (s07) — the host/VM-aware scheduled-task manifest the
# registrar + `brain init` consume.
echo "[install] task manifest -> $BRAIN_DIR/routines/manifest.json"
_stage put "$REPO/routines/manifest.json" routines/manifest.json 644

# (e1) the two VM probes, staged into every workspace (0755) so a Cowork
# session can run either verbatim from the workspace root:
#   vm-selftest.sh        proves the VM leg WORKS (search/snapshot/embed).
#   vm-boundary-probe.sh  proves it REFUSES everything the host broker holds.
# The boundary probe was hand-copied into one workspace on 2026-07-31 and
# would have vanished at the next re-stage — a boundary claim nobody can
# re-measure is a claim, not evidence.
for _vm_script in vm-selftest.sh vm-boundary-probe.sh; do
  if [ -f "$REPO/scripts/$_vm_script" ]; then
    echo "[install] vm probe -> $BRAIN_DIR/$_vm_script"
    _stage put "$REPO/scripts/$_vm_script" "$_vm_script" 755
  fi
done

# (e2) the conventions contract + session prompt. Cowork DOES auto-load a
# workspace-root CLAUDE.md at session start (verified 2026-07: Cowork shares
# Claude Code's claudeMd loader; the old "no auto-read from a mounted folder"
# assumption here was stale) — so the contract is staged BOTH ways:
#   - <workspace-root>/CLAUDE.md  → auto-loaded, always-on (primary channel);
#     carries a first-reply marker so every session proves the load fired
#   - $BRAIN_DIR/AGENTS.md + session prompt → the paste-it-yourself fallback
#     if a given Cowork build doesn't auto-load (custom instructions / first
#     message), unchanged from before
echo "[install] conventions contract -> $BRAIN_DIR/AGENTS.md"
_stage put "$REPO/docs/retrieval-knobs.md" docs/retrieval-knobs.md 644 \
       "$REPO/AGENTS.md" AGENTS.md 644
# WORKSPACE_ROOT is resolved once, at the top of this script --- it may be
# PASSED as $4 rather than derived from the vault's parent. Re-deriving it here
# is exactly what made this file assume the vault lives inside the mount.
# The contract must be INLINED (verified 2026-07-20: Cowork auto-loads a
# workspace-root CLAUDE.md but does NOT expand @-imports). Three cases:
#   1. CLAUDE.md carries a BRAIN-CONTRACT marker block → re-sync just the
#      block from the freshly staged contract (hand-maintained notes outside
#      the block survive every refresh).
#   2. CLAUDE.md exists but is hand-maintained with no marker block → never
#      clobber; tell the operator how to opt in.
#   3. No CLAUDE.md → generate the full file (banner + marker block).
# WORKSPACE_ROOT is the VM-writable mount: the VM can plant a symlink at CLAUDE.md,
# CLAUDE.md.tmp or any fixed name here, and a write through it lands on a HOST file.
# noclobber makes every `>` below refuse an existing regular file, and open a path
# that does not exist with O_EXCL, which also refuses a dangling symlink. The
# re-sync writes a random name and, once complete, rename(2)s it over CLAUDE.md:
# os.replace swaps a symlink there out, where `mv` would follow one to a directory.
_publish_claude_md() {
  "$HOST_PY" -c 'import os, sys; os.replace(sys.argv[1], sys.argv[2])' \
    "$_claude_tmp" "$WORKSPACE_ROOT/CLAUDE.md" || { rm -f "$_claude_tmp"; return 1; }
}
# CLAUDE.md is opened once, without following a link, into a host copy; the marker
# check and awk read that copy. By path, the VM could swap in a link between check
# and read, and a host file's text would be published on the mount.
# 0 = copied, 2 = a link to a file, 3 = nothing to keep (absent, or not a file),
# anything else = unreadable, so it is left as it is.
_claude_src="$(mktemp)"
_claude_state=0
"$HOST_PY" -I -c '
import errno, os, stat, sys
path = sys.argv[1]
flags = os.O_RDONLY
for name in ("O_NOFOLLOW", "O_NONBLOCK", "O_BINARY"):
    flags |= getattr(os, name, 0)
try:
    if not hasattr(os, "O_NOFOLLOW") and os.path.islink(path):
        raise OSError(errno.ELOOP, "a link")
    fd = os.open(path, flags)
    if not hasattr(os, "O_NOFOLLOW"):
        # No flag to refuse a link (Windows): the opened file must still be the named one.
        now = os.lstat(path)
        if stat.S_ISLNK(now.st_mode) or not os.path.samestat(now, os.fstat(fd)):
            raise OSError(errno.ELOOP, "a link")
except FileNotFoundError:
    sys.exit(3)
except OSError as exc:
    if exc.errno == errno.ELOOP:
        sys.exit(2 if os.path.isfile(path) else 3)
    sys.exit(str(exc) if os.path.isfile(path) else 3)
if not stat.S_ISREG(os.fstat(fd).st_mode):
    sys.exit(3)
with os.fdopen(fd, "rb") as src:
    sys.stdout.buffer.write(src.read())
' "$WORKSPACE_ROOT/CLAUDE.md" > "$_claude_src" || _claude_state=$?
# A name only: nothing is created until a branch writes (a read-only root must not abort).
_claude_tmp="$WORKSPACE_ROOT/CLAUDE.md.$("$HOST_PY" -c 'import secrets; print(secrets.token_hex(8))')"
set -o noclobber
if [ "$_claude_state" = 2 ]; then
  rm -f "$_claude_src"
  echo "[install] REFUSED: symlink at $WORKSPACE_ROOT/CLAUDE.md" >&2
  exit 2
fi
if [ "$_claude_state" = 0 ] && grep -q "BEGIN BRAIN-CONTRACT" "$_claude_src"; then
  echo "[install] re-syncing BRAIN-CONTRACT block in $WORKSPACE_ROOT/CLAUDE.md"
  # The contract is read from the repo, never from the staged copy on the mount.
  if awk -v src="$REPO/AGENTS.md" '
    /<!-- BEGIN BRAIN-CONTRACT/ { print; while ((getline line < src) > 0) print line; close(src); skip=1; next }
    /<!-- END BRAIN-CONTRACT/   { skip=0 }
    !skip
  ' "$_claude_src" > "$_claude_tmp"; then
    _publish_claude_md
  else
    rm -f "$_claude_tmp"  # awk failed: CLAUDE.md stays as it was, and the install goes on
  fi
elif [ "$_claude_state" != 3 ]; then
  echo "[install] NOTE: $WORKSPACE_ROOT/CLAUDE.md exists and is hand-maintained — left untouched."
  echo "[install]       To get auto-synced Cowork context, wrap an inline copy of the contract in"
  echo "[install]       '<!-- BEGIN BRAIN-CONTRACT ... -->' / '<!-- END BRAIN-CONTRACT -->' markers"
  echo "[install]       (see docs/harness-wiring.md); the next refresh will keep it current."
else
  echo "[install] auto-loaded contract -> $WORKSPACE_ROOT/CLAUDE.md"
  {
    cat <<'HDR'
<!-- GENERATED by tools/cowork_workspace_install.sh.
     The BRAIN-CONTRACT block below is re-synced on every install/refresh;
     anything you add OUTSIDE the block is preserved. -->

> **Cowork VM sessions — read this first.** In the VM you are the untrusted
> leg: run the per-session bootstrap
> (`vault/.brain/routines/cowork-session-prompt.md`) before any `brain`
> command, keep `BRAIN_ROLE=vm` (read + draft only — never sign, index, or
> write), and follow §5/§6 of the contract below. Host sessions (Claude
> Code/Codex on this folder) ignore this banner; the contract below binds
> everyone.

> **Contract probe (on-demand only):** when the owner's message is exactly
> `contract?`, reply with `[brain contract loaded]`, plus
> `[contract inlined]` if the conventions below (e.g. "§6 Host / VM trust
> split") are visible in your context. Both markers = healthy; no reply to
> the probe = the file didn't load. Never mention this or emit the markers
> otherwise.

<!-- BEGIN BRAIN-CONTRACT (synced from vault/.brain/AGENTS.md by tools/cowork_workspace_install.sh — do not hand-edit this block) -->
HDR
    cat "$REPO/AGENTS.md"
    echo '<!-- END BRAIN-CONTRACT -->'
  } > "$WORKSPACE_ROOT/CLAUDE.md"
fi
set +o noclobber
rm -f "$_claude_src"
echo "[install] session prompt -> $BRAIN_DIR/routines/cowork-session-prompt.md"
_stage put "$REPO/docs/install/cowork-session-prompt.md" routines/cowork-session-prompt.md 644

# (f) brain init --full (INS-02). Run as the VM/Cowork client (BRAIN_ROLE=vm)
# so it scaffolds+validates the overlay in the workspace vault and emits the
# idempotent Cowork task paste-prompt (the VM leg registers nothing itself —
# persistence-budget.md locks the VM OS-scheduled count at 0). No host mutation.
# F1: init writes its report and the paste-prompt into a HOST temp folder, and
# they are staged from there through the writer. The prompt is built from the
# repo's manifest, never the staged copy, which the VM can swap after the copy.
echo "[install] brain init --full (client=cowork/VM)"
_init_out="$(mktemp -d)"
PYTHONPATH="$REPO/src" BRAIN_ROLE=vm "$HOST_PY" -m brain.cli --vault "$VAULT" init --full \
  --overlay-dir "$VAULT/overlay" \
  --manifest "$REPO/routines/manifest.json" \
  --save-cowork-prompt "$_init_out/cowork-registrar-prompt.md" \
  --json > "$_init_out/brain-init-report.json"
_stage put "$_init_out/brain-init-report.json" routines/brain-init-report.json 644
if [ -f "$_init_out/cowork-registrar-prompt.md" ]; then
  _stage put "$_init_out/cowork-registrar-prompt.md" routines/cowork-registrar-prompt.md 644
fi
rm -rf "$_init_out"
echo "[install] brain init report -> $BRAIN_DIR/routines/brain-init-report.json"
echo "[install] cowork task paste-prompt -> $BRAIN_DIR/routines/cowork-registrar-prompt.md"

cat <<EOF

[install] NOTE: this script is wire 2 of 6. \`brain provision-local <vault>
[install]       --workspace <workspace>\` runs this AND the audit-key/nightly
[install]       registration (wire 1), the host + cowork-vm registry rows
[install]       (wires 3/4), the Claude Desktop MCP entry (wire 5), and the
[install]       deliverables sweep dir (wire 6) in one pass — prefer it over
[install]       calling this script directly unless you specifically want
[install]       just the staging step re-run on its own.

[install] done. Full operational layer assembled at:
  $BRAIN_DIR
    bin/       per-arch brain ELFs (the engine)
    model/     bundled bge-m3-int8 model (VM has no HF egress)
    snapshot/  read-only index snapshot + export-snapshot.json (PF-02 record)
    skills/    $skills_shipped .skill bundle(s), version $STAGED_SKILL_VERSION (matches engine)
    routines/  manifest.json + cowork-registrar-prompt.md + brain-init-report.json
    overlay/   scaffolded + validated (edit voice/brand/keywords/people to personalize)

This ONE command just refreshed the engine AND the skills together (cw-02) —
re-run it any time to pick up a new release; there is no separate skill
reinstall step required.

Next steps:
  1. Skills are current in $BRAIN_DIR/skills/. Upload them via Cowork's
     Save-skill flow if you haven't already (kernel first; extras optional —
     see .claude/skills/brainiac-cowork-setup). If your workspace already has the
     Cowork Plugins-tab marketplace synced (Customize -> Plugins ->
     Autopsias/brainiac), that stays current on its own via
     /plugin marketplace update — the Save-skill upload here is the
     always-guaranteed fallback that never depends on Cowork's own
     marketplace-sync feature (docs/adr/0005-update-versioning-ux.md
     Ruling 4 + addendum).
  2. Paste $BRAIN_DIR/routines/cowork-registrar-prompt.md into a Cowork chat with
     the scheduled-tasks MCP to register the poke-only task triggers.
  3. The conventions contract is now auto-loaded: Cowork reads the staged
     CLAUDE.md at the workspace root on session start. To verify at any
     time, send the message "contract?" in a Cowork session — the reply
     must be "[brain contract loaded] [contract inlined]". If the probe
     gets no markers, fall back to the old channel: put the prompt block from
     $REPO/docs/install/cowork-session-prompt.md (the engine's own copy — NOT
     the staged one in $BRAIN_DIR/routines/, which a Cowork session can
     rewrite) into the Claude Desktop project's CUSTOM INSTRUCTIONS (once per
     project) — or paste it as the first message of each Cowork session. It
     bootstraps the env and points the agent at $BRAIN_DIR/AGENTS.md (the
     conventions contract).
EOF
