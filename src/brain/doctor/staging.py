"""Staged-workspace, marketplace-cache, and registry-drift doctor checks."""
from __future__ import annotations

import http.client
import io
import json
import os as os
import re as re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any as Any, Callable, Optional

from ._common import (
    CURRENT as CURRENT,
    MANUAL_REQUIRED as MANUAL_REQUIRED,
    NOT_DETECTABLE as NOT_DETECTABLE,
    STALE as STALE,
    UNMANAGED as UNMANAGED,
    UNKNOWN as UNKNOWN,
    WARN as WARN,
    _read_json as _read_json,
    _read_shared_text as _read_shared_text,
    _row as _row,
    _compare as _compare,
)
from .plugins import _version_tuple as _version_tuple


def check_cos_deployed_skill() -> dict | None:
    """Lane-aware: what registered host hooks report for deployed COS skills.

    NEVER gates the exit code. Returns ``None`` when no registered host hook
    reports deployed COS skill rows.
    """
    from .. import host_hooks as _host_hooks

    hooks = _host_hooks.providers_with(_host_hooks.load_host_hooks(), "doctor_rows")
    for provider in hooks:
        rows = _host_hooks.call_hook_method(
            provider, "doctor_rows", {}, default=[],
        ) or []
        if rows:
            return rows[0]
    return None


# --------------------------------------------------------------------------
# Surface 8 — staged Cowork workspaces (tools/workspace_registry.py entries)
# --------------------------------------------------------------------------

# `check_staged_workspaces` and `check_staged_skill_bundles` are RE-EXPORTS,
# not definitions. They were defined here, hardcoding
# `Path(vault_dir) / ".brain"`. Closed Stacks (2026-08-29) rewrote both in
# `vmstaging.py` against the one relocation-aware resolver and pinned them
# with tests --- but `doctor.py`'s facade still re-exported THESE, so
# `run_doctor` kept running the co-located pair and the fixed pair was dead
# code. Measured 2026-08-31 on a vault `brain provision-local` had just
# wired correctly: two GATING `stale` rows and `brain doctor` exit 1, while
# `vmstaging`'s own resolver read the same vault as `current`. Re-exported
# rather than re-pointed in `doctor.py` so there is ONE definition and no
# second copy to drift. `check_workspace_schema` below keeps its own
# `<vault>/.brain`: the snapshot is not a STAYS-on-the-mount directory.
from .vmstaging import (  # noqa: E402,F401  (facade re-export)
    _cowork_vault_dir as _cowork_vault_dir,
    check_staged_skill_bundles as check_staged_skill_bundles,
    check_staged_workspaces as check_staged_workspaces,
)


def check_workspace_schema(registry_entries: list[dict], binary_schema_version: int) -> list[dict]:
    rows = []
    for entry in registry_entries:
        if entry.get("target") == "host":
            continue
        vault_dir = _cowork_vault_dir(entry)
        snap_meta = Path(vault_dir) / ".brain" / "snapshot" / "snapshot.manifest.json"
        surface = f"Snapshot schema ({vault_dir})"
        # Pinned: the vault folder, .brain and snapshot.
        state, text = _read_shared_text(snap_meta, 3)
        if state == "refused":
            rows.append(_row(surface, WARN, f"{snap_meta} was not read: {text}",
                             remediation="remove the planted entry, then run brain snapshot on the host"))
            continue
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):  # missing (empty text) or damaged
            data = None
        if not isinstance(data, dict):
            rows.append(_row(surface, NOT_DETECTABLE, f"{snap_meta} not found"))
            continue
        stored: Any = data.get("schema_version")
        try:
            stored_int = int(stored)
        except (TypeError, ValueError, OverflowError):  # OverflowError: 1e999
            rows.append(_row(surface, UNKNOWN, f"schema_version unreadable: {stored!r}"))
            continue
        if stored_int == binary_schema_version:
            rows.append(_row(surface, CURRENT, f"schema {stored_int} == binary {binary_schema_version}",
                             raw={"schema_version": stored_int}))
        elif stored_int > binary_schema_version:
            rows.append(_row(surface, STALE,
                             f"snapshot schema {stored_int} > binary {binary_schema_version} "
                             "(binary is OLDER than the snapshot — refresh the engine, don't rebuild down)",
                             remediation="/brainiac-update", raw={"schema_version": stored_int}))
        else:
            rows.append(_row(surface, STALE,
                             f"snapshot schema {stored_int} < binary {binary_schema_version} (stale snapshot)",
                             remediation="brain snapshot (on the host, then re-stage)",
                             raw={"schema_version": stored_int}))
    return rows


# --------------------------------------------------------------------------
# Surface — marketplace CACHE freshness (local git rev-list only, no fetch).
# Deliberately separate from "published-marketplace freshness" per hardening:
# a local checkout that hasn't been refreshed must never be reported CURRENT
# just because it matches its own stale HEAD.
# --------------------------------------------------------------------------

