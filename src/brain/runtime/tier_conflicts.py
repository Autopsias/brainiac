"""Host-controlled durable classification conflict store (TRUST-01).

Enforces intake-order-independent access limits without rewriting immutable
historical originals or mutating the signed audit chain.

State lives strictly in host-private storage (``config.index_dir(vault)``),
never inside ``vault/``. Updates use a write-ahead journal so an interrupted
write still fails closed on read and replays cleanly on recovery.

Leaf module: depends only on stdlib, ``brain.classification``, ``brain.config``,
and ``brain.atomic_temp`` so every layer (ingest, sync, rebuild, egress,
snapshot, projection, maintenance) can import it without package cycles.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from .. import classification as cls
from .. import config
from ._tier_conflict_reconcile import (  # noqa: F401
    CONFLICT_JOURNAL_NAME,
    CONFLICT_LEDGER_NAME,
    CONTAINER_SUFFIXES,
    LINEAGE_LEDGER_NAME,
    SCHEMA_VERSION,
    TierConflictStoreError,
    _invalidate_stale_local_snapshot,
    _invalidate_stale_local_snapshot_raw_zone,
    _is_raw_note_row,
    _read_json_safe,
    _read_stored_index_floor,
    _reconcile_live_index,
    _snapshot_exposes_below_floor,
    _snapshot_exposes_raw_zone_below_floor,
    _strictest,
    _validate_lineage_store,
    _write_json_atomic,
    conflict_journal_path,
    conflict_ledger_path,
    is_container_lineage_complete,
    lineage_ledger_path,
    pre_lineage_nested_descendants,
    read_raw_note_origin_suffix,
    record_container_lineage,
    record_parent_child_link,
)
from ._tier_conflict_schema import (  # noqa: F401
    ALL_AUTHORITIES,
    OFFLINE_BOUNDARY_NOTE,
    TRUSTED_AUTHORITIES,
    UNRESOLVED_CONTAINER_STATUSES,
    UNTRUSTED_AUTHORITIES,
    VALID_STATUSES,
    _apply_journal_op,
    _empty_store,
    _entry_tiers,
    _merge_entry,
    _merge_unresolved_container,
    _now_iso,
    _validate_entry,
    _validate_store,
    _validate_unresolved_container,
)


def descendant_ids_for(vault: Path, parent_id: str) -> list[str]:
    """Return all transitive child note IDs via host lineage, conflict parents, and pre-lineage raw notes."""
    if not parent_id:
        return []
    lineage_path = lineage_ledger_path(vault)
    lineage = _validate_lineage_store(_read_json_safe(lineage_path), lineage_path)
    adj: dict[str, set[str]] = {
        pid: set(kids) for pid, kids in lineage["children_by_parent"].items()
    }
    conflict_store = load_conflict_store(vault)
    for nid, entry in conflict_store["by_id"].items():
        for pid in entry.get("parents") or ():
            if pid and pid != nid:
                adj.setdefault(pid, set()).add(nid)
    ordered: list[str] = []
    seen = {parent_id}
    queue = [parent_id]
    while queue:
        cur = queue.pop(0)
        for child in sorted(adj.get(cur, ())):
            if child in seen:
                continue
            seen.add(child)
            ordered.append(child)
            queue.append(child)
    pre_edges = pre_lineage_nested_descendants(vault, [parent_id, *ordered])
    for pid, kids in pre_edges.items():
        adj.setdefault(pid, set()).update(kids)
    extra_queue = [parent_id, *ordered]
    while extra_queue:
        cur = extra_queue.pop(0)
        for child in sorted(adj.get(cur, ())):
            if child in seen:
                continue
            seen.add(child)
            ordered.append(child)
            extra_queue.append(child)
    return ordered


def _load_store_from_paths(ledger: Path, jpath: Path) -> dict[str, Any]:
    store = _validate_store(_read_json_safe(ledger), ledger)
    journal = _read_json_safe(jpath)
    if journal is not None:
        _apply_journal_op(store, journal, jpath)
    return store


def load_conflict_store(vault: Path) -> dict[str, Any]:
    """Read the durable conflict store, folding any pending journal in memory."""
    return _load_store_from_paths(conflict_ledger_path(vault), conflict_journal_path(vault))


def _raw_zone_floor_from_store(store: dict[str, Any]) -> str | None:
    tiers = [str(e["effective_tier"]) for e in store.get("unresolved_containers", {}).values()]
    return max(tiers, key=cls.rank) if tiers else None


def _floors_from_store(store: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
    by_id: dict[str, str] = {}
    by_path: dict[str, str] = {}
    for note_id, entry in store["by_id"].items():
        if entry["status"] == "dismissed":
            continue
        tier = str(entry["effective_tier"])
        by_id[str(note_id)] = tier
        rel = str(entry.get("rel_path") or "")
        if rel:
            by_path[rel] = _strictest(by_path.get(rel), tier)
    return by_id, by_path


def effective_conflict_policy_from_dir(
    store_dir: Path,
) -> tuple[dict[str, str], dict[str, str], str | None]:
    """Return ``(by_id, by_path, raw_zone_floor)`` from an explicit host-private directory."""
    store = _load_store_from_paths(
        Path(store_dir) / CONFLICT_LEDGER_NAME,
        Path(store_dir) / CONFLICT_JOURNAL_NAME,
    )
    by_id, by_path = _floors_from_store(store)
    return by_id, by_path, _raw_zone_floor_from_store(store)


def effective_conflict_floors_from_dir(store_dir: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Return ``(floor_by_id, floor_by_path)`` from an explicit host-private directory."""
    by_id, by_path, _raw_floor = effective_conflict_policy_from_dir(store_dir)
    return by_id, by_path


