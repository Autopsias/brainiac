"""Single-writer advisory lockfile between the scheduled job and ad-hoc CLI
writes (CC-02).

Mechanism = ``fcntl.flock`` on a sidecar ``writer.lock`` file, held for the
holder's process lifetime -- deliberately NOT a pidfile ("write pid,
kill(pid, 0), break if dead"). PID reuse makes a live unrelated process
read as "holder alive", and check-then-unlink is itself racy. flock is
released by the KERNEL on crash/SIGKILL/process exit, so there is no
stale-lock heuristic to get wrong. The pid written into the file is
metadata for the error message ONLY -- never the liveness authority.

Re-entrant WITHIN one process (``sync`` self-delegates to ``rebuild``; both
must share one lock, not deadlock on it) via a module-level depth counter
keyed by the resolved lock path -- safe because this process is
single-threaded for write verbs (CLI-invoked, one command per process).

Read paths and the VM leg NEVER call this -- they must create no lock file
at all (AGENTS.md: the VM never writes the index).

Windows has no ``flock``. The equivalent is ``msvcrt.locking``, which takes a
MANDATORY byte-range lock rather than an advisory whole-file one -- so it must
target a sentinel byte far past the holder JSON at offset 0, or the kernel
would block ``current_holder`` from ever reading the metadata back. Same
kernel-releases-on-crash property, so the no-stale-heuristic reasoning above
holds on both platforms.
"""
from __future__ import annotations

import contextlib
import json
import os
import random
import secrets
import sys
import time
from pathlib import Path
from typing import Any, Generator

# The byte msvcrt locks on Windows. Must sit beyond any holder-metadata write
# (a ~100-byte JSON object at offset 0) because that lock is mandatory, not
# advisory. Locking past EOF is legal and does not extend the file.
_SENTINEL_OFFSET = 1 << 20


def _atomic_temp_path(path: Path) -> Path:
    """Return an unpredictable temporary sibling that fits ``NAME_MAX``."""
    suffix = f".{secrets.token_hex(8)}.tmp"
    try:
        name_max = int(os.pathconf(path.parent, "PC_NAME_MAX"))
    except (OSError, ValueError, AttributeError):
        name_max = 255
    keep = max(1, name_max - len(suffix.encode("utf-8")) - 1)
    stem = path.name.encode("utf-8")[:keep].decode("utf-8", "ignore")
    return path.with_name(f".{stem}{suffix}")


class WriterLockBusy(RuntimeError):
    """Raised when the writer lock could not be acquired within the bound.

    ``holder`` is a BEST-EFFORT read of the lockfile's metadata (finding 2,
    2026-07-20 dedup batch) -- it names the pid/verb that most recently wrote
    the file, never a liveness-verified fact. The metadata write itself only
    ever happens AFTER this process's own ``flock`` succeeds (see
    ``writer_lock`` below), so by construction it reflects the CURRENT holder
    at write time; the caveat below exists because reading it is still an
    unsynchronized file read racing a live writer, not because the write
    ordering is wrong.
    """

    def __init__(self, holder: dict[str, Any], verb: str):
        self.holder = holder
        self.verb = verb
        pid = holder.get("pid")
        held_verb = holder.get("verb")
        # Every branch keeps the original best-effort caveat: even a running
        # pid is not proof THIS pid holds the lock (pid reuse, and the read
        # races a live writer). `alive` narrows the caveat, it never lifts it.
        if holder.get("alive") is False:
            liveness = (
                f" -- WARNING: pid {pid} is NO LONGER RUNNING, so this metadata is "
                "STALE: it names a process that has exited. Either another process "
                "holds the lock, or this is a leaked lockfile"
            )
        elif holder.get("alive") is True:
            liveness = " -- that pid is running, though the mapping to this lock is best-effort"
        else:
            liveness = " -- holder read best-effort from lockfile metadata; stale metadata possible"
        super().__init__(
            f"writer lock busy: reportedly held by pid={pid} (verb={held_verb})"
            f"{liveness} -- could not acquire for {verb!r} within the bound"
        )


