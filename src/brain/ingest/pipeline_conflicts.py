"""Atomic container-scope conflict planning and unresolved-container recovery (TRUST-01).

Keeps duplicate container conflict discovery, lineage backfill, single-journal
batch commit, and fail-closed unresolved-container recovery in one cohesive
module under ``brain.ingest``.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import deliverable_claims as claims
from . import handlers as H
from . import pipeline_common as common
from . import pipeline_files as files
from . import pipeline_nested
from . import tier_conflicts
from .pipeline_records import ClaimRecord

CONTAINER_HANDLERS = (H.ZipHandler, H.EmailHandler)
CONTAINER_SUFFIXES = frozenset(
    ext for handler in CONTAINER_HANDLERS for ext in handler.extensions
)


@dataclass
class _ContainerWalk:
    targets: dict[str, dict[str, str]] = field(default_factory=dict)
    edges: list[tuple[str, str]] = field(default_factory=list)
    completed_containers: list[tuple[str, str]] = field(default_factory=list)
    unseen_nested: list[tuple[str, dict[str, Any], int]] = field(default_factory=list)
    error: str | None = None


@dataclass
class ConflictApplyResult:
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    unresolved_containers: list[dict[str, Any]] = field(default_factory=list)
    primary_conflict: dict[str, Any] | None = None
    propagation_error: str | None = None


def applicable_incoming_floors(record: ClaimRecord) -> list[tuple[str, str]]:
    """Return typed ``(required_tier, authority)`` floors without collapsing authority."""
    from .. import classification as cls

    trusted: list[tuple[str, str]] = []
    untrusted: list[tuple[str, str]] = []
    tier_floor = getattr(record, "tier_floor", "") or ""
    if tier_floor in cls.TIERS:
        floor_auth = getattr(record, "tier_floor_authority", "trusted_parent") or "trusted_parent"
        if floor_auth in tier_conflicts.TRUSTED_AUTHORITIES:
            trusted.append((tier_floor, floor_auth))
        elif floor_auth in tier_conflicts.UNTRUSTED_AUTHORITIES:
            untrusted.append((tier_floor, floor_auth))
    claimed = getattr(record, "claimed", None)
    if getattr(record, "deliverable", False) and not (claimed and claims.is_retry(claimed)):
        req = getattr(record, "requested_classification", "") or ""
        if req in cls.TIERS:
            trusted.append((req, "deliverable_lane"))
    raw_bytes = getattr(record, "original_bytes", None)
    if isinstance(raw_bytes, (bytes, bytearray)):
        try:
            text = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = ""
        declared = common.declared_classification(text) if text else ""
        if declared in cls.TIERS:
            untrusted.append((declared, "untrusted_label"))

    out: list[tuple[str, str]] = []
    best_trusted = max(trusted, key=lambda item: cls.rank(item[0])) if trusted else None
    if best_trusted is not None:
        out.append(best_trusted)
    best_untrusted = max(untrusted, key=lambda item: cls.rank(item[0])) if untrusted else None
    if best_untrusted is not None and (
        best_trusted is None or cls.rank(best_untrusted[0]) > cls.rank(best_trusted[0])
    ):
        out.append(best_untrusted)
    return out


def _resolve_container_handler(
    suffix: str, origin_suffix: str | None,
) -> tuple[type[H.Handler] | None, str]:
    if suffix in CONTAINER_SUFFIXES:
        return H.handler_for(Path("x" + suffix)), suffix
    if origin_suffix in CONTAINER_SUFFIXES:
        return H.handler_for(Path("x" + origin_suffix)), origin_suffix
    if suffix:
        return H.handler_for(Path("x" + suffix)), suffix
    if origin_suffix:
        return H.handler_for(Path("x" + origin_suffix)), origin_suffix
    return None, ""


def _is_potential_container(
    suffix: str, origin_suffix: str | None, known_descendants: list[str],
) -> bool:
    if suffix in CONTAINER_SUFFIXES or origin_suffix in CONTAINER_SUFFIXES or known_descendants:
        return True
    if not suffix or H.handler_for(Path("x" + suffix)) is None:
        return True
    return origin_suffix is not None and (
        not origin_suffix or H.handler_for(Path("x" + origin_suffix)) is None
    )


def _raw_originals_sha_index(vault: Path) -> dict[str, str]:
    """Fallback sha256 -> raw note id map from immutable archived originals."""
    raw_dir = Path(vault) / "raw"
    originals_root = (raw_dir / "originals").resolve()
    if raw_dir.is_symlink() or not raw_dir.is_dir():
        return {}
    from .. import frontmatter as fm

    out: dict[str, str] = {}
    try:
        entries = list(os.scandir(raw_dir))
    except OSError:
        return out
    for entry in entries:
        if not entry.name.endswith(".md") or entry.is_symlink() or not entry.is_file(follow_symlinks=False):
            continue
        note_id = entry.name[:-3]
        try:
            fd = os.open(entry.path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
            with os.fdopen(fd, "r", encoding="utf-8") as fh:
                meta, _ = fm.parse_text(fh.read())
        except OSError:
            continue
        origin = str(meta.get("origin") or "").strip() if isinstance(meta, dict) else ""
        if not origin:
            continue
        orig_path = Path(vault) / origin
        try:
            if orig_path.is_symlink() or not orig_path.resolve().is_relative_to(originals_root):
                continue
            data = files.read_nofollow(orig_path, max_bytes=common.MAX_INGEST_BYTES)
        except (OSError, ValueError, files.ReadRefused):
            continue
        out.setdefault(files.sha256_bytes(data), note_id)
    return out


def _extract_single_container(
    vault: Path, cur_id: str, cur_bytes: bytes, cur_suffix: str,
) -> tuple[list[dict[str, Any]] | None, type[H.Handler] | None, str | None]:
    origin_suffix = tier_conflicts.read_raw_note_origin_suffix(vault, cur_id)
    handler, eff_suffix = _resolve_container_handler(cur_suffix, origin_suffix)
    if handler is None:
        return None, None, "no_handler_for_extension"
    if not handler.available():
        return None, handler, f"missing_dependency:{handler.dependency_name}"
    result = files.extract_verified_buffer(handler, cur_bytes, eff_suffix, vault)
    if not result.ok:
        return None, handler, result.quarantine_reason or "extraction_failed"
    nested = result.metadata.get("nested") if isinstance(result.metadata, dict) else None
    return (nested if isinstance(nested, list) else None), handler, None


def _consume_nested_budget(budget: dict[str, int], byte_len: int) -> bool:
    if (
        budget["items"] >= common.MAX_TOTAL_NESTED_ITEMS
        or budget["bytes"] + byte_len > common.MAX_TOTAL_NESTED_BYTES
    ):
        return False
    budget["items"] += 1
    budget["bytes"] += byte_len
    return True


class _ContainerTreeWalker:
    """Bounded recursive walker resolving existing members and lineage inside a container."""

    def __init__(
        self,
        vault: Path,
        manifest: dict[str, str],
        store_by_sha: dict[str, str],
        budget: dict[str, int],
    ) -> None:
        self.vault = vault
        self.manifest = manifest
        self.store_by_sha = store_by_sha
        self.budget = budget
        self.walk = _ContainerWalk()
        self.visited: set[str] = set()
        self._disk_sha_map: dict[str, str] | None = None

    def _lookup_member_id(self, m_sha: str) -> str | None:
        m_id = self.manifest.get(m_sha) or self.store_by_sha.get(m_sha)
        if m_id:
            return m_id
        if self._disk_sha_map is None:
            self._disk_sha_map = _raw_originals_sha_index(self.vault)
        return self._disk_sha_map.get(m_sha)

    def walk_node(
        self, cur_id: str, cur_bytes: bytes, cur_suffix: str, cur_sha: str, depth: int,
    ) -> str | None:
        if cur_id in self.visited:
            return None
        self.visited.add(cur_id)
        nested, handler, err = _extract_single_container(self.vault, cur_id, cur_bytes, cur_suffix)
        if err is not None:
            return err
        if not nested:
            if handler in CONTAINER_HANDLERS and cur_sha:
                self.walk.completed_containers.append((cur_id, cur_sha))
            return None
        if depth >= common.MAX_NESTED_DEPTH:
            return "nested_depth_exceeded"
        return self._walk_members(cur_id, cur_sha, nested, depth)

    def _walk_members(
        self, cur_id: str, cur_sha: str, nested: list[dict[str, Any]], depth: int,
    ) -> str | None:
        cur_err: str | None = None
        has_unseen = False
        for idx, item in enumerate(nested):
            m_name = H.strip_control_chars(item.get("name") or f"member-{idx}")
            m_bytes = item.get("data", b"")
            if not _consume_nested_budget(self.budget, len(m_bytes)):
                cur_err = cur_err or "nested_budget_exceeded"
                break
            m_sha = files.sha256_bytes(m_bytes)
            m_id = self._lookup_member_id(m_sha)
            m_suffix = Path(m_name).suffix.lower()
            if not m_id:
                self.walk.unseen_nested.append((cur_id, item, depth))
                has_unseen = True
                if _is_potential_container(m_suffix, "", []):
                    sub_err = self.walk_node(cur_id, m_bytes, m_suffix, m_sha, depth + 1)
                    if sub_err:
                        cur_err = cur_err or sub_err
                continue
            self.walk.edges.append((cur_id, m_id))
            self.walk.targets.setdefault(m_id, {
                "parent": cur_id,
                "original_sha": m_sha,
                "incoming_file": m_name,
            })
            m_origin = tier_conflicts.read_raw_note_origin_suffix(self.vault, m_id)
            if _is_potential_container(m_suffix, m_origin, []):
                sub_err = self.walk_node(m_id, m_bytes, m_suffix, m_sha, depth + 1)
                if sub_err:
                    cur_err = cur_err or sub_err
        if cur_err is None and not has_unseen and cur_sha:
            self.walk.completed_containers.append((cur_id, cur_sha))
        return cur_err


def _extract_container_tree(
    vault: Path,
    root_id: str,
    root_bytes: bytes,
    root_suffix: str,
    root_sha: str,
    manifest: dict[str, str],
    store_by_sha: dict[str, str],
    *,
    start_depth: int,
    budget: dict[str, int],
) -> _ContainerWalk:
    walker = _ContainerTreeWalker(vault, manifest, store_by_sha, budget)
    walker.walk.error = walker.walk_node(root_id, root_bytes, root_suffix, root_sha, start_depth)
    return walker.walk


def _build_batch_specs(
    vault: Path,
    existing_id: str,
    ordered_targets: list[tuple[str, dict[str, Any]]],
    floors: list[tuple[str, str]],
) -> list[dict[str, Any]]:
    tier_cache = {
        nid: files.existing_note_classification(vault, nid) or ""
        for nid, _meta in ordered_targets
    }
    specs: list[dict[str, Any]] = []
    for required_tier, authority in floors:
        for nid, meta in ordered_targets:
            specs.append({
                "existing_id": nid,
                "existing_tier": tier_cache[nid],
                "required_tier": required_tier,
                "original_sha": meta["original_sha"],
                "incoming_file": meta["incoming_file"],
                "authority": authority,
                "parent": meta["parent"],
            })
    return specs


def _ordered_conflict_targets(
    existing_id: str,
    *,
    parent: str | None,
    original_sha: str,
    incoming_name: str,
    known_descendants: list[str],
    walk_targets: dict[str, dict[str, str]],
    sha_by_id: dict[str, str],
) -> list[tuple[str, dict[str, Any]]]:
    ordered: list[tuple[str, dict[str, Any]]] = [(
        existing_id,
        {"parent": parent, "original_sha": original_sha, "incoming_file": incoming_name},
    )]
    seen = {existing_id}
    for nid in (*known_descendants, *walk_targets.keys()):
        if not nid or nid in seen:
            continue
        seen.add(nid)
        meta = walk_targets.get(nid)
        ordered.append((
            nid,
            {
                "parent": meta["parent"] if meta else existing_id,
                "original_sha": (meta["original_sha"] if meta else "") or sha_by_id.get(nid, ""),
                "incoming_file": meta["incoming_file"] if meta else incoming_name,
            },
        ))
    return ordered


def _admit_unseen_members(
    record: ClaimRecord,
    unseen_nested: list[tuple[str, dict[str, Any], int]],
    floors: list[tuple[str, str]],
    admit_fn: Callable[[ClaimRecord], Any],
) -> None:
    from .. import classification as cls

    trusted_floors = [f for f in floors if f[1] in tier_conflicts.TRUSTED_AUTHORITIES]
    chosen = (
        max(trusted_floors, key=lambda item: cls.rank(item[0]))
        if trusted_floors
        else max(floors, key=lambda item: cls.rank(item[0]))
    )
    req_tier, req_auth = chosen
    budget = getattr(record, "budget", None)
    if budget is None:
        budget = {"bytes": 0, "items": 0}
    else:  # the walk counted these members; the admission below counts them again
        budget["items"] -= len(unseen_nested)
        budget["bytes"] -= sum(len(item.get("data", b"")) for _, item, _ in unseen_nested)
    grouped: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for parent_id, item, depth in unseen_nested:
        grouped.setdefault((parent_id, depth), []).append(item)
    for (parent_id, depth), items in grouped.items():
        pipeline_nested.process_nested(
            items,
            parent_slug=parent_id,
            depth=depth,
            budget=budget,
            drain=record.drain,
            provenance=getattr(record, "provenance", None),
            parent_tier=req_tier,
            parent_tier_authority=req_auth,
            origin=claims.origin_of(record.claimed) if record.claimed else None,
            admit=admit_fn,
        )


def hold_existing(
    vault: Path, note_id: str, floors: list[tuple[str, str]],
    *, original_sha: str, incoming_name: str, index: Any | None,
) -> dict[str, Any] | None:
    """Hold a note, and its members on record, at each ``(level, authority)`` where it is stored lower.

    It opens no archive: with the bytes at hand use ``apply_duplicate_tier_conflicts``. The signed note is
    not rewritten; ``None`` means that it already stands at that level or above."""
    targets = _ordered_conflict_targets(
        note_id, parent=None, original_sha=original_sha, incoming_name=incoming_name,
        known_descendants=tier_conflicts.descendant_ids_for(vault, note_id), walk_targets={}, sha_by_id={},
    )
    batch = tier_conflicts.record_tier_conflict_batch(
        vault, specs=_build_batch_specs(vault, note_id, targets, floors), index=index)
    return next((c for c in batch["conflicts"] if c.get("note_id") == note_id), None)


def apply_duplicate_tier_conflicts(
    record: ClaimRecord,
    existing_id: str,
    *,
    floors: list[tuple[str, str]],
    index: Any | None,
    admit_unseen: bool = True,
    admit_fn: Callable[[ClaimRecord], Any] | None = None,
) -> ConflictApplyResult:
    """Discover full container scope, backfill lineage, and commit conflicts in one atomic journal."""
    if not floors:
        return ConflictApplyResult()
    vault = record.drain.vault
    manifest = record.drain.manifest
    sha_by_id = {nid: sha for sha, nid in manifest.items()}
    store = tier_conflicts.load_conflict_store(vault)
    incoming_name = getattr(record, "orig_name", record.claimed.name if record.claimed else "")
    incoming_suffix = record.claimed.suffix.lower() if record.claimed else Path(incoming_name).suffix.lower()
    origin_suffix = tier_conflicts.read_raw_note_origin_suffix(vault, existing_id)
    known_descendants = tier_conflicts.descendant_ids_for(vault, existing_id)
    may_be_container = _is_potential_container(incoming_suffix, origin_suffix, known_descendants)

    walk = _ContainerWalk()
    if may_be_container:
        raw_bytes = getattr(record, "original_bytes", None)
        if raw_bytes is None:
            walk.error = "missing_claimed_buffer"
        else:
            walk = _extract_container_tree(
                vault,
                existing_id,
                raw_bytes,
                incoming_suffix,
                record.original_sha,
                manifest,
                store["by_sha"],
                start_depth=getattr(record, "depth", 0),
                budget=getattr(record, "budget", {"bytes": 0, "items": 0}),
            )
            if walk.edges or walk.completed_containers:
                tier_conflicts.record_container_lineage(
                    vault,
                    edges=walk.edges,
                    complete_containers=walk.completed_containers,
                )
                known_descendants = tier_conflicts.descendant_ids_for(vault, existing_id)

    ordered_targets = _ordered_conflict_targets(
        existing_id,
        parent=getattr(record, "parent", None),
        original_sha=record.original_sha,
        incoming_name=incoming_name,
        known_descendants=known_descendants,
        walk_targets=walk.targets,
        sha_by_id=sha_by_id,
    )
    specs = _build_batch_specs(vault, existing_id, ordered_targets, floors)
    unresolved_specs: list[dict[str, Any]] = []
    if walk.error is not None:
        lineage_certified = tier_conflicts.is_container_lineage_complete(
            vault, existing_id, record.original_sha,
        )
        if not lineage_certified:
            for required_tier, authority in floors:
                unresolved_specs.append({
                    "container_id": existing_id,
                    "rel_path": f"raw/{existing_id}.md",
                    "original_sha": record.original_sha,
                    "required_tier": required_tier,
                    "authority": authority,
                    "reason": walk.error,
                    "incoming_file": incoming_name,
                })

    batch = tier_conflicts.record_tier_conflict_batch(
        vault,
        specs=specs,
        unresolved_containers=unresolved_specs,
        index=index,
    )
    conflicts = batch["conflicts"]
    primary = next((c for c in conflicts if c.get("note_id") == existing_id), None)
    if primary is None and conflicts:
        primary = conflicts[0]

    prop_err = (
        walk.error
        if (walk.error is not None and (conflicts or batch["unresolved_containers"]))
        else None
    )
    if walk.error is None and admit_unseen and walk.unseen_nested and admit_fn is not None:
        _admit_unseen_members(record, walk.unseen_nested, floors, admit_fn)

    return ConflictApplyResult(
        conflicts=conflicts,
        unresolved_containers=batch["unresolved_containers"],
        primary_conflict=primary,
        propagation_error=prop_err,
    )


def read_archived_original_verified(
    vault: Path, note_id: str, expected_sha: str,
) -> tuple[bytes, str] | None:
    if not expected_sha:
        return None
    note_path = Path(vault) / "raw" / f"{note_id}.md"
    if note_path.is_symlink() or not note_path.is_file():
        return None
    try:
        fd = os.open(note_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return None
    from .. import frontmatter as fm

    meta, _ = fm.parse_text(text)
    origin = str(meta.get("origin") or "").strip() if isinstance(meta, dict) else ""
    if not origin:
        return None
    orig_path = Path(vault) / origin
    originals_root = (Path(vault) / "raw" / "originals").resolve()
    try:
        if orig_path.is_symlink() or not orig_path.resolve().is_relative_to(originals_root):
            return None
        data = files.read_nofollow(orig_path, max_bytes=common.MAX_INGEST_BYTES)
    except (OSError, ValueError, files.ReadRefused):
        return None
    if files.sha256_bytes(data) != expected_sha:
        return None
    return data, orig_path.suffix.lower()


def _unresolved_floors(uc: dict[str, Any]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    if uc.get("trusted_tier") and uc.get("trusted_authority"):
        out.append((str(uc["trusted_tier"]), str(uc["trusted_authority"])))
    if uc.get("untrusted_tier") and uc.get("untrusted_authority"):
        out.append((str(uc["untrusted_tier"]), str(uc["untrusted_authority"])))
    return out


def recover_unresolved_containers(
    vault: Path,
    *,
    manifest: dict[str, str] | None = None,
    index: Any | None = None,
) -> dict[str, list[str]]:
    """Retry unpacking unresolved pre-lineage containers from immutable archived originals."""
    vault = Path(vault)
    store = tier_conflicts.load_conflict_store(vault)
    unresolved = store.get("unresolved_containers") or {}
    if not unresolved:
        return {"recovered": [], "remaining": []}
    active_manifest = manifest if manifest is not None else files.load_manifest(vault)
    sha_by_id = {nid: sha for sha, nid in active_manifest.items()}
    recovered: list[str] = []
    remaining: list[str] = []

    for cid, uc in sorted(unresolved.items()):
        verified = read_archived_original_verified(vault, cid, str(uc.get("original_sha") or ""))
        if verified is None:
            remaining.append(cid)
            continue
        orig_bytes, suffix = verified
        walk = _extract_container_tree(
            vault,
            cid,
            orig_bytes,
            suffix,
            str(uc["original_sha"]),
            active_manifest,
            store["by_sha"],
            start_depth=0,
            budget={"bytes": 0, "items": 0},
        )
        if walk.error is not None:
            remaining.append(cid)
            continue
        if walk.edges or walk.completed_containers:
            tier_conflicts.record_container_lineage(
                vault, edges=walk.edges, complete_containers=walk.completed_containers,
            )
        descendants = tier_conflicts.descendant_ids_for(vault, cid)
        ordered = _ordered_conflict_targets(
            cid,
            parent=None,
            original_sha=str(uc.get("original_sha") or ""),
            incoming_name=f"recovered:{cid}",
            known_descendants=descendants,
            walk_targets=walk.targets,
            sha_by_id=sha_by_id,
        )
        floors = _unresolved_floors(uc)
        desc_specs = _build_batch_specs(vault, cid, ordered, floors)
        tier_conflicts.resolve_unresolved_container(
            vault, cid, descendant_specs=desc_specs, index=index,
        )
        recovered.append(cid)

    return {"recovered": recovered, "remaining": remaining}
