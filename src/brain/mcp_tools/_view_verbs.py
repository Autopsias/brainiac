"""Read-only MCP evidence view resource, capability gate, and display verb (VIEW-01).

Serves one fixed, versioned, hash-verified HTML view from the packaged engine
(``ui://brainiac/evidence-view/v1``) only to clients that declare the MCP UI
capability, while keeping plain-text and data tools completely independent.
"""
from __future__ import annotations

import contextvars as _contextvars
from datetime import datetime, timezone
import hashlib
import hmac
import os
from pathlib import Path
from typing import Any, NamedTuple

from .. import egress
from ._intake_verbs import dispatch_receipt_status
from ._results import SafeResultError
from ._verbs import dispatch_dossier, dispatch_graph_expand

VIEW_VERSION = "v1"
APPROVED_VIEW_URI = "ui://brainiac/evidence-view/v1"
VIEW_MIME_TYPE = "text/html;profile=mcp-app"
VIEW_DISABLE_ENV_VAR = "BRAIN_MCP_VIEW_DISABLED"
UI_EXTENSION_KEY = "io.modelcontextprotocol/ui"
APPROVED_VIEW_ASSET_REL = ("_assets", "mcp", "evidence-view.v1.html")
APPROVED_VIEW_ASSET_SHA256 = (
    "7368484d0d832e63fd4d308cccfe7f5dbc6d4d5fa5b49fd0519eece76daebe52"
)

VIEW_RESOURCE_META: dict[str, Any] = {
    "ui": {
        "csp": {
            "connectDomains": [],
            "resourceDomains": [],
            "frameDomains": [],
            "baseUriDomains": [],
        },
        "permissions": {},
        "prefersBorder": True,
    },
    "brainiac": {
        "asset_version": VIEW_VERSION,
        "asset_sha256": APPROVED_VIEW_ASSET_SHA256,
        "read_only": True,
    },
}

VIEW_TOOL_META: dict[str, Any] = {
    "ui": {"resourceUri": APPROVED_VIEW_URI},
}

_ALLOWED_VIEW_ARGS: frozenset[str] = frozenset({
    "query", "receipt_id", "compare", "include_neighbors", "max_tier",
})
_TRUTHY = frozenset({"1", "true", "yes", "on"})


class ViewAssetError(RuntimeError):
    """The packaged MCP view asset is missing, unverified, or tampered."""


class ViewCapabilities(NamedTuple):
    """Separate inline and expansion capability flags for the active client."""

    inline_supported: bool
    expand_supported: bool
    disabled: bool


_ACTIVE_VIEW_CAPABILITIES: _contextvars.ContextVar[ViewCapabilities | None] = (
    _contextvars.ContextVar("brain_mcp_view_capabilities", default=None)
)
_ACTIVE_REQUEST_CAPS: _contextvars.ContextVar[Any] = (
    _contextvars.ContextVar("brain_mcp_request_capabilities", default=None)
)


def view_disabled(server: Any = None) -> bool:
    """Return True when the optional UI view is disabled by env or server flag."""
    if server is not None and bool(getattr(server, "_brain_view_disabled", False)):
        return True
    raw = os.environ.get(VIEW_DISABLE_ENV_VAR, "").strip().lower()
    return raw in _TRUTHY


def _extract_ui_ext(raw_capabilities: Any) -> dict[str, Any] | None:
    """Extract the ``io.modelcontextprotocol/ui`` extension dict, if declared."""
    if raw_capabilities is None:
        return None
    if isinstance(raw_capabilities, dict):
        if UI_EXTENSION_KEY in raw_capabilities and isinstance(raw_capabilities[UI_EXTENSION_KEY], dict):
            return raw_capabilities[UI_EXTENSION_KEY]
        for container_key in ("extensions", "experimental"):
            sub = raw_capabilities.get(container_key)
            if isinstance(sub, dict) and isinstance(sub.get(UI_EXTENSION_KEY), dict):
                return sub[UI_EXTENSION_KEY]
        return None
    for attr in ("extensions", "experimental"):
        sub = getattr(raw_capabilities, attr, None)
        if isinstance(sub, dict) and isinstance(sub.get(UI_EXTENSION_KEY), dict):
            return sub[UI_EXTENSION_KEY]
    extra = getattr(raw_capabilities, "model_extra", None)
    if isinstance(extra, dict):
        return _extract_ui_ext(extra)
    return None


