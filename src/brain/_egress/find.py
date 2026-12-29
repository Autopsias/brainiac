"""Reads a ``find`` command: its roots, the commands it runs, the names it can list.

A part of :mod:`brain._egress.control`. A name test (``-name '*.pyc'``) is the usual
reason why a ``find … -delete`` in ``~/.claude`` cannot reach the guard's files.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from functools import partial

from ._common import _bin_name
from .paths import _fold, _glob_matches

_FIND = frozenset("find gfind".split())
_FIND_OR = frozenset({"-o", "-or", ","})
_FIND_ACTS = ("-delete", "-exec", "-ok", "-print", "-fprint", "-ls", "-fls")
#: Name tests of ``find`` and ``Get-ChildItem``.
_NAME_TESTS = frozenset({"-name", "-iname", "-filter", "-include"})
_FIND_FLAGS = frozenset(
    "-a -and -not -true -false -depth -mount -xdev -prune -empty -executable -readable "
    "-writable -nouser -nogroup -daystart -delete -print -print0 -ls -quit "
    "-exec -execdir -ok -okdir".split()
)
#: A longer ``find`` expression is not read, so it counts as "every file".
_MAX_TESTS = 100


def _root_end(argv: Sequence[str]) -> int:
    """Index of the first word of ``find`` that is an expression and not a root."""
    i = 1
    while i < len(argv):
        if argv[i] in ("(", "!", ",") or (
            argv[i].startswith("-")
            and not re.fullmatch(r"-(?:[HLPEXdsxf]+|O\d|-)", argv[i])
        ):
            break
        i += 1
    return i


def _exec_bodies(argv: Sequence[str]) -> tuple[list[str], list[list[str]]]:
    """Split ``find`` words into the expression and each command that it runs."""
    rest: list[str] = []
    bodies: list[list[str]] = []
    open_body = False
    for tok in argv:
        if open_body:
            if tok == ";" or (tok == "+" and bodies[-1][-1:] == ["{}"]):
                open_body = False
            else:
                bodies[-1].append(tok)
            continue
        rest.append(tok)
        if tok in ("-exec", "-execdir", "-ok", "-okdir"):
            bodies.append([])
            open_body = True
    return rest, bodies


def _find_tests(
    argv: Sequence[str], assigned: dict[str, list[str]]
) -> partial[bool] | None:
    """The name tests that limit what ``find`` lists; None when there is no limit."""
    names = [_bin_name(a) for a in argv]
    start = next((i for i, n in enumerate(names) if n in _FIND | {"get-childitem", "gci"}), None)
    if start is None:
        return None
    argv = argv[start:]
    end = _root_end(argv) if names[start] in _FIND else 1
    for root in dict.fromkeys(argv[1:end]):  # `X=-o; find ~ $X -name a` hides an operator there
        values = assigned.get(root.strip("${}"), []) if root.startswith("$") else []
        if any(re.search(r"(?:^|\s)[-(!,]", v) for v in values):
            return None
    tests = _exec_bodies(argv[end:])[0]
    if len(tests) > _MAX_TESTS or any("$" in t for t in tests):
        return None
    if not any(t.lower() in _NAME_TESTS or t in ("-path", "-ipath") for t in tests):
        return None
    for a, b in zip(tests, tests[1:]):  # is `b` an operator, or the value of `a`?
        operator = b in _FIND_OR | _NAME_TESTS | {"!", "-not", "(", ")"}
        flag = a in _FIND_FLAGS | _FIND_OR or not re.match(r"-\D", a)
        if operator and not flag:
            return None
    return partial(_may_reach, tuple(tests))


def _may_reach(tests: Sequence[str], name: str, path: str) -> bool:
    """False only when the name tests keep ``find`` from acting on this entry."""
    todo = list(reversed(tests))
    result = _find_any(todo, name, path)[0]
    return result is not False or bool(todo)  # words left over: not understood


def _find_any(todo: list[str], name: str, path: str) -> tuple[bool | None, bool]:
    """Evaluate ``a -o b``; None is "cannot know". Also tell if it holds an action."""
    results: list[bool | None] = []
    acts = False
    while True:
        value, acted = _find_all(todo, name, path)
        results.append(value)
        acts = acts or acted
        if not todo or todo[-1] not in _FIND_OR:
            break
        todo.pop()
    known = False if all(r is False for r in results) else None
    return (True if True in results else known, acts)


def _find_all(todo: list[str], name: str, path: str) -> tuple[bool | None, bool]:
    """Evaluate ``a b c``. A test after an action comes too late to protect a file."""
    result: bool | None = True
    acts = False
    while todo and todo[-1] not in _FIND_OR and todo[-1] != ")":
        value, acted = _find_term(todo, name, path)
        if not acts and result is not False:
            result = value if value is not True else result
        acts = acts or acted
    return (result, acts)


def _find_term(todo: list[str], name: str, path: str) -> tuple[bool | None, bool]:
    tok = todo.pop()
    if tok in ("!", "-not") and todo:
        value, acts = _find_term(todo, name, path)
        return (None if acts or value is None else not value, acts)
    if tok == "(":
        inner = _find_any(todo, name, path)
        if todo:
            todo.pop()
        return inner
    if tok.lower() in _NAME_TESTS and todo:
        globs = todo.pop()
        if tok.lower() in ("-filter", "-include") and (
            "," in globs or (todo and todo[-1].startswith(","))
        ):
            return (None, False)
        if any(_glob_matches(globs, dots) for dots in (".", "..")):
            return (None, False)  # the folder where `find` starts can have that name
        if tok == "-iname":
            return (_glob_matches(globs.casefold(), name.casefold()), False)
        # Both sides are case-folded here and `find` does not fold, so a match is only
        # possible: `! -name 'BRAINIAC*'` keeps the guard's files in the list.
        return (None if _glob_matches(_fold(globs), name) else False, False)
    if tok == "-path" and todo and todo[-1].startswith("*"):
        glob = _fold(todo.pop())  # the start folder can end in dots: `find ~/.claude/.`
        ends = any(_glob_matches(glob, path + dots) for dots in ("", "/.", "/.."))
        return (None if ends else False, False)
    if tok == "-ipath" and todo and todo[-1].startswith("*"):
        # Only the plain end of the pattern counts: `find` spells the part before it as
        # its root was typed (`./`, `a/../`, a link), and `path` does not.
        end = re.split(r"[]*?\\]", todo.pop())[-1].casefold()
        # Only dots: the folder where `find` starts can be typed so.
        ends = not end.strip(".") or "/" in end or name.casefold().endswith(end)
        return (None if ends else False, False)
    return (None, tok.startswith(_FIND_ACTS))