# path (str) -> depth, for this process only. Re-entrancy is process-local;
# flock itself is process-scoped (not thread-scoped), which matches the
# single-threaded-per-write-verb assumption documented above.
_DEPTH: dict[str, int] = {}
_FD: dict[str, int] = {}


def _pid_alive(pid: Any) -> bool | None:
    """Whether `pid` still names a running process. None when we cannot tell.

    UNIX ONLY, deliberately. `os.kill(pid, 0)` is the standard no-op liveness
    probe there. On Windows `os.kill` does not carry signal-0's probe
    semantics, so this returns None and the holder record stays exactly as
    best-effort as it was before.

    ponytail: pid reuse can make a dead holder read as alive. That is the
    known ceiling and it is the SAFE direction to be wrong in -- this value
    only ever downgrades a claim ("held" -> "stale"), so a false "alive" costs
    a confusing message, while a false "stale" would invite someone to break a
    lock that is genuinely held.
    """
    if sys.platform == "win32":
        return None
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # it exists; it is just not ours to signal
    except OSError:
        return None  # cannot tell -- never claim a live lock is stale
    return True


def _read_holder(lock_path: Path) -> dict[str, Any]:
    """Read the lockfile metadata, and say whether that holder is still alive.

    The record is written on acquire and NEVER cleared on release: release
    unlocks and closes the fd without truncating, and a killed process never
    reaches release at all. So the file routinely names a long-dead pid, and
    every consumer of it -- `current_holder`, `WriterLockBusy`'s message,
    `brain doctor` -- reported that dead pid as the holder.

    Field cost (2026-08-26): a maintain run's lockfile named a pid that had
    exited hours earlier, and three sessions spent the night reasoning about a
    holder that did not exist. Truncating on release does not fix it (the
    killed process is exactly the case that skips release), so the liveness
    check belongs HERE, at read time.

    Adds `alive`: True (running), False (gone -- the record is stale), or None
    (could not determine, e.g. Windows, or no pid in the record).
    """
    try:
        holder = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(holder, dict):
        return {}
    holder["alive"] = _pid_alive(holder.get("pid"))
    return holder


def open_lock_fd(lock_path: Path) -> int:
    """Open the lockfile read/write, never inheritable, never through a symlink.

    An inherited fd would keep the lock alive after the process that acquired
    it exits -- the exact leaked-lock failure mode this module exists to avoid.
    POSIX spells that ``O_CLOEXEC``; Windows spells it ``O_NOINHERIT`` and also
    needs ``O_BINARY`` so the holder JSON is written without newline
    translation.

    ``O_NOFOLLOW`` because the caller ``ftruncate``s this descriptor to write
    the holder JSON: a symlink planted at the lock name would hand that
    truncation to whatever it points at (the sqlite index, say). Both lock
    files this opens now live off the mount, so nothing should be able to plant
    one -- which is exactly why the primitive itself should not be the weak
    link if that ever stops being true. Windows has no ``O_NOFOLLOW``; there
    the flag resolves to 0 and the location is the whole defence.
    """
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    for name in ("O_CLOEXEC", "O_NOINHERIT", "O_BINARY"):
        flags |= getattr(os, name, 0)
    return os.open(str(lock_path), flags, 0o600)


_open_lock_fd = open_lock_fd


_WIN_SHARED_FDS: set[int] = set()
_WIN_LOCKFILE_FAIL_IMMEDIATELY = 0x1


def _win32_overlapped(offset: int) -> Any:
    import ctypes
    from ctypes import wintypes

    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    ov = _OVERLAPPED()
    ov.Offset = offset & 0xFFFFFFFF
    ov.OffsetHigh = (offset >> 32) & 0xFFFFFFFF
    return ov


