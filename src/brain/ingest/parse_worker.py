"""Run one handler's `extract` in a child process.

WHY. Pillow, lxml (inside python-docx/pptx/openpyxl) and pypdf parse hostile
mail attachments. A crash (segfault, abort), a hang or a memory blow-up inside
one of them took the whole ingest run down, and the next hourly run met the
same file again. In a child process only that file fails: it is quarantined
with `parser_crashed` / `parser_timeout` and the run goes on.

LIMIT. The child runs as the same account with no sandbox. It contains crashes,
hangs and runaway CPU, not a parser exploit that runs code (such code could do
what the parent can). That is also why the result comes back as a pickle: the
child is no less trusted than the parent, and pickle keeps the exact types
(bytes in `metadata["nested"]`, the concealment records).

BRAIN_PARSE_ISOLATION=0 runs the handler in-process, as before.
"""
from __future__ import annotations

import os
import pickle
import subprocess
import sys
from pathlib import Path

from .._support.isolated_boot import LOAD_BRAIN
from .handlers.base import ExtractResult

_BOOT = LOAD_BRAIN + (
    "from brain.ingest.parse_worker import _child; _child(*sys.argv[2:])"
)


def _timeout() -> float:
    try:
        return float(os.environ.get("BRAIN_PARSE_TIMEOUT_S", "900"))
    except ValueError:
        return 900.0


def _package_root() -> str:
    import brain

    return str(Path(brain.__file__).parent.parent)


def extract_isolated(handler, path: Path) -> ExtractResult:
    if os.environ.get("BRAIN_PARSE_ISOLATION", "1") == "0" or os.name != "posix":
        return handler.extract(path)
    timeout = _timeout()
    cmd = [sys.executable, "-I", "-c", _BOOT, _package_root(),
           handler.__module__, handler.__qualname__, str(path), str(int(timeout))]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout)  # noqa: S603 - fixed argv
    except subprocess.TimeoutExpired:
        return ExtractResult.quarantine("parser_timeout", warnings=[f"no result after {timeout:.0f} s"])
    if proc.returncode != 0 or not proc.stdout:
        why = f"signal {-proc.returncode}" if proc.returncode < 0 else f"exit {proc.returncode}"
        tail = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-1:]
        return ExtractResult.quarantine("parser_crashed", warnings=[why, *tail])
    kind, value = pickle.loads(proc.stdout)  # noqa: S301 - our own child, same account
    if kind == "raise":
        raise value
    return value


def _child(module: str, qualname: str, path: str, cpu_s: str) -> None:
    import importlib
    import resource

    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))  # no core file of MNPI bytes
    cpu = int(cpu_s)
    resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
    out = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)  # a handler's own prints must not corrupt the result stream
    handler = importlib.import_module(module)
    for part in qualname.split("."):
        handler = getattr(handler, part)
    try:
        payload = ("ok", handler.extract(Path(path)))
    except Exception as exc:  # the parent re-raises it, as an in-process call would  # noqa: BLE001 — sends the exception to the parent, which re-raises it
        payload = ("raise", exc)
    try:
        data = pickle.dumps(payload)
    except Exception as exc:  # an unpicklable exception: keep its text  # noqa: BLE001 — sends a RuntimeError carrying the pickling error text instead
        data = pickle.dumps(("raise", RuntimeError(f"{type(exc).__name__}: {exc}")))
    out.write(data)
    out.flush()