def effective_conflict_policy(vault: Path) -> tuple[dict[str, str], dict[str, str], str | None]:
    """Return ``(floor_by_id, floor_by_path, raw_zone_floor)`` for all active conflicts."""
    store = load_conflict_store(vault)
    by_id, by_path = _floors_from_store(store)
    return by_id, by_path, _raw_zone_floor_from_store(store)


def effective_conflict_floors(vault: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Return ``(floor_by_id, floor_by_path)`` for all active tier conflicts."""
    by_id, by_path, _raw_floor = effective_conflict_policy(vault)
    return by_id, by_path


def raw_zone_conflict_floor(vault: Path) -> str | None:
    """Return the fail-closed raw-zone floor while any pre-lineage container is unresolved."""
    return _raw_zone_floor_from_store(load_conflict_store(vault))


def floor_for_note(
    note_id: str,
    rel_path: str,
    zone: str,
    by_id: dict[str, str],
    by_path: dict[str, str],
    raw_zone_floor: str | None = None,
) -> str | None:
    """Return the strictest active conflict floor for a single note, or ``None``."""
    candidates: list[str] = []
    if note_id and note_id in by_id:
        candidates.append(by_id[note_id])
    norm_rel = rel_path.replace("\\", "/").lstrip("/") if rel_path else ""
    if norm_rel and norm_rel in by_path:
        candidates.append(by_path[norm_rel])
    if raw_zone_floor and _is_raw_note_row(norm_rel, zone):
        candidates.append(raw_zone_floor)
    return max(candidates, key=cls.rank) if candidates else None


def recover_conflict_journal(vault: Path, *, index: Any | None = None) -> int:
    """Replay any interrupted conflict journal and reconcile local derivatives."""
    vault = Path(vault)
    jpath = conflict_journal_path(vault)
    journal = _read_json_safe(jpath)
    if journal is None:
        return 0
    ledger = conflict_ledger_path(vault)
    store = _validate_store(_read_json_safe(ledger), ledger)
    _apply_journal_op(store, journal, jpath)
    _write_json_atomic(ledger, store)
    target_id = str((journal.get("record") or {}).get("note_id") or "")
    target_lower = journal.get("op") == "replace" and bool(journal.get("allow_lower"))
    for note_id, entry in store["by_id"].items():
        allow_lower = target_lower and str(note_id) == target_id
        if entry["status"] == "dismissed" and not allow_lower:
            continue
        if entry["status"] != "dismissed":
            rel = str(entry.get("rel_path") or "")
            _invalidate_stale_local_snapshot(vault, str(note_id), rel, str(entry["effective_tier"]))
        _reconcile_live_index(index, vault, entry, allow_lower=allow_lower)
    raw_floor = _raw_zone_floor_from_store(store)
    if raw_floor:
        _invalidate_stale_local_snapshot_raw_zone(vault, raw_floor)
    jpath.unlink(missing_ok=True)
    return 1


def effective_tier_for(
    vault: Path,
    *,
    note_id: str | None = None,
    rel_path: str | None = None,
    zone: str = "",
    base_tier: str | None = None,
) -> str:
    """Compute the strictest tier across ``base_tier`` and active conflict floors."""
    by_id, by_path, raw_floor = effective_conflict_policy(vault)
    conflict_floor = floor_for_note(
        str(note_id or ""), str(rel_path or ""), zone, by_id, by_path, raw_floor,
    )
    candidates: list[str | None] = [base_tier, conflict_floor]
    best: str | None = None
    best_rank = -1
    for c in candidates:
        if c is None:
            continue
        norm = cls.normalize(c)
        r = cls.rank(norm)
        if r > best_rank:
            best = norm
            best_rank = r
    return best if best is not None else cls.DEFAULT_DENY_TIER


def _build_conflict_entry(
    vault: Path,
    store: dict[str, Any],
    *,
    existing_id: str,
    existing_tier: str,
    required_tier: str,
    original_sha: str,
    incoming_file: str,
    authority: str,
    parent: str | None,
    index: Any | None,
    now: str,
) -> dict[str, Any] | None:
    if authority not in ALL_AUTHORITIES:
        raise ValueError(f"unknown conflict authority: {authority!r}")
    req_norm = cls.normalize(required_tier)
    existing_valid = existing_tier in cls.TIERS
    if existing_valid and cls.rank(req_norm) <= cls.rank(existing_tier):
        return None
    rel_path = f"raw/{existing_id}.md"
    is_trusted = authority in TRUSTED_AUTHORITIES
    prev = store["by_id"].get(existing_id)
    pre_untrusted = None
    if not is_trusted and (prev is None or prev.get("untrusted_tier") is None):
        stored_floor = _read_stored_index_floor(index, vault, existing_id, rel_path)
        prev_trusted = prev.get("trusted_tier") if prev else None
        if existing_valid or stored_floor or prev_trusted:
            pre_untrusted = _strictest(
                _strictest(existing_tier if existing_valid else None, stored_floor),
                prev_trusted,
            )
    return {
        "note_id": existing_id,
        "rel_path": rel_path,
        "original_sha": original_sha,
        "existing_tier": existing_tier if existing_valid else "",
        "effective_tier": req_norm,
        "authority": authority,
        "trusted_tier": req_norm if is_trusted else None,
        "trusted_authority": authority if is_trusted else None,
        "untrusted_tier": None if is_trusted else req_norm,
        "untrusted_authority": None if is_trusted else authority,
        "pre_untrusted_floor": pre_untrusted,
        "status": "active_conflict" if is_trusted else "pending_host_review",
        "review_required": True,
        "permanent": False,
        "parents": [parent] if parent else [],
        "sources": [{
            "file": incoming_file,
            "claimed_tier": req_norm,
            "authority": authority,
            "parent": parent,
            "recorded_at": now,
        }],
        "prior_exports_require_refresh": True,
        "offline_boundary_note": OFFLINE_BOUNDARY_NOTE,
        "updated_at": now,
    }


def _build_unresolved_entry(spec: dict[str, Any], now: str) -> dict[str, Any]:
    authority = str(spec["authority"])
    if authority not in ALL_AUTHORITIES:
        raise ValueError(f"unknown conflict authority: {authority!r}")
    cid = str(spec["container_id"])
    req_norm = cls.normalize(str(spec["required_tier"]))
    is_trusted = authority in TRUSTED_AUTHORITIES
    return {
        "container_id": cid,
        "rel_path": str(spec.get("rel_path") or f"raw/{cid}.md"),
        "original_sha": str(spec.get("original_sha") or ""),
        "effective_tier": req_norm,
        "authority": authority,
        "trusted_tier": req_norm if is_trusted else None,
        "trusted_authority": authority if is_trusted else None,
        "untrusted_tier": None if is_trusted else req_norm,
        "untrusted_authority": None if is_trusted else authority,
        "status": "unresolved_propagation" if is_trusted else "pending_host_review",
        "reason": str(spec.get("reason") or "extraction_failed"),
        "review_required": True,
        "prior_exports_require_refresh": True,
        "offline_boundary_note": OFFLINE_BOUNDARY_NOTE,
        "updated_at": now,
    }


def _reconcile_batch_outputs(
    vault: Path,
    store: dict[str, Any],
    merged_by_id: dict[str, dict[str, Any]],
    ordered_ids: list[str],
    index: Any | None,
) -> tuple[bool, bool]:
    any_index = False
    any_snap = False
    raw_floor = _raw_zone_floor_from_store(store)
    if raw_floor and _invalidate_stale_local_snapshot_raw_zone(vault, raw_floor):
        any_snap = True
    for nid in ordered_ids:
        entry = merged_by_id[nid]
        rel = str(entry.get("rel_path") or f"raw/{nid}.md")
        if _invalidate_stale_local_snapshot(vault, nid, rel, str(entry["effective_tier"])):
            any_snap = True
        if _reconcile_live_index(index, vault, entry, allow_lower=False):
            any_index = True
    return any_index, any_snap


def _build_validated_batch(
    vault: Path,
    store: dict[str, Any],
    specs: list[dict[str, Any]],
    unresolved_containers: list[dict[str, Any]] | None,
    *,
    index: Any | None,
    now: str,
    jpath: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    entries: list[dict[str, Any]] = []
    for spec in specs:
        built = _build_conflict_entry(
            vault,
            store,
            existing_id=str(spec["existing_id"]),
            existing_tier=str(spec.get("existing_tier") or ""),
            required_tier=str(spec["required_tier"]),
            original_sha=str(spec.get("original_sha") or ""),
            incoming_file=str(spec.get("incoming_file") or ""),
            authority=str(spec["authority"]),
            parent=spec.get("parent"),
            index=index,
            now=now,
        )
        if built is not None:
            _validate_entry(built["note_id"], built, jpath)
            entries.append(built)
    uc_entries: list[dict[str, Any]] = []
    for uspec in unresolved_containers or ():
        built_uc = _build_unresolved_entry(uspec, now)
        _validate_unresolved_container(built_uc["container_id"], built_uc, jpath)
        uc_entries.append(built_uc)
    return entries, uc_entries


def record_tier_conflict_batch(
    vault: Path,
    *,
    specs: list[dict[str, Any]],
    unresolved_containers: list[dict[str, Any]] | None = None,
    index: Any | None = None,
    fail_after_journal: bool = False,
) -> dict[str, Any]:
    """Atomically journal, commit, and reconcile a container-scope batch of conflicts."""
    vault = Path(vault)
    recover_conflict_journal(vault, index=index)
    ledger = conflict_ledger_path(vault)
    store = _validate_store(_read_json_safe(ledger), ledger)
    jpath = conflict_journal_path(vault)
    entries, uc_entries = _build_validated_batch(
        vault, store, specs, unresolved_containers, index=index, now=_now_iso(), jpath=jpath,
    )
    if not entries and not uc_entries:
        return {
            "conflicts": [],
            "unresolved_containers": [],
            "index_updated": False,
            "stale_snapshot_invalidated": False,
        }

    _write_json_atomic(
        jpath,
        {"op": "batch_upsert", "records": entries, "unresolved_containers": uc_entries},
    )
    if fail_after_journal:
        raise RuntimeError("simulated interruption after conflict journal write")

    merged_by_id: dict[str, dict[str, Any]] = {}
    ordered_ids: list[str] = []
    for entry in entries:
        merged = _merge_entry(store, entry)
        _validate_entry(merged["note_id"], merged, ledger)
        nid = str(merged["note_id"])
        if nid not in merged_by_id:
            ordered_ids.append(nid)
        merged_by_id[nid] = merged

    merged_ucs = []
    for uc in uc_entries:
        muc = _merge_unresolved_container(store, uc)
        _validate_unresolved_container(muc["container_id"], muc, ledger)
        merged_ucs.append(muc)

    _write_json_atomic(ledger, store)
    any_index, any_snap = _reconcile_batch_outputs(vault, store, merged_by_id, ordered_ids, index)
    jpath.unlink(missing_ok=True)
    return {
        "conflicts": [
            {
                **merged_by_id[nid],
                "index_updated": any_index,
                "stale_snapshot_invalidated": any_snap,
            }
            for nid in ordered_ids
        ],
        "unresolved_containers": merged_ucs,
        "index_updated": any_index,
        "stale_snapshot_invalidated": any_snap,
    }


def record_tier_conflict(
    vault: Path,
    *,
    existing_id: str,
    existing_tier: str,
    required_tier: str,
    original_sha: str,
    incoming_file: str,
    authority: str,
    parent: str | None = None,
    index: Any | None = None,
    fail_after_journal: bool = False,
) -> dict[str, Any] | None:
    """Persist a durable conflict floor and invalidate stale local derivatives."""
    if authority not in ALL_AUTHORITIES:
        raise ValueError(f"unknown conflict authority: {authority!r}")
    req_norm = cls.normalize(required_tier)
    if existing_tier in cls.TIERS and cls.rank(req_norm) <= cls.rank(existing_tier):
        return None
    vault = Path(vault)
    recover_conflict_journal(vault, index=index)
    ledger = conflict_ledger_path(vault)
    store = _validate_store(_read_json_safe(ledger), ledger)
    entry = _build_conflict_entry(
        vault,
        store,
        existing_id=existing_id,
        existing_tier=existing_tier,
        required_tier=required_tier,
        original_sha=original_sha,
        incoming_file=incoming_file,
        authority=authority,
        parent=parent,
        index=index,
        now=_now_iso(),
    )
    if entry is None:
        return None
    jpath = conflict_journal_path(vault)
    _validate_entry(existing_id, entry, jpath)
    _write_json_atomic(jpath, {"op": "upsert", "record": entry})
    if fail_after_journal:
        raise RuntimeError("simulated interruption after conflict journal write")
    merged = _merge_entry(store, entry)
    _validate_entry(existing_id, merged, ledger)
    _write_json_atomic(ledger, store)

    eff = str(merged["effective_tier"])
    snapshot_invalidated = _invalidate_stale_local_snapshot(
        vault, existing_id, str(merged["rel_path"]), eff,
    )
    index_updated = _reconcile_live_index(index, vault, merged, allow_lower=False)
    jpath.unlink(missing_ok=True)
    return {
        **merged,
        "index_updated": index_updated,
        "stale_snapshot_invalidated": snapshot_invalidated,
    }


def resolve_unresolved_container(
    vault: Path,
    container_id: str,
    *,
    descendant_specs: list[dict[str, Any]],
    index: Any | None = None,
    fail_after_journal: bool = False,
) -> dict[str, Any]:
    """Atomically commit recovered descendant floors and clear the unresolved container barrier."""
    vault = Path(vault)
    recover_conflict_journal(vault, index=index)
    ledger = conflict_ledger_path(vault)
    store = _validate_store(_read_json_safe(ledger), ledger)
    if container_id not in store["unresolved_containers"]:
        raise KeyError(f"no unresolved container recorded for {container_id!r}")
    now = _now_iso()
    jpath = conflict_journal_path(vault)
    entries: list[dict[str, Any]] = []
    for spec in descendant_specs:
        built = _build_conflict_entry(
            vault,
            store,
            existing_id=str(spec["existing_id"]),
            existing_tier=str(spec.get("existing_tier") or ""),
            required_tier=str(spec["required_tier"]),
            original_sha=str(spec.get("original_sha") or ""),
            incoming_file=str(spec.get("incoming_file") or ""),
            authority=str(spec["authority"]),
            parent=spec.get("parent"),
            index=index,
            now=now,
        )
        if built is not None:
            _validate_entry(built["note_id"], built, jpath)
            entries.append(built)

    _write_json_atomic(
        jpath,
        {
            "op": "resolve_unresolved",
            "container_id": container_id,
            "records": entries,
            "clear_unresolved": True,
        },
    )
    if fail_after_journal:
        raise RuntimeError("simulated interruption after resolve_unresolved journal write")
    touched_ids: list[str] = []
    for entry in entries:
        merged = _merge_entry(store, entry)
        _validate_entry(merged["note_id"], merged, ledger)
        nid = str(merged["note_id"])
        if nid not in touched_ids:
            touched_ids.append(nid)
    store["unresolved_containers"].pop(container_id, None)
    _write_json_atomic(ledger, store)

    raw_floor = _raw_zone_floor_from_store(store)
    if raw_floor:
        _invalidate_stale_local_snapshot_raw_zone(vault, raw_floor)
    for nid in touched_ids:
        entry = store["by_id"][nid]
        _invalidate_stale_local_snapshot(
            vault, nid, str(entry.get("rel_path") or f"raw/{nid}.md"), str(entry["effective_tier"]),
        )
        _reconcile_live_index(index, vault, entry, allow_lower=False)
    jpath.unlink(missing_ok=True)
    return {"container_id": container_id, "descendants_protected": touched_ids}


def _sanitize_reviewer(reviewer: str) -> str:
    if not isinstance(reviewer, str):
        raise ValueError("reviewer must be a non-empty string")
    cleaned = reviewer.strip()
    if not cleaned or any(ord(ch) < 32 for ch in cleaned):
        raise ValueError("reviewer must be a non-empty printable string")
    return cleaned


def _apply_resolution_decision(
    entry: dict[str, Any], note_id: str, decision: str,
) -> dict[str, Any]:
    tt, ta, ut, ua = _entry_tiers(entry)
    untrusted_exceeds = bool(ut and (not tt or cls.rank(ut) > cls.rank(tt)))
    updated = dict(entry)
    if decision == "dismiss":
        if not untrusted_exceeds and tt:
            raise ValueError(
                f"cannot dismiss trusted conflict for {note_id!r}; raise the note "
                "via audited host write instead"
            )
        updated["untrusted_tier"] = None
        updated["untrusted_authority"] = None
        if tt:
            updated["trusted_tier"] = tt
            updated["trusted_authority"] = ta
            updated["effective_tier"] = tt
            updated["authority"] = ta
            updated["status"] = "confirmed_host_review" if ta == "host_review" else "active_conflict"
        else:
            existing = entry.get("existing_tier")
            updated["effective_tier"] = existing if existing in cls.TIERS else entry["effective_tier"]
            updated["authority"] = ua if ua in UNTRUSTED_AUTHORITIES else entry["authority"]
            updated["status"] = "dismissed"
    else:
        confirmed_tier = _strictest(tt, entry["effective_tier"])
        updated["trusted_tier"] = confirmed_tier
        updated["trusted_authority"] = "host_review"
        updated["untrusted_tier"] = None
        updated["untrusted_authority"] = None
        updated["effective_tier"] = confirmed_tier
        updated["authority"] = "host_review"
        updated["status"] = "confirmed_host_review"
    updated["review_required"] = False
    return updated


def _unresolved_resolution_update(
    uc: dict[str, Any] | None, note_id: str, decision: str, now: str,
) -> tuple[str | None, dict[str, Any] | None]:
    if uc is None:
        return None, None
    tt, ta, ut, _ua = _entry_tiers(uc)
    if decision == "dismiss":
        if tt is None:
            return "clear", None
        if not (ut and cls.rank(ut) > cls.rank(tt)):
            raise ValueError(f"cannot dismiss trusted unresolved container {note_id!r}")
        next_uc = dict(uc)
        next_uc["untrusted_tier"] = None
        next_uc["untrusted_authority"] = None
        next_uc["effective_tier"] = tt
        next_uc["authority"] = ta
        next_uc["status"] = "unresolved_propagation"
        next_uc["updated_at"] = now
        return "replace", next_uc
    confirmed_tier = _strictest(tt, uc["effective_tier"])
    next_uc = dict(uc)
    next_uc["trusted_tier"] = confirmed_tier
    next_uc["trusted_authority"] = "host_review"
    next_uc["untrusted_tier"] = None
    next_uc["untrusted_authority"] = None
    next_uc["effective_tier"] = confirmed_tier
    next_uc["authority"] = "host_review"
    next_uc["status"] = "unresolved_propagation"
    next_uc["updated_at"] = now
    return "replace", next_uc


def _resolve_unresolved_only(
    vault: Path,
    store: dict[str, Any],
    ledger: Path,
    uc: dict[str, Any],
    note_id: str,
    *,
    decision: str,
    clean_reviewer: str,
    audit_chain: Any | None,
) -> dict[str, Any]:
    now = _now_iso()
    u_action, u_record = _unresolved_resolution_update(uc, note_id, decision, now)
    from ..auditing.chain import AuditChain

    chain = audit_chain if audit_chain is not None else AuditChain(
        config.default_audit_log(vault), vault=vault,
    )
    rel_path = str(uc.get("rel_path") or f"raw/{note_id}.md")
    new_status = "dismissed" if u_action == "clear" else str(u_record["status"])
    new_tier = str(uc["effective_tier"]) if u_action == "clear" else str(u_record["effective_tier"])
    audit_rec = chain.append(
        verb="tier_conflict_resolve",
        path=rel_path,
        reason=(
            f"decision={decision} note_id={note_id} reviewer={clean_reviewer} "
            f"prev_status={uc['status']} new_status={new_status} "
            f"prev_tier={uc['effective_tier']} new_tier={new_tier}"
        ),
    )
    jpath = conflict_journal_path(vault)
    j_payload: dict[str, Any] = {
        "op": "resolve_unresolved",
        "container_id": note_id,
        "records": [],
        "clear_unresolved": u_action == "clear",
    }
    if u_record is not None:
        u_record["resolved_by"] = clean_reviewer
        u_record["resolved_at"] = now
        u_record["audit_ts"] = audit_rec["ts"]
        u_record["audit_source"] = audit_rec["source"]
        _validate_unresolved_container(note_id, u_record, jpath)
        j_payload["updated_unresolved"] = u_record
    _write_json_atomic(jpath, j_payload)
    if u_action == "clear":
        store["unresolved_containers"].pop(note_id, None)
    elif u_record is not None:
        store["unresolved_containers"][note_id] = u_record
    _write_json_atomic(ledger, store)
    raw_floor = _raw_zone_floor_from_store(store)
    if raw_floor:
        _invalidate_stale_local_snapshot_raw_zone(vault, raw_floor)
    jpath.unlink(missing_ok=True)
    if u_record is not None:
        return u_record
    return {
        "container_id": note_id,
        "status": "dismissed",
        "resolved_by": clean_reviewer,
        "resolved_at": now,
        "audit_ts": audit_rec["ts"],
        "audit_source": audit_rec["source"],
    }


def resolve_tier_conflict(
    vault: Path,
    note_id: str,
    *,
    decision: str,
    reviewer: str = "host",
    audit_chain: Any | None = None,
    index: Any | None = None,
) -> dict[str, Any]:
    """Audited host review resolution for a pending conflict entry."""
    if decision not in ("confirm", "dismiss"):
        raise ValueError(f"decision must be 'confirm' or 'dismiss', got {decision!r}")
    clean_reviewer = _sanitize_reviewer(reviewer)
    vault = Path(vault)
    recover_conflict_journal(vault, index=index)
    ledger = conflict_ledger_path(vault)
    store = _validate_store(_read_json_safe(ledger), ledger)
    entry = store["by_id"].get(note_id)
    if entry is None:
        uc = store["unresolved_containers"].get(note_id)
        if uc is None:
            raise KeyError(f"no tier conflict recorded for {note_id!r}")
        return _resolve_unresolved_only(
            vault, store, ledger, uc, note_id,
            decision=decision, clean_reviewer=clean_reviewer, audit_chain=audit_chain,
        )

    now = _now_iso()
    updated = _apply_resolution_decision(entry, note_id, decision)
    u_action, u_record = _unresolved_resolution_update(
        store["unresolved_containers"].get(note_id), note_id, decision, now,
    )
    updated["resolved_by"] = clean_reviewer
    updated["resolved_at"] = now
    updated["updated_at"] = now

    from ..auditing.chain import AuditChain

    chain = audit_chain if audit_chain is not None else AuditChain(
        config.default_audit_log(vault), vault=vault,
    )
    rel_path = str(entry.get("rel_path") or f"raw/{note_id}.md")
    reason = (
        f"decision={decision} note_id={note_id} reviewer={clean_reviewer} "
        f"prev_status={entry['status']} new_status={updated['status']} "
        f"prev_tier={entry['effective_tier']} new_tier={updated['effective_tier']}"
    )
    audit_rec = chain.append(verb="tier_conflict_resolve", path=rel_path, reason=reason)
    updated["audit_ts"] = audit_rec["ts"]
    updated["audit_source"] = audit_rec["source"]

    jpath = conflict_journal_path(vault)
    allow_lower = decision == "dismiss"
    _validate_entry(note_id, updated, jpath)
    j_payload: dict[str, Any] = {"op": "replace", "record": updated, "allow_lower": allow_lower}
    if u_action == "clear":
        j_payload["unresolved_action"] = "clear"
    elif u_action == "replace" and u_record is not None:
        _validate_unresolved_container(note_id, u_record, jpath)
        j_payload["unresolved_action"] = "replace"
        j_payload["unresolved_record"] = u_record
    _write_json_atomic(jpath, j_payload)
    store["by_id"][note_id] = updated
    if u_action == "clear":
        store["unresolved_containers"].pop(note_id, None)
    elif u_action == "replace" and u_record is not None:
        store["unresolved_containers"][note_id] = u_record
    _write_json_atomic(ledger, store)
    _reconcile_live_index(index, vault, updated, allow_lower=allow_lower)
    if updated["status"] != "dismissed":
        _invalidate_stale_local_snapshot(vault, note_id, rel_path, str(updated["effective_tier"]))
    raw_floor = _raw_zone_floor_from_store(store)
    if raw_floor:
        _invalidate_stale_local_snapshot_raw_zone(vault, raw_floor)
    jpath.unlink(missing_ok=True)
    return updated


def _normalized_body_hash(body: str) -> str:
    norm = "\n".join(line.rstrip() for line in (body or "").strip().splitlines())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def scan_tier_conflicts(vault: Path, index: Any | None = None) -> dict[str, Any]:
    """Report-only scan of durable conflicts, stale derivatives, and cross-tier twins."""
    vault = Path(vault)
    jpath = conflict_journal_path(vault)
    journal_pending = jpath.exists() and not jpath.is_symlink()
    store = load_conflict_store(vault)
    active = [e for e in store["by_id"].values() if e["status"] != "dismissed"]
    unresolved = list(store["unresolved_containers"].values())
    raw_floor = _raw_zone_floor_from_store(store)
    pending_review = [e for e in active if e.get("review_required")]
    unapplied_in_index: list[dict[str, Any]] = []
    body_hash_mismatches: list[dict[str, Any]] = []
    conn = getattr(index, "conn", None)
    if conn is not None:
        by_id, _ = _floors_from_store(store)
        for nid, eff_tier in sorted(by_id.items()):
            row = conn.execute("SELECT classification FROM notes WHERE id = ?", (nid,)).fetchone()
            if row and cls.rank(row[0]) < cls.rank(eff_tier):
                unapplied_in_index.append({
                    "note_id": nid, "indexed_tier": row[0], "effective_tier": eff_tier,
                })
        by_hash: dict[str, list[tuple[str, str]]] = {}
        for nid, tier, body in conn.execute(
            "SELECT id, classification, body FROM notes WHERE body IS NOT NULL"
        ).fetchall():
            if body:
                by_hash.setdefault(_normalized_body_hash(body), []).append((str(nid), str(tier or "")))
        for digest, members in sorted(by_hash.items()):
            if len(members) >= 2 and len({t for _, t in members}) > 1:
                body_hash_mismatches.append({
                    "body_sha256": digest,
                    "notes": [{"id": nid, "classification": t} for nid, t in sorted(members)],
                })
    snap_db = config.snapshot_dir(vault) / config.SNAPSHOT_DB
    stale_snapshot = any(
        _snapshot_exposes_below_floor(
            snap_db, str(e["note_id"]), str(e.get("rel_path") or ""), str(e["effective_tier"]),
            vault=vault,
        )
        for e in active
    ) or bool(raw_floor and _snapshot_exposes_raw_zone_below_floor(snap_db, raw_floor))
    return {
        "active_conflicts": len(active),
        "pending_host_review": len(pending_review),
        "unresolved_containers": len(unresolved),
        "raw_zone_floor": raw_floor,
        "journal_pending": journal_pending,
        "unapplied_in_index": unapplied_in_index,
        "body_hash_tier_mismatches": body_hash_mismatches,
        "stale_snapshot": stale_snapshot,
        "conflicts": sorted(active, key=lambda e: str(e.get("note_id") or "")),
        "unresolved_container_entries": sorted(
            unresolved, key=lambda e: str(e.get("container_id") or "")
        ),
        "offline_boundary_note": OFFLINE_BOUNDARY_NOTE,
    }
