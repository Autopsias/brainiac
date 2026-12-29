#!/bin/bash
# SEC-07 PreToolUse egress guard — thin POSIX launcher for `brain.egress_guard`.
# Preserves ~/.claude/hooks/brainiac-egress-guard.sh compatibility and .engine
# pin hardening without trusting the inherited $PATH.
set -uo pipefail
PATH=/usr/bin:/bin:/usr/sbin:/sbin; export PATH
_self="$0"
case "$_self" in */*) : ;; *) _self="./$_self" ;; esac
_pin="${_self%.sh}.engine"
_pypin="${_self%.sh}.python"
_brain=""
if [ -r "$_pin" ]; then
  IFS= read -r _brain < "$_pin" || _brain=""
  case "$_brain" in /*) : ;; *) _brain="" ;; esac
  if [ -z "$_brain" ] || [ ! -x "$_brain" ]; then
    printf '%s\n' \
      "brainiac-egress-guard: the PINNED engine named in $_pin is missing or not executable — REFUSING, fail-closed." >&2
    exit 2
  fi
elif [ -x "$HOME/.brainiac/venv/bin/brain" ]; then
  _brain="$HOME/.brainiac/venv/bin/brain"
else
  for _c in "$HOME/.local/bin/brain" /usr/local/bin/brain /opt/homebrew/bin/brain /usr/bin/brain; do
    if [ -x "$_c" ]; then _brain="$_c"; break; fi
  done
fi
[ -n "$_brain" ] || exit 0
# One start per candidate. Python answers 0 (allow) or 2 (refuse) only after the guard
# module is loaded, and reads the call only then. Any other status means "not this
# Python": the call is still unread, so the next candidate can take it. A guard that is
# killed after it read the call leaves an empty one, and an empty call is refused.
_try() {
  [ -n "$1" ] && [ -x "$1" ] || return 0
  "$1" -I -c '
import sys
try:
    from brain.egress_guard import main
except (ModuleNotFoundError, SystemExit):
    sys.exit(3)
try:
    verdict = main(sys.argv[-2:])
except BaseException:
    verdict = None
# Only the integers 0 and 2 are verdicts: None and False would also exit 0.
if type(verdict) is not int or verdict not in (0, 2):
    print("brainiac-egress-guard: the guard gave no verdict — REFUSING, fail-closed.", file=sys.stderr)
    verdict = 2
sys.exit(verdict)' --script-path "$_self"
  case $? in 0) exit 0 ;; 2) exit 2 ;; esac
}
if [ -r "$_pypin" ]; then
  IFS= read -r _py < "$_pypin" || _py=""
  case "$_py" in /*) _try "$_py" ;; esac
fi
for _c in "${_brain%/*}/python3" "${_brain%/*}/python" "$HOME/.brainiac/venv/bin/python3" \
          /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
  _try "$_c"
done
printf '%s\n' "brainiac-egress-guard: no usable Python interpreter — REFUSING, fail-closed." >&2
exit 2
