"""Host-private storage, principal binding, and retention for ingest receipts (RECEIPT-01).

Receipts live strictly off the VM-visible vault mount under host app-data
(``0700`` dir, ``0600`` store file), serialized under an exclusive file lock
so distinct local processes against the same vault see a consistent record
across restarts and update forwarding.
"""
from __future__ import annotations

import contextlib
import copy
import datetime as _dt
import json
import os
import secrets
import sqlite3
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import classification as cls
from .. import config, config_hostpaths
from .._support.regular_file import read_regular_text
from ..atomic_temp import write_text_atomic
from . import pipeline_common as common

RECEIPT_SCHEMA_VERSION = 1
RECEIPT_ID_PREFIX = "rcpt_"

RECEIPT_STATUSES: tuple[str, ...] = (
    "received",
    "processing",
    "indexed",
    "duplicate",
    "quarantined",
    "awaiting_review",
    "skipped",
    "failed",
)
TERMINAL_STATUSES: frozenset[str] = frozenset({
    "indexed",
    "duplicate",
    "quarantined",
    "skipped",
    "failed",
})
RECONCILABLE_STATUSES: frozenset[str] = frozenset({
    "received",
    "processing",
})


class ReceiptStoreReadError(OSError):
    """Raised when an existing host receipt store cannot be read or parsed."""

RECEIPT_RETENTION_DAYS_ENV = "BRAIN_RECEIPT_RETENTION_DAYS"
DEFAULT_RECEIPT_RETENTION_DAYS = 30
RECEIPT_TEMP_RETENTION_HOURS_ENV = "BRAIN_RECEIPT_TEMP_RETENTION_HOURS"
DEFAULT_RECEIPT_TEMP_RETENTION_HOURS = 24

MAX_INGEST_BYTES_ENV = "BRAIN_INGEST_MAX_BYTES"
MAX_DECOMPRESSED_BYTES_ENV = "BRAIN_INGEST_MAX_DECOMPRESSED_BYTES"
MAX_BATCH_ITEMS_ENV = "BRAIN_INGEST_MAX_BATCH_ITEMS"
MAX_BATCH_BYTES_ENV = "BRAIN_INGEST_MAX_BATCH_BYTES"
DEFAULT_MAX_BATCH_ITEMS = 100
DEFAULT_MAX_BATCH_BYTES = common.MAX_TOTAL_NESTED_BYTES

_STORE_FILENAME = "receipts.json"
_LOCK_FILENAME = "receipts.lock"
_STAGING_DIRNAME = "staging"


@dataclass(frozen=True)
class TransferLimits:
    """Effective transfer and batch limits enforced before and during ingest."""

    max_file_bytes: int
    max_decompressed_bytes: int
    max_batch_items: int
    max_batch_bytes: int

    def as_dict(self) -> dict[str, int]:
        return {
            "max_file_bytes": self.max_file_bytes,
            "max_decompressed_bytes": self.max_decompressed_bytes,
            "max_batch_items": self.max_batch_items,
            "max_batch_bytes": self.max_batch_bytes,
        }


def _env_positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return val if val > 0 else default


def _smaller_limit(configured: int, provider: int | None, field: str) -> int:
    if configured <= 0:
        raise ValueError(f"{field} must be > 0 (got {configured})")
    if provider is None:
        return configured
    if isinstance(provider, bool) or not isinstance(provider, int) or provider <= 0:
        raise ValueError(f"provider {field} must be a positive integer (got {provider!r})")
    return min(configured, provider)