def check_marketplace_cache(marketplace_dir: Path) -> dict:
    surface = "Marketplace cache freshness"
    if not (marketplace_dir / ".git").exists():
        return _row(surface, NOT_DETECTABLE, f"{marketplace_dir} is not a git checkout")
    try:
        head = subprocess.run(
            ["git", "-C", str(marketplace_dir), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=15,
        ).stdout.strip()
        upstream = subprocess.run(
            ["git", "-C", str(marketplace_dir), "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
            capture_output=True, text=True, timeout=15,
        ).stdout.strip()
        if not upstream:
            return _row(surface, NOT_DETECTABLE, "no upstream tracking branch configured", raw={"head": head})
        behind = subprocess.run(
            ["git", "-C", str(marketplace_dir), "rev-list", "--count", f"HEAD..{upstream}"],
            capture_output=True, text=True, timeout=15,
        )
        if behind.returncode != 0:
            return _row(surface, UNKNOWN, behind.stderr.strip() or "git rev-list failed")
        count = int(behind.stdout.strip() or "0")
    except Exception as exc:  # noqa: BLE001 — report path: any git or parse error returns an UNKNOWN row
        return _row(surface, UNKNOWN, f"{type(exc).__name__}: {exc}")
    # HARDEN:codex-HIGH — this is LOCAL cache state only (no fetch was run),
    # so "0 commits behind the last-known origin ref" is NOT the same claim as
    # "current vs what's actually published". Never collapse the two.
    if count == 0:
        return _row(surface, CURRENT,
                    "0 commits behind local cache of origin — cache not refreshed this run; "
                    "run `brain update`/`git fetch` to compare against published",
                    raw={"commits_behind_cache": 0})
    return _row(surface, STALE,
                f"{count} commit(s) behind local cache of origin (cache not refreshed — "
                "run `brain update` to pull and compare against published)",
                remediation="git -C <marketplace-dir> pull  # or: /brainiac-update",
                raw={"commits_behind_cache": count})


# --------------------------------------------------------------------------
# Registry-drift visibility (PyPI publish addendum). OPT-IN ONLY (see
# run_doctor's ``registry_fetch`` param) — this is the one surface allowed to
# touch the network, and even then only via an injected fetcher, a single
# cached HTTPS metadata read, never by default and never inside a fixture
# test. Compares three numbers: the repo's latest git release tag, the
# locally-installed engine version, and the latest published PyPI version.
# Degrades to NOT_DETECTABLE/UNKNOWN silently offline — never raises, never
# gates (informational: a human decides whether "marketplace ahead of
# published engine" matters right now).
# --------------------------------------------------------------------------

def _latest_git_tag(repo_root: Path) -> Optional[str]:
    try:
        out = subprocess.run(
            ["git", "-C", str(repo_root), "tag", "--list", "v*", "--sort=-v:refname"],
            capture_output=True, text=True, timeout=10,
        )
    except Exception:  # fail-open: no git or no tags: version unknown  # noqa: BLE001 — best-effort probe: any git error returns None
        return None
    for line in (out.stdout or "").splitlines():
        line = line.strip()
        if line:
            return line.lstrip("v")
    return None


PYPI_DEFAULT_TIMEOUT = 3.0
PYPI_MAX_TIMEOUT = 10.0
_PYPI_MAX_RESPONSE_BYTES = 1_048_576
_PYPI_MAX_LINE_BYTES = 8192
_PYPI_MAX_HEADERS = 100
_PYPI_MAX_HEADER_BYTES = 65_536
_PYPI_MAX_REDIRECTS = 5
_PYPI_BASE_URL_ENV = "BRAIN_PYPI_BASE_URL"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_FORBIDDEN_TRAILER_HEADERS = frozenset({
    "content-length", "transfer-encoding", "host", "content-encoding", "location",
})
_FALLBACK_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[A-Za-z0-9._+-]*)$")
_HTTP_TOKEN_RE = re.compile(rb"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_STATUS_LINE_RE = re.compile(rb"^HTTP/(1\.[01]) ([0-9]{3})(?: ([^\x00-\x08\x0a-\x1f\x7f]*))?\r\n$")
_CHUNK_SIZE_RE = re.compile(rb"^[0-9A-Fa-f]{1,16}(?:[ \t]*;[^\x00-\x08\x0a-\x1f\x7f]*)?\r\n$")
_DNS_RESOLVE_CODE = (
    "import json, socket, sys; "
    "rows = socket.getaddrinfo(sys.argv[1], int(sys.argv[2]), 0, socket.SOCK_STREAM); "
    "print(json.dumps([[int(a), int(t), int(p), list(sa)] for a, t, p, _, sa in rows]))"
)
_FROZEN_DNS_SEMAPHORE = threading.Semaphore(4)


def _bounded_timeout(timeout: float) -> float:
    import math

    try:
        val = float(timeout)
    except (TypeError, ValueError):
        return PYPI_DEFAULT_TIMEOUT
    if not math.isfinite(val) or val <= 0:
        return PYPI_DEFAULT_TIMEOUT
    return min(max(val, 0.1), PYPI_MAX_TIMEOUT)


def _is_valid_version_string(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text or len(text) > 64 or any(ch.isspace() for ch in text):
        return False
    try:
        from packaging.version import InvalidVersion, Version

        try:
            Version(text)
            return True
        except InvalidVersion:
            return False
    except ImportError:
        return bool(_FALLBACK_VERSION_RE.fullmatch(text))


def _normalize_dist_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def _is_trusted_registry_url(url: str, *, allow_loopback: bool) -> tuple[bool, Optional[str]]:
    import urllib.parse

    try:
        parsed = urllib.parse.urlparse(url)
        _ = parsed.port
    except ValueError:
        return False, "malformed registry URL"
    host = (parsed.hostname or "").lower()
    if parsed.username or parsed.password or "@" in parsed.netloc:
        return False, "registry URL must not embed credentials"
    if parsed.query or parsed.fragment or "?" in url or "#" in url:
        return False, "registry URL must not include query or fragment"
    if parsed.scheme == "https" and host == "pypi.org" and parsed.port in (None, 443):
        return True, None
    if allow_loopback and parsed.scheme in ("http", "https") and host in _LOOPBACK_HOSTS:
        return True, None
    return False, f"untrusted registry URL host: {host or 'empty'}"


def _resolve_pypi_url(dist_name: str) -> tuple[Optional[str], Optional[str], bool]:
    if not dist_name or "/" in dist_name or any(ch.isspace() for ch in dist_name):
        return None, f"invalid distribution name: {dist_name!r}", False
    raw_base = os.environ.get(_PYPI_BASE_URL_ENV, "").strip()
    if not raw_base:
        return f"https://pypi.org/pypi/{dist_name}/json", None, False
    ok, err = _is_trusted_registry_url(raw_base, allow_loopback=True)
    if not ok:
        return None, err, False
    import urllib.parse

    try:
        parsed = urllib.parse.urlparse(raw_base)
    except ValueError:
        return None, "malformed registry URL", False
    allow_loopback = (parsed.hostname or "").lower() in _LOOPBACK_HOSTS
    return f"{raw_base.rstrip('/')}/pypi/{dist_name}/json", None, allow_loopback


def _is_timeout_error(exc: BaseException) -> bool:
    import urllib.error

    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    return isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, (TimeoutError, socket.timeout))


class _UntrustedRedirectError(ValueError):
    """Raised when a registry redirect or host resolution leaves the trusted origin."""


class _MalformedResponseError(ValueError):
    """Raised when an HTTP registry response violates strict RFC 9112 framing."""


def _fetch_err(reason_code: str, detail: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "version": None, "reason_code": reason_code, "detail": detail, **extra}


def _quiet(fn: Callable[..., Any], *args: Any) -> None:
    try:
        fn(*args)
    except Exception:  # noqa: BLE001 — best-effort cleanup on cancel/error
        pass


def _shutdown_and_close(sock: Any) -> None:
    _quiet(sock.shutdown, socket.SHUT_RDWR)
    _quiet(sock.close)


def _kill_and_reap(proc: Any) -> None:
    _quiet(proc.kill)
    _quiet(proc.wait, 0.5)


class _DeadlineScope:
    """Single monotonic wall-clock deadline and cancellation handle for one lookup."""

    def __init__(self, bounded: float, *, deadline: Optional[float] = None) -> None:
        self.bounded = bounded
        self.deadline = time.monotonic() + bounded if deadline is None else deadline
        self._lock = threading.Lock()
        self._cancelled = False
        self._resources: list[tuple[Any, Callable[[Any], None]]] = []

    def remaining(self) -> float:
        with self._lock:
            cancelled = self._cancelled
        rem = self.deadline - time.monotonic()
        if cancelled or rem <= 0:
            raise TimeoutError(f"overall deadline {self.bounded:.1f}s exceeded")
        return rem

    def track(self, obj: Any, closer: Callable[[Any], None]) -> Any:
        with self._lock:
            if not self._cancelled:
                self._resources.append((obj, closer))
                return obj
        closer(obj)
        raise TimeoutError(f"overall deadline {self.bounded:.1f}s exceeded")

    def untrack(self, obj: Any) -> None:
        with self._lock:
            self._resources = [pair for pair in self._resources if pair[0] is not obj]

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            items, self._resources = self._resources, []
        for obj, closer in items:
            closer(obj)


def _untrack_if_closed(scope: _DeadlineScope, sock: Any) -> None:
    try:
        closed = sock.fileno() == -1
    except Exception:  # noqa: BLE001 — closed or non-fd socket
        closed = True
    if closed:
        scope.untrack(sock)


class _DeadlineRawIO(io.RawIOBase):
    """Raw socket reader enforcing one monotonic deadline on every recv."""

    def __init__(self, raw: Any, sock: Any, scope: _DeadlineScope) -> None:
        self._raw, self._sock, self._scope = raw, sock, scope

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> Any:
        self._sock.settimeout(self._scope.remaining())
        n = self._raw.readinto(b)
        self._scope.remaining()
        return n

    def close(self) -> None:
        try:
            self._raw.close()
        finally:
            _untrack_if_closed(self._scope, self._sock)
            super().close()


class _DeadlineSocket:
    """Socket wrapper enforcing one monotonic deadline across sends and makefile reads."""

    def __init__(self, sock: Any, scope: _DeadlineScope) -> None:
        self.raw_sock, self._scope = sock, scope

    def sendall(self, data: Any, flags: int = 0) -> None:
        self.raw_sock.settimeout(self._scope.remaining())
        self.raw_sock.sendall(data, flags)
        self._scope.remaining()

    def send(self, data: Any, flags: int = 0) -> int:
        self.raw_sock.settimeout(self._scope.remaining())
        n = self.raw_sock.send(data, flags)
        self._scope.remaining()
        return n

    def makefile(self, mode: str = "r", buffering: Optional[int] = None, **kwargs: Any) -> Any:
        if "b" in mode and "r" in mode and "w" not in mode:
            wrapped = _DeadlineRawIO(self.raw_sock.makefile("rb", buffering=0), self.raw_sock, self._scope)
            return wrapped if buffering == 0 else io.BufferedReader(wrapped)
        return self.raw_sock.makefile(mode, buffering=-1 if buffering is None else buffering, **kwargs)

    def close(self) -> None:
        try:
            self.raw_sock.close()
        finally:
            _untrack_if_closed(self._scope, self.raw_sock)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.raw_sock, name)


def _run_with_deadline(
    scope: _DeadlineScope, fn: Callable[[], Any], *, cancel_on_timeout: bool = True,
) -> Any:
    """Run ``fn`` under one outer monotonic deadline; cancel tracked I/O on expiry."""
    done = threading.Event()
    box: dict[str, Any] = {}

    def _worker() -> None:
        try:
            box["result"] = fn()
        except BaseException as exc:  # noqa: BLE001 — forward worker outcome across thread boundary
            box["error"] = exc
        finally:
            done.set()

    threading.Thread(target=_worker, name="brain-pypi-lookup", daemon=True).start()
    if not done.wait(max(0.0, scope.deadline - time.monotonic())):
        if cancel_on_timeout:
            scope.cancel()
        raise TimeoutError(f"overall deadline {scope.bounded:.1f}s exceeded")
    if "error" in box:
        raise box["error"]
    scope.remaining()
    return box["result"]


def _resolve_host_in_thread(host: str, port: int, scope: _DeadlineScope) -> list[Any]:
    if not _FROZEN_DNS_SEMAPHORE.acquire(timeout=scope.remaining()):
        raise TimeoutError(f"DNS lookup deadline {scope.bounded:.1f}s exceeded")

    def _lookup() -> list[Any]:
        try:
            return socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
        finally:
            _FROZEN_DNS_SEMAPHORE.release()

    return _run_with_deadline(scope, _lookup, cancel_on_timeout=False)


def _resolve_host_with_deadline(host: str, port: int, scope: _DeadlineScope) -> list[Any]:
    """Resolve host within one deadline; IP literals skip DNS and hostnames run killably."""
    try:
        return socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM, 0, socket.AI_NUMERICHOST)
    except socket.gaierror:
        pass
    scope.remaining()
    if getattr(sys, "frozen", False) or not sys.executable:
        return _resolve_host_in_thread(host, port, scope)
    proc = subprocess.Popen(
        [sys.executable, "-I", "-B", "-S", "-c", _DNS_RESOLVE_CODE, host, str(port)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        scope.track(proc, lambda p: _quiet(p.kill))
        stdout, stderr = proc.communicate(timeout=scope.remaining())
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(f"DNS lookup deadline {scope.bounded:.1f}s exceeded") from exc
    finally:
        scope.untrack(proc)
        if proc.poll() is None:
            _kill_and_reap(proc)
    scope.remaining()
    if proc.returncode != 0:
        raise socket.gaierror((stderr or "").strip() or f"DNS lookup failed for {host}")
    try:
        return [(int(a), int(t), int(p), "", tuple(sa)) for a, t, p, sa in json.loads(stdout)]
    except (ValueError, TypeError) as exc:
        raise socket.gaierror(f"invalid DNS lookup result for {host}") from exc


def _assert_loopback_addr(sa: Any) -> None:
    import ipaddress

    raw_ip = str(sa[0]).split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(raw_ip)
    except ValueError as exc:
        raise _UntrustedRedirectError("loopback host resolved to invalid address") from exc
    if not addr.is_loopback:
        raise _UntrustedRedirectError("loopback host resolved to non-loopback address")


def _connect_one(
    addr_info: tuple[Any, ...], *, scope: _DeadlineScope, source_address: Any, require_loopback: bool,
) -> Any:
    import errno

    af, socktype, proto, _canon, sa = addr_info
    if require_loopback:
        _assert_loopback_addr(sa)
    sock = None
    try:
        rem = scope.remaining()
        sock = scope.track(socket.socket(af, socktype, proto), _shutdown_and_close)
        sock.settimeout(rem)
        if source_address:
            sock.bind(source_address)
        sock.connect(sa)
        scope.remaining()
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError as opt_err:
            if opt_err.errno != errno.ENOPROTOOPT:
                raise
        return sock
    except Exception:
        if sock is not None:
            _quiet(sock.close)
            scope.untrack(sock)
        raise


def _create_deadline_connection(
    address: tuple[str, int], *, scope: _DeadlineScope, source_address: Any = None, require_loopback: bool = False,
) -> Any:
    infos = _resolve_host_with_deadline(address[0], address[1], scope)
    if not infos:
        raise OSError("getaddrinfo returns an empty list")
    err: Optional[OSError] = None
    for info in infos:
        try:
            return _connect_one(info, scope=scope, source_address=source_address, require_loopback=require_loopback)
        except OSError as exc:
            err = exc
            if _is_timeout_error(exc):
                raise
    assert err is not None
    raise err


def _read_crlf_line(fp: Any, limit: int, scope: _DeadlineScope) -> bytes:
    scope.remaining()
    line = fp.readline(limit + 1)
    scope.remaining()
    if len(line) > limit:
        raise _MalformedResponseError("HTTP line exceeded length limit")
    if not line:
        raise http.client.IncompleteRead(b"")
    if not line.endswith(b"\r\n"):
        if b"\n" in line or b"\r" in line:
            raise _MalformedResponseError("invalid line ending in HTTP response")
        raise http.client.IncompleteRead(line)
    if b"\r" in line[:-2] or b"\n" in line[:-2]:
        raise _MalformedResponseError("bare CR or LF in HTTP line")
    return line


def _parse_header_line(line: bytes) -> tuple[str, str]:
    body = line[:-2]
    if body[:1] in (b" ", b"\t") or b":" not in body:
        raise _MalformedResponseError("malformed HTTP header line")
    name_b, val_b = body.split(b":", 1)
    if not _HTTP_TOKEN_RE.fullmatch(name_b):
        raise _MalformedResponseError("invalid HTTP header name")
    if any((b < 0x20 and b != 0x09) or b == 0x7F for b in val_b):
        raise _MalformedResponseError("invalid control byte in HTTP header value")
    return name_b.decode("ascii"), val_b.strip(b" \t").decode("latin-1")


def _read_headers_strict(fp: Any, scope: _DeadlineScope, *, trailer: bool = False) -> Any:
    headers = http.client.HTTPMessage()
    total_bytes = count = 0
    while True:
        line = _read_crlf_line(fp, _PYPI_MAX_LINE_BYTES, scope)
        total_bytes += len(line)
        if total_bytes > _PYPI_MAX_HEADER_BYTES:
            raise _MalformedResponseError("HTTP header block exceeded size limit")
        if line == b"\r\n":
            return headers
        count += 1
        if count > _PYPI_MAX_HEADERS:
            raise _MalformedResponseError("HTTP header count exceeded limit")
        name, val = _parse_header_line(line)
        if trailer and name.lower() in _FORBIDDEN_TRAILER_HEADERS:
            raise _MalformedResponseError(f"forbidden HTTP trailer header: {name}")
        headers[name] = val


def _read_exact(fp: Any, size: int, scope: _DeadlineScope) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        scope.remaining()
        part = fp.read(min(16384, remaining))
        scope.remaining()
        if not part:
            raise http.client.IncompleteRead(b"".join(chunks), remaining)
        chunks.append(part)
        remaining -= len(part)
    return b"".join(chunks)


def _read_chunked_strict(fp: Any, *, max_bytes: int, scope: _DeadlineScope) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        line = _read_crlf_line(fp, _PYPI_MAX_LINE_BYTES, scope)
        if not _CHUNK_SIZE_RE.fullmatch(line):
            raise _MalformedResponseError("invalid chunk size line in HTTP response")
        size = int(line[:-2].split(b";", 1)[0].strip(b" \t"), 16)
        if size == 0:
            _read_headers_strict(fp, scope, trailer=True)
            return b"".join(chunks)
        if total + size > max_bytes:
            raise _MalformedResponseError("registry response exceeded size limit")
        chunks.append(_read_exact(fp, size, scope))
        total += size
        if _read_exact(fp, 2, scope) != b"\r\n":
            raise _MalformedResponseError("missing CRLF terminator after HTTP chunk")


def _read_until_eof_strict(fp: Any, *, max_bytes: int, scope: _DeadlineScope) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        scope.remaining()
        chunk = fp.read(min(16384, max_bytes + 1 - total))
        scope.remaining()
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if total > max_bytes:
            raise _MalformedResponseError("registry response exceeded size limit")
        chunks.append(chunk)


def _begin_strict_response(resp: Any, scope: _DeadlineScope) -> None:
    if resp.headers is not None:
        return
    match = _STATUS_LINE_RE.fullmatch(_read_crlf_line(resp.fp, _PYPI_MAX_LINE_BYTES, scope))
    if not match:
        raise _MalformedResponseError("invalid HTTP status line")
    ver_b, code_b, reason_b = match.groups()
    resp.version = 10 if ver_b == b"1.0" else 11
    resp.code = resp.status = int(code_b.decode("ascii"))
    resp.reason = (reason_b or b"").decode("latin-1").strip()
    resp.headers = resp.msg = _read_headers_strict(resp.fp, scope)
    resp.will_close, resp.length = True, None
    _, te_tokens = _header_values(resp.headers, "Transfer-Encoding")
    resp.chunked = [tok.lower() for tok in te_tokens] == ["chunked"]


def _read_strict_body(
    resp: Any, scope: _DeadlineScope, *, max_bytes: int, expected_length: Optional[int], is_chunked: bool,
) -> bytes:
    try:
        if resp.fp is None:
            raise http.client.IncompleteRead(b"")
        if is_chunked:
            return _read_chunked_strict(resp.fp, max_bytes=max_bytes, scope=scope)
        if expected_length is not None:
            return _read_exact(resp.fp, expected_length, scope)
        return _read_until_eof_strict(resp.fp, max_bytes=max_bytes, scope=scope)
    finally:
        resp._close_conn()


def _open_deadline_tcp(conn: Any, scope: _DeadlineScope) -> Any:
    req_loop = not conn._tunnel_host and conn.host.lower() in _LOOPBACK_HOSTS
    raw = _create_deadline_connection(
        (conn.host, conn.port), scope=scope, source_address=conn.source_address, require_loopback=req_loop,
    )
    conn.sock = _DeadlineSocket(raw, scope)
    if conn._tunnel_host:
        conn._tunnel()
        return conn.sock.raw_sock
    return raw


def _wrap_deadline_tls(conn: Any, raw: Any, scope: _DeadlineScope) -> None:
    raw.settimeout(scope.remaining())
    try:
        tls = conn._context.wrap_socket(
            raw, server_hostname=conn._tunnel_host or conn.host, suppress_ragged_eofs=False,
        )
    except Exception:
        _quiet(raw.close)
        scope.untrack(raw)
        raise
    scope.untrack(raw)
    scope.track(tls, _shutdown_and_close)
    conn.sock = _DeadlineSocket(tls, scope)
    scope.remaining()


def _make_deadline_connections(scope: _DeadlineScope) -> tuple[type, type]:
    class _StrictHTTPResponse(http.client.HTTPResponse):
        def begin(self) -> None:
            _begin_strict_response(self, scope)

        def read_body_strict(
            self, *, max_bytes: int, expected_length: Optional[int], is_chunked: bool,
        ) -> bytes:
            return _read_strict_body(
                self, scope, max_bytes=max_bytes, expected_length=expected_length, is_chunked=is_chunked,
            )

    class _DeadlineHTTPConnection(http.client.HTTPConnection):
        response_class = _StrictHTTPResponse

        def connect(self) -> None:
            _open_deadline_tcp(self, scope)

    class _DeadlineHTTPSConnection(http.client.HTTPSConnection):
        response_class = _StrictHTTPResponse

        def connect(self) -> None:
            _wrap_deadline_tls(self, _open_deadline_tcp(self, scope), scope)

    return _DeadlineHTTPConnection, _DeadlineHTTPSConnection


def _build_registry_opener(scope: _DeadlineScope) -> Any:
    import urllib.request

    http_cls, https_cls = _make_deadline_connections(scope)

    class _DeadlineHTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, req: Any) -> Any:
            return self.do_open(http_cls, req)

    class _DeadlineHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req: Any) -> Any:
            return self.do_open(https_cls, req, context=self._context)  # ty: ignore[unresolved-attribute]  # typeshed omits HTTPSHandler._context

    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.ProxyHandler({}))
    opener.add_handler(_DeadlineHTTPHandler())
    opener.add_handler(_DeadlineHTTPSHandler())
    return opener


