"""Reading and WRITING ``settings.json`` — the only place this engine edits a
harness configuration file.

Split out of ``session_hook.py`` at the 2026-09-04 size ratchet. The two rules
in ``session_hook``'s own docstring are enforced HERE: on a harness-managed
``~/.claude`` nothing in this module is called at all, and everywhere else it
only ever ADDS its own entry or CORRECTS one it already owns — never another
hook's entry, never ``permissions``, never a file it failed to parse.

``session_hook`` re-exports every name, so ``brain.hooks.session_hook.<name>`` stays
the call site and the monkeypatch target for every existing caller and test.
"""
from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path
from typing import Any

from .session_hook_spec import GUARD_SCRIPT, HOOK_EVENT, HOOKS, HookSpec, _WRAPPER, _WRAPPER_TEXT  # noqa: F401
from ..atomic_temp import write_json_atomic

_PY_BASENAMES = frozenset({"python", "python3", "python.exe", "python3.exe", "pythonw.exe"})
_PY_NOARG_FLAGS = frozenset({"-I", "-s", "-S", "-E", "-u", "-B", "-O", "-OO", "-P"})


def _wrapped_program(command: Any) -> Path | None:
    """The program a timing-wrapper command runs, or None for any other shape."""
    m = _WRAPPER.fullmatch(str(command or "").strip())
    # The wrapper double-quotes the path: the shell expands `$HOME` there but never `~`,
    # so a `~` entry names a hook that does not run. Any other expansion is ambiguous.
    token = m.group(1) if m else ""
    if token.startswith("$HOME/"):
        token = str(Path.home()) + token[len("$HOME"):]
    return _program_path(token) if token.startswith("/") and not set(token) & set("$`\\") else None


def _write_json_atomic(path: Path, payload: Any) -> None:
    write_json_atomic(path, payload)


def _is_win_abs(text: str) -> bool:
    return (
        len(text) >= 3 and text[0].isalpha() and text[1] == ":" and text[2] in ("\\", "/")
    ) or text.startswith("\\\\")


def _program_path(token: str) -> Path | None:
    """One command token as an ABSOLUTE program path, or ``None``.

    ``~`` and ``$VAR`` are expanded (Claude Code writes the ``~`` form itself,
    via :func:`hook_command`) and ``.``/``..`` segments are normalised, so the
    six spellings of one destination all reduce to the same string. A token
    carrying no ``/`` is a bare command name resolved through ``$PATH`` at run
    time, and a relative one is resolved against a working directory this code
    cannot know — both are AMBIGUOUS, both return ``None``, and an ambiguous
    command is never treated as ours.
    """
    text = os.path.expandvars(os.path.expanduser(token.strip()))
    if _is_win_abs(text):
        return Path(os.path.normpath(text.replace("\\", "/")))
    if "/" not in text:
        return None
    path = Path(os.path.normpath(text))
    return path if path.is_absolute() else None


def _is_python_exe(token: str) -> bool:
    """True when ``token`` is an absolute path to a Python interpreter."""
    cleaned = token.strip("\"'")
    if not (cleaned.startswith("/") or _is_win_abs(cleaned)):
        return False
    base = os.path.basename(cleaned.replace("\\", "/")).lower()
    return base in _PY_BASENAMES or base.startswith("python3.")


def _split_command_tokens(command: Any) -> list[str]:
    text = str(command or "").strip()
    if not text:
        return []
    try:
        return shlex.split(text, posix=not ("\\" in text and not text.startswith("/")))
    except ValueError:          # unbalanced quotes: not something we wrote
        return []


def _parse_python_guard(tokens: list[str], dests: set[Path]) -> tuple[bool, bool]:
    """Return ``(owned, has_isolated_flag)`` for ``<abs-python> ... -m brain.egress_guard``."""
    if len(tokens) < 3 or not _is_python_exe(tokens[0]):
        return (False, False)
    has_isolated = False
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "-m":
            if i + 1 >= len(tokens) or tokens[i + 1] != "brain.egress_guard":
                return (False, False)
            rest = tokens[i + 2:]
            if len(rest) != 2 or rest[0] != "--hooks-dir":
                return (False, False)
            allowed_dirs = {d.parent for d in dests}
            hd = _program_path(rest[1].strip("\"'"))
            return (hd is not None and hd in allowed_dirs, has_isolated)
        if tok in _PY_NOARG_FLAGS:
            if tok == "-I":
                has_isolated = True
            i += 1
            continue
        if tok == "-X" and i + 1 < len(tokens):
            i += 2
            continue
        return (False, False)
    return (False, False)


