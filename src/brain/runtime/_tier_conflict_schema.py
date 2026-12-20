"""Schema validation, authority merging, and journal replay for TRUST-01.

Private sibling of ``brain.runtime.tier_conflicts`` (leaf: stdlib +
``classification`` + ``_tier_conflict_reconcile``).
"""
from __future__ import annotations

import datetime as _dt
from pathlib import Path
from typing import Any

from .. import classification as cls
from ._tier_conflict_reconcile import (
    SCHEMA_VERSION,
    TierConflictStoreError,
    _strictest,
)

TRUSTED_AUTHORITIES = frozenset({
    "trusted_parent",
    "deliverable_lane",
    "tierguard_verdict",
    "host_review",
})
UNTRUSTED_AUTHORITIES = frozenset({
    "untrusted_label",
    "declared_label",
    "submitter_claim",
})
ALL_AUTHORITIES = TRUSTED_AUTHORITIES | UNTRUSTED_AUTHORITIES
VALID_STATUSES = frozenset({
    "active_conflict",
    "pending_host_review",
    "confirmed_host_review",
    "dismissed",
})
UNRESOLVED_CONTAINER_STATUSES = frozenset({
    "unresolved_propagation",
    "pending_host_review",
})

OFFLINE_BOUNDARY_NOTE = (
    "Local host derivatives were invalidated or updated. Offline snapshots "
    "or projections already copied outside host control cannot be revoked "
    "retroactively and must be refreshed from the host."
)


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _empty_store() -> dict[str, Any]:
    return {
        "version": SCHEMA_VERSION,
        "by_id": {},
        "by_path": {},
        "by_sha": {},
        "unresolved_containers": {},
    }


def _validate_str_map(mapping: Any, label: str, path: Path) -> dict[str, str]:
    if not isinstance(mapping, dict):
        raise TierConflictStoreError(f"malformed conflict store {label}: {path}")
    out: dict[str, str] = {}
    for k, v in mapping.items():
        if not (isinstance(k, str) and k and isinstance(v, str) and v):
            raise TierConflictStoreError(f"malformed conflict store {label} entry: {path}")
        out[k] = v
    return out


def _validate_optional_authority(
    entry: dict[str, Any], tier_key: str, auth_key: str, allowed: frozenset[str], path: Path,
) -> tuple[str | None, str | None]:
    tier = entry.get(tier_key)
    auth = entry.get(auth_key)
    if tier is not None and (not isinstance(tier, str) or tier not in cls.TIERS):
        raise TierConflictStoreError(f"malformed {tier_key} in conflict store: {path}")
    if auth is not None and (not isinstance(auth, str) or auth not in allowed):
        raise TierConflictStoreError(f"malformed {auth_key} in conflict store: {path}")
    if (tier is None) != (auth is None):
        raise TierConflictStoreError(
            f"inconsistent {tier_key}/{auth_key} pair in conflict store: {path}"
        )
    return tier, auth


def _validate_entry_metadata(note_id: str, entry: dict[str, Any], path: Path) -> None:
    rel_path = entry.get("rel_path")
    if rel_path is not None and not isinstance(rel_path, str):
        raise TierConflictStoreError(f"malformed rel_path in conflict entry {note_id!r}: {path}")
    existing = entry.get("existing_tier")
    if existing not in (None, "") and (not isinstance(existing, str) or existing not in cls.TIERS):
        raise TierConflictStoreError(f"malformed existing_tier in conflict entry {note_id!r}: {path}")
    pre_floor = entry.get("pre_untrusted_floor")
    if pre_floor is not None and (not isinstance(pre_floor, str) or pre_floor not in cls.TIERS):
        raise TierConflictStoreError(
            f"malformed pre_untrusted_floor in conflict entry {note_id!r}: {path}"
        )
    for flag in ("review_required", "permanent"):
        val = entry.get(flag)
        if val is not None and not isinstance(val, bool):
            raise TierConflictStoreError(f"malformed {flag} in conflict entry {note_id!r}: {path}")
    parents = entry.get("parents")
    if parents is not None and (not isinstance(parents, list) or not all(isinstance(p, str) for p in parents)):
        raise TierConflictStoreError(f"malformed parents in conflict entry {note_id!r}: {path}")
    sources = entry.get("sources")
    if sources is not None and (not isinstance(sources, list) or not all(isinstance(s, dict) for s in sources)):
        raise TierConflictStoreError(f"malformed sources in conflict entry {note_id!r}: {path}")


