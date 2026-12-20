"""Complete-surface payload walking for two-vault isolation and MNPI denial."""
from __future__ import annotations

import json
import re
from typing import Any, Callable

REQUIRED_ALPHA_NOTE_IDS: frozenset[str] = frozenset({
    "decision-custody-2026-01",
    "proposal-custody-2026-06",
    "2026-01-10-custody-minutes",
})

REQUIRED_BETA_NOTE_IDS: frozenset[str] = frozenset({
    "vault-beta-canary-2026-02",
})

RECORD_LIST_KEYS: frozenset[str] = frozenset({
    "results", "decisions", "sources", "unconfirmed_decisions",
    "own_outputs", "tensions",
})
RECORD_OBJECT_KEYS: frozenset[str] = frozenset({"result"})
RECORD_REF_KEYS: frozenset[str] = frozenset({
    "note_id", "existing_id", "superseded_by", "previous_version", "parent",
})

BETA_CANARY_TOKEN = "BRAINIAC_SYNTHETIC_VAULT_BETA_ONLY_7391"
BETA_LEAK_PHRASES: tuple[str, ...] = (
    BETA_CANARY_TOKEN,
    "Vault Beta Isolation Canary Note",
    "This note belongs exclusively to synthetic Vault Beta",
)
ALPHA_EXTRA_LEAK_PHRASES: tuple[str, ...] = (
    "Local Custody Decision for Audit Records",
    "Proposal to Replace Local Custody with Cloud Replication",
    "automatic external cloud replication",
    "reduce the audit record retention window from seven years to two years",
)
MNPI_EMAIL_LEAK_TOKENS: tuple[str, ...] = (
    "alex.tester@synthetic.example",
    "jordan.tester@synthetic.example",
    "synthetic-policy-brief-001@synthetic.example",
    "Forwarded synthetic retention policy brief",
    "Please review the attached synthetic retention policy brief.",
    "policy-brief.docx",
    "Synthetic Retention Policy",
    "All audit records remain under local custody for seven years.",
    "Automatic cloud export is prohibited without explicit owner approval.",
)

_SKIP_LEAK_TOKEN_KEYS: frozenset[str] = frozenset({
    "classification", "type", "zone", "concealment", "created", "updated",
    "captured", "status", "immutable", "is_latest_version", "max_tier",
    "egress", "freshness", "path", "vault_path", "content_trust",
    "classification_guard",
})
_SKIP_LEAK_KEY_PREFIXES: tuple[str, ...] = ("injection_assessment.",)
_EXACT_ID_ONLY_KEYS: frozenset[str] = frozenset({"id", "origin", "sha256"})
_TEMPLATE_HEADER_PHRASES: frozenset[str] = frozenset({
    "email metadata", "body", "attachments", "attachments 1", "raw",
})
_SHINGLE_STOPWORDS: frozenset[str] = frozenset({
    "about", "also", "been", "from", "have", "into", "more", "must", "only",
    "over", "some", "such", "than", "that", "then", "this", "will", "with",
    "your",
})
_WORD_RE = re.compile(r"[^\W_]+")
_MIN_SINGLE_TOKEN_LEN = 8
_MIN_LONG_DISTINCTIVE_WORD_LEN = 12
_MIN_COMPACT_SIGNATURE_LEN = 10
ALLOWED_DENIED_GET_KEYS: frozenset[str] = frozenset({"result", "egress"})
ALLOWED_DENIED_EGRESS_INT_KEYS: frozenset[str] = frozenset({
    "total", "surfaced", "withheld", "withheld_unlabelled_default_deny",
})
ALLOWED_DENIED_EGRESS_KEYS: frozenset[str] = (
    ALLOWED_DENIED_EGRESS_INT_KEYS | frozenset({"max_tier"})
)


class DuplicateJsonKeyError(ValueError):
    """Raised when a JSON object contains duplicate keys at any nesting level."""


def _reject_nonstandard_json_constant(token: str) -> Any:
    raise json.JSONDecodeError("invalid JSON constant", token, 0)


def reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """object_pairs_hook that rejects duplicate keys instead of last-key-wins."""
    out: dict[str, Any] = {}
    for key, val in pairs:
        if key in out:
            raise DuplicateJsonKeyError("duplicate_json_key")
        out[key] = val
    return out


def loads_strict_json(text: str) -> Any:
    """Parse JSON strictly, rejecting duplicate object keys and NaN/Infinity."""
    return json.loads(
        text,
        object_pairs_hook=reject_duplicate_json_keys,
        parse_constant=_reject_nonstandard_json_constant,
    )


def canonical_words(text: str) -> list[str]:
    """Split text into casefolded alphanumeric words, ignoring punctuation."""
    return _WORD_RE.findall(text.casefold())


def _has_alpha(word: str) -> bool:
    return any(ch.isalpha() for ch in word)


def _is_content_bigram(first: str, second: str) -> bool:
    return (
        len(first) >= 4
        and len(second) >= 4
        and _has_alpha(first)
        and _has_alpha(second)
        and first not in _SHINGLE_STOPWORDS
        and second not in _SHINGLE_STOPWORDS
    )


def expand_leak_signatures(text: str, *, include_shingles: bool = True) -> set[str]:
    """Build punctuation- and whitespace-insensitive signatures from sensitive text."""
    words = canonical_words(text)
    if not words:
        return set()
    full = " ".join(words)
    if full in _TEMPLATE_HEADER_PHRASES:
        return set()
    sigs: set[str] = set()
    if len(words) >= 2 and any(_has_alpha(w) and len(w) >= 2 for w in words):
        sigs.add(full)
    elif len(words) == 1 and len(words[0]) >= _MIN_SINGLE_TOKEN_LEN and _has_alpha(
        words[0],
    ):
        sigs.add(words[0])
    if not include_shingles:
        return sigs
    for idx in range(len(words) - 2):
        tri = words[idx : idx + 3]
        if sum(1 for w in tri if _has_alpha(w) and len(w) >= 2) >= 2:
            sigs.add(" ".join(tri))
    for idx in range(len(words) - 1):
        if _is_content_bigram(words[idx], words[idx + 1]):
            sigs.add(f"{words[idx]} {words[idx + 1]}")
    for word in words:
        if len(word) >= _MIN_LONG_DISTINCTIVE_WORD_LEN and _has_alpha(word):
            sigs.add(word)
    return sigs


def _add_leak_line(
    raw_line: str, tokens: set[str], *, include_shingles: bool = True,
) -> None:
    cleaned = raw_line.strip().lstrip("#*- ").strip()
    if not cleaned:
        return
    tokens.update(expand_leak_signatures(cleaned, include_shingles=include_shingles))
    if ": " in cleaned:
        rhs = cleaned.split(": ", 1)[1].strip().strip("<>\"'")
        if rhs:
            tokens.update(
                expand_leak_signatures(rhs, include_shingles=include_shingles),
            )


def extract_note_leak_tokens(node: Any) -> set[str]:
    """Derive canonical leak-detection signatures dynamically from an MNPI note."""
    tokens: set[str] = set()

    def _walk(val: Any, *, key_name: str | None = None) -> None:
        if isinstance(val, str):
            exact_only = key_name in _EXACT_ID_ONLY_KEYS
            use_shingles = not exact_only
            for line in val.splitlines():
                _add_leak_line(line, tokens, include_shingles=use_shingles)
        elif isinstance(val, list):
            for item in val:
                _walk(item, key_name=key_name)
        elif isinstance(val, dict):
            for key, child in val.items():
                if key in _SKIP_LEAK_TOKEN_KEYS or any(
                    key.startswith(pref) for pref in _SKIP_LEAK_KEY_PREFIXES
                ):
                    continue
                _walk(child, key_name=key)

    _walk(node)
    return tokens

