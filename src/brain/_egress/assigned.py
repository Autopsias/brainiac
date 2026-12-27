"""The values one command gives its variables, for :mod:`brain._egress.control`.

``P=/a; P+=/b`` leaves ``/a/b`` in ``P``. Every value a variable can hold is kept, so
control checks each path that the command may reach.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

Values = dict[str, list[str]]

#: Values one command may give its variables, and characters its expanded words may
#: fill. An empty ``X=`` takes every word after it, so without a bound a padded
#: command needs work and memory that grow with the square of its size.
MAX_VALUES = 100_000
MAX_TEXT = 200_000_000

_ASSIGN_RE = re.compile(r"^\$?([A-Za-z_]\w*)(\+?)=(.*)$", re.DOTALL)
_SETS_DEFAULT_RE = re.compile(r"\$\{(\w+):?=([^{}]*)\}")


class TooManyPaths(Exception):
    """The command names more paths than the hook has time to check."""


def _bounded(count: int, limit: int = MAX_VALUES) -> None:
    """Refuse the command before it builds a list of ``count`` items (or characters)."""
    if count > limit:
        raise TooManyPaths


def _assignments(argvs: Iterable[Sequence[str]], given: Values | None = None) -> Values:
    """Every value the command gives each variable, ``for`` lists included."""
    out: Values = {}
    whole: Values = {}  # what each variable holds so far, with every `X+=` joined on

    def store(name: str, values: Sequence[str], append: bool = False) -> None:
        nonlocal text
        now = whole.setdefault(name, list((given or {}).get(name, ())))
        out.setdefault(name, []).extend(values)
        word = re.escape(name)  # `for '*' in a` gives a name that is no variable
        itself = re.compile(rf"\$(?:{word}\b|\{{{word}\}})")
        if not append and not any(map(itself.search, values)):
            now.extend(values)
            return
        # shortcut: an `X+=` that a branch skips or a loop repeats is joined once; walk
        # the branches if such a command ever has to be refused.
        text += sum(len(v) * (1 + w.count("$")) + len(w) for v in now for w in values)
        _bounded(text, MAX_TEXT)
        # `$X` in a new value of X is the old value: left in, it would never stop expanding.
        full = [(v if append else "") + itself.sub(lambda _, v=v: v, w)
                for v in now or [""] for w in values]
        full = [f for f in full if f"${name}" not in f and f"${{{name}" not in f]
        if append:
            now[:] = full or now
            out[name].extend(full)
        else:
            now.extend(full)

    text = 0  # characters that the joined values fill
    listed = 0  # words that an empty `X=` or a `for` takes, counted for each of them
    for argv in argvs:
        for i, tok in enumerate(argv):
            for name, value in _SETS_DEFAULT_RE.findall(tok):
                store(name, [value])
            if m := _ASSIGN_RE.match(tok):
                name, plus, value = m.groups()
                # After `X=` comes the list of `X=(a b)`: the parentheses are gone here.
                listed += 0 if value else len(argv) - i
                _bounded(listed)
                store(name, [value] if value else argv[i + 1 :] or [""], bool(plus and value))
            elif tok == "for" and argv[i + 2 : i + 3] == ["in"]:
                listed += len(argv) - i
                _bounded(listed)
                store(argv[i + 1], argv[i + 3 :])
            elif tok == "for" and len(argv) == i + 2:  # `for x; do` walks "$@"
                store(argv[i + 1], ["$@"])
            elif tok in ("=", "+=") and argv[i + 1 : i + 2] and i and argv[i - 1].startswith("$"):
                store(argv[i - 1][1:], argv[i + 1 : i + 2], tok == "+=")
    return out
