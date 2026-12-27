"""Machine-wide cap on concurrent model work (load + inference).

WHY. One `brain search` peaks at ~4 GB for a few seconds: loading the fp32
reranker alone measures 3.0 GB, a 15-pair rerank adds ~1 GB (measured
2026-10-18, M4 Pro). On 2026-10-18 three subagents ran ten searches at once on
a 24 GB Mac; macOS recorded ten Python processes at 4.1-6.8 GB each and the
machine froze until a forced reset. Jetsam stopped only small system daemons,
never the searches. Nothing in brain bounded how many ran together.

WHAT. `model_slot()` waits for one of `$BRAIN_MODEL_SLOTS` (default 2) slot
files under `$BRAIN_MODEL_SLOT_DIR` (default ~/.cache/brain-model-slots) and
holds an exclusive `flock` on it for the duration of the block. The kernel drops
the lock when the process dies, so a crash never leaks a slot. The folder is
0o700 and the slot files 0o600: a second account must not be able to open a slot
file and hold its lock (flock needs no write access).

RE-ENTRANT PER PROCESS. A search holds a slot and its reranker worker thread
runs inside it; that work must not wait for a second slot. So the first
acquire in a process takes a slot, and nested or concurrent acquires in the
same process ride on it until the depth returns to zero. The cap is therefore
"processes doing model work", which is what costs memory.

FAIL OPEN. If the slot directory cannot be created or opened (read-only HOME,
Windows without fcntl), the work runs unguarded: a guard must never stop a
search from working. ponytail: no Windows lock — add msvcrt when a Windows
host runs parallel searches.
"""
from __future__ import annotations

import contextlib
import importlib
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Generator

from . import search_deadline

fcntl: Any
try:
    fcntl = importlib.import_module("fcntl")
except ImportError:  # Windows
    fcntl = None

_POLL_SECONDS = 0.2
_gate = threading.Lock()  # a second thread waits here while the first acquires
_state = threading.Lock()
_depth = 0
_fd: int | None = None


def slot_count() -> int:
    raw = os.environ.get("BRAIN_MODEL_SLOTS", "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else 2


def slot_dir() -> Path:
    raw = os.environ.get("BRAIN_MODEL_SLOT_DIR")
    return Path(raw) if raw else Path.home() / ".cache" / "brain-model-slots"


def _try_take(paths: list[Path]) -> int | None:
    for path in paths:
        # Owner-only, never a symlink: flock() takes LOCK_EX through ANY open fd,
        # so a slot file another account can open could be held forever.
        fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            if hasattr(os, "fchmod"):  # absent on Windows
                os.fchmod(fd, 0o600)  # tighten a 0o644 file an older release made
        except OSError:
            os.close(fd)  # not ours: raise to _acquire, which fails open, never "busy"
            raise
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            continue
        return fd
    return None


def _acquire() -> int | None:
    if fcntl is None:
        return None
    try:
        root = slot_dir()
        root.mkdir(parents=True, exist_ok=True)
        from ..config import secure_file_permissions

        secure_file_permissions(root, 0o700)
        paths = [root / f"slot-{i}.lock" for i in range(slot_count())]
        fd = _try_take(paths)
        if fd is not None:
            return fd
        print(f"brain: waiting for a model slot ({len(paths)} in use on this "
              "machine; $BRAIN_MODEL_SLOTS sets the cap)", file=sys.stderr, flush=True)
        while fd is None:
            if search_deadline.expired():
                # The search would lose its whole answer at the host's 60 s cut;
                # run this one unguarded (its rerank passes are skipped anyway).
                search_deadline.mark_hit()
                print("brain: search deadline passed while waiting for a model "
                      "slot; running unguarded", file=sys.stderr, flush=True)
                return None
            time.sleep(_POLL_SECONDS)
            fd = _try_take(paths)
        return fd
    except OSError as exc:
        print(f"brain: model slot unavailable ({exc}); running unguarded",
              file=sys.stderr, flush=True)
        return None


@contextlib.contextmanager
def model_slot() -> Generator[None, None, None]:
    global _depth, _fd
    with _gate:
        with _state:
            first = _depth == 0
        fd = _acquire() if first else None  # a KeyboardInterrupt here holds nothing
        with _state:
            _depth += 1
            if first:
                _fd = fd
    try:
        yield
    finally:
        with _state:
            _depth -= 1
            if _depth == 0 and _fd is not None:
                os.close(_fd)  # closing the only fd on the file drops the flock
                _fd = None


# One loaded ONNX session + tokenizer per model per process. A fresh BrainCore
# per CLI call used to reload both (~3.8 s measured 2026-11-28); the warm engine
# (brain.runtime.warm_engine) builds a fresh core per request and reuses these.
_loaded: dict = {}
_loaded_lock = threading.Lock()
_key_locks: dict = {}


def shared_model(key: tuple, load):
    """Return `load()`'s result, built once per process for `key`."""
    with _loaded_lock:  # per-key lock: the embedder and reranker load in parallel
        lock = _key_locks.setdefault(key, threading.Lock())
    with lock:
        if key not in _loaded:
            _loaded[key] = load()
        return _loaded[key]


def clear_shared_models() -> None:
    with _loaded_lock:
        _loaded.clear()
        _key_locks.clear()