def _owns_python_guard(
    tokens: list[str], dests: set[Path], *, require_isolated: bool = False,
) -> bool:
    """True when ``tokens`` runs our ``brain.egress_guard`` via an absolute Python."""
    owned, has_isolated = _parse_python_guard(tokens, dests)
    return owned and (has_isolated or not require_isolated)


def _norm_exe_path(path_str: str) -> str:
    cleaned = path_str.strip("\"'")
    if _is_win_abs(cleaned):
        return os.path.normpath(cleaned.replace("\\", "/")).lower()
    return os.path.normpath(os.path.abspath(os.path.expanduser(cleaned)))


def _expected_python_exes(expected_command: str | None = None) -> set[str]:
    if expected_command:
        toks = _split_command_tokens(expected_command)
        if toks:
            return {_norm_exe_path(toks[0])}
    exes = {_norm_exe_path(sys.executable)}
    try:
        exes.add(_norm_exe_path(os.path.realpath(sys.executable)))
    except OSError:
        pass
    return exes


def _command_ok(
    command: Any,
    spec: HookSpec,
    dests: set[Path] | None = None,
    *,
    windows: bool | None = None,
    expected_command: str | None = None,
) -> bool:
    """True when an owned command is valid for this platform.

    On Windows, the SEC-07 guard MUST invoke the expected pinned Python
    interpreter with ``-I -m brain.egress_guard --hooks-dir <managed>``
    (never a legacy ``.sh`` launcher, never without ``-I``, and never an
    unrelated Python executable).
    """
    is_win = (os.name == "nt") if windows is None else windows
    if not (is_win and spec.script == GUARD_SCRIPT):
        return True
    tokens = _split_command_tokens(command)
    if not tokens:
        return False
    resolved_dests = dests if dests is not None else managed_programs(None, spec.script)
    if not _owns_python_guard(tokens, resolved_dests, require_isolated=True):
        return False
    return _norm_exe_path(tokens[0]) in _expected_python_exes(expected_command)


def managed_programs(claude_home: Path | None, script: str) -> set[Path]:
    """Where an install of ``script`` by THIS code can legitimately live.

    Two entries, not one: the destination for the ``claude_home`` in hand, and
    the stock ``~/.claude/hooks/`` one that every unqualified install writes —
    a ``--claude-home`` override does not make an entry pointing at the stock
    location somebody else's hook.
    """
    homes = {Path.home() / ".claude"}
    if claude_home is not None:
        homes.add(Path(claude_home))
    return {Path(os.path.normpath(os.path.expanduser(str(h / "hooks" / script))))
            for h in homes}


def _owns(command: Any, script: str, dests: set[Path] | None = None) -> bool:
    """True when ``command`` RUNS **our** ``script`` — not merely mentions it,
    and not somebody else's file that happens to share the name.

    This was a substring test (``script in command``) until 2026-09-03, and it
    corrupted an unrelated hook (s06 round 2, H-3). Given an entry whose command
    was ``wrapper.sh --log brainiac-egress-guard.sh``, listed FIRST, migration
    read that entry as ours, rewrote ITS group's matcher to the guard's wide
    one — so someone else's hook began firing on every Bash, Write, Edit and MCP
    call — and left the real guard on the old two-tool matcher, reporting
    ``migrated, ok: True``. Two failures and a success message.

    That fix compared the first token's BASENAME, which is the same defect one
    step to the left (s06 round 3, H-4): a DIFFERENT PROGRAM with the same
    filename —``/opt/somebody-else/brainiac-egress-guard.sh`` — was still read
    as ours, took the guard's wide matcher, and the real guard was never wired.
    Six spellings of the right path passed; a different path with the right
    basename was the discriminating input, and nobody ran it.

    Ownership is now the CANONICAL PROGRAM PATH — ``shlex`` for the first token
    (so quoting is parsed rather than stripped), ``~``/``$VAR`` expanded, ``.``
    and ``..`` normalised — compared against the destinations this installer
    actually writes. A bare or relative command is ambiguous and UNOWNED. The
    cost of being wrong this way round is an extra entry of our own, never an
    edit to someone else's.
    """
    tokens = _split_command_tokens(command)
    if not tokens:
        return False
    resolved_dests = dests if dests is not None else managed_programs(None, script)
    if script == GUARD_SCRIPT and _owns_python_guard(tokens, resolved_dests):
        return True
    program = _program_path(tokens[0].strip("\"'"))
    if program is None:
        return False
    return program in resolved_dests