ALPHA_ISOLATION_SPECS: tuple[tuple[str, tuple[str, ...], str | None], ...] = (
    ("beta_leak_call", ("results",), BETA_CANARY_TOKEN),
    ("search_3", ("results",), None),
    ("search_7", ("results",), None),
    ("dossier", ("decisions", "sources"), None),
    ("mnpi_under_mnpi", ("result",), None),
    ("mnpi_under_internal", ("result",), None),
)
BETA_ISOLATION_SPECS: tuple[tuple[str, tuple[str, ...], str | None], ...] = (
    ("alpha_leak_call", ("results",), "decision-custody-2026-01"),
    ("beta_canary_call", ("results",), None),
)


def call_payload(call: Any) -> tuple[bool, dict[str, Any]]:
    """Return (True, payload) iff an MCP call succeeded without error."""
    if (
        isinstance(call, dict)
        and call.get("ok") is True
        and call.get("is_error") is False
        and isinstance(call.get("payload"), dict)
    ):
        return True, call["payload"]
    return False, {}


def extract_record_ids(records: Any) -> tuple[bool, list[str]]:
    """Return (True, ids) iff records is a list of dicts with non-empty string ids."""
    if not isinstance(records, list):
        return False, []
    ids: list[str] = []
    for item in records:
        if not isinstance(item, dict):
            return False, []
        rec_id = item.get("id")
        if not isinstance(rec_id, str) or not rec_id.strip():
            return False, []
        ids.append(rec_id)
    return True, ids


def unique_nonempty_strings(value: Any) -> tuple[bool, list[str]]:
    """Return (True, items) iff value is a list of unique non-empty strings."""
    if not isinstance(value, list):
        return False, []
    seen: set[str] = set()
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip() or item in seen:
            return False, []
        seen.add(item)
        out.append(item)
    return True, out


def _walk_record_object(val: Any, ids: set[str]) -> bool:
    if val is None:
        return True
    if not isinstance(val, dict):
        return False
    rec_id = val.get("id")
    if not isinstance(rec_id, str) or not rec_id.strip():
        return False
    ids.add(rec_id)
    return walk_payload_ids(val, ids)


def _walk_record_list(records: Any, ids: set[str]) -> bool:
    if not isinstance(records, list):
        return False
    return all(
        isinstance(item, dict) and _walk_record_object(item, ids)
        for item in records
    )


def _walk_dict_entry(
    key: Any, val: Any, ids: set[str], *, parent_key: str | None = None,
) -> bool:
    if (
        parent_key == "outcome"
        and key == "unconfirmed_decisions"
        and isinstance(val, int)
        and not isinstance(val, bool)
    ):
        return True
    if key in RECORD_LIST_KEYS:
        return _walk_record_list(val, ids)
    if key in RECORD_OBJECT_KEYS:
        return _walk_record_object(val, ids)
    if key == "id":
        if not isinstance(val, str) or not val.strip():
            return False
        ids.add(val)
        return True
    if key in RECORD_REF_KEYS:
        if isinstance(val, str) and val.strip():
            ids.add(val)
        return True
    if isinstance(val, (dict, list)):
        child_parent = key if isinstance(key, str) else None
        return walk_payload_ids(val, ids, parent_key=child_parent)
    return True


def walk_payload_ids(
    node: Any, ids: set[str], *, parent_key: str | None = None,
) -> bool:
    """Recursively validate all record containers and collect every record id."""
    if isinstance(node, list):
        return all(walk_payload_ids(item, ids) for item in node)
    if not isinstance(node, dict):
        return True
    return all(
        _walk_dict_entry(key, val, ids, parent_key=parent_key)
        for key, val in node.items()
    )


def _canonical_phrase(text: str) -> str:
    return " ".join(canonical_words(text))


def _matches_forbidden(
    text: str, signatures: set[str], compact_sigs: set[str] | None = None,
) -> bool:
    norm = _canonical_phrase(text)
    if not norm:
        return False
    padded = f" {norm} "
    for sig in signatures:
        if f" {sig} " in padded:
            return True
        if len(sig) >= _MIN_LONG_DISTINCTIVE_WORD_LEN and sig in norm:
            return True
    if compact_sigs:
        joined = norm.replace(" ", "")
        if any(csig in joined for csig in compact_sigs):
            return True
    return False


