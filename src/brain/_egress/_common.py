"""Definitions shared by the Bash (``shell``) and PowerShell (``ps``) analyzers.

A leaf: both analyzers import from here, so neither has to import the other for
a helper. ``shell`` re-exports every name.
"""
from __future__ import annotations

import os
import re
import time
from collections.abc import Sequence
from typing import NamedTuple

from .paths import Reach, is_abs_path, read_attachment_bounded, resolve_attachment_path


_OUTBOUND_BINS = frozenset(
    {
        "curl",
        "wget",
        "nc",
        "ncat",
        "netcat",
        "telnet",
        "ssh",
        "scp",
        "sftp",
        "rsync",
        "ftp",
        "lftp",
        "httpie",
        "http",
        "xh",
        "gh",
        "glab",
        "aws",
        "az",
        "gcloud",
        "gsutil",
        "s3cmd",
        "rclone",
        "kubectl",
        "mail",
        "mailx",
        "sendmail",
        "msmtp",
        "mutt",
        "osascript",
        "socat",
        "dig",
        "nslookup",
        "host",
        "whois",
    }
)


_GIT_OUTBOUND_SUBS = frozenset(
    {
        "push",
        "clone",
        "fetch",
        "pull",
        "remote",
        "ls-remote",
        "send-email",
        "submodule",
    }
)


_GIT_RISKY_CONFIG_KEYS = frozenset(
    {
        "core.sshcommand",
        "core.fsmonitor",
        "credential.helper",
        "http.proxy",
        "https.proxy",
    }
)


_GIT_GLOBAL_TAKES_ARG = frozenset(
    {
        "-c",
        "-C",
        "--git-dir",
        "--work-tree",
        "--namespace",
        "--exec-path",
        "--config-env",
        "--super-prefix",
    }
)


_UPLOAD_FLAGS = frozenset(
    {
        "-T",
        "--upload-file",
        "-K",
        "--config",
        "--post-file",
        "--body-file",
        "--netrc-file",
    }
)


_UPLOAD_EQ_PREFIXES = (
    "--post-file=",
    "--body-file=",
    "--upload-file=",
    "--config=",
    "--netrc-file=",
)


_DATA_FLAGS = frozenset(
    {
        "-d",
        "--data",
        "--data-binary",
        "--data-urlencode",
        "--data-ascii",
        "--data-raw",
        "--json",
        "-F",
        "--form",
        "--form-string",
    }
)


#: Programs that run the command after them, and their options that take a value.
#: ``control`` reads only these: to it, an unknown wrapper is the stricter case.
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
#: The same list with the names and options that the send check also needs.
_SEND_WRAPS = {
    **_WRAPS,
    "sudo": _WRAPS["sudo"] | frozenset(
        "-r -t --user --group --host --prompt --close-from --chdir --chroot --role --type "
        "--other-user --command-timeout".split()
    ),
    "doas": _WRAPS["doas"] | {"-a"},
    "stdbuf": frozenset("-i -o -e --input --output --error".split()),
    "caffeinate": frozenset("-t -w".split()),
    "flock": frozenset("-w -E --timeout --wait --conflict-exit-code".split()),
    "ionice": frozenset("-c -n -p -P -u --class --classdata --pid --pgid --uid".split()),
    "arch": frozenset("-arch -e -d".split()),
    "xcrun": frozenset("-sdk --sdk -toolchain --toolchain".split()),
}


def _wrapped_at(name: str, args: Sequence[str]) -> int:
    """Index in ``args`` of the command that the wrapper ``name`` runs."""
    takes, i = _SEND_WRAPS[name], 0
    while i < len(args) and args[i].startswith("-") and args[i] != "--":
        tok, step = args[i], 2 if args[i] in takes else 1
        # In a bundle (`sudo -Eu root`) the value follows only a last letter.
        if step == 1 and tok[1:2] != "-" and name not in ("arch", "xcrun"):
            first = next((j for j in range(1, len(tok)) if f"-{tok[j]}" in takes), 0)
            step = 2 if first == len(tok) - 1 > 0 else 1
        i += step
    i += list(args[i : i + 1]) == ["--"]
    return i + (name == "flock")  # its lock file


