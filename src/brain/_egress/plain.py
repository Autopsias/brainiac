"""Puts the values of a very simple command in place of its variables.

``D="$HOME/a b"; rm -rf "$D/"`` is ``rm -rf "$HOME/a b/"``, and the guard then judges that
text with its usual rules. Only two whole-command shapes are read: plain assignments, then
either ``rm`` commands or one ``find``. Every character is named here on purpose, so any
other command, quote, redirection or expansion leaves the command as it was.
"""

from __future__ import annotations

import os
import re

#: No capitals after the first letter and no ``_``: Bash gives its own values to such names
#: (``DIRSTACK``, ``BASH_REMATCH``, ``_``), whatever the command assigned.
_NAME = r"[A-Za-z][a-z0-9]*"
_HOME = r"\$HOME\b|\$\{HOME\}"
_BLANK = r"[ \t]+"
_NEXT = r"[ \t]*(?:;|&&|\n)[ \t\n]*"
_ASSIGN_RE = re.compile(
    rf'({_NAME})=(?:"((?:[\w ./-]|{_HOME})*)"|([\w./-]*)){_NEXT}', re.ASCII)

# No `:` after a name: zsh reads `"$D:h"` as the directory above `$D`.
_RM = rf'rm(?:{_BLANK}(?:"(?:[\w ./-]|\$\w+|\$\{{\w+\}})*"|[\w./~-])+)+'
_RMS_RE = re.compile(rf"{_RM}(?:{_NEXT}{_RM})*", re.ASCII)
_USE_RE = re.compile(r"\$(?:(\w+)|\{(\w+)\})", re.ASCII)

_NUMBER = (rf"(-[acm](?:time|min){_BLANK}[-+])"
           rf"\$(?:({_NAME})|\{{({_NAME})\}})(?=[ \t]|$)")
# No `;`, `{` or `}`: this `find` can run no other program.
_WORD = (rf"(?:'[\w ./*?\[\]!-]*'|\"(?:[\w ./*?\[\]-]|{_HOME})*\""
         rf"|[\w./~*?!+-]|\\[()]|{_HOME})+")
_FIND_RE = re.compile(rf"find(?:{_BLANK}(?:{_NUMBER}|{_WORD}))+", re.ASCII)
_NUMBER_RE = re.compile(_NUMBER, re.ASCII)
_HOME_RE = re.compile(r"\$HOME\b")
#: A longer result costs seconds and much memory to judge.
_FILLED_LIMIT = 100_000


def settled(command: str) -> str:
    """``command`` with its values filled in, or unchanged when it is not that simple."""
    text = command.strip(" \t\n")
    values: dict[str, str] = {}
    at = 0
    while m := _ASSIGN_RE.match(text, at):
        values[m[1]] = m[2] or m[3] or ""
        at = m.end()
    text = text[at:]
    if _RMS_RE.fullmatch(text):
        values["HOME"] = "${HOME}"
        # Braced, so that a letter after `${A}` cannot join the name: `$HOMEx` is unknown.
        values = {n: _HOME_RE.sub("${HOME}", v) for n, v in values.items()}
        names = [a or b for a, b in _USE_RE.findall(text)]
        if set(names) <= values.keys() and sum(len(values[n]) for n in names) <= _FILLED_LIMIT:
            return _USE_RE.sub(lambda m: values[m[1] or m[2]], text)
    elif _FIND_RE.fullmatch(text):
        # A name that the command does not set can come from outside, as this hook sees it.
        for _, a, b in _NUMBER_RE.findall(text):
            values.setdefault(a or b, os.environ.get(a or b) or "1")
        if all(re.fullmatch(r"[0-9]+", v) for v in values.values()):
            return _NUMBER_RE.sub(lambda m: m[1] + values[m[2] or m[3]], text)
    return command