def _validate_status_invariants(
    note_id: str,
    entry: dict[str, Any],
    tt: str | None,
    ta: str | None,
    ut: str | None,
    ua: str | None,
    path: Path,
) -> None:
    status = entry["status"]
    eff = entry["effective_tier"]
    auth = entry["authority"]
    review_req = entry.get("review_required")
    if status == "dismissed":
        if tt is not None or ut is not None or auth not in UNTRUSTED_AUTHORITIES or review_req is True:
            raise TierConflictStoreError(f"inconsistent dismissed conflict entry {note_id!r}: {path}")
        return
    if status == "pending_host_review":
        if (
            ut is None
            or (tt is not None and cls.rank(ut) <= cls.rank(tt))
            or eff != ut
            or auth != ua
            or review_req is False
        ):
            raise TierConflictStoreError(f"inconsistent pending_host_review entry {note_id!r}: {path}")
        return
    if status == "active_conflict":
        if tt is None or (ut is not None and cls.rank(ut) > cls.rank(tt)) or eff != tt or auth != ta:
            raise TierConflictStoreError(f"inconsistent active_conflict entry {note_id!r}: {path}")
        return
    if tt is None or ta != "host_review" or ut is not None or eff != tt or auth != "host_review" or review_req is True:
        raise TierConflictStoreError(f"inconsistent confirmed_host_review entry {note_id!r}: {path}")


def _validate_entry(note_id: str, entry: Any, path: Path) -> dict[str, Any]:
    if not isinstance(note_id, str) or not note_id or not isinstance(entry, dict):
        raise TierConflictStoreError(f"malformed conflict entry for {note_id!r}: {path}")
    if entry.get("note_id") != note_id:
        raise TierConflictStoreError(f"mismatched note_id in conflict entry {note_id!r}: {path}")
    if entry.get("status") not in VALID_STATUSES:
        raise TierConflictStoreError(f"malformed status in conflict entry {note_id!r}: {path}")
    if entry.get("authority") not in ALL_AUTHORITIES:
        raise TierConflictStoreError(f"malformed authority in conflict entry {note_id!r}: {path}")
    eff = entry.get("effective_tier")
    if not isinstance(eff, str) or eff not in cls.TIERS:
        raise TierConflictStoreError(f"malformed effective_tier in conflict entry {note_id!r}: {path}")
    if "trusted_tier" not in entry or "untrusted_tier" not in entry:
        raise TierConflictStoreError(
            f"missing explicit authority tier fields in conflict entry {note_id!r}: {path}"
        )
    tt, ta = _validate_optional_authority(entry, "trusted_tier", "trusted_authority", TRUSTED_AUTHORITIES, path)
    ut, ua = _validate_optional_authority(entry, "untrusted_tier", "untrusted_authority", UNTRUSTED_AUTHORITIES, path)
    _validate_entry_metadata(note_id, entry, path)
    _validate_status_invariants(note_id, entry, tt, ta, ut, ua, path)
    return dict(entry)


def _validate_unresolved_container(cid: str, entry: Any, path: Path) -> dict[str, Any]:
    if not isinstance(cid, str) or not cid or not isinstance(entry, dict):
        raise TierConflictStoreError(f"malformed unresolved container {cid!r}: {path}")
    if entry.get("container_id") != cid:
        raise TierConflictStoreError(f"mismatched container_id in unresolved entry {cid!r}: {path}")
    status = entry.get("status")
    eff = entry.get("effective_tier")
    auth = entry.get("authority")
    reason = entry.get("reason")
    if (
        status not in UNRESOLVED_CONTAINER_STATUSES
        or auth not in ALL_AUTHORITIES
        or not isinstance(eff, str)
        or eff not in cls.TIERS
        or not isinstance(reason, str)
        or not reason.strip()
        or "trusted_tier" not in entry
        or "untrusted_tier" not in entry
    ):
        raise TierConflictStoreError(f"malformed unresolved container fields for {cid!r}: {path}")
    for key in ("rel_path", "original_sha"):
        if key in entry and not isinstance(entry[key], str):
            raise TierConflictStoreError(f"malformed {key} in unresolved container {cid!r}: {path}")
    tt, ta = _validate_optional_authority(
        entry, "trusted_tier", "trusted_authority", TRUSTED_AUTHORITIES, path,
    )
    ut, ua = _validate_optional_authority(
        entry, "untrusted_tier", "untrusted_authority", UNTRUSTED_AUTHORITIES, path,
    )
    if status == "pending_host_review":
        if ut is None or (tt is not None and cls.rank(ut) <= cls.rank(tt)) or eff != ut or auth != ua:
            raise TierConflictStoreError(f"inconsistent pending unresolved container {cid!r}: {path}")
    elif tt is None or (ut is not None and cls.rank(ut) > cls.rank(tt)) or eff != tt or auth != ta:
        raise TierConflictStoreError(f"inconsistent unresolved_propagation entry {cid!r}: {path}")
    return dict(entry)


