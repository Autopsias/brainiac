"""Every path a shell command can reach, spelled the way the filesystem sees it.

:func:`paths.check_control_files` decides whether a path is one of the guard's
own files. This module gives it the paths: each word of a command after brace,
variable and tilde expansion, joined to every directory the command may be in.

A path that still holds ``$`` has a part nobody can know before it runs. What the
command does to the path travels beside it in :class:`paths.Reach`, never inside
the text, so nothing a session types can be mistaken for it.

Three rules keep it from guessing. What a command changes is decided by the program
that runs (:func:`_command`), never by a word that merely looks like one. Text that
a shell will run (``sh -c``, a pipe into ``sh``) is read as shell again. A list
(``find -exec``, a pipe into ``xargs``) changes only when the command that gets it
changes the path it is handed: :data:`_GIVEN` stands for that path.

This is a floor, not a perimeter: a path that an interpreter computes at run
time, or that a script on disk holds, is not visible here (docs/
security-acceptances.md, limit 4).
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from functools import partial

from . import program
from .fetch import FETCH, fetched
from ._common import _GIT_GLOBAL_TAKES_ARG, _bin_name
from .assigned import _ASSIGN_RE, MAX_TEXT, TooManyPaths, Values, _assignments, _bounded
from .defaults import SOME, edited, filled, known_words, split_words, whole_words
from .find import _FIND, _exec_bodies, _find_tests, _root_end
from .lexer import _extract_redirects_ops
from .paths import Reach, is_abs_path, joined, path_pieces, reaches_home

Tokens = Sequence[tuple[str, bool]]
Cwds = Sequence["str | None"]
#: ``(tokens, possible cwds, separator)`` for each command of a list.
Segments = Sequence[tuple[Tokens, Cwds, str]]
#: Reads shell text again: ``(text, cwds, variables)`` to the paths it reaches, or
#: None when the text cannot be read.
Nested = Callable[[str, Cwds, Values], "Iterable[Reach] | None"]

#: Stands for each path of a list, in the command that the list is handed to.
_GIVEN = "/.brainiac-given"
#: The same as a last part, where ``*`` alone would leave out ``.claude``.
_ANY_NAME = "/{.,}*"

#: Paths one command may name before duplicates go. Each costs file-system calls,
#: and Claude Code lets a call through when its hook runs out of time.
MAX_PATHS = 5000

#: Expansion steps per word; what is left over keeps its ``$`` and stays unknown.
_MAX_STEPS = 64

_VAR_RE = re.compile(r"\$(?:\{([^{}]*)\}|(\w+|[@*]))")
_ODD_VAR_RE = re.compile(r"\$[^\w{/@*]")
_PARAM_RE = re.compile(r"(\w+|[@*])(?:\[[^\]]*\])?(.*)", re.DOTALL)
_DEFAULT_RE = re.compile(r":?([-=+?])(.*)", re.DOTALL)
_BRACE_RE = re.compile(r"\{([^{}]*)\}")
_PS_VAR_RE = re.compile(r"\$\{?env:(\w+)\}?|%(\w+)%", re.IGNORECASE)
_CODE_SPLIT_RE = re.compile(r"[\s\"'`;|&<>(),=]+")
_PIN_SUFFIXES = (".engine", ".python", ".registry")
_HOME_NAMES = frozenset({"home", "userprofile"})
_PS_SWITCHES = frozenset("-recurse -r -force -fo -verbose".split())

_DESTROY = frozenset(
    "rm rmdir unlink shred srm trash truncate chmod chown chgrp chflags patch ed ex "
    "remove-item ri del erase rd clear-content clc set-acl set-content add-content "
    "sc ac out-file new-item ni".split()
)
_COMPRESS = frozenset("gzip gunzip xz bzip2 zstd".split())
#: Options with which a compressor leaves its input file alone.
_KEEPS_RE = re.compile(r"-[0-9a-z]*[cklt]|--(?:stdout|keep|list|test)")
_MOVE = frozenset("mv ln move move-item mi ren rename-item rni".split())
_COPY = frozenset("cp install rsync ditto copy copy-item cpi".split())
_UNPACK = frozenset("tar bsdtar gtar unzip".split())
_SHELLS = frozenset("bash sh zsh dash ksh".split())
_CODE = _SHELLS | frozenset(
    "python python3 py node nodejs deno bun ruby perl php "
    "awk gawk mawk osascript trap pwsh powershell cmd".split()
)
_ACTS = _DESTROY | _COMPRESS | _MOVE | _COPY | _UNPACK | _CODE | frozenset(
    "xargs sudo find git sed".split()
)
_LIST = frozenset("find fd gfind get-childitem gci dir ls".split())
#: Every name that :func:`_changes` knows.
_CHANGES = _DESTROY | _COMPRESS | _MOVE | _COPY | _UNPACK | _LIST | frozenset(
    "dd git sed gsed perl tee".split()
) | FETCH
#: Commands that change nothing on this host: their arguments are text, patterns or
#: files to read. ``ssh`` acts on another host.
_READ = frozenset(
    "echo printf grep egrep fgrep rg ag man which type cat head tail wc sort uniq cut "
    "tr jq less more file stat diff cmp comm column nl du realpath basename dirname "
    "readlink test [ true false for ssh select-string sls findstr write-output "
    "write-host get-content gc".split()
)
_GIT_READ = frozenset("commit log show diff grep add tag blame status".split())
_KEYWORDS = frozenset("if then else elif do while until ! { time coproc".split())
#: Programs that run the command after them, and their options that take a value.
_WRAPS = {
    "sudo": frozenset("-u -g -h -p -C -D -R -T -U".split()),
    "doas": frozenset("-u -C".split()),
    "env": frozenset("-u -C -S".split()),
    "xargs": frozenset("-I -L -n -P -d -s -E -J -a -R".split()),
    "nice": frozenset({"-n"}),
    "timeout": frozenset("-s -k --signal --kill-after".split()),
    "parallel": frozenset("-j -S -N -n -a -I --jobs --joblog".split()),
    **dict.fromkeys("command builtin nohup exec setsid busybox toybox".split(), frozenset[str]()),
}
#: Modes that leave the owner in, so the guard still runs from that directory.
_OPEN_MODE_RE = re.compile(
    r"[0-7]?7[0-7]{2}|[ugoa]*\+[rwxXst]+|[go]+[-+=][rwxXstugo]*"
    r"|[ugoa]*=(?=\w*r)(?=\w*w)(?=\w*[xX])[rwxXst]+"
)
_CHMOD_OPTION_RE = re.compile(r"-[RvfchHLP]+|--[a-z].*")
_CD = frozenset("cd pushd popd chdir".split())
_PS_CD = frozenset("set-location sl push-location".split())
_DIR_OPTIONS = frozenset({"-C", "--chdir", "--directory", "--work-tree"})
_DEST_OPTIONS = frozenset({"-t", "--target-directory", "-destination"})


class _Env:
    """The variables one command assigns, and what is left of its budget."""

    def __init__(
        self,
        argvs: Sequence[Sequence[str]],
        deadline: float,
        given: Values | None = None,
        nested: Nested | None = None,
    ) -> None:
        self.assigned = _merged(given or {}, _assignments(argvs, given))
        self.deadline = deadline
        self.left = MAX_PATHS
        self.text_left = MAX_TEXT
        self.nested = nested
        self.objects = False  # PowerShell: a pipe hands its paths to any command
        # A long script repeats its words; only a new one costs budget.
        self.expanded: dict[str, list[str]] = {}
        self.blanked: dict[str, list[str]] = {}
        self.depth = 0
        self.resolved: dict[tuple[str, tuple[str | None, ...]], list[str]] = {}
        self.removed: dict[str, str] = {}
        self.fragments: dict[str, dict[str, None]] = {}
        self.scanned: set[tuple[object, ...]] = set()

    def is_new(self, *scan: object) -> bool:
        """False when this text was read the same way before: its paths are known."""
        new = scan not in self.scanned
        self.scanned.add(scan)
        return new

    def spend(self, paths: list[str]) -> list[str]:
        """Count ``paths``; a padded command must be refused, never outlast the hook."""
        self.left -= len(paths)
        self.text_left -= sum(map(len, paths))
        if self.left < 0 or self.text_left < 0:
            raise TooManyPaths
        self.check_time()
        return paths

    def check_time(self) -> None:
        """For each loop whose steps cost no path: repeated words, segments, texts."""
        if time.monotonic() > self.deadline:
            raise TooManyPaths


# --- expansion ---------------------------------------------------------------


def _expand_braces(word: str) -> list[str]:
    done: list[str] = []
    todo = [word]
    for _ in range(_MAX_STEPS):
        if not todo:
            return done
        cur = todo.pop()
        found = next(
            (
                m
                for m in _BRACE_RE.finditer(cur)
                if cur[m.start() - 1 : m.start()] != "$"
                and ("," in m.group(1) or ".." in m.group(1))
            ),
            None,
        )
        if found is None:
            done.append(cur)
            continue
        inner = found.group(1)
        options = inner.split(",") if "," in inner else ["*"]
        _bounded(len(options) * len(cur), MAX_TEXT)
        todo.extend(cur[: found.start()] + o + cur[found.end() :] for o in options)
    return done + [re.sub(r"[{}]", "*", t) for t in todo]


def _lookup(name: str, assigned: Values) -> list[str]:
    if values := assigned.get(name):
        return list(dict.fromkeys(values))
    if name.lower() in _HOME_NAMES:
        return [os.path.expanduser("~")]
    # The hook's environment is a hint about the shell's, so the name also stays
    # unknown: a wrong hint must not hide the control file behind it.
    value = os.environ.get(name)
    return [value, "$_"] if value and name not in ("PWD", "OLDPWD", "_") else []


def _values(m: re.Match[str], assigned: Values) -> list[str]:
    """What one ``$X`` or ``${X…}`` can become; empty when nobody knows."""
    if m.group(2):
        return _lookup(m.group(2), assigned)
    param = _PARAM_RE.fullmatch(m.group(1))
    if not param:  # `${#X}`, `${!X}`
        return ["$_"]
    name, op = param.groups()
    known = _lookup(name, assigned)
    _bounded(len(known), MAX_PATHS)
    if not op:
        return known
    if default := _DEFAULT_RE.fullmatch(op):
        word = [] if default.group(1) == "?" else [default.group(2)]
        return [*(known or [f"${{{name}}}"]), *word]
    return [edited(value, op) for value in known] or ["$_"]


def _expand_vars(word: str, env: _Env) -> list[str]:
    if word not in env.expanded:
        found = dict.fromkeys(_expanded(word, env))
        env.expanded[word] = env.spend(list(found))
    return env.expanded[word]


def _expanded(word: str, env: _Env, blank: bool = False) -> list[str]:
    """What ``word`` can become. ``blank`` puts nothing where a value is not known."""
    # `${X:-dist}` has a default in Bash; in PowerShell it is only an odd name.
    values_of = partial(_blank_values, env=env) if blank else _values
    done: list[str] = []
    word = _ODD_VAR_RE.sub("$_", word)
    if blank:  # all at once, so a padded word cannot use up the steps below
        word = _VAR_RE.sub(partial(_shortened, env=env, values_of=values_of), word)
    todo = [word]
    for _ in range(_MAX_STEPS):
        if not todo:
            return done
        env.check_time()
        cur = todo.pop()
        for m in _VAR_RE.finditer(cur):
            if values := values_of(m, env.assigned):
                _bounded(len(todo) + len(values), MAX_PATHS)
                _bounded(len(values) * len(cur) + sum(map(len, values)), MAX_TEXT)
                todo.extend(cur[: m.start()] + v + cur[m.end() :] for v in values)
                break
        else:
            done.append(_unknown_names(cur))
    return done + [_unknown_names(t) for t in todo]


def _shortened(m: re.Match[str], env: _Env, values_of: Callable[..., list[str]]) -> str:
    """The value of ``m`` when it has only one, which is plain text and not longer."""
    env.check_time()
    first, *more = set(values_of(m, env.assigned))
    return m[0] if more or "$" in first or len(first) > len(m[0]) else first


def _blanked(value: str, env: _Env) -> list[str]:
    """``value`` with its unknown parts empty; nothing while it is being worked out."""
    if value not in env.blanked:
        env.blanked[value] = []
        env.depth += 1
        _bounded(env.depth, _MAX_STEPS)
        env.blanked[value] = _expanded(value, env, blank=True)
        env.depth -= 1
    return env.blanked[value]


def _blank_values(m: re.Match[str], assigned: Values, env: _Env) -> list[str]:
    """:func:`_values`, where a part that nobody knows is empty, as Bash reads an unset one."""
    if (m.group(1) or m.group(2)) == "PWD":
        return ["."]
    given = None if env.objects else filled(m[0], assigned, _lookup, partial(_blanked, env=env))
    known = ["" if v == "$_" else v for v in given or _values(m, assigned)]
    # Braces keep the name apart from the text after it: `${X}aude` with `X=$Y`.
    return [re.sub(r"\$(\w+)$", r"${\1}", v) for v in known] or [""]


def _emptied(word: str, known: Sequence[str], env: _Env) -> list[str]:
    """``word`` as if each variable in it with no known value and no default were empty.

    ``rm -rf ~/.claude/$X`` removes the whole directory when ``X`` is unset. A word that
    begins with the unknown part (``$BUILD/dist``) is normally somewhere else, so what is
    left of it counts only when it still spells out the home directory or a path below.
    """
    if not any("$" in w for w in known):
        return []
    out = [w.replace(SOME, "$_") for w in _expanded(word, env, blank=True) if w]
    if any(w.startswith("$") for w in known):
        out = [w for w in out if w[0] != "/" or reaches_home(w)]
    return out


def _unknown_names(word: str) -> str:
    """Spell what stays unknown as ``$X``; a default nobody reached is its own text."""
    for _ in range(_MAX_STEPS):
        word, found = re.subn(r"\$\{\w+:?[-=+]([^{}]*)\}", r"\1", word)
        if not found:
            break
    else:
        raise TooManyPaths
    word = re.sub(r"\$\{(\w*)(?:[^\w{}][^{}]*)?\}", r"$\1", word)
    return re.sub(r"\$[@*]", "$_", word)


def _resolve(word: str, cwds: Cwds, env: _Env) -> list[str]:
    key = (word, tuple(cwds))
    if key not in env.resolved:
        env.resolved[key] = list(dict.fromkeys(_resolved(word, cwds, env)))
    return env.resolved[key]


def _resolved(word: str, cwds: Cwds, env: _Env) -> list[str]:
    out: list[str] = []
    for braced in _expand_braces(word):
        known = _expand_vars(braced, env)
        words = [*known, *_emptied(braced, known, env)]
        if " " not in braced:  # Bash splits an unquoted `$Y/` whose value holds a space
            words += [p for w in words if " " in w for p in w.split() if p[0] in "/~"]
        for w in words:
            if w.startswith("~+"):
                w = "$PWD" + w[2:]
            homes = ["~", *env.assigned.get("HOME", [])] if w[:2] in ("~", "~/") else [""]
            for home in homes:
                full = os.path.expanduser(home + w[1:]) if home else w
                if full.startswith("~"):
                    full = os.path.expanduser(full)
                out.extend(env.spend(_place(full, cwds)))
    return out


def _place(word: str, cwds: Cwds) -> list[str]:
    head, _, tail = word.partition("/")
    if head == "$PWD":
        word = tail or "."
    elif word.startswith("$") or is_abs_path(word):
        return joined("", word)
    _bounded(len(word) * len(cwds), MAX_TEXT)
    return [p for c in cwds for p in joined("$PWD" if c is None else c, word)]


def _removed(text: str, env: _Env) -> str:
    """The part of program text that removes a directory."""
    if text not in env.removed:
        found = program.removing(text, env.deadline)
        if found is None:
            raise TooManyPaths
        env.removed[text] = found
    return env.removed[text]


def _fragments(text: str, env: _Env) -> dict[str, None]:
    if text not in env.fragments:
        env.fragments[text] = dict.fromkeys(_CODE_SPLIT_RE.split(text))
    return env.fragments[text]


def _code_paths(text: str, cwds: Cwds, env: _Env, removed: str) -> list[Reach]:
    """Path-like fragments of program text, which may change directory itself.

    ``removed`` is the part of the text whose paths are removed.
    """
    out: list[Reach] = []
    gone = _fragments(removed, env)
    for frag in _fragments(text, env):
        if re.search(r"[/~$]", frag):
            # A bare `/` or `~` in a program is a division or a prefix, not a target.
            change = "tree" if frag in gone and re.search(r"\w", frag) else ""
            out.extend(Reach(p, change) for p in _resolve(frag, [*cwds, None], env))
            if frag.startswith("/"):  # the end of `home + "/.claude/..."`
                out.append(Reach("$_" + frag))
        elif frag.endswith(_PIN_SUFFIXES):
            # Only the pins: the `.sh` name also belongs to the repository's copy.
            out.append(Reach("$PWD/" + frag))
    return out


# --- what one command changes ------------------------------------------------


def _operands(args: Sequence[str]) -> list[str]:
    return [a for a in args if a and not a.startswith("-")]


def _split_dest(args: Sequence[str]) -> tuple[list[str], str]:
    ops: list[str] = []
    dest = ""
    it = iter(args)
    for a in it:
        if a.lower() in _DEST_OPTIONS:
            dest = next(it, "")
        elif a.startswith("--target-directory="):
            dest = a.split("=", 1)[1]
        elif not a.startswith("-"):
            ops.append(a)
    if not dest and len(ops) > 1:
        dest = ops.pop()
    return (ops, dest)


def _copied(name: str, args: Sequence[str]) -> list[Reach]:
    """What a copy, move or link command writes or removes."""
    ops, dest = _split_dest(args)
    moves = name in _MOVE
    # `-T`, and `ln -n` when `dest` is a link, replace `dest` itself.
    replaces = r"-(?:-no-|[A-Za-z]*[Tnh])" if name == "ln" else r"-(?:-no-t|[A-Za-z]*T)"
    onto = any(re.match(replaces, a) for a in args)
    recursive = moves or name in ("rsync", "ditto") or any(
        re.match(r"-(?:-recursive|-archive|[a-z]*[ra])", a, re.IGNORECASE)
        for a in args
    )
    kind = "tree" if recursive else "file"
    out = [Reach(src, "tree") for src in ops] if moves else []
    for src in ops if dest else ():
        base = os.path.basename(src.rstrip("/"))
        # Each path of a list is a file as often as a directory.
        merges = (
            base in ("", ".", "..", "~") or name == "ditto" or onto or dest == _GIVEN
        )
        if merges or (src.endswith("/") and not moves):
            out.append(Reach(dest, kind))
        # A name nobody knows yet can be any name.
        name_in_dest = "*" if re.search(r"[${}]", base) else base
        out.append(Reach(f"{dest}/{name_in_dest}", kind))
    return out


def _unpacked(name: str, args: Sequence[str]) -> list[Reach]:
    """What an archive command writes: only extraction puts files in a directory."""
    if name == "unzip":
        if any(re.match(r"-[a-ce-z]*[lptvZ]", a) for a in args):
            return []
        into = [b for a, b in zip(args, args[1:]) if a == "-d"]
        into.extend(a[2:] for a in args if re.match(r"-d.", a))
    else:
        if "--remove-files" in args:
            return [Reach(a, "tree") for a in _operands(args)]
        options = [*args[:1], *(a for a in args if a.startswith("-"))]
        if not any(re.match(r"-?[A-Za-z]*x|--(?:ext|get)", a) for a in options):
            return []
        into = _directories(args)
    return [Reach(f"{d}/*", "file") for d in into or ["."]]


def _git_verb(args: Sequence[str]) -> list[str]:
    """``args`` of git from its verb on."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in _GIT_GLOBAL_TAKES_ARG else 1
    return list(args[i:])