_INLINE_NET_RE = re.compile(
    r"(?:https?|ftp|sftp|ssh)://|\b(?:urllib|http\.client|requests|httpx|"
    r"aiohttp|socket|smtplib|ftplib|xmlrpc|XMLHttpRequest|WebSocket|"
    r"net\.connect|dgram|fetch\s*\(|Net\.WebClient|System\.Net\.Http)\b",
    re.IGNORECASE,
)


_URL_RE = re.compile(r"(?:https?|ftp|sftp|ssh)://", re.IGNORECASE)


_TOO_MANY_PATHS = (
    "too many paths to check before the deadline — REFUSING, fail-closed. "
    "Split it into smaller calls."
)


#: No real directory path is this long (Linux stops at 4096, macOS at 1024). ``cd a &&
#: cd a && …`` makes a longer one with each step, so past this the command is refused.
MAX_CWD = 4096


class ShellAnalysis(NamedTuple):
    outbound: bool
    deny_reason: str | None
    extra_text: str
    resolved_paths: tuple[str, ...] = ()
    #: Every path a word can reach, for the control-file check only (see control.py).
    words: tuple[Reach, ...] = ()


def _exhausted(deadline: float, cwd: str | None) -> bool:
    """True when the command must be refused before its next segment is read."""
    return time.monotonic() > deadline or len(cwd or "") > MAX_CWD


def _bin_name(token: str) -> str:
    base = os.path.basename(token.replace("\\", "/")).lower()
    return base[:-4] if base.endswith(".exe") else base


def _resolve_dir_change(cur_cwd: str | None, target: str) -> str | None:
    """Resolve a `cd`/`env -C` target against ``cur_cwd``; return ``None`` if dynamic."""
    if not target:
        return os.path.expanduser("~")
    if target == "-" or "$" in target:
        return None
    if (
        target == "~"
        or target.startswith("~/")
        or (os.name == "nt" and target.startswith("~\\"))
    ):
        return os.path.normpath(os.path.expanduser("~") + target[1:])
    if is_abs_path(target):
        return os.path.normpath(target)
    if cur_cwd is None:
        return None
    return os.path.normpath(os.path.join(cur_cwd, target))


def _is_git_outbound(args: list[str]) -> bool:
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "-c" and i + 1 < len(args):
            kv = args[i + 1].split("=", 1)[0].strip().lower()
            if kv in _GIT_RISKY_CONFIG_KEYS or kv.startswith(("url.", "alias.")):
                return True
            i += 2
            continue
        if tok.startswith("-c") and len(tok) > 2:
            kv = tok[2:].split("=", 1)[0].strip().lower()
            if kv in _GIT_RISKY_CONFIG_KEYS or kv.startswith(("url.", "alias.")):
                return True
            i += 1
            continue
        if tok in _GIT_GLOBAL_TAKES_ARG:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return tok.lower() in _GIT_OUTBOUND_SUBS
    return False


def _at_path(
    val: str, *, allow_form_lt: bool = False, allow_name_at: bool = False
) -> str | None:
    if val.startswith("@") and val != "@-":
        return val[1:].split(";", 1)[0] if allow_form_lt else val[1:]
    if "=@" in val:
        cand = val.split("=@", 1)[1]
        return cand.split(";", 1)[0] if allow_form_lt else cand
    if allow_name_at and "@" in val:
        prefix, cand = val.split("@", 1)
        if "=" not in prefix and cand and cand != "-":
            return cand
    if allow_form_lt and "=<" in val:
        return val.split("=<", 1)[1].split(";", 1)[0]
    return None


def _collect_attachments(name: str, args: list[str]) -> list[str]:
    files: list[str] = []
    i, n = 0, len(args)
    while i < n:
        tok = args[i]
        if tok in _UPLOAD_FLAGS and i + 1 < n:
            if args[i + 1] != "-":
                files.append(args[i + 1])
            i += 2
        elif tok in _DATA_FLAGS and i + 1 < n:
            if p := _at_path(
                args[i + 1],
                allow_form_lt=tok in ("-F", "--form"),
                allow_name_at=(tok == "--data-urlencode"),
            ):
                files.append(p)
            i += 2
        elif name == "curl" and tok in ("-H", "--header") and i + 1 < n:
            if p := _at_path(args[i + 1]):
                files.append(p)
            i += 2
        else:
            if p := _extract_inline_attachment(name, tok):
                files.append(p)
            i += 1
    return files + _option_files(name, args)


