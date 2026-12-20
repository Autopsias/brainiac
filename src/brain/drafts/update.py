"""Validate a draft's declared in-place update of an existing note (UPD-01).

The trust rule, in one sentence: the untrusted leg may rewrite ONLY notes the
untrusted lane itself authored (``provenance.trust: untrusted``), only under
``brain/`` (raw/ is append-only), and only against the exact version it read
(``base_sha256`` — the sha256 that ``brain get`` returned). Everything else
fails closed with a reason that names the host-side way forward. The base-hash
rule is also the lost-update guard: a draft staged from a stale read refuses
instead of silently clobbering a newer write.

Split out of :mod:`brain.drafts.drain` at the file-size ratchet; the drain owns
the pipeline, this module owns only the update lane's validation.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import classification as cls
from .. import frontmatter, provenance
from .._support.containment import contained_in as _contained_in
from ..lock import vault_writer_lock
from ..notes import _read_note_bytes, _UnsafeNote, note_from_text, safe_slug, sha256_text

_GENERATED_MAP_NAMES = frozenset({"backlinks.md", "catalog.md"})


class UntrustedAuthorRefusal(ValueError):
    """Note text authored by an untrusted leg failed a host-broker control."""


def sanitize_untrusted_note(content: str, *, path: Path, vault: Path) -> str:
    """Apply the host-broker's untrusted-author controls to note text.

    THE ONE implementation, shared by draft drain and `brain write --untrusted-author`.
    Enforces a safe id, strips/forbids forged host-only provenance, rejects YAML
    anchors/aliases, and stamps `provenance.trust: untrusted` (fail-closed).
    """
    note = note_from_text(content, path, vault)
    if note is None:
        raise UntrustedAuthorRefusal("no frontmatter — cannot identify the note")
    try:
        safe_slug(note.id)
    except ValueError as exc:
        raise UntrustedAuthorRefusal(f"unsafe id (fail-closed): {exc}") from exc
    if frontmatter.split(content) is None:
        return content
    try:
        content = provenance.without_host_only_text(content)
    except provenance.HostOnlyKeyResidue as exc:
        raise UntrustedAuthorRefusal(f"host-only provenance forgery: {exc}") from exc
    split = frontmatter.split(content)
    if split is not None and frontmatter.uses_alias(split[0]):
        raise UntrustedAuthorRefusal("frontmatter uses YAML anchors/aliases (fail-closed)")
    if note.type != "source" and note.zone != "raw":
        content = frontmatter.drop_keys(content, ("sha256",))
    stamped = frontmatter.set_keys(content, {"provenance.trust": "untrusted"})
    trust = frontmatter.parse_text(stamped)[0].get("provenance.trust")
    if trust != "untrusted":
        raise UntrustedAuthorRefusal(
            f"provenance.trust reads {trust!r} after stamping (fail-closed)"
        )
    return stamped

#: Transport-only frontmatter keys of the update lane (UPD-01, 2026-08-30).
#: They declare intent to the DRAIN and are dropped before signing — a
#: committed note never carries them.
UPDATE_TRANSPORT_KEYS = ("updates", "base_sha256")


@dataclass
class UpdateVerdict:
    """Either an accepted target ``rel_path`` or a fail-closed skip reason."""

    rel_path: str = ""
    reason: str = ""


def is_uninitialized_notes_table(core: Any, exc: BaseException) -> bool:
    """True only when ``exc`` is ``no such table: notes`` on a brand-new empty DB."""
    import sqlite3  # noqa: PLC0415

    if not isinstance(exc, sqlite3.OperationalError):
        return False
    if "no such table" not in str(exc).lower():
        return False
    index = getattr(core, "index", None)
    conn = getattr(index, "conn", None) if index is not None else None
    if not isinstance(conn, sqlite3.Connection):
        return False
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='notes' LIMIT 1"
        ).fetchone()
    except Exception:  # noqa: BLE001 — fail closed if sqlite_master is unreadable
        return False
    return row is None


def _floor_tiers_for(core: Any, note_id: str, rel_path: str) -> list[str]:
    """Return all known classification floors for ``note_id`` / ``rel_path``."""
    from ..index_stages.sync import load_classification_floors

    index = getattr(core, "index", None)
    conn = getattr(index, "conn", None) if index is not None else None
    if conn is None or not callable(getattr(conn, "execute", None)):
        return []
    tiers: list[str] = []
    try:
        abs_path = str((core.vault / rel_path).resolve())
        rows = conn.execute(
            "SELECT classification, path FROM notes WHERE id=? OR path=? OR path=?",
            (note_id, rel_path, abs_path),
        ).fetchall()
        for raw_tier, _row_path in rows:
            tiers.append(cls.normalize(raw_tier))
        floor_by_id, floor_by_path = load_classification_floors(conn)
        if note_id in floor_by_id:
            tiers.append(cls.normalize(floor_by_id[note_id]))
        if rel_path in floor_by_path:
            tiers.append(cls.normalize(floor_by_path[rel_path]))
    except Exception as exc:  # noqa: BLE001 — fail closed when floor lookup fails
        if is_uninitialized_notes_table(core, exc):
            return []
        return [cls.DEFAULT_DENY_TIER]
    return tiers


def _check_classification_floor(
    proposed_meta: dict[str, Any], floor_tiers: list[str], *, require_explicit: bool,
) -> str:
    """Refuse updates or floor-colliding creates that lower classification."""
    if not floor_tiers and not require_explicit:
        return ""
    raw_tier = proposed_meta.get("classification")
    if not isinstance(raw_tier, str) or raw_tier.strip() not in cls.RANK:
        return (
            "update-invalid-classification: explicit valid classification is "
            "required"
        )
    proposed = raw_tier.strip()
    if floor_tiers:
        floor = max(floor_tiers, key=cls.RANK.__getitem__)
        if cls.RANK[proposed] < cls.RANK[floor]:
            return (
                f"update-downgrade-refused: cannot lower classification from "
                f"{floor} to {proposed}"
            )
    return ""


def check_create_classification_floor(
    core: Any, note: Any, note_id: str, rel_path: str,
) -> str:
    """Refuse an untrusted create that undercuts a persisted classification floor."""
    floors = _floor_tiers_for(core, note_id, rel_path)
    return _check_classification_floor(note.meta, floors, require_explicit=False)


def _indexed_path_state(core: Any) -> dict[str, tuple[str, str]] | None:
    """Map normalized indexed paths to ``(id, content_hash)``; None on error."""
    from ..index_stages.sync import _chain_key

    index = getattr(core, "index", None)
    conn = getattr(index, "conn", None) if index is not None else None
    if conn is None or not callable(getattr(conn, "execute", None)):
        return {}
    try:
        rows = conn.execute("SELECT path, id, content_hash FROM notes").fetchall()
    except Exception as exc:  # noqa: BLE001 — fail closed on unreadable index
        if is_uninitialized_notes_table(core, exc):
            return {}
        return None
    return {
        _chain_key(str(path or ""), core.vault): (str(nid or ""), str(chash or ""))
        for path, nid, chash in rows
    }


def _disk_note_id(vault: Path, norm: str) -> str | None:
    """Return the parsed frontmatter id of a live contained note, or None."""
    target = vault / norm
    if not target.exists() or target.is_symlink():
        return None
    try:
        raw = _read_note_bytes(target, vault)
        parsed = note_from_text(
            raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n"),
            target,
            vault,
        )
    except (OSError, UnicodeDecodeError, _UnsafeNote):
        return None
    return parsed.id if parsed is not None else None


def unindexed_signed_id_exists(core: Any, note_id: str) -> bool:
    """Detect a live signed note with ``note_id`` not yet reflected in the index.

    Checks both newly signed paths and previously indexed paths whose latest
    signed digest no longer matches ``notes.content_hash`` (so a signed edit
    that changes a note's ``id`` before ``sync`` cannot escape detection).
    """
    audit = getattr(core, "audit", None)
    if audit is None:
        return False
    from ..index_stages.sync import _chain_key
    from ..remediation.branches import chain_provenance

    indexed_by_path = _indexed_path_state(core)
    if indexed_by_path is None:
        return True
    provenance = chain_provenance(Path(audit.log_path))
    for rel, signed_digest in provenance.latest_by_path.items():
        norm = _chain_key(rel, core.vault)
        indexed = indexed_by_path.get(norm)
        if indexed is not None:
            indexed_id, indexed_hash = indexed
            if indexed_id == note_id:
                return True
            if indexed_hash and signed_digest and indexed_hash == signed_digest:
                continue
        if _disk_note_id(core.vault, norm) == note_id:
            return True
    return False


def _index_path_exists(core: Any, rel_path: str) -> bool:
    """Return True if any indexed note lives at ``rel_path`` (fail closed)."""
    from ..index_stages.sync import _chain_key

    index = getattr(core, "index", None)
    conn = getattr(index, "conn", None) if index is not None else None
    if conn is None or not callable(getattr(conn, "execute", None)):
        return False
    abs_path = str((core.vault / rel_path).resolve())
    rows = conn.execute(
        "SELECT path FROM notes WHERE path=? OR path=?",
        (rel_path, abs_path),
    ).fetchall()
    return any(_chain_key(str(r[0] or ""), core.vault) == rel_path for r in rows)


def _target_rel_path(core: Any, note: Any, note_id: str, promotion_path) -> str:
    """Resolve the LIVE note's own VAULT-RELATIVE path.

    The index row wins (it stores the note's path, possibly absolute), disk is
    the fallback. A path that does not resolve inside the vault returns ""
    (fail closed — the caller reports the target as missing).
    """
    try:
        row = core.index.get(note_id)
    except Exception as exc:  # noqa: BLE001 — fail closed when index lookup errors
        logging.getLogger(__name__).warning("draft_update: index lookup failed; refusing update: %s", exc)
        return ""
    raw_path = str((row or {}).get("path") or "")
    if not raw_path:
        fallback, _ = promotion_path(note, note_id)
        return fallback if (core.vault / fallback).exists() else ""
    p = Path(raw_path)
    if not p.is_absolute():
        p = core.vault / p
    try:
        return p.resolve().relative_to(core.vault.resolve()).as_posix()
    except ValueError:
        return ""


def _read_verified_untrusted_target(
    core: Any, rel_path: str, note_id: str,
) -> tuple[Any, str]:
    """Read, parse, and verify trust + chain provenance for an update target."""
    try:
        # ONE contained read (F78): the trust claim below and the chain proof
        # further down are both made over THIS buffer. Re-opening the path for
        # the hash let a mount writer show the parse forged bytes and the hash
        # the genuine signed ones (`notes._load` closes the same window).
        raw = _read_note_bytes(core.vault / rel_path, core.vault)
        current_text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except (OSError, UnicodeDecodeError, _UnsafeNote) as exc:
        return None, f"update-target-unreadable: {type(exc).__name__}"
    current = note_from_text(current_text, core.vault / rel_path, core.vault)
    if current is None:
        return None, f"update-target-unparseable: {rel_path!r} has no frontmatter"
    if current.id != note_id:
        return (
            None,
            f"update-target-id-mismatch: {rel_path!r} belongs to "
            f"{current.id!r}, not {note_id!r}",
        )
    if str(current.meta.get("provenance.trust") or "").strip() != "untrusted":
        return (
            None,
            f"update-needs-owner: {note_id!r} is host-authored — apply "
            "it on the host with `brain write`",
        )
    # The on-disk `provenance.trust` is a CLAIM anyone with mount write access
    # can edit in. Authorize only bytes the audit chain's latest signed write
    # for this path covers (UPD-01 / F56); a hand-relabelled file is drift.
    from ..remediation.branches import chain_provenance

    provenance = chain_provenance(Path(core.audit.log_path))
    if not provenance.covers_current(rel_path, hashlib.sha256(raw).hexdigest()):
        return (
            None,
            f"update-refused-drift: {note_id!r} differs from its latest "
            "signed write — the host must review it, apply with `brain write`",
        )
    return current, ""


def validate_update(
    core: Any, note: Any, note_id: str, *, approved: bool, promotion_path,
    expected_rel_path: str | None = None,
) -> UpdateVerdict:
    """Check every UPD-01 guard; see the module docstring for the trust rule."""
    if approved:
        return UpdateVerdict(
            reason="update-refused: the approved queue does not carry updates")
    declared = str(note.meta.get("updates") or "").strip()
    if declared != note_id:
        return UpdateVerdict(
            reason=f"update-id-mismatch: updates {declared!r} but the draft id "
                   f"is {note_id!r}")
    rel_path = _target_rel_path(core, note, note_id, promotion_path)
    if not rel_path or not (core.vault / rel_path).exists():
        return UpdateVerdict(
            reason=f"update-target-missing: {note_id!r} has no live note on disk")
    if expected_rel_path is not None and rel_path != expected_rel_path:
        return UpdateVerdict(
            reason=f"update-path-mismatch: {note_id!r} lives at {rel_path!r}, "
                   f"not {expected_rel_path!r}")
    if not rel_path.startswith("brain/"):
        return UpdateVerdict(
            reason=f"update-refused-immutable-zone: {rel_path!r} is not under "
                   "brain/ (raw/ is append-only)")
    current, err = _read_verified_untrusted_target(core, rel_path, note_id)
    if err:
        return UpdateVerdict(reason=err)
    # No `or ""`: the frontmatter parser turns an all-digit scalar into an
    # int, and 0 is falsy — an all-zero hash must fail as STALE, not missing.
    raw_base = note.meta.get("base_sha256")
    base_sha = "" if raw_base is None else str(raw_base).strip().lower()
    if not base_sha:
        return UpdateVerdict(
            reason="update-missing-base: declare base_sha256 (the sha256 "
                   "`brain get` returned for the version you read)")
    verified_body_sha = sha256_text(current.body)
    if base_sha != verified_body_sha:
        return UpdateVerdict(
            reason=f"stale-base: {note_id!r} changed since the draft's "
                   "base_sha256 — re-read the note and re-stage")
    floor_tiers = [
        cls.normalize(current.meta.get("classification")),
        *_floor_tiers_for(core, note_id, rel_path),
    ]
    cls_err = _check_classification_floor(note.meta, floor_tiers, require_explicit=True)
    if cls_err:
        return UpdateVerdict(reason=cls_err)
    return UpdateVerdict(rel_path=rel_path)


def _validated_untrusted_relpath(vault: Path, relpath: str) -> str:
    """Resolve ``relpath`` strictly inside ``vault/brain/`` without symlinks."""
    vault_res = vault.resolve()
    brain_root = vault_res / "brain"
    candidate = vault / relpath
    if candidate.is_symlink():
        raise UntrustedAuthorRefusal(f"unsafe-path: {relpath!r} is a symlink")
    if not _contained_in(candidate, brain_root):
        raise UntrustedAuthorRefusal(
            f"unsafe-path: untrusted writes must stay inside brain/ ({relpath!r})"
        )
    cur = candidate.parent
    while True:
        if cur.is_symlink():
            raise UntrustedAuthorRefusal(
                f"unsafe-path: symlinked parent for {relpath!r}"
            )
        if cur == vault or cur.resolve() == vault_res or cur == cur.parent:
            break
        cur = cur.parent
    norm = candidate.resolve().relative_to(vault_res).as_posix()
    if not norm.startswith("brain/") or not norm.endswith(".md"):
        raise UntrustedAuthorRefusal(
            f"unsafe-path: untrusted writes require a brain/*.md path ({relpath!r})"
        )
    if Path(norm).name in _GENERATED_MAP_NAMES:
        raise UntrustedAuthorRefusal(
            f"unsafe-path: cannot overwrite generated map {norm!r}"
        )
    return norm


def load_context_manifest(manifest_path: Path) -> tuple[list[dict[str, Any]], str | None]:
    """Read a host-staged synthesis context manifest fail-closed."""
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise UntrustedAuthorRefusal(
            f"context-manifest-unreadable: {manifest_path} is missing or unsafe"
        )
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UntrustedAuthorRefusal(
            f"context-manifest-invalid: {type(exc).__name__}"
        ) from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise UntrustedAuthorRefusal("context-manifest-invalid: expected object with items list")
    max_tier = payload.get("max_tier")
    if max_tier is not None and (not isinstance(max_tier, str) or max_tier not in cls.RANK):
        raise UntrustedAuthorRefusal(f"context-manifest-invalid: bad max_tier {max_tier!r}")
    return payload["items"], max_tier


def _normalize_context_path(vault: Path, raw_path: Any, item_id: str) -> str:
    """Resolve a bound context note path inside ``vault`` without symlinks."""
    text = str(raw_path).strip() if isinstance(raw_path, (str, Path)) else ""
    if not text:
        raise UntrustedAuthorRefusal(f"context-missing-path: {item_id!r}")
    vault_res = vault.resolve()
    target = Path(text)
    if not target.is_absolute():
        target = vault / target
    if target.is_symlink() or not _contained_in(target, vault_res):
        raise UntrustedAuthorRefusal(f"context-unsafe-path: {item_id!r}")
    cur = target.parent
    while True:
        if cur.is_symlink():
            raise UntrustedAuthorRefusal(f"context-unsafe-path: {item_id!r}")
        if cur == vault or cur.resolve() == vault_res or cur == cur.parent:
            break
        cur = cur.parent
    return target.resolve().relative_to(vault_res).as_posix()


def _parse_context_item(
    vault: Path, item: Any, max_tier: str | None,
) -> tuple[str, str, str, str, str]:
    """Validate required manifest fields for one supplied context item."""
    if not isinstance(item, dict):
        raise UntrustedAuthorRefusal("context-item-invalid: expected object")
    item_id = str(item.get("id") or "").strip()
    expected_title = item.get("title")
    expected_tier = str(item.get("classification") or "").strip()
    expected_sha = str(item.get("body_sha256") or "").strip().lower()
    if (
        not item_id
        or not isinstance(expected_title, str)
        or expected_tier not in cls.RANK
        or not expected_sha
    ):
        raise UntrustedAuthorRefusal(f"context-item-incomplete: {item_id!r}")
    expected_path = _normalize_context_path(vault, item.get("path"), item_id)
    if max_tier is not None and cls.RANK[expected_tier] > cls.RANK[max_tier]:
        raise UntrustedAuthorRefusal(
            f"context-tier-exceeded: {item_id!r} ({expected_tier}) exceeds {max_tier}"
        )
    return item_id, expected_title, expected_tier, expected_sha, expected_path


def _verify_context_disk_note(
    vault: Path,
    item_id: str,
    rel_path: str,
    expected_title: str,
    expected_tier: str,
    expected_sha: str,
) -> None:
    """Confirm the live on-disk note matches bound id, title, tier, path, and body digest."""
    target = vault / rel_path
    if target.is_symlink() or not _contained_in(target, vault):
        raise UntrustedAuthorRefusal(f"context-unsafe-path: {item_id!r}")
    try:
        raw = _read_note_bytes(target, vault)
        text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except (OSError, UnicodeDecodeError, _UnsafeNote) as exc:
        raise UntrustedAuthorRefusal(
            f"context-unreadable: {item_id!r} ({type(exc).__name__})"
        ) from exc
    parsed = note_from_text(text, target, vault)
    if parsed is None or parsed.id != item_id:
        raise UntrustedAuthorRefusal(f"context-id-changed: {item_id!r}")
    if parsed.title != expected_title:
        raise UntrustedAuthorRefusal(f"context-title-changed: {item_id!r} changed on disk")
    disk_tier = str(parsed.meta.get("classification") or "").strip()
    if disk_tier not in cls.RANK or disk_tier != expected_tier:
        raise UntrustedAuthorRefusal(
            f"context-reclassified: {item_id!r} changed on disk from {expected_tier} to {disk_tier!r}"
        )
    if sha256_text(parsed.body) != expected_sha:
        raise UntrustedAuthorRefusal(f"context-body-changed: {item_id!r} changed on disk")


def _verify_context_item(
    core: Any, item: Any, max_tier: str | None,
) -> str:
    """Revalidate one supplied context item (index + live disk) under the writer lock."""
    item_id, expected_title, expected_tier, expected_sha, expected_path = (
        _parse_context_item(core.vault, item, max_tier)
    )
    try:
        live = core.index.get(item_id)
    except Exception as exc:  # noqa: BLE001 — fail closed on index lookup error
        raise UntrustedAuthorRefusal(
            f"context-lookup-failed: {item_id!r} ({type(exc).__name__})"
        ) from exc
    if not isinstance(live, dict) or live.get("id") != item_id or not isinstance(live.get("body"), str):
        raise UntrustedAuthorRefusal(f"context-missing: {item_id!r} not in live index")
    if str(live.get("title") or "") != expected_title:
        raise UntrustedAuthorRefusal(f"context-title-changed: {item_id!r} changed in index")
    live_tier = str(live.get("classification") or "").strip()
    if live_tier not in cls.RANK or live_tier != expected_tier:
        raise UntrustedAuthorRefusal(
            f"context-reclassified: {item_id!r} changed from {expected_tier} to {live_tier!r}"
        )
    if max_tier is not None and cls.RANK[live_tier] > cls.RANK[max_tier]:
        raise UntrustedAuthorRefusal(
            f"context-tier-exceeded: {item_id!r} ({live_tier}) exceeds {max_tier}"
        )
    if sha256_text(live["body"]) != expected_sha:
        raise UntrustedAuthorRefusal(f"context-body-changed: {item_id!r} changed in index")
    live_path = _normalize_context_path(core.vault, live.get("path"), item_id)
    if live_path != expected_path:
        raise UntrustedAuthorRefusal(
            f"context-path-changed: {item_id!r} moved from {expected_path!r} to {live_path!r}"
        )
    _verify_context_disk_note(
        core.vault, item_id, expected_path, expected_title, expected_tier, expected_sha,
    )
    return live_tier


def _verify_context_manifest(
    core: Any,
    note: Any,
    context_items: list[dict[str, Any]] | None,
    max_context_tier: str | None,
) -> None:
    """Revalidate all supplied synthesis context items under the writer lock."""
    if context_items is None and max_context_tier is None:
        return
    if max_context_tier is not None and max_context_tier not in cls.RANK:
        raise UntrustedAuthorRefusal(f"context-invalid-max-tier: {max_context_tier!r}")
    verified_tiers = [
        _verify_context_item(core, item, max_context_tier)
        for item in (context_items or ())
    ]
    if verified_tiers:
        cls_err = _check_classification_floor(
            note.meta, verified_tiers, require_explicit=True,
        )
        if cls_err:
            raise UntrustedAuthorRefusal(cls_err)


def authorize_and_write_untrusted(
    core: Any,
    relpath: str,
    content: str,
    *,
    reason: str = "",
    context_items: list[dict[str, Any]] | None = None,
    max_context_tier: str | None = None,
) -> dict[str, Any]:
    """Validate and write an untrusted-authored note under the writer lock.

    Enforces create-only semantics unless the note carries an authorized UPD-01
    update (`updates` + `base_sha256` against a signed untrusted target under
    ``brain/`` with no classification downgrade). When ``context_items`` is
    supplied, revalidates every bound context item (index + live disk) under
    the same lock before signing. Refusals change zero bytes and append zero
    audit entries.
    """
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    rel_path = _validated_untrusted_relpath(core.vault, relpath)
    sanitized = sanitize_untrusted_note(
        normalized, path=core.vault / rel_path, vault=core.vault,
    )
    note = note_from_text(sanitized, core.vault / rel_path, core.vault)
    if note is None:
        raise UntrustedAuthorRefusal("no frontmatter — cannot identify the note")
    note_id = safe_slug(note.id)

    core._require_host("write notes (sign + commit)")
    with vault_writer_lock(core.vault, verb="write-untrusted"):
        rel_path = _validated_untrusted_relpath(core.vault, relpath)
        _verify_context_manifest(core, note, context_items, max_context_tier)
        target = core.vault / rel_path
        try:
            indexed_by_id = core.index.get(note_id) is not None
            indexed_by_path = _index_path_exists(core, rel_path)
        except Exception as exc:  # noqa: BLE001 — fail closed on index lookup error
            raise UntrustedAuthorRefusal(
                f"index-lookup-failed (fail-closed): {type(exc).__name__}"
            ) from exc
        already_exists = (
            target.exists()
            or target.is_symlink()
            or indexed_by_id
            or indexed_by_path
            or unindexed_signed_id_exists(core, note_id)
        )
        declared_update = str(note.meta.get("updates") or "").strip()
        if already_exists:
            if not declared_update:
                raise UntrustedAuthorRefusal(
                    f"create-only-refusal: {note_id!r} ({rel_path}) already exists"
                )
            verdict = validate_update(
                core,
                note,
                note_id,
                approved=False,
                promotion_path=lambda _n, _id: (rel_path, "brain"),
                expected_rel_path=rel_path,
            )
            if verdict.reason:
                raise UntrustedAuthorRefusal(verdict.reason)
            sanitized = frontmatter.drop_keys(sanitized, UPDATE_TRANSPORT_KEYS)
        else:
            if declared_update:
                raise UntrustedAuthorRefusal(
                    f"update-target-missing: {declared_update!r} has no live note"
                )
            cls_err = check_create_classification_floor(core, note, note_id, rel_path)
            if cls_err:
                raise UntrustedAuthorRefusal(cls_err)
        return core.write_note(rel_path, sanitized, reason=reason, subtree="brain")