def _git_changes(args: Sequence[str]) -> list[Reach]:
    """``git clean``, unless it only lists what it would remove."""
    rest = _git_verb(args)
    if rest[:1] != ["clean"]:
        return []
    if any(re.match(r"-(?:-dry-run$|[dfiqxX]*n)", a) for a in rest):
        return []
    excluded = {i + 1 for i, a in enumerate(rest) if a in ("-e", "--exclude")}
    specs = _operands([a for i, a in enumerate(rest) if i and i not in excluded])
    return [Reach(s, "tree") for s in specs or ["."]]


def _command(argv: Sequence[str]) -> int:
    """Index of the program that ``argv`` runs, behind keywords, ``X=1`` and wrappers."""
    i = 0
    while i < len(argv):
        name = _bin_name(argv[i])
        if name in _KEYWORDS or _ASSIGN_RE.match(argv[i]):
            i += 1
            continue
        if name not in _WRAPS:
            break
        i += 1
        while i < len(argv) and argv[i].startswith("-") and argv[i] != "--":
            i += 2 if argv[i] in _WRAPS[name] else 1
        i += argv[i : i + 1] == ["--"]
        i += name == "timeout"  # its duration
    return min(i, len(argv))


def _only_reads(argv: Sequence[str]) -> bool:
    name = _bin_name(argv[0]) if argv else ""
    if name == "git":
        return next(iter(_git_verb(argv[1:])), "") in _GIT_READ
    return name in _READ