def effective_transfer_limits(
    *,
    provider_limits: dict[str, int] | TransferLimits | None = None,
    configured_limits: TransferLimits | None = None,
) -> TransferLimits:
    """Apply the smaller of configured and provider limits on every axis."""
    if configured_limits is None:
        configured_limits = TransferLimits(
            max_file_bytes=min(
                _env_positive_int(MAX_INGEST_BYTES_ENV, common.MAX_INGEST_BYTES),
                common.MAX_INGEST_BYTES,
            ),
            max_decompressed_bytes=min(
                _env_positive_int(
                    MAX_DECOMPRESSED_BYTES_ENV, common.MAX_TOTAL_NESTED_BYTES,
                ),
                common.MAX_TOTAL_NESTED_BYTES,
            ),
            max_batch_items=_env_positive_int(
                MAX_BATCH_ITEMS_ENV, DEFAULT_MAX_BATCH_ITEMS,
            ),
            max_batch_bytes=_env_positive_int(
                MAX_BATCH_BYTES_ENV, DEFAULT_MAX_BATCH_BYTES,
            ),
        )
    if provider_limits is None:
        return configured_limits
    prov = (
        provider_limits.as_dict()
        if isinstance(provider_limits, TransferLimits)
        else dict(provider_limits)
    )
    return TransferLimits(
        max_file_bytes=_smaller_limit(
            configured_limits.max_file_bytes,
            prov.get("max_file_bytes"),
            "max_file_bytes",
        ),
        max_decompressed_bytes=_smaller_limit(
            configured_limits.max_decompressed_bytes,
            prov.get("max_decompressed_bytes"),
            "max_decompressed_bytes",
        ),
        max_batch_items=_smaller_limit(
            configured_limits.max_batch_items,
            prov.get("max_batch_items"),
            "max_batch_items",
        ),
        max_batch_bytes=_smaller_limit(
            configured_limits.max_batch_bytes,
            prov.get("max_batch_bytes"),
            "max_batch_bytes",
        ),
    )


def utc_now(now: _dt.datetime | None = None) -> _dt.datetime:
    if now is None:
        return _dt.datetime.now(_dt.timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=_dt.timezone.utc)
    return now.astimezone(_dt.timezone.utc)


def format_utc(ts: _dt.datetime) -> str:
    return utc_now(ts).isoformat().replace("+00:00", "Z")


def parse_utc(raw: str | None) -> _dt.datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = _dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    return utc_now(dt)


def retention_days() -> int:
    return _env_positive_int(RECEIPT_RETENTION_DAYS_ENV, DEFAULT_RECEIPT_RETENTION_DAYS)


def temp_retention_hours() -> int:
    return _env_positive_int(
        RECEIPT_TEMP_RETENTION_HOURS_ENV, DEFAULT_RECEIPT_TEMP_RETENTION_HOURS,
    )


def normalize_principal(principal: Any) -> dict[str, Any] | None:
    """Validate and normalize the canonical local principal tuple.

    Expects ``(os_uid, role, max_tier, client_scope)`` as a mapping, a
    ``Principal`` NamedTuple (``brain.mcp_tools._catalog.Principal``), or a
    4-element tuple. Returns ``None`` whenever caller identity is unavailable
    or malformed so callers fail closed.
    """
    if principal is None:
        return None
    if isinstance(principal, dict):
        os_uid = principal.get("os_uid")
        role = principal.get("role")
        max_tier = principal.get("max_tier")
        client_scope = principal.get("client_scope")
    elif all(
        hasattr(principal, attr)
        for attr in ("os_uid", "role", "max_tier", "client_scope")
    ):
        os_uid = principal.os_uid
        role = principal.role
        max_tier = principal.max_tier
        client_scope = principal.client_scope
    elif isinstance(principal, tuple) and len(principal) == 4:
        os_uid, role, max_tier, client_scope = principal
    else:
        return None

    if isinstance(os_uid, bool) or not isinstance(os_uid, int) or os_uid < 0:
        return None
    if not isinstance(role, str) or not role.strip():
        return None
    if not isinstance(max_tier, str) or max_tier.strip() not in cls.RANK:
        return None
    if not isinstance(client_scope, str) or not client_scope.strip():
        return None
    return {
        "os_uid": os_uid,
        "role": role.strip().lower(),
        "max_tier": max_tier.strip(),
        "client_scope": client_scope.strip().lower(),
    }