def _win32_try_shared_lock(fd: int) -> bool:
    import ctypes
    import msvcrt

    windll = getattr(ctypes, "windll", None)
    get_osfhandle = getattr(msvcrt, "get_osfhandle", None)
    if windll is None or get_osfhandle is None:
        raise NotImplementedError("shared advisory locks on Windows require kernel32.LockFileEx")
    handle = get_osfhandle(fd)
    ov = _win32_overlapped(_SENTINEL_OFFSET)
    ok = bool(
        windll.kernel32.LockFileEx(
            handle, _WIN_LOCKFILE_FAIL_IMMEDIATELY, 0, 1, 0, ctypes.byref(ov),
        )
    )
    if ok:
        _WIN_SHARED_FDS.add(fd)
    return ok


def _win32_unlock_shared(fd: int) -> None:
    import ctypes
    import msvcrt

    windll = getattr(ctypes, "windll", None)
    get_osfhandle = getattr(msvcrt, "get_osfhandle", None)
    if windll is not None and get_osfhandle is not None:
        handle = get_osfhandle(fd)
        ov = _win32_overlapped(_SENTINEL_OFFSET)
        windll.kernel32.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(ov))
    _WIN_SHARED_FDS.discard(fd)


def try_lock(fd: int, *, shared: bool = False) -> bool:
    """Non-blocking advisory lock (shared or exclusive). True on success."""
    if os.name == "nt":
        if shared:
            return _win32_try_shared_lock(fd)
        import msvcrt

        os.lseek(fd, _SENTINEL_OFFSET, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl

    op = (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB
    try:
        fcntl.flock(fd, op)
        return True
    except OSError:
        return False


_try_lock = try_lock


def unlock(fd: int) -> None:
    """Release an advisory lock acquired via :func:`try_lock`."""
    with contextlib.suppress(OSError):
        if os.name == "nt":
            if fd in _WIN_SHARED_FDS:
                _win32_unlock_shared(fd)
                return
            import msvcrt

            os.lseek(fd, _SENTINEL_OFFSET, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)


_unlock = unlock


def _acquire_with_deadline(
    fd: int,
    deadline: float,
    try_fn: Any,
    *,
    on_timeout: Any,
) -> None:
    """Retry ``try_fn(fd)`` with clamped exponential backoff before ``deadline``."""
    delay = 0.05
    while True:
        if try_fn(fd):
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise on_timeout()
        sleep_for = min(remaining, delay * (0.5 + random.random()))
        if sleep_for > 0:
            time.sleep(sleep_for)
        delay = min(delay * 2, 2.0)
        if time.monotonic() >= deadline:
            raise on_timeout()


@contextlib.contextmanager
def advisory_file_lock(
    path: Path, *, timeout_s: float = 30.0, shared: bool = False,
) -> Generator[None, None, None]:
    """Acquire a non-reentrant shared or exclusive advisory lock on ``path``.

    Intended for host-private state locks (ADR-0015 §1.3/§2.1) such as
    ``<index_dir>/cos-state.lock`` where routine writers hold ``LOCK_SH`` and
    migrations hold ``LOCK_EX``. Raises ``TimeoutError`` on timeout.
    """
    lock_path = Path(path)
    parent_existed = lock_path.parent.exists()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if not parent_existed:
        with contextlib.suppress(OSError, ImportError):
            from .config import secure_file_permissions

            secure_file_permissions(lock_path.parent, 0o700)

    fd = open_lock_fd(lock_path)
    deadline = time.monotonic() + max(0.0, timeout_s)
    acquired = False
    try:
        mode = "shared" if shared else "exclusive"
        _acquire_with_deadline(
            fd,
            deadline,
            lambda desc: try_lock(desc, shared=shared),
            on_timeout=lambda: TimeoutError(
                f"could not acquire {mode} advisory lock on {lock_path} "
                f"within {timeout_s}s"
            ),
        )
        acquired = True
        yield
    finally:
        if acquired:
            unlock(fd)
        with contextlib.suppress(OSError):
            os.close(fd)


@contextlib.contextmanager
def vault_writer_lock(vault: Any, *, verb: str,
                      timeout: float | None = None) -> Generator[None, None, None]:
    """The single-writer lock for ``vault``, off the mount (INT-05).

    Every index-mutating verb goes through here, and there is exactly ONE lock:
    ``config.writer_lock_path``. A real host runs two engines (the launchd job
    on a ``BRAIN_BIN``-pinned build, a hand-run ``brain`` off PATH), so they
    only exclude each other once BOTH resolve this path — which makes restaging
    the pinned engine an ordered release step, not something the code can
    absorb. A second lock at the old ``<vault>/.brain/writer.lock`` was tried
    and removed: a lock on the VM-writable mount cannot provide exclusion at
    all (unlink the inode, drop a replacement, and the next holder flocks a
    different file), so it bought nothing while exposing this module's
    ``ftruncate`` to a planted symlink. See the INT-05 appendix in
    ``docs/release-runbook.md`` for the ordering it was standing in for.
    """
    from . import config

    # Acquisition-time diagnosis (INT-05 round 3): if $BRAIN_INDEX_DIR is on the
    # mount, this lock lives in app-data while the INDEX it protects does not.
    config.warn_if_lock_dir_fallback(vault)
    with writer_lock(config.writer_lock_path(vault), verb=verb, timeout=timeout):
        yield


@contextlib.contextmanager
def writer_lock(lock_path: Path, *, verb: str,
                timeout: float | None = None) -> Generator[None, None, None]:
    """Acquire the single-writer lock for ``verb``, re-entrantly.

    ``timeout`` bounds the wait (default ``$BRAIN_WRITER_LOCK_SECONDS`` or
    30s; tests use a short override). On timeout, raises ``WriterLockBusy``
    naming the current holder (pid + verb) read from the lock file.
    """
    key = str(lock_path)
    depth = _DEPTH.get(key, 0)
    if depth > 0:
        # Already held by this process (re-entrant call, e.g. sync -> rebuild).
        _DEPTH[key] = depth + 1
        try:
            yield
        finally:
            _DEPTH[key] = _DEPTH[key] - 1
        return

    bound = timeout if timeout is not None else float(
        os.environ.get("BRAIN_WRITER_LOCK_SECONDS", "30")
    )
    # Creation happens HERE, at acquisition — never in the name-resolution
    # helper that every index-mutating verb (and the read-side liveness probe)
    # calls just to learn the path.
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError, ImportError):
        from .config import secure_file_permissions

        secure_file_permissions(lock_path.parent, 0o700)

    fd = _open_lock_fd(lock_path)
    deadline = time.monotonic() + max(0.0, bound)
    acquired = False
    try:
        _acquire_with_deadline(
            fd,
            deadline,
            lambda desc: _try_lock(desc),
            on_timeout=lambda: WriterLockBusy(_read_holder(lock_path), verb),
        )
        acquired = True

        # Seek-then-write rather than os.pwrite (absent on Windows). Offset 0
        # is deliberately OUTSIDE the Windows sentinel lock range so
        # `current_holder` can still read this back while the lock is held.
        info = {"pid": os.getpid(), "verb": verb, "started": time.time()}
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, json.dumps(info).encode("utf-8"))
        _FD[key] = fd
        _DEPTH[key] = 1
        try:
            yield
        finally:
            _DEPTH[key] = 0
            del _FD[key]
    finally:
        if acquired:
            _unlock(fd)
        os.close(fd)


def current_holder(lock_path: Path) -> dict[str, Any]:
    """Read who holds -- or LAST held -- the lock, plus whether that pid is
    still running (`alive`: True / False / None-when-unknown).

    Still for status and error messages only. `alive` narrows the old blanket
    caveat rather than removing it: an `alive: False` record is definitely
    stale, but `alive: True` can still be a recycled pid (see `_pid_alive`)."""
    return _read_holder(lock_path)