def _run_names(argv: Sequence[str]) -> list[str]:
    """Names in ``argv`` that can be a program it runs.

    That is one name for a program whose arguments are known to be data, and every
    word for the rest, because an unknown wrapper can run any of them.
    """
    start = _command(argv)
    before = [n for n in map(_bin_name, argv[:start]) if n in _WRAPS]
    argv = argv[start:]
    if not argv:
        return before
    name = _bin_name(argv[0])
    if name in _FIND:
        bodies = _exec_bodies(argv)[1]
        return [*before, name, *(_bin_name(a) for body in bodies for a in body)]
    if _only_reads(argv) or name in _LIST:
        return [*before, name]
    return before + [_bin_name(a) for a in argv]


def _destroyed(name: str, args: Sequence[str]) -> list[Reach]:
    if name == "chmod":
        mode = next((a for a in args if not _CHMOD_OPTION_RE.fullmatch(a)), "")
        if all(_OPEN_MODE_RE.fullmatch(clause) for clause in mode.split(",")):
            return []
    if name in _COMPRESS and any(_KEEPS_RE.match(a) for a in args):
        return []
    deep = name not in ("rm", "unlink") or any(
        re.match(r"-[a-z-]*r|\$", a, re.IGNORECASE) for a in args
    )
    return [Reach(a, "tree" if deep else "file") for a in _operands(args)]


