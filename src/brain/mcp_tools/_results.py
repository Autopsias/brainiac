"""Dual text/structured MCP result finalization, path sanitization, and bound cursors.

Runs AFTER egress filtering and AFTER mandatory SEC-06 audit logging so neither
text nor structured content can leave the broker without a durable record, and
validation or serialization failures never reflect caller input or intermediate
data.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import time
from typing import Any

from ._catalog import Principal, _ACTIVE_PRINCIPAL
from ._schemas import PAGINATED_TOOLS, TOOL_OUTPUT_SCHEMAS
from ..retrieval.decision_support import (
    COMPACT_DOSSIER_LIMIT_BYTES,
    CompactDossierTooLarge,
    _enforce_compact_limit,
)

DEFAULT_MAX_RESPONSE_BYTES = 65_536
MIN_MAX_RESPONSE_BYTES = 512
MAX_MAX_RESPONSE_BYTES = 1_048_576
DEFAULT_MAX_PAGE_ITEMS = 50
CURSOR_TTL_SECONDS = 900

_HOST_ID_KEYS = frozenset({
    "hostname", "host_id", "os_uid", "machine_id", "host_user", "username",
})
_PROSE_KEYS = frozenset({
    "body", "snippet", "text", "title", "subject", "query", "pattern",
    "next_action", "message", "reason", "hint", "note", "command",
})
_ABS_WIN_RE = re.compile(r"^[A-Za-z]:[\\/]")
_FILE_URI_RE = re.compile(r"^file:/+", re.IGNORECASE)
_UNC_ROOT_RE = re.compile(r"^//[^/]+(?:/[^/]+)?/?")
_WIN_EXT_UNC_RE = re.compile(r"^//\?/UNC/", re.IGNORECASE)
_WIN_EXT_RE = re.compile(r"^//[.?]/")
_VAULT_REL_MARKERS = ("brain/", "raw/", ".brain/", "inbox/", "overlay/")
_PROCESS_CURSOR_KEY = secrets.token_bytes(32)
_PROTECTED_ITEM_KEYS = frozenset({
    "id",
    "type",
    "classification",
    "is_latest_version",
    "superseded_by",
    "superseded_date",
    "previous_version",
    "evidence",
    "support_reason",
    "concealment",
    "content_trust",
    "drift",
    "own_output",
    "produced_by",
    "create_safety",
    "tensions",
    "provenance",
    "sender",
    "sent",
    "subject",
    "authoritative",
})


class SafeResultError(RuntimeError):
    """Non-reflecting broker error carrying a stable reason code."""

    def __init__(self, reason: str, message: str) -> None:
        self.reason = reason
        self.message = message
        super().__init__(f"[{reason}] {message}")


def new_cursor_key() -> bytes:
    """Generate a fresh per-server HMAC signing key for continuation cursors."""
    return secrets.token_bytes(32)


def max_response_bytes() -> int:
    """Resolve the configured UTF-8 response byte budget."""
    raw = os.environ.get("BRAIN_MCP_MAX_RESPONSE_BYTES", "").strip()
    if raw:
        try:
            value = int(raw)
            return max(MIN_MAX_RESPONSE_BYTES, min(MAX_MAX_RESPONSE_BYTES, value))
        except ValueError:
            pass
    return DEFAULT_MAX_RESPONSE_BYTES


def max_page_items() -> int:
    """Resolve the configured maximum items per page."""
    raw = os.environ.get("BRAIN_MCP_MAX_PAGE_ITEMS", "").strip()
    if raw:
        try:
            return max(1, min(200, int(raw)))
        except ValueError:
            pass
    return DEFAULT_MAX_PAGE_ITEMS


def _is_abs_path(value: str) -> bool:
    s = value.strip()
    return (
        s.startswith("/")
        or s.startswith("\\")
        or bool(_ABS_WIN_RE.match(s))
        or bool(_FILE_URI_RE.match(s))
    )


def _normalize_abs_path(value: str) -> str:
    cleaned = value.strip()
    if m := _FILE_URI_RE.match(cleaned):
        prefix = m.group(0)
        cleaned = cleaned[len(prefix):]
        if cleaned.lower().startswith("localhost/"):
            cleaned = cleaned[9:]
        elif len(prefix) == len("file://") and not cleaned.startswith("/"):
            cleaned = "//" + cleaned
        elif re.match(r"^[A-Za-z]:[\\/]", cleaned):
            pass
        else:
            cleaned = "/" + cleaned.lstrip("/")
    normalized = cleaned.replace("\\", "/")
    normalized = _WIN_EXT_UNC_RE.sub("//", normalized)
    return _WIN_EXT_RE.sub("", normalized)


def _relativize_path(value: str, vault_root: Path | None) -> str:
    if not _is_abs_path(value):
        return value
    normalized = _normalize_abs_path(value)
    if vault_root is not None and not normalized.startswith("//") and not _ABS_WIN_RE.match(normalized):
        try:
            rel = Path(normalized).resolve().relative_to(vault_root)
            return rel.as_posix()
        except (OSError, ValueError):
            pass
    for marker in _VAULT_REL_MARKERS:
        idx = normalized.rfind(f"/{marker}")
        if idx != -1:
            return normalized[idx + 1:]
    stripped = _UNC_ROOT_RE.sub("", normalized) if normalized.startswith("//") else _ABS_WIN_RE.sub("", normalized)
    stripped = stripped.lstrip("/")
    name = PurePosixPath(stripped).name if stripped else ""
    return "" if _is_abs_path(name) else name


def _vault_id_for_path(value: str) -> str:
    from .. import config as _config

    return _config.vault_slug8(Path(value))


def _vault_ref_for_path(value: str) -> dict[str, str]:
    normalized = _normalize_abs_path(value)
    stripped = _UNC_ROOT_RE.sub("", normalized) if normalized.startswith("//") else _ABS_WIN_RE.sub("", normalized)
    name = PurePosixPath(stripped.rstrip("/")).name if stripped.strip("/") else "vault"
    return {"name": name or "vault", "id": _vault_id_for_path(value)}


def _sanitize_dict(
    obj: dict[str, Any], *, vault_root: Path | None, tool: str,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    vault_path_hint = obj.get("vault_path")
    has_rel_hint = isinstance(vault_path_hint, str) and bool(vault_path_hint) and not _is_abs_path(vault_path_hint)
    for key, val in obj.items():
        if key in _HOST_ID_KEYS:
            continue
        if isinstance(val, str) and _is_abs_path(val):
            if key == "page":
                continue
            if key == "vault":
                out.setdefault("id", _vault_id_for_path(val))
                continue
            if key == "draft":
                rel_draft = _relativize_path(val, None)
                out[key] = PurePosixPath(rel_draft).name if rel_draft else ""
                continue
            if key == "path":
                out[key] = vault_path_hint if has_rel_hint else _relativize_path(val, vault_root)
                continue
            if key == "scope":
                out[key] = _vault_id_for_path(val)
                continue
        out[key] = _sanitize_value(val, vault_root=vault_root, tool=tool, parent_key=key)
    return out


def _sanitize_value(
    obj: Any, *, vault_root: Path | None, tool: str, parent_key: str = "",
) -> Any:
    if isinstance(obj, list):
        if parent_key == "vaults":
            return [
                _vault_ref_for_path(item) if isinstance(item, str) and _is_abs_path(item)
                else _sanitize_value(item, vault_root=vault_root, tool=tool)
                for item in obj
            ]
        return [_sanitize_value(item, vault_root=vault_root, tool=tool, parent_key=parent_key) for item in obj]
    if isinstance(obj, str):
        if parent_key not in _PROSE_KEYS and _is_abs_path(obj):
            return _relativize_path(obj, vault_root)
        return obj
    if isinstance(obj, dict):
        return _sanitize_dict(obj, vault_root=vault_root, tool=tool)
    return obj


def sanitize_external_payload(
    payload: dict[str, Any], *, vault: Any = None, tool: str = "",
) -> dict[str, Any]:
    """Remove absolute filesystem paths and host identifiers from MCP output."""
    vault_root: Path | None = None
    if vault:
        try:
            vault_root = Path(vault).resolve()
        except OSError:
            vault_root = None
    sanitized = _sanitize_value(payload, vault_root=vault_root, tool=tool)
    return sanitized if isinstance(sanitized, dict) else payload


def _query_hash(query_args: dict[str, Any]) -> str:
    filtered = {k: v for k, v in (query_args or {}).items() if k != "cursor"}
    canonical = json.dumps(filtered, sort_keys=True, separators=(",", ":"), default=str)
    return _b64e(hashlib.sha256(canonical.encode("utf-8")).digest()[:9])


def _principal_digest(key: bytes, principal: Principal) -> str:
    """Keyed digest of the canonical Principal tuple so cursors never disclose os_uid."""
    canonical = json.dumps(
        [principal.os_uid, principal.role, principal.max_tier, principal.client_scope],
        separators=(",", ":"),
    ).encode("utf-8")
    return _b64e(hmac.new(key, b"principal:" + canonical, hashlib.sha256).digest()[:9])


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode((text + pad).encode("ascii"))


def encode_cursor(
    *,
    key: bytes | None,
    tool: str,
    query_args: dict[str, Any],
    principal: Principal,
    offset: int,
    ttl_seconds: int = CURSOR_TTL_SECONDS,
    now: float | None = None,
) -> str:
    """Create an HMAC-signed cursor bound to tool, query args, principal, and expiry."""
    signing_key = key or _PROCESS_CURSOR_KEY
    now_ts = time.time() if now is None else float(now)
    body = {
        "v": 1,
        "t": tool,
        "qh": _query_hash(query_args),
        "ph": _principal_digest(signing_key, principal),
        "o": int(offset),
        "e": int(now_ts + max(1, int(ttl_seconds))),
    }
    raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    sig = hmac.new(signing_key, raw, hashlib.sha256).digest()[:16]
    return f"{_b64e(raw)}.{_b64e(sig)}"


def decode_cursor(
    token: Any,
    *,
    key: bytes | None,
    tool: str,
    query_args: dict[str, Any],
    principal: Principal,
    now: float | None = None,
) -> int:
    """Verify a cursor token and return its validated non-negative offset."""
    if not isinstance(token, str) or "." not in token:
        raise SafeResultError("invalid_cursor", "Continuation cursor is invalid.")
    parts = token.split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise SafeResultError("invalid_cursor", "Continuation cursor is invalid.")
    signing_key = key or _PROCESS_CURSOR_KEY
    try:
        raw = _b64d(parts[0])
        sig = _b64d(parts[1])
        expected_sig = hmac.new(signing_key, raw, hashlib.sha256).digest()[:16]
        if not hmac.compare_digest(sig, expected_sig):
            raise SafeResultError("invalid_cursor", "Continuation cursor is invalid.")
        body = json.loads(raw.decode("utf-8"))
    except SafeResultError:
        raise
    except (ValueError, TypeError, UnicodeDecodeError):
        raise SafeResultError("invalid_cursor", "Continuation cursor is invalid.") from None
    if not isinstance(body, dict) or body.get("v") != 1:
        raise SafeResultError("invalid_cursor", "Continuation cursor is invalid.")
    exp = body.get("e")
    now_ts = time.time() if now is None else float(now)
    if not isinstance(exp, (int, float)) or isinstance(exp, bool) or now_ts > float(exp):
        raise SafeResultError(
            "expired_cursor",
            "Continuation cursor has expired; repeat the query from the start.",
        )
    ph = body.get("ph")
    if not isinstance(ph, str) or not hmac.compare_digest(ph, _principal_digest(signing_key, principal)):
        raise SafeResultError(
            "foreign_cursor",
            "Continuation cursor does not match the current caller context or tier.",
        )
    if body.get("t") != tool or body.get("qh") != _query_hash(query_args):
        raise SafeResultError(
            "cursor_mismatch",
            "Continuation cursor does not match the requested tool or query parameters.",
        )
    offset = body.get("o")
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise SafeResultError("invalid_cursor", "Continuation cursor is invalid.")
    return offset


def _json_dumps_compact(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _json_size(payload: dict[str, Any]) -> int:
    return len(_json_dumps_compact(payload).encode("utf-8"))


def _fit_str_field(target: dict[str, Any], field: str, payload: dict[str, Any], budget: int) -> bool:
    val = target.get(field)
    if not isinstance(val, str) or _json_size(payload) <= budget:
        return False
    lo, hi, best = 0, len(val), ""
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = (val[:mid] + "...") if mid > 0 and mid < len(val) else val[:mid]
        target[field] = candidate
        if _json_size(payload) <= budget:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    target[field] = best
    return True


_EMPTY_PLACEHOLDER_KEYS = (
    "is_latest_version", "superseded_by", "superseded_date",
    "previous_version", "subject", "support_reason", "produced_by",
)
_PROTECTED_TENSION_KEYS = frozenset({
    "id", "relation", "concealment", "own_output", "produced_by",
    "evidence", "is_latest_version", "superseded_by", "superseded_date",
    "sender", "sent", "provenance",
})


def _trim_tensions(item: dict[str, Any], payload: dict[str, Any], budget: int) -> bool:
    tensions = item.get("tensions")
    if _json_size(payload) <= budget or not isinstance(tensions, list):
        return False
    trimmed = False
    item["tensions"] = [dict(t) if isinstance(t, dict) else t for t in tensions]
    for tension in item["tensions"]:
        if not isinstance(tension, dict) or _json_size(payload) <= budget:
            continue
        for field in ("snippet", "title", "body"):
            if _fit_str_field(tension, field, payload, budget):
                trimmed = True
        for key in [k for k in list(tension) if k not in _PROTECTED_TENSION_KEYS]:
            if _json_size(payload) <= budget:
                break
            tension.pop(key, None)
            trimmed = True
    return trimmed


def _trim_single_item(item: dict[str, Any], payload: dict[str, Any], budget: int) -> bool:
    trimmed = False
    for field in ("body", "snippet", "text", "title"):
        if _fit_str_field(item, field, payload, budget):
            trimmed = True
        if _json_size(payload) <= budget:
            return trimmed
    # Drop only non-safeguard auxiliary keys; evidence, provenance, concealment,
    # trust, and retirement safeguards in _PROTECTED_ITEM_KEYS are never removed.
    drop_order = sorted(
        (k for k in item if k not in _PROTECTED_ITEM_KEYS),
        key=lambda k: len(json.dumps(item[k], ensure_ascii=False, default=str)),
        reverse=True,
    )
    for key in drop_order:
        if _json_size(payload) <= budget:
            return trimmed
        item.pop(key, None)
        trimmed = True
    for key in _EMPTY_PLACEHOLDER_KEYS:
        if _json_size(payload) <= budget:
            return trimmed
        if item.get(key) == "":
            item.pop(key, None)
            trimmed = True
    for field in ("support_reason", "subject"):
        if _fit_str_field(item, field, payload, budget):
            trimmed = True
    return _trim_tensions(item, payload, budget) or trimmed


def _compact_egress(out: dict[str, Any], budget: int) -> None:
    if _json_size(out) <= budget or not isinstance(out.get("egress"), dict):
        return
    egress_obj = dict(out["egress"])
    out["egress"] = egress_obj
    _fit_str_field(egress_obj, "hint", out, budget)
    for opt_key in ("hint", "warnings", "casing_mismatch_warnings", "total"):
        if _json_size(out) <= budget:
            return
        egress_obj.pop(opt_key, None)
    if _json_size(out) > budget and egress_obj.get("withheld_unlabelled_default_deny") == 0:
        egress_obj.pop("withheld_unlabelled_default_deny", None)


def _compact_envelope(out: dict[str, Any], budget: int) -> None:
    if _json_size(out) <= budget:
        return
    out["truncated"] = True
    out["next_action"] = "Use cursor." if "next_cursor" in out else "Truncated."
    for nested_key, fields in (
        ("freshness", ("hint",)),
        ("outcome", ("hint", "reason", "next_action")),
    ):
        nested = out.get(nested_key)
        if _json_size(out) > budget and isinstance(nested, dict):
            copied = dict(nested)
            out[nested_key] = copied
            for field in fields:
                _fit_str_field(copied, field, out, budget)
                if _json_size(out) > budget:
                    copied.pop(field, None)
    outcome = out.get("outcome")
    if _json_size(out) > budget and isinstance(outcome, dict) and outcome.get("warning"):
        out["outcome"] = {**outcome, "warning": "Old copy: newer decisions can be missing."}
    for field in ("care_warning", "query", "pattern", "note", "message"):
        if _json_size(out) > budget:
            _fit_str_field(out, field, out, budget)
    for opt_key in ("embedder_notice", "care_warning", "freshness", "note", "message"):
        if _json_size(out) > budget:
            out.pop(opt_key, None)
    _compact_egress(out, budget)


def _set_page_meta(
    out: dict[str, Any],
    *,
    tool: str,
    offset: int,
    count: int,
    total: int,
    cursor_args: dict[str, Any],
    principal: Principal,
    cursor_key: bytes | None,
    next_action: str,
) -> None:
    next_offset = offset + count
    if next_offset < total and count > 0:
        out["truncated"] = True
        out["next_cursor"] = encode_cursor(
            key=cursor_key, tool=tool, query_args=cursor_args,
            principal=principal, offset=next_offset,
        )
        out["next_action"] = next_action
    else:
        out.pop("next_cursor", None)
        out.pop("next_action", None)
        if not out.get("truncated"):
            if offset > 0:
                out["truncated"] = False
            else:
                out.pop("truncated", None)


def _paginate_list_payload(
    payload: dict[str, Any],
    *,
    tool: str,
    offset: int,
    budget: int,
    page_cap: int,
    cursor_args: dict[str, Any],
    principal: Principal,
    cursor_key: bytes | None,
) -> dict[str, Any]:
    items = list(payload.get("results") or [])
    total = len(items)
    sliced = items[offset: offset + page_cap]
    out = dict(payload)
    out["results"] = sliced
    page_action = f"Call {tool} with cursor for next page."
    _set_page_meta(
        out, tool=tool, offset=offset, count=len(out["results"]), total=total,
        cursor_args=cursor_args, principal=principal, cursor_key=cursor_key,
        next_action=page_action,
    )
    while len(out["results"]) > 1 and _json_size(out) > budget:
        out["results"] = out["results"][:-1]
        _set_page_meta(
            out, tool=tool, offset=offset, count=len(out["results"]), total=total,
            cursor_args=cursor_args, principal=principal, cursor_key=cursor_key,
            next_action=page_action,
        )
    if len(out["results"]) == 1 and isinstance(out["results"][0], dict) and _json_size(out) > budget:
        one = dict(out["results"][0])
        out["results"] = [one]
        if "next_cursor" not in out:
            out["truncated"] = True
            out["next_action"] = "Truncated to fit budget; use get for full note."
        _trim_single_item(one, out, budget)
    _compact_envelope(out, budget)
    if _json_size(out) > budget and "next_cursor" in out:
        if len(out["results"]) == 1 and isinstance(out["results"][0], dict):
            _trim_single_item(out["results"][0], out, budget)
        _compact_envelope(out, budget)
        if _json_size(out) > budget:
            out["truncated"] = True
            out.pop("next_action", None)
        if _json_size(out) > budget:
            out.pop("next_cursor", None)
    return out


def _trim_row_list(out: dict[str, Any], list_key: str, budget: int) -> None:
    rows = out.get(list_key)
    if not isinstance(rows, list) or not rows or _json_size(out) <= budget:
        return
    copied = [dict(r) if isinstance(r, dict) else r for r in rows]
    out[list_key] = copied
    out["truncated"] = True
    out.setdefault("next_action", "Dossier trimmed to fit budget.")
    for row in copied:
        if isinstance(row, dict) and _json_size(out) > budget:
            _trim_single_item(row, out, budget)


def _shed_dossier_outcome_and_retired(out: dict[str, Any], budget: int) -> None:
    for opt_key in ("outcome", "retired_excluded"):
        if _json_size(out) <= budget or opt_key not in out:
            continue
        val = out[opt_key]
        if opt_key == "outcome" and isinstance(val, dict) and val.get("status"):
            out[opt_key] = {k: val[k] for k in ("status", "warning") if val.get(k)}
            if _json_size(out) <= budget or val.get("warning"):   # an old copy is always named
                continue
        out.pop(opt_key, None)


def _shed_dossier_optional(out: dict[str, Any], *, offset: int, budget: int) -> None:
    if _json_size(out) <= budget:
        return
    out.pop("query", None)
    for opt_list in ("own_outputs", "unconfirmed_decisions"):
        rows = out.get(opt_list)
        if isinstance(rows, list):
            rows = list(rows)
            out[opt_list] = rows
            while rows and _json_size(out) > budget:
                rows.pop()
            if _json_size(out) > budget and not rows:
                out.pop(opt_list, None)
    decisions = out.get("decisions")
    if isinstance(decisions, list) and _json_size(out) > budget:
        decisions = list(decisions)
        out["decisions"] = decisions
        min_keep = 0 if offset > 0 else 1
        while len(decisions) > min_keep and _json_size(out) > budget:
            decisions.pop()
    _shed_dossier_outcome_and_retired(out, budget)
    if _json_size(out) > budget and "next_cursor" in out:
        out.pop("next_cursor", None)
        out["next_action"] = "Truncated; narrow query."
    if _json_size(out) > budget and offset == 0 and out.get("decisions") and out.get("sources"):
        out["sources"] = []
        out["truncated"] = True
        out["next_action"] = "Sources omitted; raise budget."


def _paginate_dossier_payload(
    payload: dict[str, Any],
    *,
    offset: int,
    budget: int,
    page_cap: int,
    cursor_args: dict[str, Any],
    principal: Principal,
    cursor_key: bytes | None,
) -> dict[str, Any]:
    sources = list(payload["sources"])
    total_sources = len(sources)
    out = dict(payload)
    out["sources"] = sources[offset: offset + page_cap]
    page_action = "Call dossier with cursor for remaining sources."
    _set_page_meta(
        out, tool="dossier", offset=offset, count=len(out["sources"]), total=total_sources,
        cursor_args=cursor_args, principal=principal, cursor_key=cursor_key,
        next_action=page_action,
    )
    while len(out["sources"]) > 1 and _json_size(out) > budget:
        out["sources"] = out["sources"][:-1]
        _set_page_meta(
            out, tool="dossier", offset=offset, count=len(out["sources"]), total=total_sources,
            cursor_args=cursor_args, principal=principal, cursor_key=cursor_key,
            next_action=page_action,
        )
    if len(out["sources"]) == 1 and isinstance(out["sources"][0], dict) and _json_size(out) > budget:
        one = dict(out["sources"][0])
        out["sources"] = [one]
        if "next_cursor" not in out:
            out["truncated"] = True
            out["next_action"] = "Source truncated to fit budget; use get for full note."
        _trim_single_item(one, out, budget)
    for list_key in ("decisions", "unconfirmed_decisions", "own_outputs"):
        _trim_row_list(out, list_key, budget)
    if isinstance(out.get("decision_summary"), dict) and _json_size(out) > budget:
        try:
            _enforce_compact_limit(out, budget)
        except CompactDossierTooLarge:
            # Fail closed in finalize_tool_result without truncating safety_warnings.
            return out
        return out
    _compact_envelope(out, budget)
    _shed_dossier_optional(out, offset=offset, budget=budget)
    return out


def _bound_diagnose(out: dict[str, Any], budget: int) -> None:
    trace = out.get("trace")
    if not isinstance(trace, dict):
        return
    copied = dict(trace)
    out["trace"] = copied
    out["truncated"] = True
    out["next_action"] = "Trace trimmed."
    for key in ("attribution", "stages"):
        if _json_size(out) <= budget:
            return
        copied.pop(key, None)
    if _json_size(out) > budget:
        out.pop("trace", None)
        out["next_action"] = "Trace omitted."


def _bound_non_list_payload(payload: dict[str, Any], *, tool: str, budget: int) -> dict[str, Any]:
    if _json_size(payload) <= budget:
        return payload
    out = dict(payload)
    out["truncated"] = True
    if isinstance(out.get("result"), dict):
        copied = dict(out["result"])
        out["result"] = copied
        out["next_action"] = "Body truncated to fit budget; use grep or narrow query."
        _trim_single_item(copied, out, budget)
    elif tool == "diagnose" and isinstance(out.get("trace"), dict):
        _bound_diagnose(out, budget)
    elif isinstance(out.get("text"), str):
        out["next_action"] = "Guide text truncated to fit budget."
        _fit_str_field(out, "text", out, budget)
    else:
        out.setdefault("next_action", "Truncated to fit budget.")
        for list_key in ("alerts", "unreachable", "vaults"):
            if isinstance(out.get(list_key), list) and _json_size(out) > budget:
                rows = list(out[list_key])
                out[list_key] = rows
                while rows and _json_size(out) > budget:
                    rows.pop()
        for str_key in ("command", "reason"):
            if _json_size(out) > budget:
                _fit_str_field(out, str_key, out, budget)
        for opt_dict in ("proposal", "sync", "old", "new"):
            if _json_size(out) > budget and opt_dict in out:
                out.pop(opt_dict, None)
    _compact_envelope(out, budget)
    return out


def bound_and_paginate(
    payload: dict[str, Any],
    *,
    tool: str,
    offset: int,
    query_args: dict[str, Any],
    principal: Principal,
    cursor_key: bytes | None,
    budget: int | None = None,
    page_cap: int | None = None,
) -> dict[str, Any]:
    """Bound response byte size and paginate list tools with signed cursors."""
    limit_bytes = max_response_bytes() if budget is None else budget
    limit_items = max_page_items() if page_cap is None else page_cap
    if tool == "dossier":
        return _paginate_dossier_payload(
            payload, offset=offset, budget=limit_bytes, page_cap=limit_items,
            cursor_args=query_args, principal=principal, cursor_key=cursor_key,
        )
    if tool in PAGINATED_TOOLS and isinstance(payload.get("results"), list):
        return _paginate_list_payload(
            payload, tool=tool, offset=offset, budget=limit_bytes, page_cap=limit_items,
            cursor_args=query_args, principal=principal, cursor_key=cursor_key,
        )
    return _bound_non_list_payload(payload, tool=tool, budget=limit_bytes)


def validate_structured_output(tool: str, payload: Any) -> None:
    """Validate ``payload`` against the tool's declared JSON schema without reflecting data."""
    schema = TOOL_OUTPUT_SCHEMAS.get(tool)
    if schema is None:
        return
    if not isinstance(payload, dict):
        raise SafeResultError(
            "output_validation_failed",
            f"Tool {tool!r} produced a non-object structured output.",
        )
    import jsonschema

    try:
        jsonschema.validate(instance=payload, schema=schema)
    except jsonschema.ValidationError:
        raise SafeResultError(
            "output_validation_failed",
            f"Tool {tool!r} output failed schema validation.",
        ) from None