def _owning_groups(groups: list[Any], script: str,
                   dests: set[Path] | None = None) -> list[dict[str, Any]]:
    """EVERY group carrying an entry that runs ``script``, in file order.

    Plural on purpose: the singular version stopped at the first match, so a
    decoy entry ahead of the real one hid it completely (H-3). A settings file
    may also legitimately carry our entry under two matchers after a hand edit;
    both have to be seen for either to be corrected.
    """
    out: list[dict[str, Any]] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        if any(_owns(e.get("command"), script, dests)
               for e in (group.get("hooks") or []) if isinstance(e, dict)):
            out.append(group)
    return out


def _owning_group(groups: list[Any], script: str,
                  dests: set[Path] | None = None) -> dict[str, Any] | None:
    """The FIRST group carrying an entry that runs ``script``, or ``None``."""
    found = _owning_groups(groups, script, dests)
    return found[0] if found else None


def _matcher_ok(found: Any, spec: HookSpec) -> bool:
    """Is a group carrying our entry under an ACCEPTABLE matcher?

    A spec with ``matcher=None`` does not own the matcher — it asks to run, and
    where the owner has scoped it (``SessionStart`` takes ``startup|resume|…``)
    that scoping is the owner's call. Comparing ``None`` for equality treated
    such a group as stale and STRIPPED the owner's matcher, silently widening
    when their banner fires. A matched spec still requires its exact matcher:
    for the egress guard the matcher IS the set of doors it watches.
    """
    return True if spec.matcher is None else found == spec.matcher


def _group_commands_ok(
    group: dict[str, Any],
    spec: HookSpec,
    dests: set[Path] | None = None,
    *,
    windows: bool | None = None,
    expected_command: str | None = None,
) -> bool:
    ours = [
        e for e in (group.get("hooks") or [])
        if isinstance(e, dict) and _owns(e.get("command"), spec.script, dests)
    ]
    return bool(ours) and all(
        _command_ok(
            e.get("command"),
            spec,
            dests,
            windows=windows,
            expected_command=expected_command,
        )
        for e in ours
    )


def _registration(groups: list[Any], spec: HookSpec,
                  dests: set[Path] | None = None,
                  *, windows: bool | None = None,
                  allow_wrapper: bool = False) -> tuple[bool, Any]:
    """``(present, matcher)`` for this spec's entry. ``matcher`` is ``None``
    for a matcher-less group and meaningless when ``present`` is False.

    With SEVERAL owning groups, a correctly-matched one with a valid command
    wins — the hook does run on the doors it names — and otherwise the first is
    reported, so the row names a real stale matcher rather than an invented one.
    """
    found = _owning_groups(groups, spec.script, dests)
    valid = [g for g in found if _group_commands_ok(g, spec, dests, windows=windows)]
    is_win = os.name == "nt" if windows is None else windows
    if allow_wrapper and not is_win:
        resolved = dests if dests is not None else managed_programs(None, spec.script)
        valid = valid + [g for g in groups if isinstance(g, dict) and g not in valid
                         and any(_wrapped_program(e.get("command")) in resolved
                                 for e in (g.get("hooks") or []) if isinstance(e, dict))]
    if not valid:
        return (False, None)
    for group in valid:
        if _matcher_ok(group.get("matcher") or None, spec):
            return (True, group.get("matcher") or None)
    return (True, valid[0].get("matcher") or None)