def _resolve_redirect_target(
    current_url: str, headers: Any, *, allow_loopback: bool,
) -> tuple[Optional[str], Optional[dict[str, Any]]]:
    import urllib.parse

    locations = headers.get_all("Location") if headers is not None else None
    if not locations or len(locations) != 1 or not str(locations[0]).strip():
        return None, _fetch_err("lookup_malformed", "redirect response missing single Location header")
    next_url = urllib.parse.urljoin(current_url, str(locations[0]).strip())
    ok, err = _is_trusted_registry_url(next_url, allow_loopback=allow_loopback)
    if not ok:
        return None, _fetch_err("feed_untrusted", err or "untrusted redirect target")
    return next_url, None


def _header_values(headers: Any, name: str) -> tuple[bool, list[str]]:
    if headers is None:
        return False, []
    get_all = getattr(headers, "get_all", None)
    raw_vals = get_all(name) if callable(get_all) else None
    if raw_vals is None:
        val = headers.get(name) if hasattr(headers, "get") else None
        raw_vals = [val] if val is not None else []
    if not raw_vals:
        return False, []
    tokens = [p.strip() for item in raw_vals if isinstance(item, str) for p in item.split(",") if p.strip()]
    return True, tokens


def _parse_content_length(tokens: list[str], max_bytes: int) -> tuple[Optional[int], Optional[dict[str, Any]]]:
    parsed: list[int] = []
    for tok in tokens:
        if not (tok.isascii() and tok.isdigit()):
            return None, _fetch_err("lookup_malformed", "invalid Content-Length header")
        parsed.append(int(tok))
    if len(set(parsed)) != 1:
        return None, _fetch_err("lookup_malformed", "conflicting Content-Length headers")
    if parsed[0] > max_bytes:
        return None, _fetch_err("lookup_malformed", "registry response exceeded size limit")
    return parsed[0], None


