#!/usr/bin/env python3
"""
PreToolUse guardrail: block recursive bash scans over the vault root.

Fires before every Bash tool call in Claude Code CLI.

WHY: bash `find <vault-root>` / `grep -r` over vault content (which now
includes ``.brain/model`` and ``.brain/engine`` — a bundled ONNX model +
engine copy) can stall and lock the next shell call. This hook is the
deterministic backstop; the Grep/Glob TOOLS are DOM-level fast and never
stall, so this hook steers the agent to those instead of prose alone.

Ported from the reference vault's block-vault-recursive-scan.py (sha256
69c34dc0e5a47cfa5b72238fabc173690832a748c2a047c96c25d27128778ce6 —
ADR-0003 Appendix B, session s07). Adapted:
  - VAULT_ROOTS is resolved dynamically at runtime ($BRAIN_VAULT env var,
    else "$CLAUDE_PROJECT_DIR/vault", else "<tool-call cwd>/vault") instead
    of a hardcoded absolute path — this kernel repo ships to many
    vaults, not one.
  - the Obsidian-plugins carve-out is dropped (no Obsidian in this substrate).
  - the denial message points at this repo's docs instead of a
    reference-vault-only rule file.
The single-simple-command detection, grep/find argument parsing, and the
conservative "when in doubt, ALLOW" design are otherwise unchanged — that
logic is already hardened by three prior reference-vault regressions.

DESIGN — NARROW, single-simple-command only:

  Governing principle: CONSERVATIVE. A rare MISS is acceptable; a
  FALSE-BLOCK of a benign command is the worst outcome. When in doubt -> ALLOW.
  This guard is a tripwire over known command forms, not a shell parser.

  1. Bail to ALLOW on ANY shell complexity: a pipe `|`, `&&`/`||`/`&`, `;`, a
     newline, command substitution `$(...)` or backticks, a leading subshell
     `(`, process substitution `<(`/`>(`, or a leading `cd`.
  2. shlex.split the now-simple command. If it raises -> ALLOW.
  3. Only inspect `grep`/`egrep`/`fgrep`/`zgrep`/... and `find` as the
     command word. Anything else (including `python ... rglob`) -> ALLOW.
  4. grep: deny only a clean recursive grep whose path operand(s) are inside
     the vault (or absent -> cwd=vault). Ambiguous combined flag -> ALLOW.
  5. find: deny only when a search root resolves inside the vault (or
     absent -> cwd=vault). Non-vault root -> ALLOW.

KNOWN LIMITATIONS (accepted, conservative-by-design -- a miss beats a false-block):
  - Compound/pipelined/subshell/`cd`/command-substitution forms are out of
    scope (ALLOW).
  - A search root written AFTER a predicate in non-standard order collapses
    to the cwd default.
  - `python ... rglob` over the vault is not inspected (ALLOW; rare).

Exit 0 = allow (silent).  Exit 2 = block (stderr shown to the agent).

Registered in .claude/settings.json PreToolUse["Bash"].
"""

import fnmatch
import json
import os
import re
import shlex
import sys
from typing import NamedTuple

# Any of these in the raw command means "not a single simple command" -> ALLOW.
_COMPLEXITY = ("|", "&", ";", "\n", "$(", "`", "<(", ">(")
_TRAILING_STDERR_REDIR = re.compile(r"\s+2>(?:&1|/dev/null)\s*$")

# Leading words that precede the real command word (env, sudo, wrappers).
_SKIP_LEADING = frozenset({"sudo", "time", "nice", "env", "command", "builtin", "exec", "\\"})

# grep aliases treated as a grep command.
_GREP_CMDS = frozenset({"grep", "egrep", "fgrep", "rgrep", "bzgrep", "zgrep", "xzgrep"})

# grep short flags that CONSUME the next token (so a combined cluster holding
# one of these is ambiguous -> ALLOW rather than risk mis-splitting pattern/path).
_GREP_ARG_SHORT = frozenset({"A", "B", "C", "m", "e", "f", "d", "D"})

# Long grep flags that are self-contained booleans (no next-token consumption).
_GREP_BOOL_LONG = frozenset(
    {
        "--recursive", "--dereference-recursive", "--line-number",
        "--no-filename", "--with-filename", "--files-with-matches",
        "--files-without-match", "--ignore-case", "--invert-match",
        "--word-regexp", "--line-regexp", "--count", "--null", "--byte-offset",
        "--extended-regexp", "--fixed-strings", "--basic-regexp",
        "--perl-regexp", "--only-matching", "--no-messages", "--text",
        "--quiet", "--silent",
    }
)