def _validate_store(raw: dict[str, Any] | None, path: Path) -> dict[str, Any]:
    if raw is None:
        return _empty_store()
    version = raw.get("version", SCHEMA_VERSION)
    if isinstance(version, bool) or not isinstance(version, int) or version != SCHEMA_VERSION:
        raise TierConflictStoreError(f"unsupported conflict store version {version!r}: {path}")
    by_id_raw = raw.get("by_id")
    if not isinstance(by_id_raw, dict):
        raise TierConflictStoreError(f"malformed conflict store schema: {path}")
    by_id = {nid: _validate_entry(nid, entry, path) for nid, entry in by_id_raw.items()}
    by_path = _validate_str_map(raw.get("by_path"), "by_path", path)
    by_sha = _validate_str_map(raw.get("by_sha"), "by_sha", path)
    if any(nid not in by_id for nid in by_path.values()) or any(nid not in by_id for nid in by_sha.values()):
        raise TierConflictStoreError(f"dangling note_id reference in conflict store: {path}")
    unresolved_raw = raw.get("unresolved_containers")
    if unresolved_raw is None and "unresolved_containers" not in raw:
        unresolved: dict[str, dict[str, Any]] = {}
    elif not isinstance(unresolved_raw, dict):
        raise TierConflictStoreError(f"malformed unresolved_containers in conflict store: {path}")
    else:
        unresolved = {
            cid: _validate_unresolved_container(cid, uentry, path)
            for cid, uentry in unresolved_raw.items()
        }
    return {
        "version": version,
        "by_id": by_id,
        "by_path": by_path,
        "by_sha": by_sha,
        "unresolved_containers": unresolved,
    }


def _entry_tiers(
    entry: dict[str, Any],
) -> tuple[str | None, str | None, str | None, str | None]:
    """Return ``(trusted_tier, trusted_auth, untrusted_tier, untrusted_auth)``."""
    return (
        entry.get("trusted_tier"),
        entry.get("trusted_authority"),
        entry.get("untrusted_tier"),
        entry.get("untrusted_authority"),
    )


def _higher_tier_auth(
    t1: str | None, a1: str | None, t2: str | None, a2: str | None,
) -> tuple[str | None, str | None]:
    if t1 and t2:
        return (t2, a2) if cls.rank(t2) > cls.rank(t1) else (t1, a1)
    if t2:
        return t2, a2
    return t1, a1


def _merged_pre_untrusted_floor(
    prev: dict[str, Any] | None, entry: dict[str, Any], nt: str | None,
) -> str | None:
    has_untrusted = bool(entry.get("untrusted_tier") or (prev and prev.get("untrusted_tier")))
    base = prev.get("pre_untrusted_floor") if prev and prev.get("status") != "dismissed" else None
    if base is None:
        base = entry.get("pre_untrusted_floor")
    if not has_untrusted:
        return base
    if base is None and nt is None:
        return None
    return _strictest(base, nt) if (base or nt) else None