def _hand(body: Sequence[str], mark: str) -> list[str]:
    """``body`` with :data:`_GIVEN` for ``mark``, or a glob inside a longer path."""
    alone = re.compile(r"(?<![^\s\"'`=:;|&(])" + re.escape(mark))
    return [
        alone.sub(_GIVEN, a).replace(f"/{mark}", _ANY_NAME).replace(mark, "*")
        for a in body
    ]


def _xargs_body(argv: Sequence[str]) -> list[str] | None:
    """The command that ``xargs`` runs, with :data:`_GIVEN` where it puts each path."""
    names = [_bin_name(a) for a in argv]
    at = next((i for i, n in enumerate(names) if n in ("xargs", "parallel")), None)
    if at is None or _only_reads(argv[_command(argv) :]):
        return None
    end = at + _command(argv[at:])
    options, body = argv[at + 1 : end], argv[end:]
    mark = "{}" if names[at] == "parallel" else ""
    for a, b in zip(options, [*options[1:], ""]):
        if m := re.fullmatch(r"-[IJ](.*)|-i(.*)|--replace(?:=(.*))?", a, re.DOTALL):
            mark = next(filter(None, m.groups()), b if a in ("-I", "-J") else "{}")
    if mark and any(mark in a for a in body):
        return _hand(body, mark)
    return [*body, _GIVEN] if body else []