def serialize_structured_output(tool: str, payload: dict[str, Any]) -> str:
    """Serialize ``payload`` to strict compact JSON without reflecting unserializable values."""
    try:
        return _json_dumps_compact(payload)
    except (TypeError, ValueError):
        raise SafeResultError(
            "serialization_failed",
            f"Tool {tool!r} output could not be serialized.",
        ) from None


def _map_tool_call_error(name: str, exc: BaseException) -> Exception:
    from mcp.server.mcpserver.exceptions import ToolError
    from pydantic import ValidationError as PydanticValidationError
    from ..core._capture_staging import DraftTooLarge
    from ._capture_verbs import CaptureRecordError
    from ._mediation import ReadRecordError

    cause = exc.__cause__
    if isinstance(cause, CompactDossierTooLarge):
        return ToolError(
            f"[response_too_large] Tool {name!r} compact answer with mandatory safety warnings exceeds the byte limit."
        )
    if isinstance(cause, PydanticValidationError):
        return ToolError(f"[invalid_arguments] Invalid arguments for tool {name!r}.")
    if isinstance(cause, SafeResultError):
        return ToolError(str(cause))
    if isinstance(cause, (ReadRecordError, CaptureRecordError)):
        return ToolError(f"[audit_log_unavailable] Mandatory audit logging failed for tool {name!r}.")
    if isinstance(cause, DraftTooLarge):
        return ToolError(f"[invalid_arguments] {cause}")
    if isinstance(cause, ValueError) and name == "dossier":
        return ToolError(f"[invalid_arguments] Invalid arguments for tool {name!r}.")
    return ToolError(f"[tool_execution_failed] Tool {name!r} failed to execute.")


