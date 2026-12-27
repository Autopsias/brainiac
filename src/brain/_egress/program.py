"""What program text (``python -c``, ``awk``, a heredoc) removes or writes.

A reader of :mod:`brain._egress.control`, for languages the shell analyzer cannot
read. It looks at statements and names, never at values, so a path that the
program computes stays invisible (docs/security-acceptances.md, limit 4).
"""

from __future__ import annotations

import re
import time

#: With the assignments before it: ``D=~/x; rm -rf $D``.
_SHELL_RM_RE = re.compile(r"(?:\b\w+=[^;\n]{0,200};\s*){0,9}\brm\s+-\w*r.*", re.IGNORECASE)
_STRING_RE = re.compile(r"\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'")
#: Calls that remove or move a whole directory.
_TREE_CALL_RE = re.compile(
    r"rmtree|rm_rf|remove_dir_all|rmSync|removeSync|rmdirSync|shutil\.move|os\.renames?\b"
    r"|\]::(?:Delete|Move)",
    re.IGNORECASE,
)
#: Calls that write or remove a file, or that run another program. Every repeat in
#: these patterns is bounded, so padded text cannot outlast the hook.
_WRITE_CALL_RE = re.compile(
    r"\bunlink\b|\b(?:remove|rename|rm\w*|truncate|system|exec\w*|popen|spawn\w*|run"
    r"|delete|chmod|move|copyfile\w*|os\.replace)\s*[(@$\"']"
    r"|(?<!stdout\.)(?<!stderr\.)\bwrite\w*\("
    r"|open\([^\n]{0,200}['\"][rbt]*[wax+][bt+]*['\"]|open[^;\n]{0,200}['\"]\+?>"
    r"|print[^;}\n]{0,200}>|\|\s*\"",
    re.IGNORECASE,
)
_WORD_RE = re.compile(r"[A-Za-z_]\w*")
_DEFINES_RE = re.compile(r"\b(?:def|function|sub|func)\s+(\w+)|\b(\w+)\s*=.{0,200}(?:\blambda\b|=>)")
_BINDS_RE = re.compile(r"\bfor\s+([\w\s,()]{0,200}?)\s(?:in|of)\b|\bas\s+(\w+)|^\s*(\w+)\.\w+\(")
_MOVES_CWD_RE = re.compile(r"chdir|\bcwd\s*=")
_MODULES = frozenset("os sys shutil fs path pathlib subprocess Path File FileUtils".split())


def writes(text: str) -> bool:
    return any(
        r.search(text) for r in (_SHELL_RM_RE, _TREE_CALL_RE, _WRITE_CALL_RE)
    )


def _statements(text: str) -> list[str]:
    """Split at ``;`` and line ends, but not inside parentheses."""
    out: list[list[str]] = [[]]
    depth = 0
    for piece in re.split(r"([;\n()\[\]])", text):
        if piece in ("(", "["):
            depth += 1
        elif piece in (")", "]"):
            depth = max(0, depth - 1)
        if piece in (";", "\n") and not depth:
            out.append([])
        else:
            out[-1].append(piece)
    return ["".join(pieces) for pieces in out]


def _bound(statement: str) -> set[str]:
    """Names that the statement gives a value to, or adds one to."""
    statement = _STRING_RE.sub("''", statement)
    left, assigns, _ = re.sub(r"[=!<>]=", "", statement).partition("=")
    found = " ".join(" ".join(filter(None, m)) for m in _BINDS_RE.findall(statement))
    return set(_WORD_RE.findall(f"{left if assigns else ''} {found}")) - _MODULES


def removing(text: str, deadline: float) -> str | None:
    """The statements that remove a directory, and those their names depend on.

    None when ``deadline`` passes first.
    """
    if not (_TREE_CALL_RE.search(text) or _SHELL_RM_RE.search(text)):
        return ""
    kept: list[str] = []
    used: set[str] = set()
    calls: set[str] = set()  # functions that remove what they are given
    todo = _statements(text)
    found = [s for s in todo if _TREE_CALL_RE.search(s) or _MOVES_CWD_RE.search(s)]
    # A shell command in a string takes the rest of its line, not the whole statement:
    # that can be a long table.
    found += [m.group() for m in _SHELL_RM_RE.finditer(text)]
    while found:
        if time.monotonic() > deadline:
            return None
        kept.extend(found)
        for statement in found:
            used.update(set(_WORD_RE.findall(statement)) - _MODULES)
        taken = set(found)
        todo = [s for s in todo if s not in taken]
        for s in [*todo, *kept]:
            names = {a or b for a, b in _DEFINES_RE.findall(s)}
            if s in taken or used.intersection(_WORD_RE.findall(s)):
                calls |= names
        found = [
            s for s in todo if _bound(s) & used or calls.intersection(_WORD_RE.findall(s))
            or (_DEFINES_RE.search(s) and used.intersection(_WORD_RE.findall(s)))
        ]
    return "\n".join(kept)
