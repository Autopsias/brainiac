"""Run the ONNX embedder and reranker in a child process that exits when idle.

WHY. A brain-mcp server lives as long as the Claude desktop app. Its first
search loaded both models into the server itself: 398 MB -> 4,205 MB in one
call, kept for the server's whole life (measured 2026-12-03, brain 0.22.1).
Freeing the sessions in-process gives nothing back on macOS (1.9 GB stayed at
1.6-2.0 GB after clear_shared_models), so the models must live in a process
that can EXIT. The child here exits after BRAIN_WARM_ENGINE_IDLE_S (default
120) idle seconds, and the next call starts a new one.

The warm engine (brain.runtime.warm_engine) is not reused: it answers whole CLI
commands and refuses a caller whose BRAIN_* settings differ from its own, and
each desktop connector carries its own vault and tier settings.

Only `brain.mcp_adapter.serve` turns this on; the CLI and the warm engine keep
their in-process models.
"""
from __future__ import annotations

import multiprocessing
import os
import threading
from multiprocessing import util as _mp_util
from typing import Any

_enabled = False
_spawn_lock = threading.Lock()  # one start at a time swaps the flags hook below


def enable() -> None:
    global _enabled
    _enabled = True


def wrap(model: Any) -> Any:
    return ModelProxy(model) if _enabled else model


def unwrap(model: Any) -> Any:
    return model._model if isinstance(model, ModelProxy) else model


def _idle_s() -> float:
    return float(os.environ.get("BRAIN_WARM_ENGINE_IDLE_S", "120"))


def _child(conn: Any, model: Any, idle_s: float) -> None:
    from . import model_slot

    os.dup2(2, 1)  # fd 1 is the MCP stdio channel: a stray print must not reach it
    # The server holds the machine-wide model slot for each call it sends here.
    # A second slot for the child deadlocked two servers that searched at once
    # (both slots held by servers, both children waiting; seen 2026-12-03).
    model_slot.fcntl = None
    while conn.poll(idle_s):
        try:
            method, args, kwargs = conn.recv()
        except EOFError:
            return
        try:
            reply = (True, getattr(model, method)(*args, **kwargs))
        except Exception as exc:  # the caller re-raises it, as an in-process call would  # noqa: BLE001 — sends the exception to the parent, which re-raises it
            reply = (False, exc)
        try:
            conn.send(reply)
        except Exception as exc:  # an exception that does not pickle  # noqa: BLE001 — sends a RuntimeError that describes the unpicklable reply
            conn.send((False, RuntimeError(f"model worker: {reply[1]!r} ({exc})")))


class ModelProxy:
    """Forwards embed/embed_batch/rerank to the child; other attributes stay local."""

    def __init__(self, model: Any) -> None:
        self._model = model
        self._proc: Any = None
        self._conn: Any = None
        self._lock = threading.Lock()

    def __getattr__(self, name: str) -> Any:
        if name == "_model":
            raise AttributeError(name)
        return getattr(self._model, name)  # model_id, dim, quantization, ...

    def embed(self, text: str, *, is_query: bool = False) -> list[float]:
        return self._call("embed", text, is_query=is_query)

    def embed_batch(self, texts: Any, *, is_query: bool = False) -> list[list[float]]:
        return self._call("embed_batch", list(texts), is_query=is_query)

    def rerank(self, query: str, passages: Any) -> list[float]:
        return self._call("rerank", query, list(passages))

    def _call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        from .model_slot import model_slot

        with model_slot(), self._lock:  # re-entrant: a search usually holds it already
            for attempt in (0, 1):
                if self._proc is None or not self._proc.is_alive():
                    self._start()
                try:
                    self._conn.send((method, args, kwargs))
                    ok, value = self._conn.recv()
                except (EOFError, OSError):
                    # The child idled out as this call arrived: one new child, then fail.
                    self._stop()
                    if attempt:
                        raise
                    continue
                if ok:
                    return value
                raise value
        raise AssertionError("unreachable")

    def _start(self) -> None:
        self._stop()
        ctx = multiprocessing.get_context("spawn")  # fork would copy the server's threads
        parent, child = ctx.Pipe()
        proc = ctx.Process(target=_child, args=(child, self._model, _idle_s()), daemon=True)
        # spawn runs the child (and its resource tracker) as `python -c ...`, which puts
        # the working folder first on the import path, so a planted multiprocessing/
        # there would run as the owner. -I keeps that folder off on every Python and
        # platform, as warm_engine and parse_worker do; the child then takes the
        # server's own import path from spawn's preparation data.
        with _spawn_lock:
            flags = getattr(_mp_util, "_args_from_interpreter_flags")  # private: not in typeshed
            setattr(_mp_util, "_args_from_interpreter_flags", lambda: ["-I", *flags()])
            try:
                proc.start()
            finally:
                setattr(_mp_util, "_args_from_interpreter_flags", flags)
        child.close()
        self._proc, self._conn = proc, parent

    def _stop(self) -> None:
        if self._conn is not None:
            self._conn.close()
        if self._proc is not None:
            self._proc.join(timeout=5)
            if self._proc.is_alive():
                self._proc.kill()
                self._proc.join()
        self._proc = self._conn = None
