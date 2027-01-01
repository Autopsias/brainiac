"""Files that a pipe hands to a command that sends data: ``cat notes.md | curl -d @- …``.

``curl -d @- … < notes.md`` is inspected through its redirect; this gives the pipe the same
check. Only known programs that print their files count, as in the PowerShell analyzer.
What stays open is in docs/security-acceptances.md, A-06, limit 2.
"""

from __future__ import annotations

import glob
import os
import re
import time
from collections.abc import Sequence

from .assigned import TooManyPaths
from .control import _expand_braces
from .lexer import _extract_redirects_ops
from .paths import is_abs_path, resolve_attachment_path

FileAt = tuple[str, "str | None"]

READERS = frozenset(
    "cat tac nl head tail less more bat base64 base32 uuencode xxd od hexdump strings gzip "
    "gunzip zcat gzcat bzip2 bzcat xz xzcat zstd zstdcat openssl gpg age iconv sed awk gawk "
    "mawk grep egrep fgrep zgrep rg jq yq sort uniq cut paste fold fmt column comm diff join "
    "pr expand rev tar zip dd pandoc textutil plutil".split()
)
_OPENS = {"while": "loop", "until": "loop", "for": "loop", "select": "loop", "if": "if", "case": "case",
          "(": "(", "{": "{"}
_CLOSES = {"done": "loop", "fi": "if", "esac": "case", ")": "(", "}": "{"}
_BEFORE_A_COMMAND = frozenset(("if", "then", "elif", "else", "while", "until", "do", "!"))


def inner_command(tokens: Sequence[tuple[str, bool]]) -> list[str]:
    """The command that runs: ``cat f`` for ``do cat f``, ``then { cat f`` and ``case x in a) cat f``."""
    rest = list(tokens)
    while rest and rest[-1][1]:
        rest.pop()
    while rest:
        tok, is_op = rest[0]
        ops = [i for i, (_tok, op) in enumerate(rest) if op]
        if is_op or tok in _BEFORE_A_COMMAND:
            rest = rest[1:]
        elif tok == "case" and [rest[i][0] for i in ops[:2]] == ["(", ")"]:
            rest = rest[ops[1] + 1 :]
        elif ops and rest[ops[0]][0] == ")":  # the end of a `case` pattern
            rest = rest[ops[0] + 1 :]
        else:
            break
    return [tok for tok, _is_op in rest]


_SEARCHERS = frozenset(("grep", "egrep", "fgrep", "zgrep", "rg"))
# A plain text replacement. GNU sed can run a command (`e`) or write (`w`): those do not match.
_SED_REPLACE = re.compile(r"s([^\w\s\\])(?:\\.|(?!\1)[^\\])*\1(?:\\.|(?!\1)[^\\])*\1[gpiI0-9]*")

_NETWORK_NAME = re.compile(r"/dev/(?:tcp|udp|[$`{])")


def only_reads_text(name: str, args: Sequence[str]) -> bool:
    """A URL in the pattern of these commands sends nothing."""
    if name in _SEARCHERS:
        return not any(a.startswith("--pre") for a in args)
    return name == "sed" and all(
        a in ("-n", "-E", "-r", "-e") or _SED_REPLACE.fullmatch(a) is not None for a in args)


#: Programs that print or count the text they get, and run nothing from it.
_LOCAL_TEXT = frozenset(
    "cat tac nl head tail wc sort uniq cut paste tr fold fmt column rev".split()
)


def _is_local_stage(seg: Sequence[tuple[str, bool]]) -> bool:
    words = inner_command(_extract_redirects_ops(list(seg))[0])
    if not words or words[0] in ("}", "fi", "done", "esac"):
        return True
    if words[0] in _LOCAL_TEXT:
        return not any(a.startswith("--co") for a in words)  # `sort --compress-program`
    return only_reads_text(words[0], words[1:])


def _stays_local(sep: str, later: Sequence, grouped: bool) -> bool:
    """True when no later stage can send what this one prints.

    In a group or a loop the end of the pipe is unknown, so every later command counts.
    """
    for seg, next_sep in later:
        if not grouped and sep not in ("|", "|&"):
            break
        if not _is_local_stage(seg):
            return False
        sep = next_sep
    return True