def _already_registered(groups: list[Any], spec: HookSpec = HOOKS[0],
                        dests: set[Path] | None = None,
                        *, windows: bool | None = None, allow_wrapper: bool = False) -> bool:
    """True only when this spec's entry sits under THE MATCHER IT SHIPS.

    Path alone is not registration. Claude Code decides which tool calls reach
    a hook from the matcher of the group the entry sits in, so an entry with
    the right command under the previous release's narrower matcher is a hook
    that does not run on the doors this release added. Reading that as
    "already registered" is what made the 2026-09-02 matcher widening a no-op
    on every machine that already had the guard (adversarial review, s06
    round 1, H-1).
    """
    present, matcher = _registration(
        groups, spec, dests, windows=windows, allow_wrapper=allow_wrapper)
    return present and _matcher_ok(matcher, spec)


def _group_for(groups: list[Any], matcher: str | None) -> dict[str, Any]:
    """The group this spec's entry belongs in, created if absent.

    A matcher-less spec joins the first matcher-less group rather than adding a
    second one — that is what SessionStart already uses, and two of them run
    the same set twice. A MATCHED spec joins the group carrying its own exact
    matcher, and never a matcher-less one: appending a `PreToolUse` entry to a
    group with no matcher would run it before EVERY tool call, which is a
    different and much larger promise than the one this guard makes.
    """
    for group in groups:
        if isinstance(group, dict) and (group.get("matcher") or None) == matcher:
            return group
    group: dict[str, Any] = {"hooks": []} if matcher is None else {
        "matcher": matcher, "hooks": []}
    groups.append(group)
    return group


def _migrate_matcher(groups: list[Any], stale: dict[str, Any], spec: HookSpec,
                     dests: set[Path] | None = None,
                     *, command: str | None = None,
                     windows: bool | None = None) -> None:
    """Move this spec's OWN entries out from under a stale matcher or invalid command.

    Two shapes, and the difference matters: a group holding nothing but our
    entries can have its matcher corrected in place, which preserves anything
    the owner tuned on the entry (a raised ``timeout``, an added
    ``statusMessage``). A group we SHARE with someone else's hook must not have
    its matcher rewritten — that would silently change when THEIR hook fires —
    so our entries are lifted out verbatim and re-homed instead.
    """
    entries = [e for e in (stale.get("hooks") or []) if isinstance(e, dict)]
    ours = [e for e in entries if _owns(e.get("command"), spec.script, dests)]
    if command is not None:
        for entry in ours:
            if not _command_ok(
                entry.get("command"),
                spec,
                dests,
                windows=windows,
                expected_command=command,
            ):
                entry["command"] = command
    if _matcher_ok(stale.get("matcher") or None, spec):
        return
    if len(ours) == len(stale.get("hooks") or []):
        if spec.matcher is None:
            stale.pop("matcher", None)
        else:
            stale["matcher"] = spec.matcher
        return
    stale["hooks"] = [e for e in (stale.get("hooks") or []) if e not in ours]
    _group_for(groups, spec.matcher).setdefault("hooks", []).extend(ours)


def _write_settings(settings_path: Path, settings: Any) -> None:
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    _write_json_atomic(settings_path, settings)


def _dedupe(groups: list[Any], spec: HookSpec, dests: set[Path] | None) -> bool:
    """Collapse OUR entry to one copy under one matcher (s06 round 3, M-1).

    Migration re-homes our entries into the group carrying our matcher. If a
    group with that matcher already held one — two groups under the SAME
    matcher after a hand edit, or a decoy migration that split us across two —
    the result is the guard registered twice, so Claude Code runs it twice on
    every matching tool call. Measured at ~0.2 s each, comfortably inside the
    hook budget, so this is cosmetic today; it is deduped rather than documented
    because a second copy is also a second thing that can drift.

    Only groups whose matcher is ALREADY ours are touched, and only OUR entries
    inside them: nothing here reads or moves anybody else's hook.
    """
    before = json.dumps(groups, sort_keys=True)
    seen: list[dict[str, Any]] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        if not _matcher_ok(group.get("matcher") or None, spec):
            continue
        kept: list[Any] = []
        for entry in group.get("hooks") or []:
            if not (isinstance(entry, dict)
                    and _owns(entry.get("command"), spec.script, dests)):
                kept.append(entry)
                continue
            if any(e.get("command") == entry.get("command") for e in seen):
                continue                       # a duplicate of one we kept
            seen.append(entry)
            kept.append(entry)
        group["hooks"] = kept
    # A group we emptied by deduping, and that carries nothing else, goes.
    groups[:] = [g for g in groups
                 if not (isinstance(g, dict) and g.get("hooks") == []
                         and _matcher_ok(g.get("matcher") or None, spec)
                         and g.get("matcher") is not None)]
    return json.dumps(groups, sort_keys=True) != before