def _piped_body(argv: Sequence[str]) -> Sequence[str]:
    """A PowerShell command with :data:`_GIVEN` where it takes a path from the pipe."""
    if any(a.startswith(("$_", "$PSItem")) for a in argv):
        return [_GIVEN if a.startswith(("$_", "$PSItem")) else a for a in argv]
    own = next((a for a in argv[1:] if a.lower() not in _PS_SWITCHES), "-").lower()
    if not own.startswith(("-", "$")) or re.match(r"-(?:literal)?path\b", own):
        return argv
    return [*argv[:1], _GIVEN, *argv[1:]]


def _handed_changes(body: Sequence[str], cwds: Cwds, env: _Env) -> list[Reach]:
    """What ``body`` changes when it is handed :data:`_GIVEN`."""
    env.check_time()
    out = _changes(body, cwds, env)
    text, args, _ = _shell_text(body)
    if text and env.nested:
        given = _merged(env.assigned, _positional(args, 0))
        found = env.nested(text, cwds, given)
        if found is not None:
            return out + [r for r in found if r.change]
    names = {_bin_name(a) for a in body[_command(body) :]}
    texts = [text] if text else [a for a in body if re.search(r"[\s(@$]", a)]
    if names & _CODE and not _only_reads(body) and any(map(program.writes, texts)):
        out.append(Reach(_GIVEN, "tree"))
    return out


def _put_given(change: Reach, listed: Sequence[Reach]) -> list[Reach]:
    """``change`` with the paths of the list in the place of :data:`_GIVEN`."""
    if not listed:  # shell text inside a command that knows the list
        return [change]
    if not change.path.startswith(_GIVEN):
        return [change._replace(path=change.path.replace(_GIVEN, _ANY_NAME))]
    rest = change.path[len(_GIVEN) :]
    if not rest:
        return list(listed)
    below = rest if rest.startswith("/") else f"/*{rest}"
    return [Reach(f"{r.path}/**{below}", change.change) for r in listed]


def _rewritten(name: str, args: Sequence[str]) -> list[Reach]:
    if name == "dd":
        return [Reach(a[3:], "file") for a in args if a.startswith("of=")]
    in_place = name == "tee" or any(re.match(r"-\w*i", a) for a in args)
    return [Reach(a, "file") for a in _operands(args)] if in_place else []


