#!/usr/bin/env python3
"""
PreToolUse guardrail: never switch branches in the MAIN checkout.

Fires before every Bash tool call in Claude Code CLI.

WHY: the main checkout holds another session's files and is the tree the
nightly runs its code from. `git switch <branch>` / `git checkout <branch>` /
`git checkout -b` there silently changes both. Code fixes start with
`git worktree add`; switching branches inside a linked worktree is fine.

RULE: block when a command segment switches branch (git switch ..., git
checkout <branch|ref>, git checkout -b/-B/--orphan/--detach/-) AND, in the
directory that segment runs in, `git rev-parse --git-dir` equals
`--git-common-dir` (that is the main checkout, not a linked worktree).

NOT blocked: `git checkout -- <file>`, `git checkout <sha> -- path`,
`git checkout <existing-file>`, `git switch` in a worktree, `git worktree add`,
and anything the hook cannot parse. Conservative: when in doubt -> ALLOW.
This guard is a tripwire over known command forms, not a shell parser.

Exit 0 = allow (silent).  Exit 2 = block (stderr shown to the agent).

Registered in .claude/settings.json PreToolUse["Bash"].
"""

import json
import os
import re
import shlex
import subprocess
import sys

_SPLIT = re.compile(r"&&|\|\||[;|\n&]")
_GIT_GLOBAL_WITH_ARG = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})
_SWITCHING_FLAGS = frozenset({"-b", "-B", "--orphan", "--detach", "-d"})
_WRAPPERS = frozenset({"sudo", "env", "command", "time"})
_COMMIT_HEAD = re.compile(r"(?:^|&&|\|\||[;|\n&])\s*(?:(?:[A-Za-z_]\w*=\S+\s+|(?:sudo|env|command|time)\s+)*)(?:\S*/)?git\b(?P<opts>[^;&|\n]*?)\bcommit\b")
_COMMIT_MSG_FLAG = re.compile(r"(?:^|\s)(?:-m|--message)(?:\s+|=)")
_QUOTED_STR = re.compile(r'"(?:\\.|[^"\\])*"|\'[^\']*\'')

_DENY = """\
GUARDRAIL: branch switch in the MAIN checkout blocked.

Another session's files live in the main checkout and the nightly runs its
code. Do not change its branch. Work in a worktree instead:

  git worktree add ../<name> -b <branch> origin/main

(`git switch` / `git checkout <branch>` inside a worktree is fine, and so are
`git checkout -- <file>` and `git checkout <sha> -- <path>`.)

Hook: .claude/hooks/block-main-checkout-branch-switch.py
"""


def _git(cwd: str, *args: str, git_dir: str | None = None) -> str | None:
    cmd = ["git", "--git-dir", git_dir, *args] if git_dir else ["git", "-C", cwd, *args]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def _is_main_checkout(cwd: str, git_dir: str | None = None) -> bool:
    out = _git(cwd, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir",
               git_dir=git_dir)
    if not out:
        return False                    # not a repo / git failed -> ALLOW
    lines = out.splitlines()
    return len(lines) == 2 and os.path.realpath(lines[0]) == os.path.realpath(lines[1])


def _unique_remote_branch(target: str, cwd: str, git_dir: str | None = None) -> bool:
    out = _git(cwd, "for-each-ref", "--format=%(refname)", "refs/remotes/", git_dir=git_dir)
    if not out:
        return False
    matches = [
        ref for ref in out.splitlines()
        if len(parts := ref.split("/", 3)) == 4 and parts[3] == target
    ]
    return len(matches) == 1


def _checkout_switches(args: list[str], cwd: str, git_dir: str | None = None) -> bool:
    if "--" in args:
        return False                    # path-restore form
    if any(a in _SWITCHING_FLAGS or a.startswith(("-b", "-B")) for a in args) or "-" in args:
        return True
    positional = [a for a in args if not a.startswith("-")]
    if not positional:
        return False
    target = positional[0]
    for ref in (f"refs/heads/{target}", f"refs/remotes/{target}"):
        if _git(cwd, "rev-parse", "--verify", "--quiet", ref, git_dir=git_dir) is not None:
            return True
    if _unique_remote_branch(target, cwd, git_dir=git_dir):
        return True
    if os.path.exists(os.path.join(cwd, target)):
        return False                    # a file/dir: path restore
    # sha / tag / other ref -> detached switch; unknown -> ALLOW (maybe a pathspec)
    return _git(cwd, "rev-parse", "--verify", "--quiet", f"{target}^{{commit}}",
                git_dir=git_dir) is not None


