"""Opt-in negotiated MCP task extension for bounded long-running reads (JOBS-01).

Allows a capable, explicitly opted-in MCP ``2026-07-28`` client to start a
bounded evidence review (``dossier``) as a durable host task and later poll
status (``tasks/get``), cancel work (``tasks/cancel``), or collect the bounded
result (``tasks/result``).

Unsupported, legacy, or unconsented clients automatically retain the ordinary
synchronous ``tools/call`` path. Import status continues to use
``receipt_status``; no write, import, scheduled job, backup, or reindex
operation can be requested as a task.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any
import weakref

from .. import classification as cls
from .. import config
from .. import egress
from ._catalog import Principal, profile_tools, resolve_principal
from ._mediation import ReadRecordError, mediate

TASKS_EXTENSION_KEY = "io.modelcontextprotocol/tasks"
TASK_CREATED_RESULT_TYPE = "io.modelcontextprotocol/task_created"
TASKS_OPT_IN_ENV_VAR = "BRAIN_MCP_TASKS_OPT_IN"
TASKS_MAX_CONCURRENT_ENV_VAR = "BRAIN_MCP_TASKS_MAX_CONCURRENT"
TASKS_MAX_TTL_ENV_VAR = "BRAIN_MCP_TASKS_MAX_TTL_SECONDS"
TASKS_TIMEOUT_ENV_VAR = "BRAIN_MCP_TASKS_TIMEOUT_SECONDS"

DEFAULT_MAX_CONCURRENT = 2
DEFAULT_MAX_TTL_SECONDS = 300.0
DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_POLL_INTERVAL_MS = 250

TASKS_PROTOCOLS: frozenset[str] = frozenset({"2026-07-28"})
TASK_ELIGIBLE_TOOLS: frozenset[str] = frozenset({"dossier"})

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_OPAQUE_TASK_ID_RE = re.compile(r"\Atsk_[A-Za-z0-9_-]{16,96}\Z", re.ASCII)

_MSG_WORKING = "Bounded evidence review in progress."
_MSG_COMPLETED = "Bounded evidence review completed."
_MSG_CANCELLED = "Cancelled by requester."
_MSG_DISCONNECTED = "Cancelled on client disconnect."
_MSG_TIMEOUT = "Bounded evidence review timed out."
_MSG_INTERRUPTED = "Interrupted by host restart; re-run the request."
_MSG_FAILED = "Bounded evidence review failed."


def tasks_opted_in(server: Any = None) -> bool:
    """Return True only when negotiated MCP tasks are explicitly opted in."""
    if server is not None:
        explicit = getattr(server, "_brain_tasks_opt_in", None)
        if explicit is not None:
            return bool(explicit)
    raw = os.environ.get(TASKS_OPT_IN_ENV_VAR, "").strip().lower()
    return raw in _TRUTHY


def set_tasks_opt_in(server: Any, enabled: bool) -> None:
    """Explicitly enable or disable negotiated MCP tasks on a broker."""
    server._brain_tasks_opt_in = bool(enabled)


def max_concurrent_tasks() -> int:
    """Resolve bounded concurrency limit for host MCP tasks."""
    raw = os.environ.get(TASKS_MAX_CONCURRENT_ENV_VAR, "").strip()
    if raw:
        try:
            return max(1, min(8, int(raw)))
        except ValueError:
            pass
    return DEFAULT_MAX_CONCURRENT


def max_task_ttl_seconds() -> float:
    """Resolve bounded retention TTL in seconds for host MCP tasks."""
    raw = os.environ.get(TASKS_MAX_TTL_ENV_VAR, "").strip()
    if raw:
        try:
            return max(1.0, min(900.0, float(raw)))
        except ValueError:
            pass
    return DEFAULT_MAX_TTL_SECONDS


def task_timeout_seconds() -> float:
    """Resolve bounded execution work-time limit in seconds for one task."""
    raw = os.environ.get(TASKS_TIMEOUT_ENV_VAR, "").strip()
    if raw:
        try:
            return max(0.05, min(300.0, float(raw)))
        except ValueError:
            pass
    return DEFAULT_TIMEOUT_SECONDS


def _utc_iso(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(time.time() if ts is None else ts, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _vault_id(vault: Any) -> str:
    if not vault:
        return "no-vault"
    resolved = str(Path(vault).resolve())
    return hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:16]


def _task_state_dir(vault: Any) -> Path:
    """Return the host-private directory storing durable MCP task records."""
    base = config.index_dir(vault) if vault else config.app_data_base()
    return base / "mcp-tasks"


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
        os.chmod(path, 0o700)  # owner-only directory permissions (stricter than 0o644)
    except OSError:
        pass


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    _ensure_private_dir(path.parent)
    tmp = path.parent / f".{path.name}.{secrets.token_hex(6)}.tmp"
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False)
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp), str(path))
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _extract_client_capabilities(server: Any, ctx: Any = None, params: Any = None) -> Any:
    if server is not None:
        explicit = getattr(server, "_brain_client_capabilities", None)
        if explicit is not None:
            return explicit
    for holder in (params, ctx):
        meta = getattr(holder, "meta", None)
        if meta is not None:
            raw_meta = meta.model_dump(by_alias=True) if hasattr(meta, "model_dump") else meta
            if isinstance(raw_meta, dict):
                caps = raw_meta.get("io.modelcontextprotocol/clientCapabilities")
                if caps is not None:
                    return caps
    if ctx is not None:
        caps = getattr(ctx, "client_capabilities", None)
        if caps is not None:
            return caps
        sess_caps = getattr(getattr(ctx, "session", None), "client_capabilities", None)
        if sess_caps is not None:
            return sess_caps
    return None


def client_supports_tasks(server: Any, *, ctx: Any = None, params: Any = None) -> bool:
    """Return True only when the active client explicitly declares task support."""
    caps = _extract_client_capabilities(server, ctx=ctx, params=params)
    if caps is None:
        return False
    if isinstance(caps, dict):
        exts = caps.get("extensions")
        if isinstance(exts, dict) and isinstance(exts.get(TASKS_EXTENSION_KEY), dict):
            return True
        tasks_cap = caps.get("tasks")
        return isinstance(tasks_cap, dict)
    exts = getattr(caps, "extensions", None)
    if isinstance(exts, dict) and isinstance(exts.get(TASKS_EXTENSION_KEY), dict):
        return True
    return getattr(caps, "tasks", None) is not None


def _profile_allows_tasks(server: Any) -> bool:
    from .._support.mcp_profiles import effective_profile, is_access_revoked

    if is_access_revoked(server):
        return False
    eff_profile = effective_profile(getattr(server, "_brain_profile", None))
    eff_allowed = frozenset(profile_tools(eff_profile)) & getattr(
        server, "_brain_allowed_tools", frozenset(),
    )
    return bool(TASK_ELIGIBLE_TOOLS & eff_allowed)


def tasks_extension_advertisement(
    server: Any, *, protocol: str,
) -> dict[str, dict[str, Any]]:
    """Return the SEP-2133 ``io.modelcontextprotocol/tasks`` capability entry if enabled."""
    if protocol not in TASKS_PROTOCOLS:
        return {}
    if not tasks_opted_in(server) or not _profile_allows_tasks(server):
        return {}
    return {
        TASKS_EXTENSION_KEY: {
            "methods": ["tasks/get", "tasks/result", "tasks/cancel"],
            "tools": sorted(TASK_ELIGIBLE_TOOLS),
            "resultTypes": [TASK_CREATED_RESULT_TYPE],
        }
    }


def _collect_note_ids(payload: dict[str, Any]) -> list[str]:
    """Collect surfaced note IDs from a dossier payload for live re-authorization."""
    ids: list[str] = []
    seen: set[str] = set()
    for key in ("decisions", "unconfirmed_decisions", "sources", "own_outputs"):
        rows = payload.get(key)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if isinstance(row, dict) and isinstance(row.get("id"), str):
                nid = row["id"]
                if nid and nid not in seen:
                    seen.add(nid)
                    ids.append(nid)
    return ids


def _reverify_live_visibility(
    core: Any, note_ids: list[str], *, max_tier: str,
) -> bool:
    """Re-gate every surfaced note ID against the live index under ``max_tier``."""
    if not note_ids:
        egress.apply_gate([], max_tier=max_tier)
        return True
    if core is None:
        return False
    live_rows: list[dict[str, Any]] = []
    for nid in note_ids:
        note = core.get(nid)
        if note is None:
            egress.apply_gate([], max_tier=max_tier)
            return False
        live_rows.append({
            "id": nid,
            "classification": note.get("classification"),
        })
    permitted, report = egress.apply_gate(live_rows, max_tier=max_tier)
    return len(permitted) == len(note_ids) and int(report.get("withheld", 0)) == 0


def _to_task_dict(record: dict[str, Any]) -> dict[str, Any]:
    """Project a host task record to safe, content-free wire metadata."""
    return {
        "taskId": record["task_id"],
        "status": record["status"],
        "statusMessage": record["status_message"],
        "createdAt": record["created_at"],
        "lastUpdatedAt": record["last_updated_at"],
        "ttl": int(record["ttl_ms"]),
        "pollInterval": DEFAULT_POLL_INTERVAL_MS,
    }


def prune_expired_task_records(vault: Any, *, now: float | None = None) -> int:
    """Remove expired host-private MCP task files for ``vault``. Returns count removed."""
    state_dir = _task_state_dir(vault)
    if not state_dir.is_dir():
        return 0
    cutoff = time.time() if now is None else now
    removed = 0
    for path in list(state_dir.glob("tsk_*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        try:
            expires_at = float(data.get("expires_at", 0.0))
        except (TypeError, ValueError):
            continue
        if cutoff >= expires_at:
            try:
                path.unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
    return removed


_LIVE_INSTANCES: set[str] = set()


def _pid_is_alive(pid: Any) -> bool:
    """Return True if ``pid`` refers to an existing OS process."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class TaskManager:
    """Durable host-side manager for bounded opt-in MCP tasks."""

    def __init__(self, vault: Any) -> None:
        self._vault = vault
        self._vault_id = _vault_id(vault)
        self._state_dir = _task_state_dir(vault)
        self._instance_id = secrets.token_hex(12)
        _LIVE_INSTANCES.add(self._instance_id)
        weakref.finalize(self, _LIVE_INSTANCES.discard, self._instance_id)
        self._active: dict[str, asyncio.Task[Any]] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._recover_on_startup()

    def _is_owner_alive(self, rec: dict[str, Any]) -> bool:
        """Return True if the broker instance/process that owns ``rec`` is still live."""
        owner_inst = rec.get("owner_instance")
        if owner_inst == self._instance_id:
            return True
        owner_pid = rec.get("owner_pid")
        if owner_pid == os.getpid():
            return isinstance(owner_inst, str) and owner_inst in _LIVE_INSTANCES
        return _pid_is_alive(owner_pid)

    def _record_path(self, task_id: str) -> Path:
        return self._state_dir / f"{task_id}.json"

    def _recover_on_startup(self) -> None:
        """Prune expired records and mark orphaned in-flight tasks interrupted."""
        prune_expired_task_records(self._vault)
        if not self._state_dir.is_dir():
            return
        now = time.time()
        for path in list(self._state_dir.glob("tsk_*.json")):
            try:
                rec = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if rec.get("status") == "working" and not self._is_owner_alive(rec):
                rec["status"] = "failed"
                rec["interrupted"] = True
                rec["status_message"] = _MSG_INTERRUPTED
                rec["error_reason"] = "interrupted_by_restart"
                rec["last_updated_at"] = _utc_iso(now)
                try:
                    _write_json_atomic(path, rec)
                except OSError:
                    pass

    def _load_authorized(
        self, task_id: str, *, principal: Principal,
    ) -> dict[str, Any] | None:
        if not isinstance(task_id, str) or not _OPAQUE_TASK_ID_RE.fullmatch(task_id):
            return None
        path = self._record_path(task_id)
        if not path.is_file():
            return None
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        now = time.time()
        if now >= float(rec.get("expires_at", 0.0)):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return None
        if rec.get("vault_id") != self._vault_id:
            return None
        if tuple(rec.get("principal") or ()) != tuple(principal):
            return None
        if rec.get("status") == "working" and not self._is_owner_alive(rec):
            rec["status"] = "failed"
            rec["interrupted"] = True
            rec["status_message"] = _MSG_INTERRUPTED
            rec["error_reason"] = "interrupted_by_restart"
            rec["last_updated_at"] = _utc_iso(now)
            _write_json_atomic(path, rec)
        return rec

    def _save(self, rec: dict[str, Any]) -> None:
        _write_json_atomic(self._record_path(rec["task_id"]), rec)

    def _prune_finished_handles(self) -> None:
        for tid in [k for k, t in self._active.items() if t.done()]:
            self._active.pop(tid, None)
            self._cancel_events.pop(tid, None)

    def active_count(self) -> int:
        self._prune_finished_handles()
        return len(self._active)

    def create_task(
        self,
        server: Any,
        *,
        tool: str,
        arguments: dict[str, Any],
        principal: Principal,
        task_max_tier: str | None = None,
        requested_ttl_ms: int | None = None,
    ) -> dict[str, Any]:
        """Create a durable host task record and schedule bounded execution."""
        prune_expired_task_records(self._vault)
        self._prune_finished_handles()
        if len(self._active) >= max_concurrent_tasks():
            raise RuntimeError("[task_limit_exceeded] Too many concurrent tasks in progress.")
        max_ttl_ms = int(max_task_ttl_seconds() * 1000)
        ttl_ms = max_ttl_ms if requested_ttl_ms is None else max(1000, min(max_ttl_ms, int(requested_ttl_ms)))
        now = time.time()
        task_id = f"tsk_{secrets.token_urlsafe(24)}"
        rec: dict[str, Any] = {
            "task_id": task_id,
            "tool": tool,
            "vault_id": self._vault_id,
            "principal": list(principal),
            "task_max_tier": task_max_tier or principal.max_tier,
            "owner_pid": os.getpid(),
            "owner_instance": self._instance_id,
            "status": "working",
            "status_message": _MSG_WORKING,
            "created_at": _utc_iso(now),
            "last_updated_at": _utc_iso(now),
            "expires_at": now + (ttl_ms / 1000.0),
            "ttl_ms": ttl_ms,
            "interrupted": False,
            "error_reason": None,
            "result_text": None,
            "result_structured": None,
            "result_note_ids": [],
        }
        self._save(rec)
        cancel_ev = threading.Event()
        self._cancel_events[task_id] = cancel_ev
        task = asyncio.create_task(
            self._run_worker(server, task_id, tool, dict(arguments), cancel_ev),
        )
        self._active[task_id] = task
        return _to_task_dict(rec)

    async def _run_worker(
        self,
        server: Any,
        task_id: str,
        tool: str,
        arguments: dict[str, Any],
        cancel_ev: threading.Event,
    ) -> None:
        timeout = task_timeout_seconds()
        try:
            result = await asyncio.wait_for(
                self._execute_bounded(server, tool, arguments, cancel_ev),
                timeout=timeout,
            )
        except asyncio.CancelledError:
            self._mark_terminal(task_id, "cancelled", _MSG_CANCELLED, "task_cancelled")
            raise
        except asyncio.TimeoutError:
            cancel_ev.set()
            self._mark_terminal(task_id, "failed", _MSG_TIMEOUT, "task_timeout")
            return
        except Exception:  # noqa: BLE001 — never reflect internal details into progress records
            if cancel_ev.is_set():
                self._mark_terminal(task_id, "cancelled", _MSG_CANCELLED, "task_cancelled")
            else:
                self._mark_terminal(task_id, "failed", _MSG_FAILED, "task_failed")
            return
        if cancel_ev.is_set():
            self._mark_terminal(task_id, "cancelled", _MSG_CANCELLED, "task_cancelled")
            return
        self._mark_completed(task_id, result)

    async def _execute_bounded(
        self,
        server: Any,
        tool: str,
        arguments: dict[str, Any],
        cancel_ev: threading.Event,
    ) -> Any:
        before_hook = getattr(server, "_brain_task_before_run", None)
        if before_hook is not None:
            await before_hook(tool, arguments, cancel_ev)
        if cancel_ev.is_set():
            raise asyncio.CancelledError()
        return await server.call_tool(tool, arguments, context=None)

    def _mark_terminal(
        self, task_id: str, status: str, message: str, reason: str,
    ) -> None:
        path = self._record_path(task_id)
        if not path.is_file():
            return
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if rec.get("status") != "working":
            return
        rec["status"] = status
        rec["status_message"] = message
        rec["error_reason"] = reason
        rec["last_updated_at"] = _utc_iso()
        self._save(rec)

    def _mark_completed(self, task_id: str, call_result: Any) -> None:
        path = self._record_path(task_id)
        if not path.is_file():
            return
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if rec.get("status") != "working":
            return
        if getattr(call_result, "is_error", False):
            rec["status"] = "failed"
            rec["status_message"] = _MSG_FAILED
            rec["error_reason"] = "task_failed"
            rec["last_updated_at"] = _utc_iso()
            self._save(rec)
            return
        blocks = getattr(call_result, "content", None) or []
        text = getattr(blocks[0], "text", "") if blocks else ""
        structured = getattr(call_result, "structured_content", None)
        if not isinstance(structured, dict):
            structured = json.loads(text) if text else {}
        rec["status"] = "completed"
        rec["status_message"] = _MSG_COMPLETED
        rec["error_reason"] = None
        rec["result_text"] = text
        rec["result_structured"] = structured
        rec["result_note_ids"] = _collect_note_ids(structured)
        rec["last_updated_at"] = _utc_iso()
        self._save(rec)

    def get_status(
        self, task_id: str, *, principal: Principal,
    ) -> dict[str, Any] | None:
        rec = self._load_authorized(task_id, principal=principal)
        if rec is None:
            return None
        return _to_task_dict(rec)

    async def cancel_task(
        self, task_id: str, *, principal: Principal,
    ) -> dict[str, Any] | None:
        rec = self._load_authorized(task_id, principal=principal)
        if rec is None:
            return None
        cancel_ev = self._cancel_events.get(task_id)
        if cancel_ev is not None:
            cancel_ev.set()
        active = self._active.get(task_id)
        if active is not None and not active.done():
            active.cancel()
            try:
                await active
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._active.pop(task_id, None)
        self._cancel_events.pop(task_id, None)
        fresh = self._load_authorized(task_id, principal=principal)
        if fresh is None:
            return None
        if fresh.get("status") == "working":
            fresh["status"] = "cancelled"
            fresh["status_message"] = _MSG_CANCELLED
            fresh["error_reason"] = "task_cancelled"
            fresh["last_updated_at"] = _utc_iso()
            self._save(fresh)
        return _to_task_dict(fresh)

    async def await_if_working(
        self, task_id: str, *, principal: Principal,
    ) -> dict[str, Any] | None:
        rec = self._load_authorized(task_id, principal=principal)
        if rec is None:
            return None
        active = self._active.get(task_id)
        if rec.get("status") == "working" and active is not None and not active.done():
            try:
                await asyncio.wait_for(asyncio.shield(active), timeout=task_timeout_seconds() + 1.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):  # noqa: BLE001
                pass
        return self._load_authorized(task_id, principal=principal)

    async def shutdown(self) -> None:
        """Cancel all active tasks cleanly on client disconnect or server exit."""
        _LIVE_INSTANCES.discard(self._instance_id)
        tids = list(self._active.keys())
        for tid in tids:
            ev = self._cancel_events.get(tid)
            if ev is not None:
                ev.set()
            task = self._active.get(tid)
            if task is not None and not task.done():
                task.cancel()
        if tids:
            await asyncio.gather(
                *(self._active[tid] for tid in tids if tid in self._active),
                return_exceptions=True,
            )
        for tid in tids:
            self._mark_terminal(tid, "cancelled", _MSG_DISCONNECTED, "client_disconnected")
            self._active.pop(tid, None)
            self._cancel_events.pop(tid, None)


