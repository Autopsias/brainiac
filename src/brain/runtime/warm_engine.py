"""Warm engine: one resident host process that keeps the ONNX models loaded.

WHY. A cold `brain search` spent ~8 of its 14 s loading the embedder and the
reranker and warming caches; the same search in a warm process took 0.6 s
without rerank and ~9 s with it (measured 2026-11-28, load 12-42).

WHAT. The model-loading read verbs (READ_VERBS) hand their argv to this process over a Unix
socket and print its answer. The socket lives in a 0700 folder under
`config_hostpaths.host_private_base()`, so only the owning account can connect.
Each request runs the normal `cli.main` with a FRESH BrainCore (fresh index
handle, same classification filter, same read record); only the model
sessions are shared (`model_slot.shared_model`).

FALLS BACK, NEVER FAILS. No socket, a stale engine (code changed on disk), a
different BRAIN_/HF_ environment, role=vm, Windows, or any error: the CLI runs
in-process exactly as before. A miss also starts the engine in the background
for the next call; it exits after BRAIN_WARM_ENGINE_IDLE_S (default 120) idle
seconds. BRAIN_WARM_ENGINE=0 turns the whole path off.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

# Only the verbs that load a model. The engine answers one request at a time, so a
# short read (`recent`, `get`, `grep`) sent here would wait behind a search.
READ_VERBS = frozenset({"search", "hybrid-search", "diagnose", "dossier"})
_GLOBAL_OPTS_WITH_VALUE = {"--vault"}
_MAX_REQUEST = 1 << 20


def enabled() -> bool:
    return (os.environ.get("BRAIN_WARM_ENGINE", "1") != "0" and os.name == "posix"
            and hasattr(socket, "AF_UNIX"))


def _dir() -> Path:
    from ..config_hostpaths import host_private_base

    return host_private_base() / "warm-engine"


def _private_dir_ok(d: Path) -> bool:
    try:
        st = os.lstat(d)
    except OSError:
        return False
    import stat

    return stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077


def _env_key(env) -> dict:
    return {k: v for k, v in env.items()
            if (k.startswith(("BRAIN_", "HF_", "HUGGINGFACE_")) and k != "BRAIN_WARM_ENGINE")}


def _fingerprint() -> str:
    """Code identity: a changed engine file on disk makes a running engine stale."""
    import brain

    pkg = Path(brain.__file__).parent
    newest = 0.0
    for root, _dirs, files in os.walk(pkg):
        for f in files:
            if f.endswith(".py"):
                newest = max(newest, os.stat(os.path.join(root, f)).st_mtime)
    return f"{pkg}|{newest}"


def _verb(argv: list[str]) -> str | None:
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in _GLOBAL_OPTS_WITH_VALUE:
            i += 2
        elif a.startswith("--vault="):
            i += 1
        elif a.startswith("-"):
            return None  # --role, --version, -h: run in-process
        else:
            return a
    return None


def _forwardable(argv: list[str]) -> bool:
    if not enabled() or _verb(argv) not in READ_VERBS:
        return False
    if any(a in ("-h", "--help") for a in argv):
        return False
    return os.environ.get("BRAIN_ROLE", "host").strip().lower() != "vm"


def try_forward(argv: list[str]) -> int | None:
    """Run `argv` in the warm engine; None means: run it in-process."""
    if not _forwardable(argv):
        return None
    try:
        d = _dir()
        if len(str(d / "engine.sock")) > 100:  # AF_UNIX path limit (104 on macOS)
            return None
        if not _private_dir_ok(d):
            _spawn()
            return None
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.settimeout(0.5)
            try:
                s.connect(str(d / "engine.sock"))
            except OSError:
                _spawn()
                return None
            s.settimeout(None)  # a rerank may take tens of seconds
            req = {"argv": argv, "env": _env_key(os.environ), "cwd": os.getcwd(),
                   "fp": _fingerprint()}
            s.sendall(json.dumps(req).encode() + b"\n")
            s.shutdown(socket.SHUT_WR)
            reply = json.loads(_read_all(s))
        finally:
            s.close()
    except Exception:  # fail-open: any engine fault means the normal in-process run  # noqa: BLE001 — returns None so the command runs in-process
        return None
    if reply.get("fallback"):
        return None
    sys.stdout.write(reply.get("stdout", ""))
    sys.stderr.write(reply.get("stderr", ""))
    sys.stdout.flush()
    return int(reply.get("rc", 0))


def _read_all(s: socket.socket) -> bytes:
    chunks = []
    while chunk := s.recv(1 << 16):
        chunks.append(chunk)
    return b"".join(chunks)


# The child reaches up to brain.cli by name (runtime cannot import it); the
# warm-engine test boots this exact string, so a rename there fails a test.
CHILD_ENTRY = "from brain.cli import serve_warm; sys.exit(serve_warm())"


def _spawn() -> None:
    import brain

    from .._support.isolated_boot import LOAD_BRAIN

    # -I and an explicit package path: `-m` from the caller's folder would put
    # that folder first on the import path, and a planted brain/ package there would run.
    boot = LOAD_BRAIN + CHILD_ENTRY
    with contextlib.suppress(Exception):
        subprocess.Popen(
            [sys.executable, "-I", "-c", boot, str(Path(brain.__file__).parent.parent)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True, close_fds=True, cwd="/",
        )


def serve(run: Callable[[list[str]], int], idle_s: float | None = None) -> int:
    """Answer requests with `run` (cli.main), handed in by `cli.serve_warm`."""
    import fcntl

    from .. import config

    if not enabled() or config.role(None) != config.ROLE_HOST:
        return 0
    idle_s = idle_s if idle_s is not None else float(os.environ.get("BRAIN_WARM_ENGINE_IDLE_S", "120"))
    d = _dir()
    if len(str(d / "engine.sock")) > 100:
        return 1
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not _private_dir_ok(d):
        return 1
    lock = open(d / "engine.lock", "w", encoding="utf-8")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0  # another engine already runs
    path = d / "engine.sock"
    with contextlib.suppress(FileNotFoundError):
        path.unlink()
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(path))
    os.chmod(path, 0o600)
    srv.listen(16)
    srv.settimeout(idle_s)
    fp, env0, key0, cwd0 = _fingerprint(), dict(os.environ), _env_key(os.environ), os.getcwd()
    try:
        while True:
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                return 0
            with conn:
                if _handle(conn, run, fp, env0, key0, cwd0) == "stale":
                    return 0
    finally:
        srv.close()
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        lock.close()


def _handle(conn: socket.socket, run: Callable[[list[str]], int],
            fp: str, env0: dict, key0: dict, cwd0: str) -> str:
    conn.settimeout(10)
    try:
        raw = b""
        while len(raw) < _MAX_REQUEST and (chunk := conn.recv(1 << 16)):
            raw += chunk
        req = json.loads(raw)
        argv = [str(a) for a in req["argv"]]
    except Exception:  # fail-open: a bad request gets a fallback, the engine lives on  # noqa: BLE001 — replies fallback and returns "bad"; the engine stays up
        _reply(conn, {"fallback": True})
        return "bad"
    if req.get("fp") != fp:
        _reply(conn, {"fallback": True, "reason": "stale"})
        return "stale"
    if req.get("env") != key0 or not _forwardable(argv):
        _reply(conn, {"fallback": True, "reason": "env"})
        return "env"
    conn.settimeout(None)
    out, err = io.StringIO(), io.StringIO()
    try:
        os.chdir(req["cwd"])
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = run(argv)
            except SystemExit as exc:  # argparse usage errors
                rc = exc.code if isinstance(exc.code, int) else 2
    except Exception:  # fail-open: the caller re-runs in-process  # noqa: BLE001 — replies fallback so the caller re-runs in-process
        _reply(conn, {"fallback": True, "reason": "error"})
        return "error"
    finally:
        os.environ.clear()
        os.environ.update(env0)  # a command may set env defaults; never carry them over
        os.chdir(cwd0)
    _reply(conn, {"rc": rc, "stdout": out.getvalue(), "stderr": err.getvalue()})
    return "ok"


def _reply(conn: socket.socket, obj: dict) -> None:
    with contextlib.suppress(OSError):
        conn.sendall(json.dumps(obj).encode())
