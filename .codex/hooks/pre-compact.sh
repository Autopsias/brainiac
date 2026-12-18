#!/usr/bin/env bash
# Claude Code PreCompact hook — MEM-02 (ADR-0003 Ruling 4, session s07).
#
# Appends a checkpoint marker to the live session handoff before context
# compaction, so a resumed session can see that compaction happened mid-flight.
#
# Ported from the reference vault's pre-compact.sh (sha256
# 8c6e59990127b29f2eb12b13e30b1792ed195c6d0f6ab808898894fcedf27026 —
# ADR-0003 Appendix B), adapted: vault root resolved dynamically
# ($BRAIN_VAULT > $CLAUDE_PROJECT_DIR/vault) instead of a hardcoded path.
set -e
if [ -n "${CLAUDE_PROJECT_DIR:-}" ]; then
  PROJECT_DIR="$CLAUDE_PROJECT_DIR"
elif command -v git >/dev/null 2>&1 && _GIT_TOP=$(git rev-parse --show-toplevel 2>/dev/null) && [ -n "$_GIT_TOP" ]; then
  PROJECT_DIR="$_GIT_TOP"
else
  PROJECT_DIR="$(pwd)"
fi
VAULT_DIR="${BRAIN_VAULT:-$PROJECT_DIR/vault}"
TS="$(date -u +%Y-%m-%dT%H:%MZ)"

# Keep ONE marker: drop earlier checkpoint lines (and the blank line each
# older version wrote before it), then append the new one. Appending forever
# left a handoff of 19 markers and no state (2026-10-17). memory_files.py does
# it through pinned folders and a renamed temp file, never by path: the Cowork
# VM can plant a link at handoff.md or its temp name (security finding F7).
_HOOK_DIR=${BASH_SOURCE[0]%/*}
[ "$_HOOK_DIR" != "${BASH_SOURCE[0]}" ] || _HOOK_DIR=.
python3 -I "$_HOOK_DIR/memory_files.py" pre-compact "$VAULT_DIR" "$TS" \
  || echo "pre-compact.sh: the checkpoint marker was not written" >&2
exit 0