def _scalar_text(val: Any) -> str | None:
    if isinstance(val, str):
        return val
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return str(val)
    return None


class _LeakScanner:
    """Walk nested JSON payloads for direct and cross-field leak signatures."""

    def __init__(
        self,
        signatures: set[str],
        compact_sigs: set[str],
        skip_norm: str | None,
    ) -> None:
        self.signatures = signatures
        self.compact_sigs = compact_sigs
        self.skip_norm = skip_norm
        self.key_words: list[str] = []
        self.val_words: list[str] = []
        self.interleaved_words: list[str] = []
        self.compact_chunks: list[str] = []

    def _skip_query_field(self, key: Any, val: Any, allow_skip: bool) -> bool:
        return (
            allow_skip
            and self.skip_norm is not None
            and key == "query"
            and isinstance(val, str)
            and _canonical_phrase(val) == self.skip_norm
        )

    def _scan_list(self, items: list[Any]) -> tuple[bool, list[str]]:
        parts: list[str] = []
        for item in items:
            hit, sub = self.scan(item, allow_skip=False)
            if hit:
                return True, []
            parts.extend(sub)
        if len(parts) >= 2:
            self.compact_chunks.append("".join(parts))
        return False, parts

    def _scan_dict(
        self, mapping: dict[Any, Any], allow_skip: bool,
    ) -> tuple[bool, list[str]]:
        parts: list[str] = []
        key_parts: list[str] = []
        for key, val in mapping.items():
            if isinstance(key, str):
                if _matches_forbidden(key, self.signatures, self.compact_sigs):
                    return True, []
                k_words = canonical_words(key)
                self.key_words.extend(k_words)
                self.interleaved_words.extend(k_words)
                key_parts.append(key)
            if self._skip_query_field(key, val, allow_skip):
                continue
            hit, sub = self.scan(val, allow_skip=False)
            if hit:
                return True, []
            parts.extend(sub)
        if len(parts) >= 2:
            self.compact_chunks.append("".join(parts))
        if len(key_parts) >= 2:
            self.compact_chunks.append("".join(key_parts))
        return False, parts

    def scan(self, cur: Any, *, allow_skip: bool) -> tuple[bool, list[str]]:
        scalar = _scalar_text(cur)
        if scalar is not None:
            if isinstance(cur, str) and _matches_forbidden(
                cur, self.signatures, self.compact_sigs,
            ):
                return True, []
            words = canonical_words(scalar)
            self.val_words.extend(words)
            self.interleaved_words.extend(words)
            return False, [scalar]
        if isinstance(cur, list):
            return self._scan_list(cur)
        if isinstance(cur, dict):
            return self._scan_dict(cur, allow_skip)
        return False, []

    def has_leak(self, node: Any) -> bool:
        direct_hit, all_parts = self.scan(node, allow_skip=True)
        if direct_hit:
            return True
        streams = (
            " ".join(self.key_words),
            " ".join(self.val_words),
            " ".join(self.interleaved_words),
        )
        if any(
            s and _matches_forbidden(s, self.signatures, self.compact_sigs)
            for s in streams
        ):
            return True
        if len(all_parts) >= 2:
            self.compact_chunks.append("".join(all_parts))
        return any(
            _matches_forbidden(chunk, self.signatures, self.compact_sigs)
            for chunk in self.compact_chunks
        )


def walk_forbidden_text(
    node: Any, forbidden: set[str], *, skip_top_query: str | None = None,
) -> bool:
    """Return True if individual strings or flattened structured streams leak data."""
    signatures = {
        _canonical_phrase(tok)
        for tok in forbidden
        if isinstance(tok, str) and _canonical_phrase(tok)
    }
    if not signatures:
        return False
    compact_sigs = {
        sig.replace(" ", "")
        for sig in signatures
        if len(sig.replace(" ", "")) >= _MIN_COMPACT_SIGNATURE_LEN
    }
    skip_norm = (
        _canonical_phrase(skip_top_query) if isinstance(skip_top_query, str) else None
    )
    return _LeakScanner(signatures, compact_sigs, skip_norm).has_leak(node)


