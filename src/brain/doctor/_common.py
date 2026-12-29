"""Status classes, the row builder and the small readers every doctor module
shares. A leaf: it imports nothing from :mod:`brain.doctor`, so the surface
modules can import it while the facade re-exports them."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Optional

CURRENT = "current"
STALE = "stale"
UNMANAGED = "unmanaged"
MANUAL_REQUIRED = "manual-required"
NOT_DETECTABLE = "not-detectable"
UNKNOWN = "unknown"
# Incomplete but NEVER gating (2026-08-30 grill, "Vault wiring" row): wires
# 5/6 live in files OTHER programs rewrite, so this must never hold `brain
# update`/CI hostage to a Desktop restart. Excluded from `_GATING_STATUSES`.
WARN = "warn"

# Surfaces whose `stale`/`unknown` verdict gates the process exit code
# (ADR-0005 Ruling 2: "Only scriptable REQUIRED surfaces may hard-fail").
_GATING_STATUSES = {STALE, UNKNOWN}


def _version_key(v: str):
    """``packaging.version.Version`` when available, else an integer-tuple
    fallback over the leading ``X.Y.Z`` digits (same semantics on the
    constrained semver shape this codebase uses — never a naive string
    compare, which fails at 0.9.1 -> 0.10.0). ponytail: no hard dependency —
    packaging is a transitive install today, not a declared one."""
    try:
        from packaging.version import Version

        return Version(v)
    except Exception:  # noqa: BLE001 — report path: any import or parse error falls back to the X.Y.Z digit tuple, else (0, 0, 0)
        m = re.match(r"^(\d+)\.(\d+)\.(\d+)", v)
        if m:
            return tuple(int(x) for x in m.groups())
        return (0, 0, 0)


def _compare(a: str, b: str) -> int:
    """-1 / 0 / 1 for a<b / a==b / a>b, tolerant of non-semver strings."""
    ka, kb = _version_key(a), _version_key(b)
    try:
        if ka < kb:
            return -1
        if ka > kb:
            return 1
        return 0
    except TypeError:  # mixed Version/tuple types after a parse failure
        sa, sb = str(a), str(b)
        return -1 if sa < sb else (1 if sa > sb else 0)


def _row(
    surface: str,
    status: str,
    detail: str,
    *,
    remediation: Optional[str] = None,
    raw: Optional[dict] = None,
) -> dict:
    return {
        "surface": surface,
        "status": status,
        "detail": detail,
        "remediation": remediation,
        "raw": raw or {},
    }


def _read_json(path: Path) -> Optional[dict]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # fail-open: unreadable JSON reads as absent  # noqa: BLE001 — best-effort probe: any read or parse error returns None
        return None


_SHARED_MAX_BYTES = 1024 * 1024


def _read_shared_text(path: Path, levels: int) -> tuple[str, str]:
    """``("missing", "")``, ``("refused", reason)`` or ``("read", text)`` for a file in a
    folder that the Cowork VM can write.

    The VM can plant a link, a pipe or a huge file there. So the last ``levels``
    folders and the file are opened with no link followed, only a plain file is
    read, and the read stops at 1 MiB. Bytes that are not UTF-8 are replaced."""
    from ..ingest.pinned_text import _open_leaf
    from ..ingest.pipeline_files import pinned_parent

    try:
        with pinned_parent(path, levels, create=False) as (name, dir_fd):
            fd = _open_leaf(name, dir_fd, os.O_RDONLY)
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(_SHARED_MAX_BYTES + 1)
    except (FileNotFoundError, NotADirectoryError):  # what Path.exists() calls absent
        return "missing", ""
    except OSError as exc:
        return "refused", exc.strerror or str(exc)
    if len(raw) > _SHARED_MAX_BYTES:
        return "refused", f"larger than {_SHARED_MAX_BYTES} bytes"
    # Path.read_text() turned CRLF and a lone CR into LF; a stamp can hold either.
    return "read", raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


# --------------------------------------------------------------------------
# Surface 1 — Version SSOT (pyproject.toml)
# --------------------------------------------------------------------------

def _ssot_version(repo_root: Path) -> Optional[str]:
    pyproject = repo_root / "pyproject.toml"
    try:
        text = pyproject.read_text(encoding="utf-8")
    except Exception:  # fail-open: unreadable pyproject reads as no version  # noqa: BLE001 — best-effort probe: any read error returns None
        return None
    m = re.search(r'(?m)^version\s*=\s*"([^"]+)"', text)
    return m.group(1) if m else None