def _validate_response_framing(
    resp: Any, *, max_bytes: int,
) -> tuple[Optional[int], bool, Optional[dict[str, Any]]]:
    status = getattr(resp, "status", 200)
    if status != 200:
        reason = getattr(resp, "reason", "") or "unexpected HTTP status"
        return None, False, _fetch_err("lookup_http_error", f"HTTP {status}: {reason}", http_status=status)
    headers = getattr(resp, "headers", None)
    has_ce, raw_ce = _header_values(headers, "Content-Encoding")
    if has_ce and (not raw_ce or any(tok.lower() != "identity" for tok in raw_ce)):
        return None, False, _fetch_err("lookup_malformed", "unsupported Content-Encoding in registry response")
    has_te, raw_te = _header_values(headers, "Transfer-Encoding")
    has_cl, cl_tokens = _header_values(headers, "Content-Length")
    if has_te and has_cl:
        return None, False, _fetch_err("lookup_malformed", "ambiguous Transfer-Encoding and Content-Length headers")
    if has_te:
        if [tok.lower() for tok in raw_te] != ["chunked"] or not getattr(resp, "chunked", False):
            return None, False, _fetch_err("lookup_malformed", "unsupported Transfer-Encoding in registry response")
        return None, True, None
    if has_cl:
        if not cl_tokens:
            return None, False, _fetch_err("lookup_malformed", "invalid Content-Length header")
        expected, err = _parse_content_length(cl_tokens, max_bytes)
        return expected, False, err
    return None, False, None


