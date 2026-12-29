"""Reads a ``curl`` or ``wget`` command: the files that its options can write.

A part of :mod:`brain._egress.control`. The host is not checked here: only a download,
log or cookie file that would replace one of the guard's own files matters.
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from typing import NamedTuple


class _Options(NamedTuple):
    short: str  # letters whose value is a file to write
    long: tuple[str, ...]
    directory: tuple[str, ...]


_OPTIONS = {
    "curl": _Options(
        "oDc",
        ("--output", "--dump-header", "--cookie-jar", "--trace", "--trace-ascii", "--stderr",
         "--libcurl", "--etag-save", "--hsts", "--alt-svc"),
        ("--output-dir",),
    ),
    "wget": _Options(
        "oaOe",
        ("--output-document", "--output-file", "--append-output", "--save-cookies",
         "--hsts-file", "--warc-file", "--rejected-log", "--execute"),
        ("-P", "--directory-prefix"),
    ),
}
FETCH = frozenset(_OPTIONS)
#: ``curl`` fills these in from the URL (``#1``) or from a variable (``{{name}}``).
_FILLED_IN_RE = re.compile(r"#\d+|\{\{.*?\}\}")


def _has(args: Sequence[str], short: str, *long: str) -> bool:
    """Is one of these options there, also bundled, joined or shortened?"""
    for arg in args:
        name = arg.partition("=")[0]
        if name.startswith("--"):
            if len(name) > 3 and any(o.startswith(name) for o in long):
                return True
        elif re.match(rf"-[A-Za-z0-9#]*(?:{short})", arg):
            return True
    return False


def _filled_in(value: str) -> list[str]:
    """``value``, with each part that ``curl`` fills in as any name or any path."""
    if not _FILLED_IN_RE.search(value):
        return [value] if value else []
    # `**` also covers a folder like `.claude`; `${curl}` is judged as an unset variable.
    return [_FILLED_IN_RE.sub(any_, value) for any_ in ("*", "**", "*/**/*", "${curl}")]


def _value(args: Sequence[str], i: int, short: str, long: Sequence[str]) -> str:
    """The value that ``args[i]`` gives to one of these options, or ``""``."""
    arg = args[i]
    after = args[i + 1] if i + 1 < len(args) else ""
    if arg.startswith("--"):
        name, joined, value = arg.partition("=")
        # Both programs accept a shortened long option.
        if len(name) > 3 and any(o.startswith(name) for o in long):
            return value if joined else after
    elif short and (m := re.match(rf"-[A-Za-z0-9#]*?[{short}]=?(.*)", arg, re.DOTALL)):
        return m.group(1) or after
    return ""


def fetched(name: str, args: Sequence[str]) -> tuple[list[str], list[str]]:
    """``(files, whole folders)`` that this ``curl`` or ``wget`` can write."""
    options = _OPTIONS[name]
    if name == "curl":
        args = [re.sub(r"^--expand-", "--", a) for a in args]
    else:  # `-n H` is `-nH`
        args = [a + b if re.fullmatch(r"-[A-Za-z0-9#]*n", a) else a
                for a, b in zip(args, [*args[1:], ""], strict=True)]
    files: list[str] = []
    into: list[str] = []
    for i in range(len(args)):
        file = _value(args, i, options.short, options.long)
        folder = _value(args, i, "P" if name == "wget" else "", options.directory)
        files.extend(_filled_in(file) if name == "curl" else [file])
        into.extend(_filled_in(folder) if name == "curl" else [folder])
    into = [d for d in into if d] or ["."]
    if name == "wget":  # `-e output_document=FILE`, `-e dir_prefix=DIR`
        given = [v.partition("=")[2].strip() for v in files if "=" in v]
        files.extend(given)
        into.extend(d for d in given if d)
    files.extend([f"{d}/{f}" for d in into if d != "." for f in files if f])
    # `curl` takes the name from the URL only with these options; `wget` always does.
    if name == "wget" or _has(args, "[OJ]", "--remote-name-all", "--remote-header-name"):
        names = {_url_name(a) for a in args if not a.startswith("-")}
        # The server, a list or a recursive walk can choose the name.
        if _has(args, "[Jie]|n[A-Za-z]*d", "--remote-header-name", "--content-disposition", "--execute",
                "--trust-server-names", "--input-file", "--no-directories",
                "--directories", "--default-page"):
            names.add("*")
        files.extend(f"{d}/{n}" for d in into for n in sorted(names) if n)
    # `wget` then builds the folders of the URL directly in its target folder.
    anywhere = name == "wget" and (
        _has(args, "n[A-Za-z]*H", "--no-host-directories", "--host-directories")
        or any("addhostdir" in re.sub(r"[-_\s]", "", a).lower() for a in args))
    return [f for f in files if f and f != "-"], into if anywhere else []


def _url_name(url: str) -> str:
    base = os.path.basename(re.split(r"[?#]", url, maxsplit=1)[0].rstrip("/"))
    # A name nobody knows yet can be any name. `wget` also decodes `%2e`.
    return "*" if re.search(r"[${}\[\]%]", base) else base