async def _run_clarified_tool_call(
    *, server: Any, name: str, args: dict[str, Any],
    principal: Principal, mediate_fn: Any, tool_ctx: Any, protocol: str,
) -> Any:
    from mcp.server.mcpserver.exceptions import ToolError
    from ._elicitation import ClarifyArgError, run_clarified_read
    from ._mediation import ReadRecordError

    try:
        return await run_clarified_read(
            server=server, name=name, args=args, principal=principal,
            mediate_fn=mediate_fn, context=tool_ctx, protocol=protocol,
        )
    except ClarifyArgError:
        raise ToolError(f"[invalid_arguments] Invalid arguments for tool {name!r}.") from None
    except SafeResultError as exc:
        raise ToolError(str(exc)) from None
    except ReadRecordError:
        raise ToolError(f"[audit_log_unavailable] Mandatory audit logging failed for tool {name!r}.") from None


async def run_mediated_tool_call(
    server: Any,
    name: str,
    arguments: dict[str, Any],
    *,
    principal: Principal,
    mediate_fn: Any,
    bodyless_tools: frozenset[str],
    active_profile_var: Any,
    context: Any = None,
    protocol: str | None = None,
) -> Any:
    """Validate cursor, run tool inside SEC-06 mediation, then finalize dual output."""
    from mcp.server.mcpserver import Context
    from mcp.server.mcpserver.exceptions import ToolError

    args = dict(arguments or {})
    offset = 0
    if args.get("cursor") is not None:
        try:
            offset = decode_cursor(
                args["cursor"], key=server._brain_cursor_key, tool=name,
                query_args=args, principal=principal,
            )
        except SafeResultError as exc:
            raise ToolError(str(exc)) from None
    tool_ctx = context if context is not None else Context(
        mcp_server=server, subscriptions=getattr(server, "_subscriptions", None),
    )
    profile_token = active_profile_var.set(server._brain_profile)
    principal_token = _ACTIVE_PRINCIPAL.set(principal)
    try:
        if name in ("get", "read") and (
            args.get("clarify") or args.get("clarification_token") is not None
        ):
            raw_result = await _run_clarified_tool_call(
                server=server, name=name, args=args, principal=principal,
                mediate_fn=mediate_fn, tool_ctx=tool_ctx,
                protocol=str(protocol or getattr(server, "_brain_protocol", "2025-11-25")),
            )
        else:
            with mediate_fn(
                vault=server._brain_vault, role=principal.role,
                cmd=f"mcp:{name}", max_tier=principal.max_tier,
                expects_gate=name not in bodyless_tools,
            ):
                try:
                    raw_result = await server._tool_manager.call_tool(
                        name, args, context=tool_ctx, convert_result=False,
                    )
                except ToolError as exc:
                    raise _map_tool_call_error(name, exc) from None
    finally:
        _ACTIVE_PRINCIPAL.reset(principal_token)
        active_profile_var.reset(profile_token)
    try:
        return finalize_tool_result(
            name, raw_result, vault=server._brain_vault, query_args=args,
            principal=principal, offset=offset, cursor_key=server._brain_cursor_key,
        )
    except SafeResultError as exc:
        raise ToolError(str(exc)) from None