def _resolve_task_principal(server: Any, arguments: dict[str, Any] | None = None) -> Principal:
    from .._support.mcp_profiles import effective_profile

    eff_profile = effective_profile(getattr(server, "_brain_profile", None))
    return resolve_principal(
        role=getattr(server, "_brain_role", "host"),
        max_tier=(arguments or {}).get("max_tier"),
        client_scope=eff_profile,
        default_max_tier=cls.HOST_MCP_DEFAULT_MAX_TIER,
    )


def _ensure_task_manager(server: Any) -> TaskManager:
    mgr = getattr(server, "_brain_task_manager", None)
    if mgr is None:
        mgr = TaskManager(getattr(server, "_brain_vault", None))
        server._brain_task_manager = mgr
    return mgr


async def handle_task_augmented_tool_call(
    server: Any,
    *,
    ctx: Any,
    params: Any,
    protocol: str,
) -> dict[str, Any] | None:
    """Intercept ``tools/call`` when ``params.task`` is set on an opted-in ``2026-07-28`` session.

    Returns ``None`` when the call should proceed synchronously (unconsented,
    legacy protocol, or client does not advertise task support).
    """
    from mcp import types as mcp_types
    from .._support.mcp_profiles import is_access_revoked

    if getattr(params, "task", None) is None:
        return None
    if protocol not in TASKS_PROTOCOLS or not tasks_opted_in(server):
        return None
    if not client_supports_tasks(server, ctx=ctx, params=params):
        return None
    if is_access_revoked(server):
        return mcp_types.CallToolResult(
            content=[mcp_types.TextContent(type="text", text="[revoked_access] MCP access has been revoked")],
            is_error=True,
        )
    tool_name = str(getattr(params, "name", "") or "")
    if tool_name not in TASK_ELIGIBLE_TOOLS or not _profile_allows_tasks(server):
        return mcp_types.CallToolResult(
            content=[mcp_types.TextContent(
                type="text",
                text=(
                    f"[task_not_supported] Tool {tool_name!r} does not support "
                    "asynchronous MCP tasks."
                ),
            )],
            is_error=True,
        )
    args = dict(getattr(params, "arguments", None) or {})
    session_principal = _resolve_task_principal(server)
    call_principal = _resolve_task_principal(server, args)
    mgr = _ensure_task_manager(server)
    requested_ttl = getattr(params.task, "ttl", None)
    try:
        task_dict = mgr.create_task(
            server,
            tool=tool_name,
            arguments=args,
            principal=session_principal,
            task_max_tier=call_principal.max_tier,
            requested_ttl_ms=requested_ttl,
        )
    except RuntimeError as exc:
        return mcp_types.CallToolResult(
            content=[mcp_types.TextContent(type="text", text=str(exc))],
            is_error=True,
        )
    return {
        "resultType": TASK_CREATED_RESULT_TYPE,
        "task": task_dict,
    }