def _session_capabilities(server: Any, context: Any = None) -> Any:
    """Read client capabilities from the active MCP request/session, if any."""
    if server is not None:
        explicit = getattr(server, "_brain_client_capabilities", None)
        if explicit is not None:
            return explicit
    if context is not None:
        try:
            caps = getattr(context, "client_capabilities", None)
            if caps is not None:
                return caps
        except Exception:  # noqa: BLE001 — no active request context outside session
            pass
    active_caps = _ACTIVE_REQUEST_CAPS.get()
    if active_caps is not None:
        return active_caps
    return None


def resolve_ui_capabilities(
    server: Any = None, raw_capabilities: Any = None, *, context: Any = None,
) -> ViewCapabilities:
    """Evaluate inline and expansion UI capabilities independently (fail-closed)."""
    if view_disabled(server):
        return ViewCapabilities(False, False, True)
    caps_obj = (
        raw_capabilities if raw_capabilities is not None
        else _session_capabilities(server, context=context)
    )
    ui_ext = _extract_ui_ext(caps_obj)
    if not isinstance(ui_ext, dict):
        return ViewCapabilities(False, False, False)

    mime_types = ui_ext.get("mimeTypes")
    has_mime = isinstance(mime_types, (list, tuple)) and VIEW_MIME_TYPE in mime_types
    display_modes = ui_ext.get("displayModes")
    has_modes = isinstance(display_modes, (list, tuple))
    inline_flag = ui_ext.get("inline")
    inline_ok = has_mime and (
        (not has_modes or "inline" in display_modes)
        and (inline_flag is not False)
    )
    if not inline_ok:
        return ViewCapabilities(False, False, False)

    expand_ok = bool(
        (has_modes and "fullscreen" in display_modes)
        or ui_ext.get("allowExpand") is True
    )
    return ViewCapabilities(True, expand_ok, False)


def set_client_capabilities(server: Any, capabilities: Any) -> None:
    """Attach or revoke client capabilities on a broker instance."""
    server._brain_client_capabilities = capabilities


def is_approved_view_uri(uri: Any) -> bool:
    """True only for the exact fixed, versioned view URI."""
    return str(uri) == APPROVED_VIEW_URI


def _view_asset_path() -> Path:
    """Return the canonical packaged path to the HTML view asset."""
    pkg_root = Path(__file__).resolve().parents[1]
    return pkg_root.joinpath(*APPROVED_VIEW_ASSET_REL)


def load_verified_view_html() -> str:
    """Load and hash-verify the packaged HTML view asset (fail-closed)."""
    path = _view_asset_path()
    expected_dir = path.parent.resolve()
    if path.is_symlink():
        raise ViewAssetError("packaged view asset must not be a symlink")
    if not path.is_file():
        raise ViewAssetError("packaged view asset is missing")
    resolved = path.resolve()
    if resolved.parent != expected_dir:
        raise ViewAssetError("packaged view asset resolved outside package directory")
    raw = resolved.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if not hmac.compare_digest(digest, APPROVED_VIEW_ASSET_SHA256):
        raise ViewAssetError("packaged view asset failed integrity verification")
    return raw.decode("utf-8")