def _merge_entry(store: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    note_id = str(entry["note_id"])
    rel_path = str(entry.get("rel_path") or "")
    sha = str(entry.get("original_sha") or "")
    prev = store["by_id"].get(note_id)
    pt, pa, pu, pua = _entry_tiers(prev) if prev is not None else (None, None, None, None)
    if prev is not None and prev.get("status") == "dismissed":
        pu, pua = None, None
    merged = dict(prev) if prev is not None else dict(entry)
    et, ea, eu, eua = _entry_tiers(entry)
    nt, na = _higher_tier_auth(pt, pa, et, ea)
    nu, nua = _higher_tier_auth(pu, pua, eu, eua)
    untrusted_exceeds = bool(nu and (not nt or cls.rank(nu) > cls.rank(nt)))

    merged["trusted_tier"] = nt
    merged["trusted_authority"] = na
    merged["untrusted_tier"] = nu
    merged["untrusted_authority"] = nua
    merged["pre_untrusted_floor"] = _merged_pre_untrusted_floor(prev, entry, nt)
    if untrusted_exceeds:
        merged["effective_tier"] = nu
        merged["authority"] = nua
        merged["status"] = "pending_host_review"
        merged["review_required"] = True
    else:
        confirmed = bool(prev and prev.get("status") == "confirmed_host_review" and pt == nt)
        if confirmed:
            merged["untrusted_tier"] = None
            merged["untrusted_authority"] = None
        merged["effective_tier"] = nt
        merged["authority"] = na
        merged["status"] = "confirmed_host_review" if confirmed else "active_conflict"
        merged["review_required"] = False if confirmed else bool(
            (prev and prev.get("review_required")) or entry.get("review_required")
        )

    if prev is not None:
        merged["parents"] = sorted({*(prev.get("parents") or ()), *(entry.get("parents") or ())})
        sources = list(prev.get("sources") or ())
        for src in entry.get("sources") or ():
            if src not in sources:
                sources.append(src)
        merged["sources"] = sources
        merged["updated_at"] = entry.get("updated_at") or _now_iso()
        merged["prior_exports_require_refresh"] = True
    store["by_id"][note_id] = merged
    if rel_path:
        store["by_path"][rel_path] = note_id
    if sha:
        store["by_sha"][sha] = note_id
    return merged


def _merge_unresolved_container(store: dict[str, Any], uc_entry: dict[str, Any]) -> dict[str, Any]:
    cid = str(uc_entry["container_id"])
    prev = store["unresolved_containers"].get(cid)
    pt, pa, pu, pua = _entry_tiers(prev) if prev is not None else (None, None, None, None)
    et, ea, eu, eua = _entry_tiers(uc_entry)
    nt, na = _higher_tier_auth(pt, pa, et, ea)
    nu, nua = _higher_tier_auth(pu, pua, eu, eua)
    untrusted_exceeds = bool(nu and (not nt or cls.rank(nu) > cls.rank(nt)))
    merged = dict(prev) if prev is not None else dict(uc_entry)
    merged["trusted_tier"] = nt
    merged["trusted_authority"] = na
    merged["untrusted_tier"] = nu
    merged["untrusted_authority"] = nua
    merged["effective_tier"] = nu if untrusted_exceeds else nt
    merged["authority"] = nua if untrusted_exceeds else na
    merged["status"] = "pending_host_review" if untrusted_exceeds else "unresolved_propagation"
    merged["review_required"] = True
    merged["reason"] = str(uc_entry.get("reason") or (prev.get("reason") if prev else "extraction_failed"))
    merged["prior_exports_require_refresh"] = True
    merged["updated_at"] = uc_entry.get("updated_at") or _now_iso()
    store["unresolved_containers"][cid] = merged
    return merged


def _apply_replace_journal(store: dict[str, Any], journal: dict[str, Any], path: Path) -> None:
    record = journal.get("record")
    if not isinstance(record, dict) or not isinstance(record.get("note_id"), str):
        raise TierConflictStoreError(f"malformed replace conflict journal: {path}")
    valid = _validate_entry(record["note_id"], record, path)
    note_id = valid["note_id"]
    prev = store["by_id"].get(note_id)
    prev_tt = prev.get("trusted_tier") if prev else None
    new_tt = valid.get("trusted_tier")
    if prev_tt and (new_tt is None or cls.rank(new_tt) < cls.rank(prev_tt)):
        raise TierConflictStoreError(f"journal replace cannot lower trusted_tier for {note_id!r}: {path}")
    store["by_id"][note_id] = valid
    if valid.get("rel_path"):
        store["by_path"][str(valid["rel_path"])] = note_id
    if valid.get("original_sha"):
        store["by_sha"][str(valid["original_sha"])] = note_id
    u_action = journal.get("unresolved_action")
    if u_action == "clear":
        prev_uc = store["unresolved_containers"].get(note_id)
        if prev_uc and prev_uc.get("trusted_tier"):
            raise TierConflictStoreError(
                f"replace journal cannot clear trusted unresolved container {note_id!r}: {path}"
            )
        store["unresolved_containers"].pop(note_id, None)
    elif u_action == "replace":
        urec = journal.get("unresolved_record")
        valid_uc = _validate_unresolved_container(note_id, urec, path)
        prev_uc = store["unresolved_containers"].get(note_id)
        prev_utt = prev_uc.get("trusted_tier") if prev_uc else None
        new_utt = valid_uc.get("trusted_tier")
        if prev_utt and (new_utt is None or cls.rank(new_utt) < cls.rank(prev_utt)):
            raise TierConflictStoreError(
                f"replace journal cannot lower unresolved trusted_tier for {note_id!r}: {path}"
            )
        store["unresolved_containers"][note_id] = valid_uc


def _apply_batch_journal(store: dict[str, Any], journal: dict[str, Any], path: Path) -> None:
    records = journal.get("records")
    unresolved = journal.get("unresolved_containers") or []
    if not isinstance(records, list) or not isinstance(unresolved, list) or (not records and not unresolved):
        raise TierConflictStoreError(f"malformed batch_upsert conflict journal: {path}")
    for rec in records:
        if not isinstance(rec, dict) or not isinstance(rec.get("note_id"), str):
            raise TierConflictStoreError(f"malformed batch record in conflict journal: {path}")
        _merge_entry(store, _validate_entry(rec["note_id"], rec, path))
    for urec in unresolved:
        if not isinstance(urec, dict) or not isinstance(urec.get("container_id"), str):
            raise TierConflictStoreError(f"malformed unresolved batch record in conflict journal: {path}")
        _merge_unresolved_container(store, _validate_unresolved_container(urec["container_id"], urec, path))


def _apply_resolve_unresolved_journal(store: dict[str, Any], journal: dict[str, Any], path: Path) -> None:
    cid = journal.get("container_id")
    records = journal.get("records")
    clear_flag = journal.get("clear_unresolved")
    if not isinstance(cid, str) or not cid or not isinstance(records, list) or not isinstance(clear_flag, bool):
        raise TierConflictStoreError(f"malformed resolve_unresolved conflict journal: {path}")
    for rec in records:
        if not isinstance(rec, dict) or not isinstance(rec.get("note_id"), str):
            raise TierConflictStoreError(f"malformed resolve_unresolved record: {path}")
        _merge_entry(store, _validate_entry(rec["note_id"], rec, path))
    if clear_flag:
        prev_uc = store["unresolved_containers"].get(cid)
        if not records and prev_uc and prev_uc.get("trusted_tier"):
            raise TierConflictStoreError(
                f"resolve_unresolved journal cannot clear trusted unresolved container {cid!r} without descendant records: {path}"
            )
        store["unresolved_containers"].pop(cid, None)
    else:
        urec = journal.get("updated_unresolved")
        valid_uc = _validate_unresolved_container(cid, urec, path)
        prev_uc = store["unresolved_containers"].get(cid)
        prev_utt = prev_uc.get("trusted_tier") if prev_uc else None
        new_utt = valid_uc.get("trusted_tier")
        if prev_utt and (new_utt is None or cls.rank(new_utt) < cls.rank(prev_utt)):
            raise TierConflictStoreError(
                f"resolve_unresolved journal cannot lower trusted_tier for {cid!r}: {path}"
            )
        store["unresolved_containers"][cid] = valid_uc


def _apply_journal_op(store: dict[str, Any], journal: dict[str, Any], path: Path) -> None:
    op = journal.get("op")
    if op == "upsert":
        record = journal.get("record")
        if not isinstance(record, dict) or not isinstance(record.get("note_id"), str):
            raise TierConflictStoreError(f"malformed upsert conflict journal: {path}")
        _merge_entry(store, _validate_entry(record["note_id"], record, path))
        return
    if op == "batch_upsert":
        _apply_batch_journal(store, journal, path)
        return
    if op == "replace":
        _apply_replace_journal(store, journal, path)
        return
    if op == "resolve_unresolved":
        _apply_resolve_unresolved_journal(store, journal, path)
        return
    raise TierConflictStoreError(f"malformed conflict journal op: {op!r}")