def default_host_principal(
    *,
    role: str | None = None,
    max_tier: str | None = None,
    client_scope: str = "interactive",
) -> dict[str, Any] | None:
    """Resolve the current process's canonical local principal, or ``None``."""
    getuid = getattr(os, "getuid", None)
    if not callable(getuid):
        return None
    try:
        uid = int(getuid())
    except OSError:
        return None
    resolved_role = str(role or config.role() or "host").strip().lower()
    resolved_tier = str(max_tier or cls.DEFAULT_MAX_TIER).strip()
    return normalize_principal({
        "os_uid": uid,
        "role": resolved_role,
        "max_tier": resolved_tier,
        "client_scope": client_scope,
    })


def mint_receipt_id() -> str:
    """Mint a private opaque receipt identifier carrying zero content metadata."""
    return f"{RECEIPT_ID_PREFIX}{secrets.token_urlsafe(24)}"


def canonical_vault_key(vault: str | os.PathLike[str]) -> str:
    return str(Path(vault).expanduser().resolve())


def receipt_store_dir(vault: Path, *, create: bool = False) -> Path:
    """Return the host-private directory storing receipts for ``vault``."""
    vroot = Path(vault).expanduser().resolve()
    try:
        target = config_hostpaths.proven_off_mount(
            config.index_dir(vroot) / "ingest-receipts",
            vroot,
            what="ingest receipt store",
        )
    except config_hostpaths.HostPathUnsafe:
        fallback = (
            config_hostpaths.app_data_base()
            / "ingest-receipts"
            / config_hostpaths.vault_slug8(vroot)
        )
        target = config_hostpaths.proven_off_mount(
            fallback, vroot, what="ingest receipt store (app-data fallback)",
        )
    if create:
        target.mkdir(parents=True, exist_ok=True)
        config.secure_file_permissions(target, 0o700)
    return target


def receipt_staging_dir(vault: Path, *, create: bool = False) -> Path:
    """Host-private temporary staging directory for in-flight transfers."""
    target = receipt_store_dir(vault, create=create) / _STAGING_DIRNAME
    if create:
        target.mkdir(parents=True, exist_ok=True)
        config.secure_file_permissions(target, 0o700)
    return target


@contextlib.contextmanager
def store_lock(vault: Path) -> Generator[Path]:
    """Serialize host receipt reads/writes across processes via ``flock``."""
    sdir = receipt_store_dir(vault, create=True)
    lock_path = sdir / _LOCK_FILENAME
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    config.secure_file_permissions(lock_path, 0o600)
    try:
        try:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        except ImportError:
            pass
        yield sdir
    finally:
        try:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
        except (ImportError, OSError):
            pass
        os.close(fd)