def _downloaded(name: str, args: Sequence[str]) -> list[Reach]:
    files, folders = fetched(name, args)
    return [Reach(f, "file") for f in files] + [Reach(d, "tree") for d in folders]


def _acting(names: Sequence[str], env: _Env) -> Iterator[tuple[int, str]]:
    for i, name in enumerate(names):
        if name in _CHANGES:
            env.check_time()
            yield (i, name)


def _changes(
    argv: Sequence[str],
    cwds: Cwds,
    env: _Env,
    tests: partial[bool] | None = None,
) -> list[Reach]:
    """What ``argv`` changes, whatever wraps the command (paths not yet resolved)."""
    if (body := _xargs_body(argv)) is not None:
        return _handed_changes(body, cwds, env)
    argv = argv[_command(argv) :]
    if _only_reads(argv):
        return []
    names = [_bin_name(a) for a in argv]
    first = next((n for n in names if n and not n.startswith("-")), "")
    for i, name in _acting(names, env):
        args = argv[i + 1 :]
        if name in _LIST:
            found = _found(argv[i:], cwds, env, tests)
            if found or name == first:
                return found
        elif name in _DESTROY | _COMPRESS:
            return _destroyed(name, args)
        elif name in _MOVE | _COPY:
            return _copied(name, args)
        elif name in _UNPACK:
            return _unpacked(name, args)
        elif name in FETCH:
            return _downloaded(name, args)
        elif name == "git" and (cleaned := _git_changes(args)):
            return cleaned
        elif name in ("dd", "sed", "gsed", "perl", "tee"):
            return _rewritten(name, args)
    return []


# --- find --------------------------------------------------------------------


def _listed(argv: Sequence[str]) -> list[str]:
    """Roots that ``find`` or ``Get-ChildItem`` walks."""
    own = argv[1:] if _bin_name(argv[0]) not in _FIND else argv[1 : _root_end(argv)]
    return _operands(own) or ["."]


def _found(
    argv: Sequence[str], cwds: Cwds, env: _Env, tests: partial[bool] | None
) -> list[Reach]:
    """What ``find`` changes: the files it lists, and what its commands name."""
    expression, bodies = _exec_bodies(argv)
    if _bin_name(argv[0]) == "fd":
        runs = ("-x", "-X", "--exec", "--exec-batch")
        at = next((i for i, a in enumerate(argv) if a in runs), len(argv))
        body = list(argv[at + 1 :])
        bodies = [body if "{}" in body else [*body, "{}"]] if body else []
        argv = argv[:at]
    listed = [Reach(r, "tree", tests) for r in _listed(argv)]
    out = listed[:] if "-delete" in expression else []
    for body in bodies:
        for change in _handed_changes(_hand(body, "{}"), cwds, env):
            out.extend(_put_given(change, listed))
    return out


# --- whole commands ----------------------------------------------------------


def _merged(*sources: Values) -> Values:
    out: Values = {}
    for source in sources:
        for name, values in source.items():
            out.setdefault(name, []).extend(values)
    return out


def _positional(args: Sequence[str], first: int = 1) -> Values:
    out: Values = {str(i): [a] for i, a in enumerate(args, first)}
    return {**out, "@": list(args), "*": list(args)} if args else out


def _set_by_command(segments: Segments, heredoc_text: str) -> Values:
    """Values that ``printf -v``, ``read``, ``set --`` and a function call give."""
    out: list[Values] = []
    functions: set[str] = set()
    readers: list[str] = []
    fed = heredoc_text.split("\n")
    for tokens, _, _ in segments:
        fed.extend(_here_strings(tokens))
        argv = [t for t, is_op in _extract_redirects_ops(tokens)[0] if not is_op]
        argv = argv[_command(argv) :]
        name, args = (argv[0], argv[1:]) if argv else ("", [])
        if name == "function" or tokens[1:2] == [("(", True)]:
            functions.add(args[0] if name == "function" and args else name)
        elif name == "read":
            readers.extend(_operands(args))
        elif name == "set" or name in functions:
            out.append(_positional(args[1:] if args[:1] == ["--"] else args))
        elif name == "printf" and args[:1] == ["-v"] and len(args) > 2:
            value = args[2]
            for a in args[3:]:
                value = value.replace("%s", a, 1)
            out.append({args[1]: [value]})
        elif name in ("echo", "printf"):
            fed.extend(args)
    # Only a value that can leave the directory matters; the rest stays unknown.
    lines = [v for f in fed for v in {f, *f.split()} if v[:1] in ("~", "/", "$")]
    if lines:
        _bounded(len(readers) * len(lines))
        out.extend({r: [*lines, "$_"]} for r in readers)
    return _merged(*out)


def _directories(argv: Sequence[str]) -> list[str]:
    """Directories an option moves the command to (``git -C``, ``env --chdir=``)."""
    out = [b for a, b in zip(argv, argv[1:]) if a in _DIR_OPTIONS]
    out.extend(a.split("=", 1)[1] for a in argv if a.split("=", 1)[0] in _DIR_OPTIONS
               and "=" in a)
    out.extend(a[2:] for a in argv if a.startswith("-C") and len(a) > 2)
    return out