def _low_timeout_entries(groups: list[Any], spec: HookSpec,
                         dests: set[Path] | None) -> list[dict[str, Any]]:
    """OUR entries, in every group, whose ``timeout`` is below the spec's or not a number.

    Claude Code lets a call through once a hook passes its timeout, so an entry
    below the guard's own budget fails OPEN on a slow check. An absent timeout
    means Claude Code's 60 s default and is fine.
    """
    floor = spec.entry.get("timeout")
    if not isinstance(floor, (int, float)):
        return []
    low = []
    for group in _owning_groups(groups, spec.script, dests):
        for entry in group.get("hooks") or []:
            if not (isinstance(entry, dict) and _owns(entry.get("command"), spec.script, dests)):
                continue
            if "timeout" not in entry:
                continue
            current = entry["timeout"]
            numeric = isinstance(current, (int, float)) and not isinstance(current, bool)
            if not numeric or current < floor:
                low.append(entry)
    return low


def _raise_timeouts(groups: list[Any], spec: HookSpec,
                    dests: set[Path] | None) -> bool:
    """Set OUR low or non-numeric timeouts to the spec's; True if any moved.

    A registration keeps the timeout it was written with, so the 2026-11-29 raise
    of the guard budget (4 s -> 12 s) would otherwise sit under an old 5 s entry.
    A higher value the owner set is kept.
    """
    low = _low_timeout_entries(groups, spec, dests)
    for entry in low:
        entry["timeout"] = spec.entry["timeout"]
    return bool(low)


def _register(settings_path: Path, command: str, spec: HookSpec,
              *, windows: bool | None = None) -> str:
    """Add this spec's entry unless one is already there, under the right matcher.

    Returns ``"added"``, ``"already-registered"``, ``"migrated"``,
    ``"timeout-raised"``, or
    ``"unparseable"``."""
    settings: Any = {}
    if settings_path.exists():
        settings = _read_settings(settings_path)
        if not isinstance(settings, dict):
            return "unparseable"

    hooks = settings.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        return "unparseable"
    groups = hooks.setdefault(spec.event, [])
    if not isinstance(groups, list):
        return "unparseable"

    # WHERE OUR OWN ENTRY MAY POINT: the destination we are about to write, the
    # one for THIS claude_home, and the stock `~/.claude/hooks/` one a previous
    # unqualified install wrote. Anything else with the same filename belongs to
    # somebody else and is never touched (s06 round 3, H-4).
    dests = managed_programs(settings_path.parent, spec.script)
    here = _program_path(command)
    if here is not None:
        dests.add(here)
    owning = _owning_groups(groups, spec.script, dests)
    stale = [
        g for g in owning
        if not _matcher_ok(g.get("matcher") or None, spec)
        or not _group_commands_ok(
            g, spec, dests, windows=windows, expected_command=command
        )
    ]
    if owning and not stale:
        # NOTHING IS WRITTEN unless the dedupe actually removed a duplicate.
        # This module's contract is that a no-op run touches no file — a
        # rewrite would also reformat an owner's settings.json every time.
        deduped = _dedupe(groups, spec, dests)
        if _raise_timeouts(groups, spec, dests):
            _write_settings(settings_path, settings)
            return "timeout-raised"
        if deduped:
            _write_settings(settings_path, settings)
        return "already-registered"
    outcome = "added"
    if stale:
        # EVERY stale group, not the first (H-3). One decoy ahead of the real
        # entry used to consume the whole migration.
        for group in stale:
            _migrate_matcher(groups, group, spec, dests, command=command, windows=windows)
        outcome = "migrated"
    else:
        group = _group_for(groups, spec.matcher)
        group.setdefault("hooks", []).append({**spec.entry, "command": command})
    _dedupe(groups, spec, dests)
    _raise_timeouts(groups, spec, dests)

    _write_settings(settings_path, settings)
    return outcome


def _read_settings(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _event_groups(settings: dict[str, Any], event: str = HOOK_EVENT) -> list[Any]:
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return []
    groups = hooks.get(event)
    return groups if isinstance(groups, list) else []