def _check_endpoint_allowed(server: Any, protocol: str) -> Principal:
    from mcp.shared.exceptions import MCPError
    from mcp.types import INVALID_PARAMS, METHOD_NOT_FOUND
    from .._support.mcp_profiles import is_access_revoked

    if protocol not in TASKS_PROTOCOLS or not tasks_opted_in(server):
        raise MCPError(code=METHOD_NOT_FOUND, message="[tasks_disabled] MCP tasks are not enabled.")
    if is_access_revoked(server) or not _profile_allows_tasks(server):
        raise MCPError(code=INVALID_PARAMS, message="[task_unavailable] Task handle is unavailable.")
    return _resolve_task_principal(server)


def _broker_tasks_get(server: Any, *, task_id: str, protocol: str) -> dict[str, Any]:
    from mcp.shared.exceptions import MCPError
    from mcp.types import INTERNAL_ERROR, INVALID_PARAMS

    principal = _check_endpoint_allowed(server, protocol)
    mgr = _ensure_task_manager(server)
    try:
        with mediate(
            vault=server._brain_vault,
            role=principal.role,
            cmd="mcp:tasks/get",
            max_tier=principal.max_tier,
            expects_gate=True,
        ):
            egress.apply_gate([], max_tier=principal.max_tier)
            status = mgr.get_status(task_id, principal=principal)
    except ReadRecordError as exc:
        raise MCPError(
            code=INTERNAL_ERROR,
            message="[audit_log_unavailable] Mandatory audit logging failed for tasks/get.",
        ) from exc
    if status is None:
        raise MCPError(code=INVALID_PARAMS, message="[task_unavailable] Task handle is unavailable.")
    return status


