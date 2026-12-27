"""The ways Bash can read ``${X:-a b}``, for :mod:`brain._egress.control`.

The lexer splits it at its space, into ``${X:-a`` and ``b}``. Bash decides later: an unset
``X`` gives the words ``a`` and ``b``, and a set one gives its value alone. No single list
of words says both, so control reads the command once for each way.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Sequence
from fnmatch import fnmatchcase
from typing import NamedTuple

_OPEN_DEFAULT_RE = re.compile(r"\$\{\w+:?[-=+]")
_DEFAULT_RE = re.compile(r"\$\{(\w+):?([-=+])([^{}]*)\}")
#: ``${X:-a}``, ``${X:=a}`` and ``${X:?a}``: the forms that an unset ``X`` leaves not empty.
_FILLED_RE = re.compile(r"\$\{(!?\w+|[@*])(?:\[[^\]]*\])?(:?)([-=?])([^{}]*)\}")
#: Stands for a value that nobody knows but that is not empty. Bash takes no NUL in a word.
SOME = "\0"
_MARK_RE = re.compile(rf"{SOME}(\w+){SOME}")
_EDGE_RE = re.compile(r"\$\{|\}")
#: Defaults inside defaults; what is deeper stays as it is.
_MAX_DEPTH = 64
#: A longer value is not edited by ``${X/a/b}``, so its result stays unknown.
_MAX_VALUE = 1000


class Word(NamedTuple):
    text: str
    is_op: bool
    joined: bool = False  # its spaces are outside quotes, so they separate words


def split_words(tokens: Sequence[tuple[str, bool]]) -> Sequence[tuple[str, bool]]:
    """Every variable is unset: ``${X:-a b}`` gives the words ``a`` and ``b``."""
    out: list[tuple[str, bool]] = []
    inside = False
    for tok, is_op in tokens:
        if inside and "}" in tok:
            tok, inside = tok.replace("}", ""), False
        elif not is_op and (m := _OPEN_DEFAULT_RE.search(tok, tok.rfind("}") + 1)):
            tok, inside = tok[: m.start()] + tok[m.end() :], True
        out.append((tok, is_op))
    return tokens if inside else out


def whole_words(tokens: Sequence[tuple[str, bool]]) -> list[Word]:
    """The words with each ``${…}`` in one piece again, closed when nothing closes it."""
    out: list[Word] = []
    parts: list[str] = []
    depth = 0
    for tok, is_op in tokens:
        if is_op and not parts:
            out.append(Word(tok, True))
            continue
        for edge in _EDGE_RE.findall(tok):
            depth = depth + 1 if edge == "${" else max(0, depth - 1)
        parts.append(tok)
        if not depth:
            out.append(Word(" ".join(parts), False, len(parts) > 1))
            parts = []
    if parts:
        out.append(Word(" ".join(parts) + "}" * depth, False, True))
    return out


def known_words(words: Sequence[Word], is_set: Callable[[str], bool]) -> list[tuple[str, bool]]:
    """Each default as Bash takes it: ``$X`` when ``X`` is set, else the words of the default.

    With a colon a set ``X`` is not empty either, which ``${X?NUL}`` says to :func:`filled`.
    The mark has no braces until the end, so that a default around it is still found.
    """

    def taken(m: re.Match[str]) -> str:
        name, op, default = m.groups()
        if op == "+":
            return default if is_set(name) else ""
        if not is_set(name):
            return default
        return f"{SOME}{name}{SOME}" if m[0][2 + len(name)] == ":" else f"${name}"

    out: list[tuple[str, bool]] = []
    for text, is_op, joined in words:
        found = 0 if is_op else 1
        for _ in range(_MAX_DEPTH):
            if not found:
                break
            text, found = _DEFAULT_RE.subn(taken, text)
        text = _MARK_RE.sub(rf"${{\1?{SOME}}}", text)
        out.extend((t, is_op) for t in (text.split() if joined else [text]) if t)
    return out


def filled(
    param: str,
    assigned: dict[str, list[str]],
    lookup: Callable[[str, dict[str, list[str]]], list[str]],
    blanked: Callable[[str], list[str]],
) -> list[str] | None:
    """What a ``${X:-a}`` can become where nobody knows ``X``, or None for another form.

    Whatever the command gave ``X`` before, the default takes the place of an empty value;
    ``blanked`` tells what a value is when its own unknown parts are empty.
    ``:?`` stops the command instead. Without the colon a variable that the command sets to
    nothing stays empty, so only one that it does not set takes the default.
    """
    m = _FILLED_RE.fullmatch(param)
    if not m or not (m[2] or m[4] == SOME or m[1].lstrip("!") not in assigned):
        return None
    if m[1] == "PWD":
        return ["$PWD"]
    default = SOME if m[3] == "?" else m[4]
    values = [v for value in lookup(m[1], assigned) for v in blanked(value) or [""]]
    # A `$` is left only where a value stands for itself (`X=$Y; Y=$X`).
    return list(dict.fromkeys(v if v and "$" not in v else default for v in values or [""]))


def edited(value: str, op: str) -> str:
    """``value`` after ``${X%op}`` and its relatives, or ``$_`` when not worked out."""
    kind, arg = op[0], op[1:]
    if len(value) + len(op) > _MAX_VALUE or "$" in arg:
        return "$_"
    if kind in "%#":
        longest = arg[:1] == kind
        arg = arg[1:] if longest else arg
        cuts = range(len(value) + 1)
        if kind == "%":
            ends = [value[:i] for i in cuts if fnmatchcase(value[i:], arg)]
            return (ends[0] if longest else ends[-1]) if ends else value
        ends = [value[i:] for i in cuts if fnmatchcase(value[:i], arg)]
        return (ends[-1] if longest else ends[0]) if ends else value
    if kind == "/":
        old, _, new = arg[arg[:1] in ("/", "#", "%") :].partition("/")
        if not old or re.search(r"[*?\[\\]", old):
            return "$_"
        return value.replace(old, new, -1 if arg[0] == "/" else 1)
    value = re.sub(r"^\$(?:HOME\b|\{HOME\})", "~", value)
    if (cut := re.fullmatch(r":\s*(\d+)(?::(\d+))?", op)) and "$" not in value:
        rest = os.path.expanduser(value)[int(cut.group(1)) :]
        return rest[: int(cut.group(2))] if cut.group(2) else rest
    if kind in "^,":
        return value.upper() if kind == "^" else value.lower()
    return value if kind == "@" else "$_"