def _resolve_path(cwd: str, value: str) -> str:
    return os.path.normpath(os.path.join(cwd, os.path.expanduser(value)))


def _parse_git_globals(tokens: list[str], i: int, cwd: str) -> tuple[int, str, str | None]:
    git_dir: str | None = None
    while i < len(tokens) and tokens[i].startswith("-"):
        tok = tokens[i]
        if tok == "-C" and i + 1 < len(tokens):
            cwd = _resolve_path(cwd, tokens[i + 1])
        elif tok == "--git-dir" and i + 1 < len(tokens):
            git_dir = _resolve_path(cwd, tokens[i + 1])
        elif tok.startswith("--git-dir="):
            git_dir = _resolve_path(cwd, tok.split("=", 1)[1])
        i += 2 if tok in _GIT_GLOBAL_WITH_ARG else 1
    return i, cwd, git_dir


def _segment_switch(tokens: list[str], cwd: str) -> tuple[bool, str, str | None]:
    """(switches, cwd_git_runs_in, git_dir) for one simple command's tokens."""
    i = 0
    while i < len(tokens) and (re.match(r"^[A-Za-z_]\w*=", tokens[i]) or tokens[i] in _WRAPPERS):
        i += 1
    if i >= len(tokens):
        return False, cwd, None
    cmd_name = tokens[i].rsplit("/", 1)[-1]
    if cmd_name == "gh":
        rest = tokens[i + 1:]
        if len(rest) >= 2 and rest[0] == "pr" and rest[1] == "checkout":
            return not (set(rest[2:]) & {"-h", "--help"}), cwd, None
        return False, cwd, None
    if cmd_name != "git":
        return False, cwd, None
    i, cwd, git_dir = _parse_git_globals(tokens, i + 1, cwd)
    if i >= len(tokens):
        return False, cwd, git_dir
    sub, args = tokens[i], tokens[i + 1:]
    if sub == "switch":
        return not (set(args) & {"-h", "--help"}), cwd, git_dir
    if sub == "checkout":
        return _checkout_switches(args, cwd, git_dir=git_dir), cwd, git_dir
    return False, cwd, git_dir


def _mask_git_commit_messages(cmd: str) -> str:
    """Replace quoted `-m`/`--message` bodies of `git commit` with spaces before `_SPLIT`."""
    if "commit" not in cmd:
        return cmd
    chars = list(cmd)
    for m in _COMMIT_HEAD.finditer(cmd):
        pos = m.end()
        while pos < len(cmd):
            if cmd[pos] in ";|\n&":
                break
            flag = _COMMIT_MSG_FLAG.match(cmd, pos)
            if flag:
                qm = _QUOTED_STR.match(cmd, flag.end())
                if qm:
                    for k in range(qm.start() + 1, qm.end() - 1):
                        chars[k] = " "
                    pos = qm.end()
                    continue
            pos += 1
    return "".join(chars)


def _blocked(cmd: str, cwd: str) -> bool:
    if "git" not in cmd and "gh" not in cmd:
        return False
    cur = cwd
    for seg in _SPLIT.split(_mask_git_commit_messages(cmd)):
        try:
            tokens = shlex.split(seg.strip().lstrip("("))
        except ValueError:
            continue
        if not tokens:
            continue
        if tokens[0] == "cd" and len(tokens) > 1:
            cur = _resolve_path(cur, tokens[1])
            continue
        switches, run_cwd, git_dir = _segment_switch(tokens, cur)
        if switches and _is_main_checkout(run_cwd, git_dir=git_dir):
            return True
    return False


def main() -> None:
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
    except (json.JSONDecodeError, ValueError):
        sys.exit(0)
    if data.get("tool_name") != "Bash":
        sys.exit(0)
    cmd = (data.get("tool_input") or {}).get("command", "")
    if not cmd or not cmd.strip():
        sys.exit(0)
    cwd = data.get("cwd") or os.getcwd()
    if _blocked(cmd, cwd):
        sys.stderr.write(_DENY)
        sys.exit(2)
    sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:               # fail-open on the hook's OWN bug  # noqa: BLE001 — hook must fail open: exits 0 so its own crash allows the command
        sys.exit(0)