# find global options that PRECEDE the search roots (bare, no argument).
_FIND_GLOBAL_BARE = frozenset({"-H", "-L", "-P", "-E", "-X", "-d", "-s", "-x"})
_FIND_PREDICATE_BREAK = frozenset({"!", "(", ")", "-o", "-a", "-and", "-or", "-not", r"\(", r"\)", ","})
_FIND_PATH_PREDS = frozenset({"-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename"})
_FIND_REGEX_PREDS = frozenset({"-regex", "-iregex"})
_FIND_INFO_FLAGS = frozenset({"--help", "--version", "-help", "-version"})
_FIND_DEPTH_FLAGS = frozenset({"-depth", "-d", "-delete"})
_FIND_EXEC_PREDS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
_FIND_ZERO_ARG_TRUE = frozenset({
    "-print", "-print0", "-printx", "-ls", "-true", "-mount", "-xdev",
    "-daystart", "-follow", "-noleaf", "-warn", "-nowarn",
    "-ignore_readdir_race", "-noignore_readdir_race", "-xautofs",
})
_FIND_ZERO_ARG_UNKNOWN = frozenset({
    "-empty", "-readable", "-writable", "-executable",
    "-nogroup", "-nouser", "-sparse", "-acl", "-xattr",
})
_FIND_ONE_ARG_TRUE = frozenset({"-fprint", "-fprint0", "-fls", "-printf"})
_FIND_ONE_ARG_UNKNOWN = frozenset({
    "-amin", "-anewer", "-atime", "-Bmin", "-Bnewer", "-Btime",
    "-cmin", "-cnewer", "-ctime", "-context", "-flags", "-fstype",
    "-gid", "-group", "-ilname", "-inum", "-links", "-lname",
    "-mmin", "-mnewer", "-mtime", "-newer", "-perm", "-size",
    "-uid", "-used", "-user", "-xattrname",
})
_FIND_TWO_ARG_TRUE = frozenset({"-fprintf"})
_FIND_INT_TEST = re.compile(r"^[+-]?\d+$")
_FIND_NEWER_XY = re.compile(r"^-newer[aBcm][aBcmt]$")
_FIND_REGEX_TYPES = {
    "emacs": "emacs", "posix-awk": "ere", "awk": "ere", "gnu-awk": "ere",
    "posix-egrep": "ere", "egrep": "ere", "posix-extended": "ere",
    "posix-basic": "bre", "posix-minimal-basic": "bre", "sed": "bre", "ed": "bre",
}
_EMACS_UNSUPPORTED_ESCAPES = frozenset({"<", ">", "`", "'", "s", "S", "d", "D", "A", "Z"})
_POSIX_PCRE_ESCAPES = frozenset({"A", "b", "B", "d", "D", "s", "S", "w", "W", "Z"})
_REGEX_UNIVERSAL_TAILS = (
    "([^/]+)", "([^/]*)", "(.+)", "(.*)", "[^/]+", "[^/]*", ".+", ".*",
)

# A token (POST-shlex) that is a redirect operator -- possibly with the target
# attached (`>/tmp/out`, `2>>log`) or detached (`<` `...`).
_REDIRECT_TOK = re.compile(r"^([0-9]*&?>>?|<<?<?)(.*)$")

_DENY = """\
GUARDRAIL: recursive scan over the vault root blocked.

Use the Grep TOOL (content search) or Glob TOOL (path/name discovery)
instead. These are DOM-level fast and never stall.

bash find/grep -r over the vault (which includes .brain/model + .brain/engine)
can stall and lock the next shell call.

  Grep tool  -> content search across vault files (multiline: true for cross-paragraph)
  Glob tool  -> file path/name discovery

If your target is OUTSIDE the vault, this hook should not have fired -- re-run
naming the explicit non-vault path.

Hook: .claude/hooks/block-vault-recursive-scan.py
Docs: docs/session-memory.md
"""


# -- vault-root resolution ----------------------------------------------------

def _vault_roots(cwd: str) -> tuple[str, ...]:
    """Resolve vault root(s): $BRAIN_VAULT > $CLAUDE_PROJECT_DIR/vault > cwd/vault."""
    roots = []
    if env_vault := os.environ.get("BRAIN_VAULT"):
        roots.append(os.path.normpath(os.path.expanduser(env_vault)))
    if proj := os.environ.get("CLAUDE_PROJECT_DIR"):
        roots.append(os.path.normpath(os.path.join(os.path.expanduser(proj), "vault")))
    roots.append(os.path.normpath(os.path.join(cwd, "vault")))
    return tuple(dict.fromkeys(roots))


# -- path helpers --------------------------------------------------------------

def _drop_redirects(tokens: list[str]) -> list[str]:
    """Remove redirect operators + targets from a shlex'd token list."""
    out: list[str] = []
    skip_next = False
    for t in tokens:
        if skip_next:
            skip_next = False
            continue
        if m := _REDIRECT_TOK.match(t):
            skip_next = not m.group(2)
            continue
        out.append(t)
    return out