#: ``curl`` letters that take a value: the rest of the bundle, or the next word.
_CURL_VALUE = frozenset("AbcCdDeEFHKmoPQrtTuUwxXyYz")
#: ``gh`` commands where ``-F`` names a file; in ``gh api`` it is a ``key=value`` field.
_GH_BODY = frozenset(("issue", "pr", "release"))


def _option_files(name: str, args: Sequence[str]) -> list[str]:
    """Files named by bundled, abbreviated and per-program options. It only adds."""
    out: list[str | None] = []
    for tok, after in zip(args, [*args[1:], ""]):
        flag, eq, val = tok.partition("=")
        val = val if eq else after
        if name == "curl" and re.match(r"-[^-]", tok):
            out.append(_curl_bundle_file(tok, after))
        elif name == "curl" and flag == "--url-query" and not val.startswith("+"):
            out.append(_at_path(val, allow_name_at=True))
        elif name == "curl" and flag == "--cookie" and "=" not in val:
            out.append(val)
        elif name == "wget" and len(flag) > len("--post-") and any(
            full.startswith(flag) for full in ("--post-file", "--body-file")
        ):
            out.append(val)
        elif name == "gh" and _GH_BODY.intersection(args):
            if tok.startswith("-F"):
                out.append(tok[2:].removeprefix("=") or after)
            elif flag == "--notes-file":
                out.append(val)
    return [p for p in out if p and p != "-"]


def _curl_bundle_file(tok: str, after: str) -> str | None:
    at = next((j for j in range(1, len(tok)) if tok[j] in _CURL_VALUE), 0)
    if not at:
        return None
    letter, val = tok[at], tok[at + 1 :] or after
    if letter in "TK":
        return val
    if letter == "b":
        return None if "=" in val else val
    return _at_path(val, allow_form_lt=letter == "F") if letter in "dFH" else None


def _extract_inline_attachment(name: str, tok: str) -> str | None:
    if "=" in tok:
        _, rhs = tok.split("=", 1)
        if tok.startswith(_UPLOAD_EQ_PREFIXES):
            return rhs if rhs and rhs != "-" else None
        is_form = tok.startswith(("-F", "--form="))
        is_urlencode = tok.startswith("--data-urlencode=")
        return _at_path(rhs, allow_form_lt=is_form, allow_name_at=is_urlencode) or (
            rhs[1:].split(";", 1)[0]
            if is_form and rhs.startswith("<") and len(rhs) > 1
            else None
        )
    if name == "curl" and tok.startswith(("-d@", "-F@", "-H@")) and len(tok) > 3:
        cand = tok[3:]
        return cand if cand and cand != "-" else None
    if name == "curl" and tok.startswith(("-T", "-K")) and len(tok) > 2:
        cand = tok[2:]
        return cand if cand and cand != "-" else None
    return tok[1:] if tok.startswith("@") and tok != "@-" else None


def _read_all_attachments(
    attachments: list[tuple[str, str | None]],
    deadline: float,
    extra_parts: list[str],
    extra_resolved: Sequence[str] = (),
) -> ShellAnalysis:
    resolved: list[str] = list(extra_resolved)
    for path_str, att_cwd in dict.fromkeys(attachments):
        if (
            att_cwd is None
            and not is_abs_path(path_str)
            and not path_str.startswith("~")
        ):
            return ShellAnalysis(
                False,
                f"cannot resolve relative attachment {path_str!r} after dynamic directory "
                "change — REFUSING, fail-closed. Rewrite: write the file's full literal path in "
                "the command, with no variable (`--body-file /full/path/file.md`).",
                "",
            )
        resolved.append(resolve_attachment_path(path_str, att_cwd or ""))
        content, err = read_attachment_bounded(path_str, att_cwd or "", deadline)
        if err:
            return ShellAnalysis(False, f"{err} — REFUSING, fail-closed.", "")
        if content:
            extra_parts.append(content)
    return ShellAnalysis(
        True, None, "\n".join(extra_parts), tuple(dict.fromkeys(resolved))
    )