def finalize_tool_result(
    tool: str,
    raw_result: Any,
    *,
    vault: Any,
    query_args: dict[str, Any],
    principal: Principal,
    offset: int = 0,
    cursor_key: bytes | None = None,
) -> Any:
    """Sanitize, bound, validate, and emit matching text + structured MCP content."""
    from mcp import types as mcp_types

    if not isinstance(raw_result, dict):
        if tool in TOOL_OUTPUT_SCHEMAS:
            raise SafeResultError(
                "output_validation_failed",
                f"Tool {tool!r} produced a non-object structured output.",
            )
        from mcp.server.mcpserver.utilities.func_metadata import _convert_to_content

        return mcp_types.CallToolResult(content=_convert_to_content(raw_result))

    sanitized = sanitize_external_payload(raw_result, vault=vault, tool=tool)
    validate_structured_output(tool, sanitized)
    limit_bytes = max_response_bytes()
    if tool == "dossier" and (
        bool((query_args or {}).get("compact")) or "decision_summary" in sanitized
    ):
        limit_bytes = min(limit_bytes, COMPACT_DOSSIER_LIMIT_BYTES)
    try:
        bounded = bound_and_paginate(
            sanitized, tool=tool, offset=offset, query_args=query_args,
            principal=principal, cursor_key=cursor_key, budget=limit_bytes,
        )
    except (TypeError, ValueError):
        raise SafeResultError(
            "serialization_failed",
            f"Tool {tool!r} output could not be serialized.",
        ) from None
    validate_structured_output(tool, bounded)
    serialized = serialize_structured_output(tool, bounded)
    if len(serialized.encode("utf-8")) > limit_bytes:
        raise SafeResultError(
            "response_too_large",
            f"Tool {tool!r} response could not fit within the configured byte budget.",
        )
    text_block = mcp_types.TextContent(type="text", text=serialized)
    return mcp_types.CallToolResult(content=[text_block], structured_content=bounded)