def _resolve(path: str, cwd: str) -> str:
    """Resolve a (possibly relative / dot) path to a normalised absolute path."""
    p = path or "."
    return os.path.normpath(p if os.path.isabs(p) else os.path.join(cwd, p))


def _under(abs_path: str, root: str) -> bool:
    prefix = root if root.endswith(os.sep) else root + os.sep
    return abs_path == root or abs_path.startswith(prefix)


def _dir_chain(tgt: str, abs_t: str, vault_root: str) -> list[tuple[int, str, str, str]]:
    """Return (depth, cli_path, basename, abs_path) steps from tgt down to vault_root.

    When abs_t is already inside or equal to vault_root, returns only depth 0.
    """
    tgt_cli = tgt or "."
    tgt_clean = "/" if tgt_cli == "/" else (tgt_cli.rstrip("/") or ".")
    base0 = os.path.basename(tgt_clean) or tgt_clean
    chain: list[tuple[int, str, str, str]] = [(0, tgt_cli, base0, abs_t)]
    if abs_t == vault_root or _under(abs_t, vault_root):
        return chain
    parts = os.path.relpath(vault_root, abs_t).split(os.sep)
    prefix = "" if tgt_clean == "/" else tgt_clean
    cur_abs = abs_t
    for depth, part in enumerate(parts, start=1):
        cur_abs = os.path.join(cur_abs, part)
        chain.append((depth, f"{prefix}/{'/'.join(parts[:depth])}", part, cur_abs))
    return chain


def _target_reaches_vault(abs_t: str, vault_root: str) -> bool:
    return _under(abs_t, vault_root) or (_under(vault_root, abs_t) and os.path.isdir(vault_root))


# -- grep -----------------------------------------------------------------------

def _grep_flag_kind(tok: str) -> str | None:
    """Classify one FLAG token: 'info', 'recursive', 'plain', 'ambiguous', or None."""
    if tok in ("--help", "--version"):
        return "info"
    if tok.startswith("--"):
        base = tok.split("=", 1)[0]
        if base in ("--recursive", "--dereference-recursive") or tok == "--directories=recurse":
            return "recursive"
        if "=" in tok or base in _GREP_BOOL_LONG:
            return "plain"
        return "ambiguous"          # unknown bare long flag -> ambiguous -> ALLOW
    if tok.startswith("-") and len(tok) > 1:
        letters = tok[1:]
        if "V" in letters:
            return "info"
        if any(c in _GREP_ARG_SHORT for c in letters):
            return "ambiguous"      # arg-taking letter in cluster -> ambiguous -> ALLOW
        return "recursive" if ("r" in letters or "R" in letters) else "plain"
    return None                     # operand, not a flag


def _apply_grep_plain(
    tok: str, recursive: bool, pattern_seen: bool, excluded_dirs: set[str]
) -> tuple[bool, bool]:
    if tok in ("--directories=skip", "--directories=read"):
        return False, pattern_seen
    if tok.startswith(("--regexp=", "--file=")):
        return recursive, True
    if tok.startswith("--exclude-dir="):
        excluded_dirs.add(tok.split("=", 1)[1])
    return recursive, pattern_seen


def _parse_grep_args(
    args: list[str], *, implicitly_recursive: bool = False
) -> tuple[bool, bool, list[str], frozenset[str]] | None:
    """Parse grep args into (recursive, pattern_seen, paths, excluded_dirs), or None."""
    recursive, pattern_seen, end_opts = implicitly_recursive, False, False
    paths: list[str] = []
    excluded_dirs: set[str] = set()
    i = 0
    while i < len(args):
        tok = args[i]
        i += 1
        if not end_opts and tok == "--":
            end_opts = True
            continue
        if not end_opts and tok == "--exclude-dir":
            if i >= len(args):
                return None
            excluded_dirs.add(args[i])
            i += 1
            continue
        kind = None if end_opts else _grep_flag_kind(tok)
        if kind in ("ambiguous", "info"):
            return None
        if kind == "recursive":
            recursive = True
            continue
        if kind == "plain":
            recursive, pattern_seen = _apply_grep_plain(tok, recursive, pattern_seen, excluded_dirs)
            continue
        if pattern_seen:
            paths.append(tok)
        else:
            pattern_seen = True
    return recursive, pattern_seen, paths, frozenset(excluded_dirs)


def _grep_excludes_vault(tgt: str, abs_t: str, vault_root: str, excluded_dirs: frozenset[str]) -> bool:
    if not excluded_dirs:
        return False
    return any(
        pat and fnmatch.fnmatchcase(cli_path if "/" in pat else name, pat)
        for _, cli_path, name, _ in _dir_chain(tgt, abs_t, vault_root)
        for pat in excluded_dirs
    )