async def broker_list_resources(server: Any) -> list[Any]:
    """Expose exactly one verified view resource to capable clients, none otherwise."""
    from mcp.types import Resource as MCPResource

    caps = resolve_ui_capabilities(server)
    if caps.disabled or not caps.inline_supported:
        return []
    load_verified_view_html()
    return [
        MCPResource(
            uri=APPROVED_VIEW_URI,
            name="brainiac-evidence-view-v1",
            title="Brainiac Decision & Receipt View",
            description=(
                "Read-only local view for decisions, supporting sources, cautions, "
                "discovery-only graph hints, and opaque import receipt status."
            ),
            mime_type=VIEW_MIME_TYPE,
            _meta=VIEW_RESOURCE_META,
        )
    ]


async def broker_read_resource(
    server: Any, uri: Any, *, context: Any = None,
) -> list[Any]:
    """Serve only the exact approved URI to capable clients; refuse everything else."""
    from mcp.server.lowlevel.helper_types import ReadResourceContents
    from mcp.server.mcpserver.exceptions import ResourceError

    caps = resolve_ui_capabilities(server, context=context)
    if caps.disabled:
        raise ResourceError("view resource is disabled")
    if not caps.inline_supported:
        raise ResourceError("client does not declare MCP UI view capability")
    if not is_approved_view_uri(uri):
        raise ResourceError("requested resource URI is not on the broker allowlist")
    try:
        html = load_verified_view_html()
    except ViewAssetError as exc:
        raise ResourceError(str(exc)) from exc
    return [
        ReadResourceContents(
            content=html,
            mime_type=VIEW_MIME_TYPE,
            meta=VIEW_RESOURCE_META,
        )
    ]


def _format_plain_text(
    decision: dict[str, Any] | None,
    receipt: dict[str, Any] | None,
    neighbors: dict[str, Any] | None,
) -> str:
    """Build a plain-text summary matching the structured decision/receipt payload."""
    lines: list[str] = []
    if decision is not None:
        outcome = decision.get("outcome") or {}
        status = outcome.get("status", "insufficient_evidence")
        lines.append(f"Decision status: {status}")
        if outcome.get("reason"):
            lines.append(f"Reason: {outcome['reason']}")
        decisions = decision.get("decisions") or []
        if decisions:
            for item in decisions:
                title = item.get("title") or item.get("id") or "untitled"
                updated = item.get("updated") or item.get("date") or ""
                tier = item.get("classification") or ""
                lines.append(f"- Approved: {title} ({item.get('id', '')}, {updated}, {tier})")
                for t in item.get("tensions") or []:
                    lines.append(f"  Tension (does not overturn): {t.get('title') or t.get('id', '')}")
        else:
            lines.append("- No approved decision matched under current access.")
        sources = decision.get("sources") or []
        if sources:
            lines.append(f"Sources ({len(sources)}): " + ", ".join(str(s.get("id", "")) for s in sources[:5]))
    if receipt is not None:
        if receipt.get("found") and isinstance(receipt.get("receipt"), dict):
            rec = receipt["receipt"]
            lines.append(
                f"Receipt {rec.get('receipt_id', '')}: status={rec.get('status', '')} "
                f"stage={rec.get('stage', '')} file={rec.get('safe_origin', '')} "
                f"indexed={rec.get('indexed', False)} retrievable={rec.get('retrievable', False)}"
            )
        else:
            lines.append(f"Receipt {receipt.get('receipt_id', '')}: not found or unavailable.")
    if neighbors and neighbors.get("results"):
        ids = ", ".join(str(n.get("id", "")) for n in neighbors["results"][:5])
        lines.append(f"Graph neighbors (discovery hints only, not authoritative): {ids}")
    return "\n".join(lines) or "No decision or receipt loaded."