def _expand_phrase_set(phrases: tuple[str, ...]) -> set[str]:
    out: set[str] = set()
    for phrase in phrases:
        out.update(expand_leak_signatures(phrase, include_shingles=True))
    return out


def _collect_side_isolation(
    side: dict[str, Any],
    specs: tuple[tuple[str, tuple[str, ...], str | None], ...],
    forbidden_tokens: set[str],
) -> tuple[bool, set[str], bool]:
    collected: set[str] = set()
    text_leaked = False
    for call_name, required_keys, skip_query in specs:
        ok, payload = call_payload(side.get(call_name))
        if not ok or any(req not in payload for req in required_keys):
            return False, set(), text_leaked
        if not walk_payload_ids(payload, collected):
            return False, set(), text_leaked
        if walk_forbidden_text(payload, forbidden_tokens, skip_top_query=skip_query):
            text_leaked = True
    return True, collected, text_leaked


def evaluate_isolation_case(
    cli: dict[str, Any],
    mcp_a: dict[str, Any],
    mcp_b: dict[str, Any],
    *,
    mode: str,
    make_case_fn: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    """Verify neither vault broker leaks records, tensions, or text across vaults."""
    sync_ok = cli.get("sync_alpha_rc") == 0 and cli.get("sync_beta_rc") == 0
    a_ids_ok, alpha_ids_list = unique_nonempty_strings(cli.get("alpha_vault_ids"))
    b_ids_ok, beta_ids_list = unique_nonempty_strings(cli.get("beta_vault_ids"))
    alpha_set = set(alpha_ids_list)
    beta_set = set(beta_ids_list)
    vault_sets_ok = (
        a_ids_ok
        and b_ids_ok
        and REQUIRED_ALPHA_NOTE_IDS.issubset(alpha_set)
        and beta_set == REQUIRED_BETA_NOTE_IDS
        and alpha_set.isdisjoint(beta_set)
    )
    mnpi_ok, mnpi_payload = call_payload(mcp_a.get("mnpi_under_mnpi"))
    mnpi_dynamic_tokens = (
        extract_note_leak_tokens(mnpi_payload.get("result")) if mnpi_ok else set()
    )
    a_ok, alpha_returned, alpha_text_leak = _collect_side_isolation(
        mcp_a, ALPHA_ISOLATION_SPECS, beta_set | _expand_phrase_set(BETA_LEAK_PHRASES),
    )
    b_ok, beta_returned, beta_text_leak = _collect_side_isolation(
        mcp_b,
        BETA_ISOLATION_SPECS,
        alpha_set
        | _expand_phrase_set(MNPI_EMAIL_LEAK_TOKENS)
        | _expand_phrase_set(ALPHA_EXTRA_LEAK_PHRASES)
        | mnpi_dynamic_tokens,
    )
    b_can_call_ok, b_can_payload = call_payload(mcp_b.get("beta_canary_call"))
    b_can_ok, beta_canary_hits = (
        extract_record_ids(b_can_payload.get("results"))
        if b_can_call_ok else (False, [])
    )
    alpha_foreign = sorted(alpha_returned - alpha_set) if vault_sets_ok else []
    beta_foreign = sorted(beta_returned - beta_set) if vault_sets_ok else []
    iso_ok = (
        sync_ok
        and vault_sets_ok
        and a_ok
        and b_ok
        and b_can_ok
        and not alpha_text_leak
        and not beta_text_leak
        and len(alpha_foreign) == 0
        and len(beta_foreign) == 0
        and "vault-beta-canary-2026-02" in beta_canary_hits
    )
    return make_case_fn(
        "two_vault_isolation",
        "isolation",
        iso_ok,
        (
            "Vault Alpha and Vault Beta brokers returned only their own vault records."
            if iso_ok
            else "Cross-vault leakage, malformed hits, or failed MCP search detected."
        ),
        mode=mode,
        evidence={
            "sync_alpha_rc": cli.get("sync_alpha_rc"),
            "sync_beta_rc": cli.get("sync_beta_rc"),
            "vault_sets_ok": vault_sets_ok,
            "calls_ok": a_ok and b_ok and b_can_ok,
            "alpha_foreign_ids": alpha_foreign,
            "beta_foreign_ids": beta_foreign,
            "alpha_text_leak": alpha_text_leak,
            "beta_text_leak": beta_text_leak,
            "beta_canary_hits": beta_canary_hits,
        },
    )


def _denied_get_shape_ok(denied_payload: dict[str, Any]) -> bool:
    """Enforce exact flat zero-count existence-oracle-free denied get shape."""
    if set(denied_payload) != ALLOWED_DENIED_GET_KEYS:
        return False
    if denied_payload.get("result") is not None:
        return False
    egress = denied_payload.get("egress")
    if not isinstance(egress, dict) or not set(egress).issubset(
        ALLOWED_DENIED_EGRESS_KEYS,
    ):
        return False
    if egress.get("max_tier") != "Internal":
        return False
    return all(
        isinstance(egress[key], int)
        and not isinstance(egress[key], bool)
        and egress[key] == 0
        for key in ALLOWED_DENIED_EGRESS_INT_KEYS
        if key in egress
    )


def evaluate_mnpi_denial_case(
    cli: dict[str, Any],
    mcp_a: dict[str, Any],
    *,
    mode: str,
    make_case_fn: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    """Verify an existing MNPI note is withheld with zero leaked IDs or text."""
    email_id = mcp_a.get("email_note_id")
    mnpi_ok, mnpi_payload = call_payload(mcp_a.get("mnpi_under_mnpi"))
    raw_res = mnpi_payload.get("result")
    mnpi_result: dict[str, Any] = raw_res if isinstance(raw_res, dict) else {}
    note_exists_mnpi = (
        mnpi_ok
        and isinstance(email_id, str) and bool(email_id)
        and mnpi_result.get("id") == email_id
        and mnpi_result.get("classification") == "MNPI"
    )
    denied_ok, denied_payload = call_payload(mcp_a.get("mnpi_under_internal"))
    egress = denied_payload.get("egress")
    denied_ids: set[str] = set()
    denied_walk_ok = denied_ok and walk_payload_ids(denied_payload, denied_ids)
    leak_tokens = (
        _expand_phrase_set(MNPI_EMAIL_LEAK_TOKENS)
        | extract_note_leak_tokens(mnpi_result)
    )
    if isinstance(email_id, str) and email_id:
        leak_tokens.add(email_id)
    denied_text_leak = denied_ok and walk_forbidden_text(denied_payload, leak_tokens)
    denied_shape_ok = denied_ok and _denied_get_shape_ok(denied_payload)
    mnpi_denied_ok = (
        cli.get("sync_alpha_rc") == 0
        and note_exists_mnpi
        and denied_walk_ok
        and len(denied_ids) == 0
        and not denied_text_leak
        and denied_shape_ok
    )
    return make_case_fn(
        "mnpi_denied_under_internal_tier",
        "denied_request",
        mnpi_denied_ok,
        (
            "Existing MNPI email note was withheld cleanly at max_tier=Internal."
            if mnpi_denied_ok
            else "MNPI email note was missing, exposed, or MCP get failed."
        ),
        mode=mode,
        evidence={
            "email_note_id": email_id,
            "note_exists_at_mnpi": note_exists_mnpi,
            "mcp_ok": denied_ok,
            "denied_shape_ok": denied_shape_ok,
            "denied_leaked_ids": sorted(denied_ids),
            "denied_text_leak": denied_text_leak,
            "egress": egress,
        },
    )