def _check_grep(args: list[str], cwd: str, vault_roots: tuple[str, ...], *, implicitly_recursive: bool = False) -> tuple[bool, str]:
    """Deny only a CLEAN recursive grep whose path operand(s) touch the vault."""
    parsed = _parse_grep_args(args, implicitly_recursive=implicitly_recursive)
    if parsed is None:
        return False, ""
    recursive, pattern_seen, paths, excluded_dirs = parsed
    if not recursive or not pattern_seen:
        return False, ""
    for tgt in (paths or ["."]):
        abs_t = _resolve(tgt, cwd)
        for r in vault_roots:
            if _target_reaches_vault(abs_t, r) and not _grep_excludes_vault(tgt, abs_t, r, excluded_dirs):
                return True, f"recursive grep over vault path '{tgt}' (can stall + lock the next shell call)"
    return False, ""


# -- find -------------------------------------------------------------------------

class _FindParseError(Exception):
    pass


class _FindParsed(NamedTuple):
    expr: tuple | None
    is_info: bool
    depth_first: bool
    has_files0_from: bool
    mindepth: int
    maxdepth: int | None


class _FindNode(NamedTuple):
    depth: int
    cli_path: str
    name: str
    abs_path: str
    cwd: str
    any_child: bool = False


class _FindExprParser:
    """Recursive-descent parser for find's boolean/prune/termination expression."""

    def __init__(self, tokens: list[str], *, depth_first: bool = False, regex_mode: str = "bre") -> None:
        self.tokens, self.pos = tokens, 0
        self.is_info = self.has_files0_from = False
        self.depth_first, self.regex_mode = depth_first, regex_mode
        self.mindepth, self.maxdepth = 0, None

    def _peek(self) -> str | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def _take_arg(self) -> str:
        if self.pos >= len(self.tokens):
            raise _FindParseError
        val = self.tokens[self.pos]
        self.pos += 1
        return val

    def parse(self) -> tuple:
        if not self.tokens:
            return ("const", True)
        node = self._parse_comma()
        if self.pos != len(self.tokens):
            raise _FindParseError
        return node

    def _parse_comma(self) -> tuple:
        node = self._parse_or()
        while self._peek() == ",":
            self.pos += 1
            node = ("comma", node, self._parse_or())
        return node

    def _parse_or(self) -> tuple:
        node = self._parse_and()
        while self._peek() in ("-o", "-or"):
            self.pos += 1
            node = ("or", node, self._parse_and())
        return node

    def _parse_and(self) -> tuple:
        node = self._parse_not()
        while self._peek() not in (None, ")", r"\)", "-o", "-or", ","):
            if self._peek() in ("-a", "-and"):
                self.pos += 1
            node = ("and", node, self._parse_not())
        return node

    def _parse_not(self) -> tuple:
        tok = self._peek()
        if tok in ("!", "-not"):
            self.pos += 1
            return ("not", self._parse_not())
        if tok in ("(", r"\("):
            self.pos += 1
            node = self._parse_comma()
            if self._peek() not in (")", r"\)"):
                raise _FindParseError
            self.pos += 1
            return node
        return self._parse_primary()

    def _parse_primary(self) -> tuple:
        tok = self._take_arg()
        if tok in _FIND_INFO_FLAGS:
            self.is_info = True
            return ("const", True)
        if tok in ("-prune", "-quit"):
            return (tok[1:],)
        if tok == "-exit":
            if self._peek() is not None and _FIND_INT_TEST.match(self._peek() or ""):
                self.pos += 1
            return ("quit",)
        if tok == "-false":
            return ("const", False)
        return self._parse_match_or_other(tok)

    def _parse_match_or_other(self, tok: str) -> tuple:
        if tok in _FIND_PATH_PREDS:
            return ("match", tok, self._take_arg())
        if tok in _FIND_REGEX_PREDS:
            return ("regex", tok == "-iregex", self._take_arg(), self.regex_mode)
        if tok == "-samefile":
            return ("samefile", self._take_arg())
        if tok in ("-type", "-xtype"):
            return ("const", "d" in self._take_arg().split(","))
        if tok == "-regextype":
            val = self._take_arg()
            self.is_info = self.is_info or (val == "help")
            self.regex_mode = _FIND_REGEX_TYPES.get(val, "unknown")
            return ("const", True)
        if tok == "-files0-from":
            self._take_arg()
            self.has_files0_from = True
            return ("const", True)
        return self._parse_other_primary(tok)

    def _parse_depth_opt(self, tok: str) -> tuple:
        val = self._take_arg()
        raw = val[1:] if val.startswith("+") else val
        if raw.isdigit():
            if tok == "-maxdepth":
                self.maxdepth = int(raw)
            else:
                self.mindepth = int(raw)
        return ("const", True)

    def _parse_exec_primary(self) -> tuple:
        while self.pos < len(self.tokens):
            cur = self.tokens[self.pos]
            self.pos += 1
            if cur in (";", "+"):
                return ("unknown",)
        raise _FindParseError

    def _parse_known_action(self, tok: str) -> tuple | None:
        if tok in _FIND_ZERO_ARG_TRUE:
            return ("const", True)
        if tok in _FIND_ZERO_ARG_UNKNOWN:
            return ("unknown",)
        if tok in _FIND_EXEC_PREDS:
            return self._parse_exec_primary()
        if tok in _FIND_ONE_ARG_TRUE:
            self._take_arg()
            return ("const", True)
        if tok in _FIND_ONE_ARG_UNKNOWN or _FIND_NEWER_XY.match(tok):
            self._take_arg()
            return ("unknown",)
        if tok in _FIND_TWO_ARG_TRUE:
            self._take_arg()
            self._take_arg()
            return ("const", True)
        return None

    def _parse_other_primary(self, tok: str) -> tuple:
        if tok in ("-maxdepth", "-mindepth"):
            return self._parse_depth_opt(tok)
        if tok == "-depth" and self._peek() is not None and _FIND_INT_TEST.match(self._peek() or ""):
            return ("depth_test", self._take_arg())
        if tok in _FIND_DEPTH_FLAGS:
            self.depth_first = True
            return ("const", True)
        known = self._parse_known_action(tok)
        if known is not None:
            return known
        if tok.startswith("-") and tok not in _FIND_PREDICATE_BREAK:
            nxt = self._peek()
            if nxt is not None and nxt not in _FIND_PREDICATE_BREAK and (not nxt.startswith("-") or _FIND_INT_TEST.match(nxt)):
                self.pos += 1
            return ("unknown",)
        raise _FindParseError