def _fetch_registry_bytes(
    initial_url: str, *, scope: _DeadlineScope, allow_loopback: bool,
) -> tuple[Optional[bytes], Optional[dict[str, Any]]]:
    import urllib.request

    opener = _build_registry_opener(scope)
    current_url = initial_url
    headers = {"Accept": "application/json", "Accept-Encoding": "identity", "Connection": "close"}
    for _ in range(_PYPI_MAX_REDIRECTS + 1):
        resp = opener.open(urllib.request.Request(current_url, headers=headers), timeout=scope.remaining())
        if resp is None:
            return None, _fetch_err("feed_untrusted", "unsupported registry URL scheme")
        with resp:
            if getattr(resp, "status", None) in (301, 302, 303, 307, 308):
                next_url, err = _resolve_redirect_target(current_url, resp.headers, allow_loopback=allow_loopback)
                if err is not None:
                    return None, err
                assert next_url is not None
                current_url = next_url
                continue
            expected_length, is_chunked, framing_err = _validate_response_framing(
                resp, max_bytes=_PYPI_MAX_RESPONSE_BYTES,
            )
            if framing_err is not None:
                return None, framing_err
            raw = resp.read_body_strict(
                max_bytes=_PYPI_MAX_RESPONSE_BYTES, expected_length=expected_length, is_chunked=is_chunked,
            )
            scope.remaining()
            return raw, None
    return None, _fetch_err("lookup_http_error", f"exceeded {_PYPI_MAX_REDIRECTS} redirects")


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON key: {key!r}")
        out[key] = value
    return out


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"unsupported JSON constant: {token!r}")


