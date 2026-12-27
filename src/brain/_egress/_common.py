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
    return files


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