def _called(argv: Sequence[str], env: _Env) -> list[str]:
    """``argv`` with each variable opened that holds a command, options or a list."""
    out: list[str] = []
    opened: dict[str, list[str]] = {}
    for a in argv:
        if not a.startswith("$"):
            out.append(a)
            continue
        if a not in opened:
            env.check_time()
            listed = any(" " in v for v in env.assigned.get(a.strip("${}"), []))
            words = " ".join(_expand_vars(a, env)).split()
            acts = any(w.startswith("-") or _bin_name(w) in _ACTS for w in words)
            opened[a] = words if listed or acts else [a]
        out.extend(opened[a])
        _bounded(len(out) - len(argv))
    return out


def _here_strings(tokens: Tokens) -> list[str]:
    return [b for (a, op), (b, _) in zip(tokens, tokens[1:]) if op and a == "<<<"]


def _segment_paths(
    tokens: Tokens,
    called: Sequence[str],
    cwds: Cwds,
    env: _Env,
    listed: Sequence[Reach],
) -> list[Reach]:
    """Paths of one command; ``listed`` is what the pipe before it can hand over."""
    rem, outs, ins = _extract_redirects_ops(tokens)
    argv = [t for t, is_op in rem if not is_op]
    bases = list(cwds)
    moved = list(cwds)  # where `-C a -C b` ends: `git` changes nothing outside it
    for d in _directories(argv):
        moved = _resolve(d, moved, env)
        bases.extend(moved)
    out: list[Reach] = []
    # A bare first word is a command name, looked up on PATH and not in the cwd.
    words = argv if argv and re.search(r"[/~$=]", argv[0]) else argv[1:]
    for word in dict.fromkeys(p for t in (*words, *ins) for p in path_pieces(t)):
        out.extend(Reach(p) for p in _resolve(word, bases, env))
    if _bin_name(next(iter(called), "")) == "git":
        bases = moved
    listed = [*listed, *(Reach(w, "tree") for w in _here_strings(tokens))]
    if env.objects and listed:
        called = _piped_body(called)
    for found in _changes(called, bases, env, _find_tests(argv, env.assigned)):
        for change in _put_given(found, listed):
            env.check_time()
            paths = _resolve(change.path, bases, env)
            out.extend(change._replace(path=p) for p in paths)
    for word in dict.fromkeys(outs):
        out.extend(Reach(p, "file") for p in _resolve(word, cwds, env))
    return out


def _pipeline_paths(
    pipeline: Sequence[tuple[Tokens, Cwds]],
    env: _Env,
    heredoc_text: str,
    all_code: bool,
) -> list[Reach]:
    out: list[Reach] = []
    argvs = [
        _called([t for t, is_op in toks if not is_op], env) for toks, _ in pipeline
    ]
    calls = [
        _called([t for t, is_op in _extract_redirects_ops(toks)[0] if not is_op], env)
        for toks, _ in pipeline
    ]
    names = [_run_names(argv) for argv in argvs]
    fed = env.objects or any(n in ("xargs", "parallel") for ns in names for n in ns)
    code = all_code or any(n in _CODE for ns in names for n in ns)
    # Text for a shell is read as shell below, which knows what each `rm` takes.
    other = any(n in _CODE - _SHELLS - {"trap"} for ns in names for n in ns) or any(
        env.objects or call[:1] and call[0].startswith("$") for call in calls
    )
    inline = all_code or any(re.match(r"-\w*[ce]$|--eval", a) for v in argvs for a in v)
    listed: list[Reach] = []
    for (tokens, cwds), argv, call, ns in zip(pipeline, argvs, calls, names):
        env.check_time()
        out.extend(_segment_paths(tokens, call, cwds, env, listed))
        lists = any(n in _LIST for n in ns)
        if fed and (lists or not env.objects):
            tests = _find_tests(argv, env.assigned) if lists else None
            roots = _listed(argv[_command(argv) :]) if lists else _operands(argv[1:])
            for root in roots:
                listed.extend(Reach(p, "tree", tests) for p in _resolve(root, cwds, env))
        if code:
            texts = [t for t in argv if re.search(r"[\s(]", t)]
            for text in (*texts, heredoc_text):
                env.check_time()
                runs = other and (inline or text is heredoc_text)
                if env.is_new(text, runs, *cwds):
                    removed = _removed(text, env) if runs else ""
                    out.extend(_code_paths(text, cwds, env, removed))
    if env.nested and any(n in _SHELLS or n == "trap" for ns in names for n in ns):
        out.extend(_nested_paths(pipeline, calls, heredoc_text, env, env.nested))
    return out


def _nested_paths(
    pipeline: Sequence[tuple[Tokens, Cwds]],
    argvs: Sequence[Sequence[str]],
    heredoc_text: str,
    env: _Env,
    nested: Nested,
) -> list[Reach]:
    """Read again, as shell, each text that this pipeline gives to a shell."""
    out: list[Reach] = []
    piped = [heredoc_text]
    for (tokens, cwds), argv in zip(pipeline, argvs):
        piped.extend(_here_strings(tokens))
        text, args, reads_input = _shell_text(argv)
        texts = [text, *(piped if reads_input else ())]
        for t in dict.fromkeys(t for t in texts if t):
            env.check_time()
            if not env.is_new("nested", t, tuple(args), *cwds):
                continue
            found = nested(t, cwds, _merged(env.assigned, _positional(args, 0)))
            if found is None:  # not readable as shell, so any removal counts for all
                found = _code_paths(t, cwds, env, t if _removed(t, env) else "")
            out.extend(found)
        if _run_names(argv)[-1:] in (["echo"], ["printf"]):
            words = argv[_command(argv) + 1 :]
            piped.extend((" ".join(words), *words))
    return out


