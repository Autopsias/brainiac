"""Per-tool JSON output schemas and compatibility table for the MCP broker (RESULTS-01).

Single source of truth for:
- ``TOOL_OUTPUT_SCHEMAS``: JSON Schema (Draft 2020-12 compatible) for every
  broker tool's ``outputSchema`` and server-side output validation.
- ``RESULT_COMPATIBILITY_TABLE``: per-tool metadata documenting required keys,
  optional keys, pagination support, alias canonicalization, and path/host-id
  replacements.
- ``SAFE_ERROR_REASONS``: stable machine-readable reason codes returned in safe
  error messages without reflecting caller input or intermediate data.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

SAFE_ERROR_REASONS: frozenset[str] = frozenset({
    "invalid_arguments",
    "profile_denied",
    "invalid_cursor",
    "expired_cursor",
    "cursor_mismatch",
    "foreign_cursor",
    "output_validation_failed",
    "serialization_failed",
    "response_too_large",
    "audit_log_unavailable",
    "tool_execution_failed",
})

_EGRESS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "total": {"type": "integer", "minimum": 0},
        "surfaced": {"type": "integer", "minimum": 0},
        "withheld": {"type": "integer", "minimum": 0},
        "withheld_unlabelled_default_deny": {"type": "integer", "minimum": 0},
        "max_tier": {"type": "string"},
        "hint": {"type": "string"},
        "warnings": {"type": "array", "items": {"type": "string"}},
        "casing_mismatch_warnings": {"type": "array", "items": {"type": "string"}},
    },
    "additionalProperties": False,
}

_NOTE_HIT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["id"],
    "properties": {
        "id": {"type": "string"},
        "title": {"type": "string"},
        "type": {"type": "string"},
        "classification": {"type": "string"},
        "zone": {"type": "string"},
        "path": {"type": "string"},
        "vault_path": {"type": "string"},
        "score": {"type": "number"},
        "source": {"type": "string"},
        "snippet": {"type": "string"},
        "date": {"type": "string"},
        "updated": {"type": "string"},
        "created": {"type": "string"},
        "is_latest_version": {"anyOf": [{"type": "boolean"}, {"type": "string"}]},
        "concealment": {"type": "string"},
        "evidence": {"anyOf": [{"type": "string"}, {"type": "object"}, {"type": "array"}]},
        "create_safety": {"type": "string"},
        "own_output": {"type": "boolean"},
        "produced_by": {"type": "string"},
        "sender": {"type": "string"},
        "sent": {"type": "string"},
        "subject": {"type": "string"},
        "support_reason": {"type": "string"},
        "authoring_provenance": {"type": "string"},
        "approval_evidence": {"type": "string"},
        "tensions": {"type": "array", "items": {"type": "object"}},
    },
    "additionalProperties": True,
}

_FRESHNESS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "newest_hit_date": {"type": "string"},
        "vault_newest": {"type": "string"},
        "newer_count": {"type": "integer", "minimum": 0},
        "hint": {"type": "string"},
    },
    "additionalProperties": True,
}

_DOSSIER_OUTCOME_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["status"],
    "properties": {
        "status": {
            "type": "string",
            "enum": [
                "supported",
                "insufficient_evidence",
                "restricted_access",
                "stale_index",
                "model_failure",
            ],
        },
        "reason": {"type": "string"},
        "next_action": {"type": "string"},
    },
    "additionalProperties": True,
}

_PAGINATION_PROPS: dict[str, Any] = {
    "truncated": {"type": "boolean"},
    "next_cursor": {"type": "string"},
    "next_action": {"type": "string"},
}

_BOUND_PROPS: dict[str, Any] = {
    "truncated": {"type": "boolean"},
    "next_action": {"type": "string"},
}


def _obj_schema(
    required: list[str],
    properties: dict[str, Any],
    *,
    paginated: bool = False,
    additional_properties: bool = False,
) -> dict[str, Any]:
    props = dict(properties)
    props.update(_PAGINATION_PROPS if paginated else _BOUND_PROPS)
    return {
        "type": "object",
        "required": required,
        "properties": props,
        "additionalProperties": additional_properties,
    }


_VERSION_COMPARISON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["status", "related", "citations", "differences", "truncated"],
    "properties": {
        "status": {"type": "string", "enum": ["compared", "unrelated", "unavailable"]},
        "related": {"type": "boolean"},
        "relationship": {"type": "string"},
        "reason": {"type": "string"},
        "message": {"type": "string"},
        "older_id": {"type": "string"},
        "newer_id": {"type": "string"},
        "summary": {"type": "string"},
        "citations": {"type": "array", "items": {"type": "object"}},
        "differences": {"type": "array", "items": {"type": "object"}},
        "truncated": {"type": "boolean"},
        "warnings": {"type": "array", "items": {"type": "string"}},
        "next_action": {"type": "string"},
    },
    "additionalProperties": False,
}

_DECISION_SUMMARY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": [
        "answer_limit_bytes",
        "status",
        "effective_approvals",
        "dated_sources",
        "later_tensions",
        "retired_decisions",
        "drafts",
        "assistant_proposals",
        "read_contract",
        "safety_warnings",
        "next_action",
    ],
    "properties": {
        "answer_limit_bytes": {"type": "integer", "minimum": 1},
        "status": {"type": "string"},
        "effective_approvals": {"type": "array", "items": {"type": "object"}},
        "dated_sources": {"type": "array", "items": {"type": "object"}},
        "later_tensions": {"type": "array", "items": {"type": "object"}},
        "retired_decisions": {"type": "object"},
        "drafts": {"type": "array", "items": {"type": "object"}},
        "assistant_proposals": {"type": "array", "items": {"type": "object"}},
        "read_contract": {"type": "object"},
        "coverage_limit": {"type": "object"},
        "safety_warnings": {"type": "array", "items": {"type": "string"}},
        "next_action": {"type": "string"},
    },
    "additionalProperties": False,
}

_DOSSIER_SCHEMA: dict[str, Any] = _obj_schema(
    ["decisions", "sources", "egress"],
    {
        "query": {"type": "string"},
        "decisions": {"type": "array", "items": _NOTE_HIT_SCHEMA},
        "unconfirmed_decisions": {"type": "array", "items": _NOTE_HIT_SCHEMA},
        "sources": {"type": "array", "items": _NOTE_HIT_SCHEMA},
        "own_outputs": {"type": "array", "items": {"type": "object"}},
        "retired_excluded": {"type": "integer", "minimum": 0},
        "outcome": _DOSSIER_OUTCOME_SCHEMA,
        "freshness": _FRESHNESS_SCHEMA,
        "variants": {"type": "object"},
        "comparison": _VERSION_COMPARISON_SCHEMA,
        "decision_summary": _DECISION_SUMMARY_SCHEMA,
        "care_warning": {"anyOf": [{"type": "string"}, {"type": "object"}]},
        "egress": _EGRESS_SCHEMA,
    },
    paginated=True,
)

_SEARCH_SCHEMA: dict[str, Any] = {
    **_obj_schema(
        ["results", "egress"],
        {
            "results": {"type": "array", "items": _NOTE_HIT_SCHEMA},
            "egress": _EGRESS_SCHEMA,
            "freshness": _FRESHNESS_SCHEMA,
            "variants": {"type": "object"},
            "deadline": {"type": "object"},
            "care_warning": {"anyOf": [{"type": "string"}, {"type": "object"}]},
            "embedder_notice": {"type": "string"},
        },
        paginated=True,
    ),
    "if": {
        "properties": {
            "egress": {
                "type": "object",
                "properties": {"surfaced": {"const": 0}},
                "required": ["surfaced"],
            },
        },
        "required": ["egress"],
    },
    "then": {
        "properties": {"results": {"maxItems": 0}},
    },
}

_CLARIFICATION_OPTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["choice", "id", "label", "date", "is_latest_version"],
    "properties": {
        "choice": {"type": "string"},
        "id": {"type": "string"},
        "label": {"type": "string"},
        "date": {"type": "string"},
        "is_latest_version": {"type": "boolean"},
    },
    "additionalProperties": False,
}

_CLARIFICATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["status", "mode"],
    "properties": {
        "status": {
            "type": "string",
            "enum": [
                "needs_selection",
                "resolved",
                "cancelled",
                "declined",
                "timed_out",
                "invalid_response",
                "visibility_changed",
                "stale_version",
                "rejected",
            ],
        },
        "mode": {
            "type": "string",
            "enum": ["form", "text_fallback", "text_followup"],
        },
        "reason": {"type": "string"},
        "question": {"type": "string"},
        "options": {"type": "array", "items": _CLARIFICATION_OPTION_SCHEMA},
        "clarification_token": {"type": "string"},
        "expires_at": {"type": "string"},
        "next_action": {"type": "string"},
        "message": {"type": "string"},
        "selected_id": {"type": "string"},
        "selected_choice": {"type": "string"},
    },
    "additionalProperties": False,
}

_GET_SCHEMA: dict[str, Any] = {
    **_obj_schema(
        ["result", "egress"],
        {
            "result": {
                "anyOf": [
                    {
                        "type": "object",
                        "required": ["id"],
                        "properties": {
                            "id": {"type": "string"},
                            "title": {"type": "string"},
                            "type": {"type": "string"},
                            "classification": {"type": "string"},
                            "zone": {"type": "string"},
                            "path": {"type": "string"},
                            "body": {"type": "string"},
                            "frontmatter": {"type": "object"},
                            "concealment": {"type": "string"},
                            "content_trust": {"type": "string"},
                            "drift": {"type": "string"},
                            "is_latest_version": {"anyOf": [{"type": "boolean"}, {"type": "string"}]},
                            "superseded_by": {"type": "string"},
                            "superseded_date": {"type": "string"},
                            "previous_version": {"type": "string"},
                            "own_output": {"type": "boolean"},
                            "produced_by": {"type": "string"},
                        },
                        "additionalProperties": True,
                    },
                    {"type": "null"},
                ]
            },
            "egress": _EGRESS_SCHEMA,
            "clarification": _CLARIFICATION_SCHEMA,
        },
    ),
    "allOf": [
        {
            "if": {"properties": {"result": {"type": "null"}}, "required": ["result"]},
            "then": {
                "properties": {
                    "result": {"type": "null"},
                    "egress": _EGRESS_SCHEMA,
                    "clarification": _CLARIFICATION_SCHEMA,
                    "truncated": {"type": "boolean"},
                    "next_action": {"type": "string"},
                },
                "additionalProperties": False,
            },
        },
        {
            "if": {
                "properties": {
                    "egress": {
                        "type": "object",
                        "properties": {"surfaced": {"const": 0}},
                        "required": ["surfaced"],
                    },
                },
                "required": ["egress"],
            },
            "then": {"properties": {"result": {"type": "null"}}},
        },
    ],
}

_LIST_RESULTS_SCHEMA: dict[str, Any] = _obj_schema(
    ["results", "egress"],
    {
        "results": {"type": "array", "items": _NOTE_HIT_SCHEMA},
        "egress": _EGRESS_SCHEMA,
    },
    paginated=True,
)

_VAULT_LANGUAGES_SCHEMA: dict[str, Any] = _obj_schema(
    ["languages", "egress"],
    {
        "languages": {"type": "object"},
        "egress": _EGRESS_SCHEMA,
    },
)

_GREP_SCHEMA: dict[str, Any] = _obj_schema(
    ["pattern", "results", "egress"],
    {
        "pattern": {"type": "string"},
        "results": {"type": "array", "items": _NOTE_HIT_SCHEMA},
        "egress": _EGRESS_SCHEMA,
    },
    paginated=True,
)

_GRAPH_EXPAND_SCHEMA: dict[str, Any] = _obj_schema(
    ["results", "egress", "authoritative"],
    {
        "authoritative": {"type": "boolean"},
        "seeds": {"type": "array", "items": {"type": "string"}},
        "resolved_seeds": {"type": "array", "items": {"type": "string"}},
        "unresolved_seeds": {"type": "array", "items": {"type": "string"}},
        "depth": {"type": "integer", "minimum": 0},
        "method": {"type": "string"},
        "note": {"type": "string"},
        "provenance": {"anyOf": [{"type": "string"}, {"type": "object"}]},
        "results": {"type": "array", "items": {"type": "object"}},
        "egress": _EGRESS_SCHEMA,
    },
    paginated=True,
)

_DIAGNOSE_SCHEMA: dict[str, Any] = {
    **_obj_schema(
        ["verdict", "egress"],
        {
            "query": {"type": "string"},
            "target": {"type": "string"},
            "verdict": {"type": "string"},
            "trace": {"type": "object"},
            "egress": _EGRESS_SCHEMA,
        },
    ),
    "if": {"properties": {"verdict": {"const": "withheld"}}, "required": ["verdict"]},
    "then": {
        "properties": {
            "verdict": {"const": "withheld"},
            "target": {"const": "withheld"},
            "egress": _EGRESS_SCHEMA,
            "truncated": {"type": "boolean"},
            "next_action": {"type": "string"},
        },
        "additionalProperties": False,
    },
}

_ALERTS_SCHEMA: dict[str, Any] = _obj_schema(
    ["role", "vaults", "alerts", "ok", "unreachable"],
    {
        "role": {"type": "string"},
        "vaults": {"type": "array", "items": {"type": "object"}},
        "alerts": {"type": "array", "items": {"type": "object"}},
        "ok": {"type": "boolean"},
        "unreachable": {"type": "array"},
    },
    additional_properties=True,
)

_EXCEPTIONS_SCHEMA: dict[str, Any] = _obj_schema(
    ["role", "vaults"],
    {
        "role": {"type": "string"},
        "vaults": {"type": "array", "items": {"type": "object"}},
        "unreachable": {"type": "array"},
        "total": {"type": "integer", "minimum": 0},
        "ok": {"type": "boolean"},
    },
    additional_properties=True,
)

_SKILL_GUIDE_SCHEMA: dict[str, Any] = _obj_schema(
    ["name", "text", "disk_version", "running_version"],
    {
        "name": {"type": "string"},
        "text": {"type": "string"},
        "disk_version": {"type": "string"},
        "running_version": {"type": "string"},
        "message": {"type": "string"},
    },
)

_RECEIPT_RECORD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": [
        "receipt_id", "status", "stage", "indexed", "retrievable",
        "destination", "safe_origin", "verified_type", "size_bytes",
        "sha256", "classification", "signed", "received_at",
        "updated_at", "expires_at",
    ],
    "properties": {
        "receipt_id": {"type": "string"},
        "status": {"type": "string"},
        "stage": {"type": "string"},
        "indexed": {"type": "boolean"},
        "retrievable": {"type": "boolean"},
        "destination": {"type": "string"},
        "operation": {"type": "string"},
        "safe_origin": {"type": "string"},
        "verified_type": {"type": "string"},
        "size_bytes": {"type": "integer", "minimum": 0},
        "sha256": {"type": "string"},
        "classification": {"type": "string"},
        "signed": {"type": "boolean"},
        "note_id": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        "received_at": {"type": "string"},
        "updated_at": {"type": "string"},
        "expires_at": {"type": "string"},
        "reason": {"type": "string"},
        "warnings": {"type": "array", "items": {"type": "string"}},
        "recovery_instructions": {"type": "string"},
        "child_receipt_ids": {"type": "array", "items": {"type": "string"}},
        "parent_receipt_id": {"type": "string"},
        "transformed": {"type": "boolean"},
        "transformation": {"type": "string"},
        "original_sha256": {"type": "string"},
        "provenance_verified": {"type": "boolean"},
    },
    "additionalProperties": False,
}

_RECEIPT_STATUS_SCHEMA: dict[str, Any] = {
    **_obj_schema(
        ["found", "receipt_id"],
        {
            "found": {"type": "boolean"},
            "receipt_id": {"type": "string"},
            "receipt": _RECEIPT_RECORD_SCHEMA,
        },
    ),
    "allOf": [
        {
            "if": {"properties": {"found": {"const": False}}, "required": ["found"]},
            "then": {
                "properties": {
                    "found": {"const": False},
                    "receipt_id": {"type": "string"},
                    "truncated": {"type": "boolean"},
                    "next_action": {"type": "string"},
                },
                "additionalProperties": False,
            },
        },
        {
            "if": {"properties": {"found": {"const": True}}, "required": ["found"]},
            "then": {"required": ["found", "receipt_id", "receipt"]},
        },
    ],
}

_CAPTURE_SCHEMA: dict[str, Any] = _obj_schema(
    ["id", "signed", "indexed", "role"],
    {
        "id": {"type": "string"},
        "signed": {"type": "boolean"},
        "indexed": {"type": "boolean"},
        "role": {"type": "string"},
        "draft": {"type": "string"},
        "path": {"type": "string"},
        "sync": {"type": "object"},
        "supersede": {"type": "object"},
    },
    additional_properties=True,
)

_SUPERSEDE_SCHEMA: dict[str, Any] = _obj_schema(
    ["applied", "proposed"],
    {
        "applied": {"type": "boolean"},
        "proposed": {"type": "boolean"},
        "refused": {"anyOf": [{"type": "string"}, {"type": "boolean"}, {"type": "null"}]},
        "reason": {"type": "string"},
        "old": {"type": "object"},
        "new": {"type": "object"},
        "proposal": {"type": "object"},
        "command": {"type": "string"},
    },
    additional_properties=True,
)


_EVIDENCE_VIEW_SCHEMA: dict[str, Any] = _obj_schema(
    ["view_version", "view_mode", "display", "plain_text", "egress"],
    {
        "view_version": {"type": "string"},
        "view_mode": {"type": "string", "enum": ["decision", "receipt", "combined"]},
        "display": {
            "type": "object",
            "required": [
                "resource_uri", "inline_supported", "expand_supported",
                "disabled", "read_only", "freshness_token",
            ],
            "properties": {
                "resource_uri": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                "inline_supported": {"type": "boolean"},
                "expand_supported": {"type": "boolean"},
                "disabled": {"type": "boolean"},
                "read_only": {"type": "boolean"},
                "freshness_token": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "plain_text": {"type": "string"},
        "decision": {"type": "object"},
        "receipt": {"type": "object"},
        "neighbors": {
            "type": "object",
            "required": ["authoritative", "results"],
            "properties": {
                "authoritative": {"const": False},
                "label": {"type": "string"},
                "results": {"type": "array", "items": {"type": "object"}},
            },
            "additionalProperties": True,
        },
        "egress": _EGRESS_SCHEMA,
    },
)


TOOL_OUTPUT_SCHEMAS: dict[str, dict[str, Any]] = {
    "search": _SEARCH_SCHEMA,
    "get": _GET_SCHEMA,
    "recent": _LIST_RESULTS_SCHEMA,
    "bases_query": _LIST_RESULTS_SCHEMA,
    "dossier": _DOSSIER_SCHEMA,
    "vault_languages": _VAULT_LANGUAGES_SCHEMA,
    "grep": _GREP_SCHEMA,
    "graph_expand": _GRAPH_EXPAND_SCHEMA,
    "diagnose": _DIAGNOSE_SCHEMA,
    "alerts": _ALERTS_SCHEMA,
    "exceptions": _EXCEPTIONS_SCHEMA,
    "skill_guide": _SKILL_GUIDE_SCHEMA,
    "receipt_status": _RECEIPT_STATUS_SCHEMA,
    "evidence_view": _EVIDENCE_VIEW_SCHEMA,
    "hybrid_search": _SEARCH_SCHEMA,
    "read": _GET_SCHEMA,
    "inbox": _EXCEPTIONS_SCHEMA,
    "capture": _CAPTURE_SCHEMA,
    "supersede": _SUPERSEDE_SCHEMA,
    "unsupersede": _SUPERSEDE_SCHEMA,
}

PAGINATED_TOOLS: frozenset[str] = frozenset({
    "search", "hybrid_search", "recent", "bases_query", "dossier",
    "grep", "graph_expand",
})


@dataclass(frozen=True)
class ResultCompatibility:
    """Per-tool result contract entry for docs and verification tests."""

    tool: str
    canonical: str
    kind: str
    required_fields: tuple[str, ...]
    optional_fields: tuple[str, ...]
    paginated: bool
    path_replacements: str


RESULT_COMPATIBILITY_TABLE: tuple[ResultCompatibility, ...] = (
    ResultCompatibility(
        "dossier", "dossier", "read",
        ("decisions", "sources", "egress"),
        ("query", "unconfirmed_decisions", "outcome", "own_outputs",
         "retired_excluded", "freshness", "variants", "comparison",
         "decision_summary", "care_warning",
         "truncated", "next_cursor", "next_action"),
        True, "row.path -> vault-relative path",
    ),
    ResultCompatibility(
        "search", "search", "read",
        ("results", "egress"),
        ("freshness", "variants", "deadline", "care_warning",
         "embedder_notice", "truncated", "next_cursor", "next_action"),
        True, "row.path -> vault-relative path",
    ),
    ResultCompatibility(
        "hybrid_search", "search", "read",
        ("results", "egress"),
        ("freshness", "variants", "deadline", "care_warning",
         "embedder_notice", "truncated", "next_cursor", "next_action"),
        True, "row.path -> vault-relative path",
    ),
    ResultCompatibility(
        "get", "get", "read",
        ("result", "egress"),
        ("clarification", "truncated", "next_action"),
        False, "result.path -> vault-relative path",
    ),
    ResultCompatibility(
        "read", "get", "read",
        ("result", "egress"),
        ("clarification", "truncated", "next_action"),
        False, "result.path -> vault-relative path",
    ),
    ResultCompatibility(
        "recent", "recent", "read",
        ("results", "egress"),
        ("truncated", "next_cursor", "next_action"),
        True, "row.path -> vault-relative path",
    ),
    ResultCompatibility(
        "bases_query", "bases_query", "read",
        ("results", "egress"),
        ("truncated", "next_cursor", "next_action"),
        True, "row.path -> vault-relative path",
    ),
    ResultCompatibility(
        "vault_languages", "vault_languages", "read",
        ("languages", "egress"),
        ("truncated", "next_action"),
        False, "none (aggregate census only)",
    ),
    ResultCompatibility(
        "grep", "grep", "read",
        ("pattern", "results", "egress"),
        ("truncated", "next_cursor", "next_action"),
        True, "row.path -> vault-relative path",
    ),
    ResultCompatibility(
        "graph_expand", "graph_expand", "read",
        ("results", "egress", "authoritative"),
        ("seeds", "resolved_seeds", "unresolved_seeds", "depth", "method",
         "note", "provenance", "truncated", "next_cursor", "next_action"),
        True, "row.path -> vault-relative path (if present)",
    ),
    ResultCompatibility(
        "diagnose", "diagnose", "read",
        ("verdict", "egress"),
        ("query", "target", "trace", "truncated", "next_action"),
        False, "nested path -> vault-relative path (if present)",
    ),
    ResultCompatibility(
        "alerts", "alerts", "read",
        ("role", "vaults", "alerts", "ok", "unreachable"),
        ("truncated", "next_action"),
        False, "vaults[*], alerts[*].scope, unreachable[*].scope -> vault id",
    ),
    ResultCompatibility(
        "exceptions", "exceptions", "read",
        ("role", "vaults"),
        ("unreachable", "total", "ok", "truncated", "next_action"),
        False, "vaults[*].vault -> id; vaults[*].page removed",
    ),
    ResultCompatibility(
        "inbox", "exceptions", "read",
        ("role", "vaults"),
        ("unreachable", "total", "ok", "truncated", "next_action"),
        False, "vaults[*].vault -> id; vaults[*].page removed",
    ),
    ResultCompatibility(
        "skill_guide", "skill_guide", "read",
        ("name", "text", "disk_version", "running_version"),
        ("message", "truncated", "next_action"),
        False, "none (packaged engine text only)",
    ),
    ResultCompatibility(
        "receipt_status", "receipt_status", "read",
        ("found", "receipt_id"),
        ("receipt", "truncated", "next_action"),
        False, "host vault path and principal stripped; safe_origin basename only",
    ),
    ResultCompatibility(
        "evidence_view", "evidence_view", "read",
        ("view_version", "view_mode", "display", "plain_text", "egress"),
        ("decision", "receipt", "neighbors", "truncated", "next_action"),
        False, "inherits dossier/receipt_status sanitization; fixed versioned view URI only",
    ),
    ResultCompatibility(
        "capture", "capture", "write",
        ("id", "signed", "indexed", "role"),
        ("draft", "path", "sync", "supersede", "truncated", "next_action"),
        False, "draft -> vault-relative draft filename; path -> vault-relative path",
    ),
    ResultCompatibility(
        "supersede", "supersede", "write",
        ("applied", "proposed"),
        ("refused", "reason", "old", "new", "proposal", "command",
         "truncated", "next_action"),
        False, "old/new.path -> vault-relative path (if present)",
    ),
    ResultCompatibility(
        "unsupersede", "unsupersede", "write",
        ("applied", "proposed"),
        ("refused", "reason", "old", "new", "command", "truncated", "next_action"),
        False, "old/new.path -> vault-relative path (if present)",
    ),
)

RESULT_COMPATIBILITY_BY_NAME: dict[str, ResultCompatibility] = {
    entry.tool: entry for entry in RESULT_COMPATIBILITY_TABLE
}