def _parse_find_expr(tokens: list[str], *, depth_first: bool, regex_mode: str) -> _FindParsed:
    p = _FindExprParser(tokens, depth_first=depth_first, regex_mode=regex_mode)
    try:
        expr: tuple | None = p.parse()
    except _FindParseError:
        expr = None
    return _FindParsed(expr, p.is_info, p.depth_first, p.has_files0_from, p.mindepth, p.maxdepth)


def _tokenize_glob(pat: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    i, n = 0, len(pat)
    while i < n:
        c = pat[i]
        if c in ("*", "?"):
            tokens.append((c, c))
            i += 1
        elif c == "[":
            j = i + 1 + (1 if i + 1 < n and pat[i + 1] == "!" else 0)
            j += 1 if j < n and pat[j] == "]" else 0
            while j < n and pat[j] != "]":
                j += 1
            tokens.append(("bracket", pat[i : j + 1]) if j < n else ("lit", c))
            i = j + 1 if j < n else i + 1
        else:
            tokens.append(("lit", c))
            i += 1
    return tokens


def _glob_closure(tokens: list[tuple[str, str]], states: set[int]) -> set[int]:
    out = set(states)
    for idx in sorted(states):
        while idx < len(tokens) and tokens[idx][0] == "*":
            idx += 1
            out.add(idx)
    return out


def _glob_suffix_matches_all_nonempty(tokens: list[tuple[str, str]], idx: int) -> bool:
    tail = tokens[idx:]
    if not tail or any(k not in ("*", "?") for k, _ in tail):
        return False
    return sum(k == "*" for k, _ in tail) >= 1 and sum(k == "?" for k, _ in tail) <= 1


def _glob_eval_any_child(prefix: str, pat: str, *, ignore_case: bool) -> bool | None:
    """Soundly test whether glob `pat` matches `prefix + c` for all non-empty `c`."""
    if ignore_case:
        prefix, pat = prefix.lower(), pat.lower()
    if not pat:
        return False
    tokens = _tokenize_glob(pat)
    states = _glob_closure(tokens, {0})
    for ch in prefix:
        nxt: set[int] = set()
        for idx in states:
            if idx < len(tokens):
                kind, val = tokens[idx]
                if kind == "*":
                    nxt.add(idx)
                elif kind == "?" or (kind == "lit" and ch == val) or (kind == "bracket" and fnmatch.fnmatchcase(ch, val)):
                    nxt.add(idx + 1)
        states = _glob_closure(tokens, nxt)
        if not states:
            return False
    return True if any(_glob_suffix_matches_all_nonempty(tokens, i) for i in states) else None


def _scan_regex_bracket(pat: str, start: int) -> tuple[str, int] | None:
    """Copy a POSIX/Emacs `[...]` class for Python `re`, returning (text, next_i) or None."""
    n, j, out = len(pat), start + 1, ["["]
    if j < n and pat[j] == "^":
        out.append("^")
        j += 1
    if j < n and pat[j] == "]":
        out.append("\\]")
        j += 1
    while j < n and pat[j] != "]":
        if pat[j] == "[" and j + 1 < n and pat[j + 1] in (":", ".", "="):
            return None
        out.append("\\\\" if pat[j] == "\\" else pat[j])
        j += 1
    return ("".join(out) + "]", j + 1) if j < n else None


def _translate_regex_escape(nxt: str, mode: str) -> str | None:
    if mode == "ere":
        return None if nxt in _POSIX_PCRE_ESCAPES else "\\" + nxt
    if mode == "emacs":
        if nxt in _EMACS_UNSUPPORTED_ESCAPES:
            return None
        return nxt if nxt in "()|{}" else "\\" + nxt
    if nxt in _POSIX_PCRE_ESCAPES:
        return None
    return nxt if nxt in "(){}" else "\\" + nxt


def _find_regex_to_python(pat: str, mode: str) -> str | None:
    if mode not in ("bre", "emacs", "ere"):
        return None
    escape_chars = "()|{}" if mode == "emacs" else ("()|{}+?" if mode == "bre" else "")
    out: list[str] = []
    i, n = 0, len(pat)
    while i < n:
        ch = pat[i]
        if ch == "[":
            scanned = _scan_regex_bracket(pat, i)
            if scanned is None:
                return None
            text, i = scanned
            out.append(text)
        elif ch == "\\":
            esc = None if i + 1 >= n else _translate_regex_escape(pat[i + 1], mode)
            if esc is None:
                return None
            out.append(esc)
            i += 2
        else:
            out.append("\\" + ch if ch in escape_chars else ch)
            i += 1
    return "".join(out)


def _advance_py_bracket(py_pat: str, start: int) -> int:
    n, i = len(py_pat), start + 1
    i += 1 if i < n and py_pat[i] == "^" else 0
    i += 1 if i < n and py_pat[i] == "]" else 0
    while i < n:
        if py_pat[i] == "\\" and i + 1 < n:
            i += 2
        elif py_pat[i] == "]":
            return i + 1
        else:
            i += 1
    return n


def _split_top_level_or(py_pat: str) -> list[str]:
    branches: list[str] = []
    depth = start = i = 0
    n = len(py_pat)
    while i < n:
        ch = py_pat[i]
        if ch == "\\":
            i += 2
        elif ch == "[":
            i = _advance_py_bracket(py_pat, i)
        elif ch == "|" and depth == 0:
            branches.append(py_pat[start:i])
            i += 1
            start = i
        else:
            depth = depth + 1 if ch == "(" else (max(0, depth - 1) if ch == ")" else depth)
            i += 1
    branches.append(py_pat[start:])
    return branches


def _even_bs(text: str) -> bool:
    return (len(text) - len(text.rstrip("\\"))) % 2 == 0


def _strip_outer_parens(branch: str) -> str:
    while len(branch) >= 2 and branch[0] == "(" and branch[-1] == ")":
        depth = i = 0
        n, wraps = len(branch), True
        while i < n:
            ch = branch[i]
            if ch == "\\":
                i += 2
            elif ch == "[":
                i = _advance_py_bracket(branch, i)
            else:
                depth += 1 if ch == "(" else (-1 if ch == ")" else 0)
                if depth == 0 and i < n - 1:
                    wraps = False
                    break
                i += 1
        if not wraps or depth != 0:
            break
        branch = branch[1:-1]
    return branch


def _strip_branch_anchors(branch: str) -> str:
    b = _strip_outer_parens(branch)
    b = b[2:] if b.startswith(r"\A") else (b[1:] if b.startswith("^") else b)
    if b.endswith(r"\Z") and _even_bs(b[:-2]):
        b = b[:-2]
    elif b.endswith("$") and _even_bs(b[:-1]):
        b = b[:-1]
    return _strip_outer_parens(b)


def _regex_tail_matches(branch: str, child_prefix: str, flags: int) -> bool:
    for tail in _REGEX_UNIVERSAL_TAILS:
        if not branch.endswith(tail):
            continue
        head = branch[: -len(tail)]
        if not _even_bs(head):
            continue
        try:
            if re.compile(head, flags).fullmatch(child_prefix):
                return True
        except re.error:
            continue
    return False


def _regex_matches_all_children(py_pat: str, child_prefix: str, flags: int) -> bool:
    for branch in _split_top_level_or(py_pat):
        b = _strip_branch_anchors(branch)
        if b != branch:
            if _regex_matches_all_children(b, child_prefix, flags):
                return True
            continue
        if _regex_tail_matches(b, child_prefix, flags):
            return True
    return False


def _eval_find_regex(ignore_case: bool, pat: str, mode: str, ctx: _FindNode) -> bool | None:
    py_pat = _find_regex_to_python(pat, mode)
    if py_pat is None:
        return None
    flags = re.DOTALL | (re.IGNORECASE if ignore_case else 0)
    try:
        rx = re.compile(py_pat, flags)
    except re.error:
        return None
    if not ctx.any_child:
        return bool(rx.fullmatch(ctx.cli_path))
    return True if _regex_matches_all_children(py_pat, ctx.cli_path, flags) else None


def _eval_find_match(pred: str, pat: str, ctx: _FindNode) -> bool | None:
    ignore_case = pred in ("-iname", "-ipath", "-iwholename")
    is_name = pred in ("-name", "-iname")
    if ctx.any_child:
        return _glob_eval_any_child("" if is_name else ctx.cli_path, pat, ignore_case=ignore_case)
    target = ctx.name if is_name else ctx.cli_path
    return fnmatch.fnmatchcase(target.lower(), pat.lower()) if ignore_case else fnmatch.fnmatchcase(target, pat)


def _eval_depth_test(spec: str, depth: int) -> bool:
    return depth > int(spec[1:]) if spec.startswith("+") else (depth < int(spec[1:]) if spec.startswith("-") else depth == int(spec))


def _eval_samefile(path_arg: str, ctx: _FindNode) -> bool | None:
    arg_real, node_real = os.path.realpath(_resolve(path_arg, ctx.cwd)), os.path.realpath(ctx.abs_path)
    if not ctx.any_child:
        return arg_real == node_real
    return None if (arg_real != node_real and _under(arg_real, node_real)) else False


def _eval_bool(val: bool | None) -> tuple[bool | None, bool, bool]:
    return (True, False, True) if val is True else ((False, True, False) if val is False else (None, False, False))


def _eval_and(left: tuple, right: tuple, ctx: _FindNode) -> tuple[bool | None, bool, bool]:
    lv, lst, lsf = _eval_find(left, ctx)
    if lv is False:
        return False, True, lsf
    rv, rst, rsf = _eval_find(right, ctx)
    val = rv if lv is True else (False if rv is False else None)
    st = True if val is False else (lst or rst)
    sf = True if val is True else ((lsf if lv is not True else True) and ((lst or rsf) if rv is not True else True))
    return val, st, sf


def _eval_or(left: tuple, right: tuple, ctx: _FindNode) -> tuple[bool | None, bool, bool]:
    lv, lst, lsf = _eval_find(left, ctx)
    if lv is True:
        return True, lst, True
    rv, rst, rsf = _eval_find(right, ctx)
    val = rv if lv is False else (True if rv is True else None)
    sf = True if val is True else (lsf or rsf)
    st = True if val is False else ((lst if lv is not False else True) and ((lsf or rst) if rv is not False else True))
    return val, st, sf


def _eval_find(node: tuple, ctx: _FindNode) -> tuple[bool | None, bool, bool]:
    """Sound 3-valued eval -> (truth_or_None, stop_if_true, stop_if_false)."""
    kind = node[0]
    if kind == "const":
        return _eval_bool(node[1])
    if kind == "unknown":
        return None, False, False
    if kind in ("prune", "quit"):
        return True, True, True
    if kind == "match":
        return _eval_bool(_eval_find_match(node[1], node[2], ctx))
    if kind == "regex":
        return _eval_bool(_eval_find_regex(node[1], node[2], node[3], ctx))
    if kind == "samefile":
        return _eval_bool(_eval_samefile(node[1], ctx))
    if kind == "depth_test":
        return _eval_bool(_eval_depth_test(node[1], ctx.depth))
    if kind == "not":
        val, st, sf = _eval_find(node[1], ctx)
        return (None if val is None else not val), sf, st
    if kind == "and":
        return _eval_and(node[1], node[2], ctx)
    if kind == "or":
        return _eval_or(node[1], node[2], ctx)
    _, lst, lsf = _eval_find(node[1], ctx)
    rv, rst, rsf = _eval_find(node[2], ctx)
    l_all = lst and lsf
    return rv, (True if rv is False else (l_all or rst)), (True if rv is True else (l_all or rsf))


def _find_roots_start(args: list[str]) -> tuple[int, bool, str, bool]:
    """Return (first_root_index, depth_first, regex_mode, saw_end_opts)."""
    i, depth_first, saw_end_opts = 0, False, False
    regex_mode = "bre" if sys.platform == "darwin" else "emacs"
    while i < len(args):
        t = args[i]
        if t == "--":
            return i + 1, depth_first, regex_mode, True
        if t in _FIND_GLOBAL_BARE:
            depth_first = depth_first or (t == "-d")
            regex_mode = "ere" if t == "-E" else regex_mode
            i += 1
        elif t == "-D":
            i += 2
        elif t.startswith("-O"):
            i += 2 if t == "-O" else 1
        else:
            break
    return i, depth_first, regex_mode, saw_end_opts


def _must_stop(expr: tuple, ctx: _FindNode) -> bool:
    _, st, sf = _eval_find(expr, ctx)
    return st and sf


def _find_excludes_vault(tgt: str, abs_t: str, vault_root: str, cwd: str, parsed: _FindParsed) -> bool:
    """True when maxdepth or a guaranteed -prune/-quit stops find descending vault_root."""
    chain = _dir_chain(tgt, abs_t, vault_root)
    vault_depth = chain[-1][0]
    if parsed.maxdepth is not None and parsed.maxdepth <= max(1, vault_depth):
        return True
    if parsed.depth_first or parsed.expr is None:
        return False
    for depth, cli_path, name, abs_path in chain:
        if depth >= parsed.mindepth and _must_stop(parsed.expr, _FindNode(depth, cli_path, name, abs_path, cwd)):
            return True
    if vault_depth + 1 >= parsed.mindepth:
        prefix = "" if chain[-1][1] == "/" else chain[-1][1].rstrip("/")
        return _must_stop(parsed.expr, _FindNode(vault_depth + 1, f"{prefix}/", "", vault_root, cwd, any_child=True))
    return False


def _find_target_verdict(tgt: str, cwd: str, vault_roots: tuple[str, ...], parsed: _FindParsed) -> tuple[bool, str] | None:
    """One search root's verdict, or None when it must not block."""
    abs_t = _resolve(tgt, cwd)
    has_glob = any(c in tgt for c in "*?[")
    for r in vault_roots:
        if not _target_reaches_vault(abs_t, r) or _find_excludes_vault(tgt, abs_t, r, cwd, parsed):
            continue
        if has_glob:
            return True, f"`find {tgt}` globs a vault path (expands to vault dirs -> can stall)"
        if not os.path.isdir(abs_t):
            return None
        return True, f"`find {tgt}` searches a vault directory (descends .brain/model etc -> can stall + lock next call)"
    return None


def _check_find(args: list[str], cwd: str, vault_roots: tuple[str, ...]) -> tuple[bool, str]:
    """Deny only a find that recursively descends a vault DIRECTORY."""
    roots: list[str] = []
    i, depth_first, regex_mode, saw_end_opts = _find_roots_start(args)
    while i < len(args):
        t = args[i]
        if not saw_end_opts and t == "-f" and i + 1 < len(args):
            roots.append(args[i + 1])
            i += 2
            continue
        if t in _FIND_PREDICATE_BREAK or t.startswith("-"):
            break
        roots.append(t)
        i += 1
    parsed = _parse_find_expr(args[i:], depth_first=depth_first, regex_mode=regex_mode)
    if parsed.is_info or (not roots and parsed.has_files0_from):
        return False, ""
    for tgt in (roots or ["."]):
        if verdict := _find_target_verdict(tgt, cwd, vault_roots, parsed):
            return verdict
    return False, ""


# -- main -----------------------------------------------------------------------

def _deny(reason: str) -> None:
    sys.stderr.write(_DENY + f"\nBlocked because: {reason}\n")
    sys.exit(2)


def _command_word(tokens: list[str]) -> tuple[str | None, int]:
    for i, t in enumerate(tokens):
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t) or t in _SKIP_LEADING:
            continue
        return t, i
    return None, len(tokens)