def _shell_text(argv: Sequence[str]) -> tuple[str, Sequence[str], bool]:
    """``(text of -c or trap, the arguments after it, does the shell read its input)``."""
    names = [_bin_name(a) for a in argv]
    shells = (_SHELLS | {"trap"}).intersection(_run_names(argv))
    start = names.index("-exec") if "-exec" in names else _command(argv)
    at = next((i for i in range(start, len(argv)) if names[i] in shells), None)
    if at is None:
        return ("", (), False)
    rest = argv[at + 1 :]
    if names[at] == "trap":
        return (next(iter(_operands(rest)), ""), (), False)
    i = 0
    while i < len(rest) and rest[i][:1] in ("-", "+"):
        if rest[i] in ("--version", "--help"):
            return ("", (), False)
        if re.match(r"-[A-Za-z]*c", rest[i]):
            return (rest[i + 1] if rest[i + 1 : i + 2] else "", rest[i + 2 :], False)
        if re.match(r"-[A-Za-z]*s", rest[i]):
            return ("", (), True)
        i += 2 if rest[i].endswith(("o", "O", "file")) else 1
    return ("", (), i >= len(rest) or rest[i].startswith(("/dev/", "/proc/")))


def bash_paths(
    segments: Segments,
    heredoc_text: str,
    deadline: float,
    given: Values | None = None,
    nested: Nested | None = None,
) -> list[Reach]:
    """Paths reached by ``(tokens, possible cwds, separator)`` Bash segments.

    ``given`` holds the variables of the command around this one.

    Raises :class:`TooManyPaths`, and the caller must refuse the call.
    """
    split = [(split_words(toks), cwds, sep) for toks, cwds, sep in segments]
    whole = [(whole_words(toks), cwds, sep) for toks, cwds, sep in segments]
    pieces = [([(w.text, w.is_op) for w in words], cwds, sep) for words, cwds, sep in whole]

    def env_of(*readings: Segments) -> _Env:
        read = (_set_by_command(r, heredoc_text) for r in readings)
        argvs = [argv for r in readings for argv in _argvs(r)]
        return _Env(argvs, deadline, _merged(given or {}, *read), nested)

    # Its own variables: what the other readings add can never hide a path of this one.
    out = _walked(split, env_of(split), heredoc_text)
    env = env_of(split, pieces)
    known = [
        (known_words(words, lambda name: bool(env.assigned.get(name) or _lookup(name, {}))),
         cwds, sep)
        for words, cwds, sep in whole
    ]
    for reading in (pieces, known):
        if reading != split:
            out.extend(_walked(reading, env, heredoc_text))
    return list(dict.fromkeys(out))


def _argvs(segments: Segments) -> list[list[str]]:
    return [[t for t, is_op in toks if not is_op] for toks, _, _ in segments]


def _walked(
    segments: Segments, env: _Env, heredoc_text: str, all_code: bool = False
) -> list[Reach]:
    """Paths of the whole command, for one reading of its words."""
    argvs = _argvs(segments)
    all_code = all_code or any(argv and argv[0].startswith("$") for argv in argvs)
    out: list[Reach] = []
    pipeline: list[tuple[Tokens, Cwds]] = []
    entered: dict[str, None] = {}  # each `cd` target, for when the walker has None
    lost = False  # a `cd` the segment walker did not follow (`then cd ~`, `popd`)
    for (tokens, cwds, sep), argv in zip(segments, argvs):
        env.check_time()
        lost = lost or "popd" in argv or any(a in _CD for a in argv[1:])
        if lost or None in cwds:
            known = [*(c for c in cwds if c is not None), *entered]
            cwds = known if entered and not (lost or env.objects) else [*known, None]
        at = next((i for i, a in enumerate(argv) if a in _CD), None)
        if at is not None and argv[at] != "popd":
            lost = lost or "-" in argv[at + 1 :]
            for target in _operands(argv[at + 1 :]) or ["~"]:
                entered.update(dict.fromkeys(_resolve(target, cwds, env)))
        pipeline.append((tokens, cwds))
        if sep not in ("|", "|&"):
            out.extend(_pipeline_paths(pipeline, env, heredoc_text, all_code))
            pipeline = []
    if pipeline:
        out.extend(_pipeline_paths(pipeline, env, heredoc_text, all_code))
    return out


def _ps_word(word: str) -> str:
    if word.lower() in _PS_CD:
        return "cd"
    return _PS_VAR_RE.sub(lambda m: f"${m.group(1) or m.group(2)}", word).replace(
        "\\", "/"
    )


def powershell_paths(
    segments: Sequence[tuple[Tokens, str | None, str]], deadline: float
) -> list[Reach]:
    """Paths reached by ``(tokens, cwd, separator)`` PowerShell segments."""
    plain = [([(_ps_word(t), op) for t, op in toks], [c], sep) for toks, c, sep in segments]
    env = _Env([[t for t, _ in toks] for toks, _, _ in plain], deadline)
    env.objects = True
    # Code text is always read: `[IO.File]::Delete("...")` is an ordinary expression.
    return list(dict.fromkeys(_walked(plain, env, "", True)))