def possible_folders(cwds: Sequence[str | None]) -> list[str | None]:
    """Folders that exist, and None for one that only the shell knows."""
    return [c for c in cwds if c is None or os.path.isdir(c)]


def reader_words(name: str, args: Sequence[str], cwds: Sequence[str | None]) -> tuple[FileAt, ...]:
    """Words of a file-printing command that can name a file."""
    if name not in READERS:
        return ()
    out: list[FileAt] = []
    for arg in args:
        if arg.startswith("-") or arg.isdigit():  # `--file=x`, `-fx`, a file named `2024`
            maybe = [arg] if arg.isdigit() else [arg.partition("=")[2]]
            if arg[:1] == "-" != arg[1:2]:
                maybe += [arg[i:] for i in range(2, min(len(arg), 8))]  # `-vfx`
            out += [(w, c) for w in maybe if w for c in cwds if c is not None or is_abs_path(w)]
        else:
            out += [(w, c) for w in (arg.removeprefix("if="),) if w for c in cwds]
    return tuple(out)


def is_network_target(path: str) -> bool:
    """Bash opens a connection for these names."""
    return path.startswith(("/dev/tcp/", "/dev/udp/"))


def existing_files(files: Sequence[FileAt], deadline: float) -> list[FileAt]:
    """The words that are files. An unknown folder stays, so that the guard refuses it."""
    out: list[FileAt] = []
    for word, cwd in dict.fromkeys(files):
        if word == "/dev/null":  # always empty; `grep x f /dev/null` is a usual form
            continue
        if cwd is None and not is_abs_path(word) and not word.startswith("~"):
            out.append((word, cwd))
            continue
        try:
            names = [word, *_expand_braces(word)] if "{" in word else [word]
        except TooManyPaths:
            names = [word]
        for name in names:
            path = resolve_attachment_path(name, cwd or "")
            if os.path.lexists(path):
                out += [] if os.path.isdir(path) else [(path, cwd)]
            elif glob.has_magic(path):
                for match in glob.iglob(path):
                    if time.monotonic() > deadline:
                        break  # the reader refuses once the deadline is past
                    out += [] if os.path.isdir(match) else [(match, cwd)]
    return out


class Pipes:
    """Follows one command line, and keeps the files whose text is still in a pipe."""

    def __init__(self, deadline: float, command: str) -> None:
        self._deadline = deadline
        # With a network redirect in the line, any part of it can be the send.
        # Quotes and a variable can hide the name: `/dev/t''cp/`, `/dev/$p/`.
        self.net = _NETWORK_NAME.search(command.translate(str.maketrans("", "", "'\"\\"))) is not None
        self._files: list[FileAt] = []
        self._fed = False
        self._groups: list[tuple[str, bool]] = []  # each open group or loop: does a pipe feed it?

    def stage(
        self, seg: Sequence[tuple[str, bool]], sep: str, reads: Sequence[FileAt], sends: bool,
        later: Sequence | None = None,
    ) -> list[FileAt]:
        """Take the next command; return the files to inspect because it sends them.

        ``later`` holds the commands after a ``grep`` or ``sed`` that has a URL.
        """
        closes = self._open_groups(seg)
        if later is not None and _stays_local(sep, later, bool(self._groups)):
            sends = False
        found = existing_files(self._files, self._deadline) if sends and self._fed else []
        # After a pipe, a relative word in an unknown folder is most often a pattern.
        self._files += [f for f in reads if not self._fed or f[1] is not None or is_abs_path(f[0])]
        for kind in closes:
            # A `)` that closes nothing here (`case x in a)`) must not end a loop.
            if self._groups and self._groups[-1][0] == kind:
                self._groups.pop()
        if sep in ("|", "|&"):
            self._fed = True
        else:
            self._fed = self._groups[-1][1] if self._groups else False
            if not self._groups:
                self._files = []
        return found

    def _open_groups(self, seg: Sequence[tuple[str, bool]]) -> list[str]:
        """Note each group that starts here; return the kinds that end here."""
        closes: list[str] = []
        leading = True
        for tok, is_op in seg:
            if is_op or leading:
                if tok in _OPENS:
                    self._groups.append((_OPENS[tok], self._fed))
                elif tok in _CLOSES:
                    closes.append(_CLOSES[tok])
            leading = leading and (is_op or tok in _BEFORE_A_COMMAND)
        return closes