async def _broker_tasks_cancel(server: Any, *, task_id: str, protocol: str) -> dict[str, Any]:
    from mcp.shared.exceptions import MCPError
    from mcp.types import INTERNAL_ERROR, INVALID_PARAMS

    principal = _check_endpoint_allowed(server, protocol)
    mgr = _ensure_task_manager(server)
    try:
        with mediate(
            vault=server._brain_vault,
            role=principal.role,
            cmd="mcp:tasks/cancel",
            max_tier=principal.max_tier,
            expects_gate=True,
        ):
            egress.apply_gate([], max_tier=principal.max_tier)
            cancelled = await mgr.cancel_task(task_id, principal=principal)
    except ReadRecordError as exc:
        raise MCPError(
            code=INTERNAL_ERROR,
            message="[audit_log_unavailable] Mandatory audit logging failed for tasks/cancel.",
        ) from exc
    if cancelled is None:
        raise MCPError(code=INVALID_PARAMS, message="[task_unavailable] Task handle is unavailable.")
    return cancelled


async def _broker_tasks_result(server: Any, *, task_id: str, protocol: str) -> Any:
    from mcp import types as mcp_types
    from mcp.shared.exceptions import MCPError
    from mcp.types import INTERNAL_ERROR, INVALID_PARAMS
    from .._support.mcp_profiles import is_access_revoked

    principal = _check_endpoint_allowed(server, protocol)
    mgr = _ensure_task_manager(server)
    rec = await mgr.await_if_working(task_id, principal=principal)
    if rec is None or is_access_revoked(server) or not _profile_allows_tasks(server):
        try:
            with mediate(
                vault=server._brain_vault,
                role=principal.role,
                cmd="mcp:tasks/result",
                max_tier=principal.max_tier,
                expects_gate=True,
            ):
                egress.apply_gate([], max_tier=principal.max_tier)
        except ReadRecordError as exc:
            raise MCPError(
                code=INTERNAL_ERROR,
                message="[audit_log_unavailable] Mandatory audit logging failed for tasks/result.",
            ) from exc
        raise MCPError(code=INVALID_PARAMS, message="[task_unavailable] Task handle is unavailable.")
    status = rec.get("status")
    if status != "completed":
        try:
            with mediate(
                vault=server._brain_vault,
                role=principal.role,
                cmd="mcp:tasks/result",
                max_tier=principal.max_tier,
                expects_gate=True,
            ):
                egress.apply_gate([], max_tier=principal.max_tier)
        except ReadRecordError as exc:
            raise MCPError(
                code=INTERNAL_ERROR,
                message="[audit_log_unavailable] Mandatory audit logging failed for tasks/result.",
            ) from exc
        reason = rec.get("error_reason") or f"task_{status}"
        raise MCPError(code=INVALID_PARAMS, message=f"[{reason}] {rec.get('status_message', _MSG_FAILED)}")

    core = getattr(server, "_brain_core", None)
    note_ids = list(rec.get("result_note_ids") or [])
    effective_tier = str(rec.get("task_max_tier") or principal.max_tier)
    visible_ok = False
    try:
        with mediate(
            vault=server._brain_vault,
            role=principal.role,
            cmd="mcp:tasks/result",
            max_tier=effective_tier,
            expects_gate=True,
        ):
            visible_ok = _reverify_live_visibility(core, note_ids, max_tier=effective_tier)
    except ReadRecordError as exc:
        raise MCPError(
            code=INTERNAL_ERROR,
            message="[audit_log_unavailable] Mandatory audit logging failed for tasks/result.",
        ) from exc
    if not visible_ok:
        raise MCPError(
            code=INVALID_PARAMS,
            message="[task_unavailable] Task handle is unavailable.",
        )
    text = str(rec.get("result_text") or "")
    structured = rec.get("result_structured")
    return mcp_types.CallToolResult(
        content=[mcp_types.TextContent(type="text", text=text)],
        structured_content=structured if isinstance(structured, dict) else None,
    )