def _load_raw(sdir: Path) -> dict[str, dict[str, Any]]:
    path = sdir / _STORE_FILENAME
    try:
        raw_text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        raise ReceiptStoreReadError(
            f"failed to read receipt store {path}: {exc}"
        ) from exc
    try:
        data = json.loads(raw_text)
    except ValueError as exc:
        raise ReceiptStoreReadError(
            f"corrupt receipt store {path}: {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise ReceiptStoreReadError(f"invalid receipt store root in {path}")
    receipts = data.get("receipts")
    if not isinstance(receipts, dict):
        raise ReceiptStoreReadError(f"invalid receipts map in {path}")
    return {
        str(k): dict(v)
        for k, v in receipts.items()
        if isinstance(k, str) and isinstance(v, dict)
    }


def _save_raw(sdir: Path, receipts: dict[str, dict[str, Any]]) -> None:
    path = sdir / _STORE_FILENAME
    payload = {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "receipts": receipts,
    }
    write_text_atomic(path, json.dumps(payload, indent=2, sort_keys=True))
    config.secure_file_permissions(path, 0o600)


def save_receipt(vault: Path, receipt: dict[str, Any]) -> dict[str, Any]:
    """Persist or replace one receipt under the host store lock."""
    rid = str(receipt["receipt_id"])
    with store_lock(vault) as sdir:
        all_receipts = _load_raw(sdir)
        all_receipts[rid] = copy.deepcopy(receipt)
        _save_raw(sdir, all_receipts)
    return copy.deepcopy(receipt)


def update_receipt(
    vault: Path, receipt_id: str, updates: dict[str, Any],
    *, now: _dt.datetime | None = None,
) -> dict[str, Any] | None:
    """Atomically patch fields on an existing receipt."""
    ts = format_utc(utc_now(now))
    with store_lock(vault) as sdir:
        all_receipts = _load_raw(sdir)
        current = all_receipts.get(receipt_id)
        if current is None:
            return None
        current.update(copy.deepcopy(updates))
        current["updated_at"] = ts
        all_receipts[receipt_id] = current
        _save_raw(sdir, all_receipts)
        return copy.deepcopy(current)


def append_child_receipt(vault: Path, parent_receipt_id: str, child_receipt_id: str) -> None:
    """Link ``child_receipt_id`` onto ``parent_receipt_id`` without altering parent status."""
    with store_lock(vault) as sdir:
        all_receipts = _load_raw(sdir)
        parent = all_receipts.get(parent_receipt_id)
        if parent is None:
            return
        children = list(parent.get("child_receipt_ids") or [])
        if child_receipt_id not in children:
            children.append(child_receipt_id)
            parent["child_receipt_ids"] = children
            parent["updated_at"] = format_utc(utc_now())
            all_receipts[parent_receipt_id] = parent
            _save_raw(sdir, all_receipts)


def find_reusable_receipt(
    vault: Path,
    *,
    principal: dict[str, Any],
    destination: str,
    sha256: str,
    now: _dt.datetime | None = None,
    check_access: bool = True,
    core: Any = None,
) -> dict[str, Any] | None:
    """Return an existing non-expired receipt for the same binding and bytes.

    When ``check_access`` is True (the default for caller-facing retries),
    receipts whose effective classification exceeds the caller's ``max_tier``
    are never returned so a retry cannot disclose a hidden receipt.
    """
    if not sha256:
        return None
    caller = normalize_principal(principal)
    if caller is None:
        return None
    vkey = canonical_vault_key(vault)
    current_time = utc_now(now)
    with store_lock(vault) as sdir:
        all_receipts = _load_raw(sdir)
    matches: list[dict[str, Any]] = []
    for rec in all_receipts.values():
        if rec.get("vault") != vkey:
            continue
        if rec.get("destination") != destination or rec.get("sha256") != sha256:
            continue
        if rec.get("principal") != caller:
            continue
        if rec.get("parent_receipt_id") is not None:
            continue
        exp = parse_utc(rec.get("expires_at"))
        if exp is not None and current_time >= exp:
            continue
        if check_access and not _principal_authorized_for_receipt(
            vault, rec, caller, now=current_time, core=core,
        ):
            continue
        matches.append(rec)
    if not matches:
        return None
    matches.sort(key=lambda r: str(r.get("received_at") or ""))
    return copy.deepcopy(matches[-1])


def _is_claimable_inflight(
    rec: dict[str, Any],
    vkey: str,
    destination: str,
    sha256: str,
    current_time: _dt.datetime,
) -> bool:
    """True only for an active, uncommitted top-level staged receipt."""
    if rec.get("vault") != vkey:
        return False
    if rec.get("destination") != destination or rec.get("sha256") != sha256:
        return False
    if rec.get("parent_receipt_id") is not None:
        return False
    if rec.get("status") not in RECONCILABLE_STATUSES:
        return False
    if rec.get("signed") or rec.get("stage") == "written_pending_index":
        return False
    exp = parse_utc(rec.get("expires_at"))
    return exp is None or current_time < exp


def _staged_file_absent(vault: Path, destination: str, staged_name: Any) -> bool:
    if not isinstance(staged_name, str) or not staged_name:
        return True
    return not (Path(vault) / destination / staged_name).exists()


def find_staged_receipt_for_claim(
    vault: Path,
    *,
    destination: str,
    sha256: str,
    principal: Any = None,
    staged_file: str | None = None,
    now: _dt.datetime | None = None,
) -> dict[str, Any] | None:
    """Host-internal lookup matching an in-flight staged receipt across drain callers.

    Exact ``staged_file`` matches always take precedence over drain-caller
    principal so draining under another scope never disconnects a staged file's
    original receipt or steals a receipt belonging to a different staged file.
    """
    if not sha256:
        return None
    vkey = canonical_vault_key(vault)
    current_time = utc_now(now)
    norm_caller = normalize_principal(principal)
    with store_lock(vault) as sdir:
        all_receipts = _load_raw(sdir)
    exact: list[tuple[int, int, str, dict[str, Any]]] = []
    fallback: list[tuple[int, int, str, dict[str, Any]]] = []
    for rec in all_receipts.values():
        if not _is_claimable_inflight(rec, vkey, destination, sha256, current_time):
            continue
        is_received = 1 if rec.get("status") == "received" else 0
        same_caller = 1 if (norm_caller is not None and rec.get("principal") == norm_caller) else 0
        ts = str(rec.get("received_at") or "")
        if staged_file and rec.get("staged_file") == staged_file:
            exact.append((is_received, same_caller, ts, rec))
        elif _staged_file_absent(vault, destination, rec.get("staged_file")):
            fallback.append((same_caller, is_received, ts, rec))
    pool = exact or fallback
    if not pool:
        return None
    pool.sort(key=lambda item: (item[0], item[1], item[2]))
    return copy.deepcopy(pool[-1][3])


def load_all_receipts(vault: Path) -> dict[str, dict[str, Any]]:
    """Host-internal helper: snapshot all receipts for reconciliation/retention."""
    with store_lock(vault) as sdir:
        return _load_raw(sdir)


def _effective_classification(vault: Path, rec: dict[str, Any], core: Any = None) -> str:
    """Resolve the strictest known classification for a receipt, failing closed to MNPI."""
    tier = rec.get("classification")
    strictest = (
        tier.strip()
        if isinstance(tier, str) and tier.strip() in cls.RANK
        else cls.DEFAULT_DENY_TIER
    )
    note_id = rec.get("note_id")
    if isinstance(note_id, str) and note_id:
        live = _live_note_classification(vault, note_id, core=core)
        if live is None:
            return cls.DEFAULT_DENY_TIER
        if cls.rank(live) > cls.rank(strictest):
            strictest = live
    return strictest


def _tiers_from_index_conn(conn: Any, note_id: str, rel_path: str) -> list[str] | None:
    """Read live note and floor tiers from an open SQLite index connection."""
    from ..index_stages.floors import load_classification_floors

    tiers: list[str] = []
    try:
        rows = conn.execute(
            "SELECT classification FROM notes WHERE id=?", (note_id,),
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            rows = []
        else:
            return None
    except Exception:  # noqa: BLE001 — fail closed on index read error
        return None
    for row in rows:
        val = row[0] if row else None
        if not isinstance(val, str) or val.strip() not in cls.RANK:
            return None
        tiers.append(val.strip())
    try:
        floor_by_id, floor_by_path = load_classification_floors(conn)
    except Exception:  # noqa: BLE001 — fail closed on floor read error
        return None
    for val in (floor_by_id.get(note_id), floor_by_path.get(rel_path)):
        if val is None:
            continue
        if not isinstance(val, str) or val.strip() not in cls.RANK:
            return None
        tiers.append(val.strip())
    return tiers


def _tiers_from_sidecar(db_path: Path | None, note_id: str, rel_path: str) -> list[str] | None:
    """Read host-private classification-floor sidecar entries; fail closed on corruption."""
    from ..index_stages.floors import load_classification_floors_ledger

    if db_path is None or Path(db_path) == Path(":memory:"):
        return []
    try:
        ledger_id, ledger_path = load_classification_floors_ledger(Path(db_path))
    except (ValueError, OSError):
        return None
    tiers: list[str] = []
    for val in (ledger_id.get(note_id), ledger_path.get(rel_path)):
        if val is None:
            continue
        if not isinstance(val, str) or val.strip() not in cls.RANK:
            return None
        tiers.append(val.strip())
    return tiers


def _tiers_from_live_index(vault: Path, note_id: str, *, core: Any = None) -> list[str] | None:
    """Inspect the live SQLite index and floor sidecar even when ``core`` is omitted."""
    rel_path = f"raw/{note_id}.md"
    index = getattr(core, "index", None) if core is not None else None
    conn = getattr(index, "conn", None) if index is not None else None
    db_path = getattr(index, "db_path", None) if index is not None else None
    tiers: list[str] = []
    if conn is not None and callable(getattr(conn, "execute", None)):
        got = _tiers_from_index_conn(conn, note_id, rel_path)
        if got is None:
            return None
        tiers.extend(got)
    else:
        db_path = config.index_path(Path(vault))
        if db_path.is_symlink():
            return None
        if db_path.is_file():
            try:
                con = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
            except (sqlite3.Error, OSError):
                return None
            try:
                got = _tiers_from_index_conn(con, note_id, rel_path)
            finally:
                con.close()
            if got is None:
                return None
            tiers.extend(got)
    sidecar = _tiers_from_sidecar(
        Path(db_path) if db_path is not None else config.index_path(Path(vault)),
        note_id,
        rel_path,
    )
    if sidecar is None:
        return None
    tiers.extend(sidecar)
    return tiers


def _live_note_classification(vault: Path, note_id: str, *, core: Any = None) -> str | None:
    from .. import frontmatter as fm

    candidates: list[str] = []
    note_path = Path(vault) / "raw" / f"{note_id}.md"
    if note_path.is_file():
        try:
            meta, _ = fm.parse_text(read_regular_text(note_path))
        except (OSError, UnicodeDecodeError):
            return None
        disk_tier = meta.get("classification")
        if not isinstance(disk_tier, str) or disk_tier.strip() not in cls.RANK:
            return None
        candidates.append(disk_tier.strip())
    idx_tiers = _tiers_from_live_index(vault, note_id, core=core)
    if idx_tiers is None:
        return None
    candidates.extend(idx_tiers)
    if not candidates:
        return None
    return max(candidates, key=cls.rank)


def is_receipt_accessible(
    vault: Path,
    receipt_id: str,
    principal: Any,
    *,
    core: Any = None,
    now: _dt.datetime | None = None,
    min_classification: str | None = None,
) -> bool:
    """Single authoritative gate for whether ``principal`` may see ``receipt_id``."""
    caller = normalize_principal(principal)
    if caller is None or not str(receipt_id or "").strip():
        return False
    if min_classification is not None:
        tier = str(min_classification).strip()
        if tier not in cls.RANK or cls.rank(caller["max_tier"]) < cls.rank(tier):
            return False
    return bool(lookup_receipt(vault, receipt_id, caller, core=core, now=now).get("found"))


def not_found_response(receipt_id: str) -> dict[str, Any]:
    """Uniform lookup refusal: hidden and missing receipts are indistinguishable."""
    return {"found": False, "receipt_id": str(receipt_id or "")}


def _principal_authorized_for_receipt(
    vault: Path,
    rec: dict[str, Any],
    caller: dict[str, Any],
    *,
    now: _dt.datetime,
    core: Any = None,
) -> bool:
    if rec.get("vault") != canonical_vault_key(vault):
        return False
    bound = normalize_principal(rec.get("principal"))
    if bound is None or bound != caller:
        return False
    exp = parse_utc(rec.get("expires_at"))
    if exp is not None and now >= exp:
        return False
    eff_tier = _effective_classification(vault, rec, core=core)
    return cls.rank(caller["max_tier"]) >= cls.rank(eff_tier)


def lookup_receipt(
    vault: Path,
    receipt_id: str,
    principal: Any,
    *,
    core: Any = None,
    now: _dt.datetime | None = None,
) -> dict[str, Any]:
    """Look up one receipt, rechecking principal, vault, expiry, and tier.

    Returns the exact same ``{"found": False, "receipt_id": ...}`` payload
    when caller identity is unavailable, when the receipt does not exist,
    when the receipt is expired, or when another caller is unauthorized.
    """
    rid = str(receipt_id or "").strip()
    caller = normalize_principal(principal)
    if not rid or caller is None:
        return not_found_response(rid)
    current_time = utc_now(now)
    try:
        with store_lock(vault) as sdir:
            all_receipts = _load_raw(sdir)
            rec = all_receipts.get(rid)
    except ReceiptStoreReadError:
        return not_found_response(rid)
    if rec is None:
        return not_found_response(rid)
    if not _principal_authorized_for_receipt(
        vault, rec, caller, now=current_time, core=core,
    ):
        return not_found_response(rid)
    public_rec = {k: v for k, v in rec.items() if k != "temp_path"}
    if "child_receipt_ids" in public_rec:
        visible_children = [
            cid for cid in (public_rec.get("child_receipt_ids") or [])
            if (child := all_receipts.get(cid)) is not None
            and _principal_authorized_for_receipt(
                vault, child, caller, now=current_time, core=core,
            )
        ]
        public_rec["child_receipt_ids"] = visible_children
    parent_id = public_rec.get("parent_receipt_id")
    if parent_id is not None:
        parent = all_receipts.get(parent_id)
        if parent is None or not _principal_authorized_for_receipt(
            vault, parent, caller, now=current_time, core=core,
        ):
            public_rec.pop("parent_receipt_id", None)
    return {"found": True, "receipt": public_rec}


def expire_receipts_and_temp(
    vault: Path,
    *,
    now: _dt.datetime | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Expire temporary staging bytes and aged private receipts under retention rules.

    Never touches ``vault/raw/``, ``vault/raw/originals/``, or ``audit_chain.jsonl``.
    """
    current_time = utc_now(now)
    temp_hours = temp_retention_hours()
    rec_days = retention_days()
    temp_cutoff = current_time.timestamp() - temp_hours * 3600.0
    report: dict[str, Any] = {
        "dry_run": dry_run,
        "receipt_retention_days": rec_days,
        "temp_retention_hours": temp_hours,
        "expired_receipts": 0,
        "expired_temp_files": 0,
        "kept_receipts": 0,
    }
    sdir = receipt_store_dir(vault, create=False)
    if not sdir.is_dir():
        return report

    with store_lock(vault) as locked_dir:
        all_receipts = _load_raw(locked_dir)
        kept: dict[str, dict[str, Any]] = {}
        for rid, rec in all_receipts.items():
            exp = parse_utc(rec.get("expires_at"))
            is_terminal = rec.get("status") in TERMINAL_STATUSES
            if is_terminal and exp is not None and current_time >= exp:
                report["expired_receipts"] += 1
                continue
            kept[rid] = rec
        report["kept_receipts"] = len(kept)
        if not dry_run and report["expired_receipts"] > 0:
            _save_raw(locked_dir, kept)

        staging = locked_dir / _STAGING_DIRNAME
        if staging.is_dir():
            for entry in sorted(staging.iterdir()):
                if not entry.is_file() or entry.is_symlink():
                    continue
                try:
                    mtime = entry.stat().st_mtime
                except OSError:
                    continue
                if mtime <= temp_cutoff:
                    report["expired_temp_files"] += 1
                    if not dry_run:
                        entry.unlink(missing_ok=True)
    return report