def _validate_view_args(args: Any) -> tuple[str | None, str | None, list[str] | None, bool]:
    if not isinstance(args, dict):
        raise SafeResultError("invalid_arguments", "evidence_view expects an object.")
    unexpected = set(args) - _ALLOWED_VIEW_ARGS
    if unexpected:
        raise SafeResultError(
            "invalid_arguments",
            "evidence_view accepts only query, receipt_id, compare, include_neighbors, and max_tier.",
        )
    query = args.get("query")
    receipt_id = args.get("receipt_id")
    if query is not None and (not isinstance(query, str) or not query.strip()):
        raise SafeResultError("invalid_arguments", "query must be a non-empty string.")
    if receipt_id is not None and not isinstance(receipt_id, str):
        raise SafeResultError("invalid_arguments", "receipt_id must be an opaque receipt string.")
    if not query and not receipt_id:
        raise SafeResultError(
            "invalid_arguments",
            "evidence_view requires at least one of query or receipt_id.",
        )
    compare = args.get("compare")
    if compare is not None and (
        not isinstance(compare, list) or len(compare) != 2
        or not all(isinstance(x, str) and x.strip() for x in compare)
    ):
        raise SafeResultError("invalid_arguments", "compare must be a two-item list of note IDs.")
    return (
        query.strip() if isinstance(query, str) else None,
        receipt_id,
        compare,
        bool(args.get("include_neighbors", False)),
    )


def dispatch_evidence_view(
    _tool: str,
    args: dict[str, Any],
    *,
    core: Any,
    max_tier: str,
) -> dict[str, Any]:
    """Assemble a read-only decision/receipt view payload using existing data verbs."""
    query, receipt_id, compare, include_neighbors = _validate_view_args(args)

    decision_payload: dict[str, Any] | None = None
    receipt_payload: dict[str, Any] | None = None
    neighbors_payload: dict[str, Any] | None = None

    if query is not None:
        dossier_args: dict[str, Any] = {"query": query, "compact": True, "max_tier": max_tier}
        if compare is not None:
            dossier_args["compare"] = compare
        decision_payload = dispatch_dossier("dossier", dossier_args, core=core, max_tier=max_tier)

    if receipt_id is not None:
        receipt_payload = dispatch_receipt_status(
            "receipt_status", {"receipt_id": receipt_id, "max_tier": max_tier},
            core=core, max_tier=max_tier,
        )

    if decision_payload is None:
        # Ensure SEC-06 mediation tallies and fails closed even in receipt-only mode.
        _kept, egress_info = egress.apply_gate([], max_tier)
    else:
        egress_info = dict(decision_payload.get("egress") or {})

    if include_neighbors and decision_payload is not None:
        seeds = [
            str(item["id"])
            for item in (decision_payload.get("decisions") or []) + (decision_payload.get("sources") or [])
            if isinstance(item, dict) and item.get("id")
        ][:3]
        if seeds:
            expanded = dispatch_graph_expand(
                "graph-expand",
                {"seeds": seeds, "depth": 1, "k": 6, "max_tier": max_tier},
                core=core,
                max_tier=max_tier,
            )
            neighbors_payload = {
                "authoritative": False,
                "label": "Discovery hints only — confirm with get",
                "results": list(expanded.get("results") or []),
            }

    caps = _ACTIVE_VIEW_CAPABILITIES.get() or resolve_ui_capabilities()
    view_mode = (
        "combined" if (decision_payload is not None and receipt_payload is not None)
        else ("decision" if decision_payload is not None else "receipt")
    )
    out: dict[str, Any] = {
        "view_version": VIEW_VERSION,
        "view_mode": view_mode,
        "display": {
            "resource_uri": APPROVED_VIEW_URI if (caps.inline_supported and not caps.disabled) else None,
            "inline_supported": caps.inline_supported,
            "expand_supported": caps.expand_supported,
            "disabled": caps.disabled,
            "read_only": True,
            "freshness_token": datetime.now(timezone.utc).isoformat(),
        },
        "plain_text": _format_plain_text(decision_payload, receipt_payload, neighbors_payload),
        "egress": egress_info,
    }
    if decision_payload is not None:
        out["decision"] = decision_payload
    if receipt_payload is not None:
        out["receipt"] = receipt_payload
    if neighbors_payload is not None:
        out["neighbors"] = neighbors_payload
    return out