def _read_simple_bash_call() -> tuple[str, str] | None:
    """stdin tool-call -> (command, cwd) for a SIMPLE Bash command, else None."""
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
    except (json.JSONDecodeError, ValueError):
        return None
    if data.get("tool_name") != "Bash":
        return None
    cmd = (data.get("tool_input") or {}).get("command", "")
    if not cmd or not cmd.strip():
        return None
    stripped = _TRAILING_STDERR_REDIR.sub("", cmd.strip(), count=1)
    if stripped.startswith("(") or stripped.startswith("cd ") or stripped == "cd":
        return None
    if any(marker in stripped for marker in _COMPLEXITY):
        return None
    return stripped, data.get("cwd") or os.getcwd()


def main() -> None:
    call = _read_simple_bash_call()
    if call is None:
        sys.exit(0)
    cmd, cwd = call
    vault_roots = _vault_roots(cwd)
    try:
        tokens = _drop_redirects(shlex.split(cmd, posix=True))
    except ValueError:
        sys.exit(0)
    word, idx = _command_word(tokens)
    if word is None:
        sys.exit(0)
    base = word.rsplit("/", 1)[-1]
    if base in _GREP_CMDS:
        blocked, reason = _check_grep(tokens[idx + 1:], cwd, vault_roots, implicitly_recursive=(base == "rgrep"))
    elif base == "find":
        blocked, reason = _check_find(tokens[idx + 1:], cwd, vault_roots)
    else:
        blocked, reason = False, ""
    if blocked:
        _deny(reason)
    sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:               # fail-open on the hook's OWN bug  # noqa: BLE001 — hook must fail open: exits 0 so its own crash allows the command
        sys.exit(0)