def register_task_handlers(server: Any) -> None:
    """Register ``tasks/get``, ``tasks/result``, and ``tasks/cancel`` on the low-level server."""
    lowlevel = getattr(server, "_lowlevel_server", None)
    if lowlevel is None or not hasattr(lowlevel, "add_request_handler"):
        return

    from mcp import types as mcp_types

    async def _handle_get(ctx: Any, params: mcp_types.GetTaskRequestParams) -> dict[str, Any]:
        proto = str(getattr(ctx, "protocol_version", None) or "")
        return _broker_tasks_get(server, task_id=params.task_id, protocol=proto)

    async def _handle_result(ctx: Any, params: mcp_types.GetTaskPayloadRequestParams) -> Any:
        proto = str(getattr(ctx, "protocol_version", None) or "")
        return await _broker_tasks_result(server, task_id=params.task_id, protocol=proto)

    async def _handle_cancel(ctx: Any, params: mcp_types.CancelTaskRequestParams) -> dict[str, Any]:
        proto = str(getattr(ctx, "protocol_version", None) or "")
        return await _broker_tasks_cancel(server, task_id=params.task_id, protocol=proto)

    lowlevel.add_request_handler("tasks/get", mcp_types.GetTaskRequestParams, _handle_get)
    lowlevel.add_request_handler("tasks/result", mcp_types.GetTaskPayloadRequestParams, _handle_result)
    lowlevel.add_request_handler("tasks/cancel", mcp_types.CancelTaskRequestParams, _handle_cancel)