def _loads_json_strict(text: str) -> Any:
    return json.loads(text, object_pairs_hook=_reject_duplicate_json_keys, parse_constant=_reject_json_constant)


def _parse_pypi_payload(raw: bytes, dist_name: str) -> dict[str, Any]:
    if len(raw) > _PYPI_MAX_RESPONSE_BYTES:
        return _fetch_err("lookup_malformed", "registry response exceeded size limit")
    try:
        data = _loads_json_strict(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        return _fetch_err("lookup_malformed", f"invalid JSON payload: {exc}")
    info = data.get("info") if isinstance(data, dict) else None
    resp_name = info.get("name") if isinstance(info, dict) else None
    if not isinstance(resp_name, str) or not resp_name.strip():
        return _fetch_err("lookup_malformed", f"missing distribution name in registry payload for {dist_name}")
    if _normalize_dist_name(resp_name) != _normalize_dist_name(dist_name):
        return _fetch_err("feed_untrusted", f"registry payload distribution {resp_name!r} does not match {dist_name!r}")
    version = info.get("version") if isinstance(info, dict) else None
    if not _is_valid_version_string(version):
        return _fetch_err("lookup_malformed", f"invalid version in registry payload: {version!r}")
    return {"ok": True, "version": str(version).strip(), "reason_code": "ok", "detail": ""}


def fetch_pypi_latest_version_detailed(
    dist_name: str = "brainiac-cli", timeout: float = PYPI_DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Bounded HTTPS/loopback PyPI lookup with explicit failure classification.

    Enforces one monotonic deadline across DNS, connect, TLS, redirects, headers,
    and body, strict RFC 9112 framing, and duplicate-key-free JSON parsing.
    Never raises and never collapses failures into an up-to-date claim.
    """
    import urllib.error

    bounded = _bounded_timeout(timeout)
    scope = _DeadlineScope(bounded)
    try:
        url, url_err, allow_loopback = _resolve_pypi_url(dist_name)
    except ValueError:
        return _fetch_err("feed_untrusted", "malformed registry URL")
    if url_err or url is None:
        return _fetch_err("feed_untrusted", url_err or "untrusted registry URL")
    try:
        raw, err = _run_with_deadline(
            scope, lambda: _fetch_registry_bytes(url, scope=scope, allow_loopback=allow_loopback),
        )
    except _UntrustedRedirectError as exc:
        return _fetch_err("feed_untrusted", str(exc))
    except _MalformedResponseError as exc:
        return _fetch_err("lookup_malformed", str(exc))
    except urllib.error.HTTPError as exc:
        code, reason = exc.code, exc.reason
        _quiet(exc.close)
        return _fetch_err("lookup_http_error", f"HTTP {code}: {reason}", http_status=code)
    except Exception as exc:  # noqa: BLE001 — network boundary: classify timeout vs network error
        if _is_timeout_error(exc):
            return _fetch_err("lookup_timeout", f"timeout after {bounded:.1f}s")
        return _fetch_err("lookup_network_error", f"{type(exc).__name__}: {exc}")
    if err is not None or raw is None:
        return err or _fetch_err("lookup_network_error", "registry lookup returned no data")
    parsed = _parse_pypi_payload(raw, dist_name)
    if scope.remaining() <= 0:
        return _fetch_err("lookup_timeout", f"timeout after {bounded:.1f}s")
    return parsed


def fetch_pypi_latest_version(dist_name: str = "brainiac-cli", timeout: float = PYPI_DEFAULT_TIMEOUT) -> Optional[str]:
    """Real HTTPS fetcher (opt-in via ``brain doctor --check-registry``); degrades to ``None`` on error."""
    result = fetch_pypi_latest_version_detailed(dist_name=dist_name, timeout=timeout)
    return result["version"] if result["ok"] else None


_CANDIDATE_RESOLVER: Optional[Callable[..., dict[str, Any]]] = None
def register_release_candidate_resolver(resolver: Optional[Callable[..., dict[str, Any]]]) -> None:
    global _CANDIDATE_RESOLVER
    _CANDIDATE_RESOLVER = resolver
def fetch_release_candidate_detailed(brainiac_home: Optional[Path] = None, *, dist_name: str = "brainiac-cli", timeout: float = PYPI_DEFAULT_TIMEOUT) -> dict[str, Any]:
    if _CANDIDATE_RESOLVER is not None:
        return _CANDIDATE_RESOLVER(brainiac_home, dist_name=dist_name, timeout=timeout)
    if brainiac_home is not None and ((brainiac_home / "pilot-enrollment.json").exists() or (brainiac_home / "pilot-enrollment.json").is_symlink() or os.environ.get("BRAIN_RELEASE_POLICY_URL", "").strip()):
        return _fetch_err("policy_missing", "release policy resolver not loaded for enrolled host")
    return fetch_pypi_latest_version_detailed(dist_name=dist_name, timeout=timeout)


def check_pypi_registry_drift(
    repo_root: Path, installed_version: str, *, fetch: Callable[[], Optional[dict]],
) -> dict:
    """``fetch`` returns a dict ``{"pypi_version": str|None}`` (or None on
    total failure) — injected so this stays testable without a live network
    call; ``brain doctor --check-registry`` wires up a real fetcher built on
    ``fetch_pypi_latest_version``."""
    surface = "PyPI registry drift"
    repo_tag = _latest_git_tag(repo_root)
    try:
        result = fetch() or {}
    except Exception as exc:  # noqa: BLE001 — report path: the injected fetcher may raise anything; returns a NOT_DETECTABLE row
        return _row(surface, NOT_DETECTABLE, f"fetch failed: {type(exc).__name__}: {exc}",
                    raw={"repo_tag": repo_tag, "installed": installed_version})
    pypi_version = result.get("pypi_version")
    if pypi_version is None:
        return _row(surface, NOT_DETECTABLE,
                    "no PyPI metadata (offline, or brainiac-cli not yet published — "
                    "use the clone/dev install until it is)",
                    raw={"repo_tag": repo_tag, "installed": installed_version})
    detail = (f"repo tag {repo_tag or 'none'} / installed {installed_version} / "
              f"PyPI latest {pypi_version}")
    if _compare(repo_tag or "0.0.0", pypi_version) > 0 or _compare(installed_version, pypi_version) > 0:
        return _row(surface, UNMANAGED,
                    f"{detail} — marketplace/skills are AHEAD of the published PyPI engine; "
                    "do not publish clean-room export docs referencing an unpublished version",
                    raw={"repo_tag": repo_tag, "installed": installed_version, "pypi": pypi_version})
    return _row(surface, CURRENT if installed_version == pypi_version else UNMANAGED, detail,
                raw={"repo_tag": repo_tag, "installed": installed_version, "pypi": pypi_version})


# --------------------------------------------------------------------------
# VM leg (role-aware doctor, 2026-07-07 addendum to ADR-0005 Ruling 2) — the
# Cowork VM only ever sees the staged zero-install copy
# (cowork_workspace_install.sh: src/brain -> .brain/engine/brain, plus
# .brain/{skills,snapshot,model,maintain-state.json}). None of the HOST-only
# surfaces above (venv, pyproject SSOT, ~/.claude plugins, marketplace clone,
# Desktop store, tools/workspace_registry.py) exist there. These checks read
# ONLY what the staged workspace itself carries.
# --------------------------------------------------------------------------
