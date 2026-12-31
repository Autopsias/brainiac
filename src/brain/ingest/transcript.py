"""ING-04 — transcript capture route (ADR-0003 Ruling 1 companion, S06).

Meeting transcripts are produced EXTERNALLY (the transcriber MCP/CLI — never
in-kernel, AGENTS.md) and are already Markdown, so unlike the binary
drop-zone (``ingest/pipeline.py``) there is no extraction step and no
"original binary vs. extracted Markdown" split: the transcript file's own
text IS the note body. What the generic drop-zone pipeline genuinely CANNOT
express is real-world provenance — its own ``origin`` always points at an
archived COPY of whatever was dropped, never at the real-world thing the
content was recorded from. This module's whole job is exactly that gap: an
EXPLICIT, caller-supplied ``origin`` (a source audio/video file path, or the
literal string ``"verbal"`` for a no-recording capture) plus an optional
``language`` stamp detected from the filename (never guessed from prose).

Reuses ``ingest.pipeline``'s hardened building blocks (create-exclusive
archival, control-char-safe frontmatter, the shared density gate, the SAME
content-hash dedup manifest as the binary pipeline) rather than
reimplementing them — one dedup universe across every ingest surface.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import re
from pathlib import Path
from typing import Any

from . import pipeline as _pipeline
from .handlers.base import density_gate
from ..security import injection_scan
from .pipeline_conflicts import hold_existing
from ..notes import read_note_text, safe_slug

MAX_TRANSCRIPT_BYTES = 50 * 1024 * 1024
_ENCODINGS = ("utf-8", "utf-8-sig", "latin-1")

# Presence-based ONLY — "language if present in the filename" (S06 brief)
# means a literal recognised code as its own path segment (e.g.
# "standup_2026-07-05_en.md", "reuniao.pt.md"), never an inference from the
# transcript's prose. A wrong guess is worse than an absent field.
_LANG_CODES = ("en", "pt", "es", "fr", "de", "it", "nl")
_LANG_RE = re.compile(r"(?:^|[._-])(" + "|".join(_LANG_CODES) + r")(?:[._-]|$)", re.IGNORECASE)


def detect_language(filename: str) -> str | None:
    m = _LANG_RE.search(Path(filename).stem)
    return m.group(1).lower() if m else None


def _read_transcript(path: Path) -> tuple[bytes, str] | dict[str, Any]:
    """Read, decode, and density-check one transcript source."""
    try:
        size = path.stat().st_size
    except OSError as exc:
        return {"ok": False, "reason": f"transcript_read_error:{type(exc).__name__}: {exc}"}
    if size > MAX_TRANSCRIPT_BYTES:
        return {"ok": False, "reason": "file_too_large"}
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        return {"ok": False, "reason": f"transcript_read_error:{type(exc).__name__}: {exc}"}
    text = _decode_transcript(raw_bytes)
    if text is None:
        return {"ok": False, "reason": "transcript_decode_error"}
    reason = density_gate(text)
    if reason:
        return {"ok": False, "reason": reason}
    return raw_bytes, text


def _decode_transcript(raw_bytes: bytes) -> str | None:
    for encoding in _ENCODINGS:
        try:
            return raw_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
    return None


def _split_document_date(value: str) -> tuple[str, str]:
    """Split a caller's ``--document-date`` into (document_date, recorded_at).

    ``document_date`` is a TMP-02 valid-time key and the As Of view compares
    it LEXICALLY in SQL (``COALESCE(...) <= ?`` in ``index/_tools.py``). So a
    full datetime stored there sorts AFTER the plain date of the same day:
    a note stamped ``2026-09-10T14:43:04`` would drop out of
    ``--as-of 2026-09-10``, its OWN recording day. The date therefore stays a
    date, and the time-of-day rides in a separate ``recorded_at`` field.

    Anything that is not an ISO datetime with a time part passes through
    untouched — this route never validated the value and must not start now,
    or an existing caller's odd-but-accepted string becomes a hard failure.
    """
    head, sep, tail = value.partition("T")
    if not sep or not tail:
        return value, ""
    try:
        _dt.datetime.fromisoformat(value)
    except ValueError:
        return value, ""
    return head, value


def _transcript_meta(
    *,
    slug: str,
    today: str,
    origin: str,
    body_sha: str,
    classification: str,
    language: str | None,
    document_date: str | None,
) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "id": slug,
        "type": "source",
        "classification": classification,
        "captured": today,
        "origin": origin,
        "sha256": body_sha,
        "immutable": True,
    }
    if language:
        meta["language"] = language
    if document_date:
        day, recorded_at = _split_document_date(document_date)
        meta["document_date"] = day
        if recorded_at:
            meta["recorded_at"] = recorded_at
    return meta


def _duplicate_result(
    core: Any, note_id: str, path: Path, trusted: str | None, label: str | None, original_sha: str,
) -> dict[str, Any]:
    """The answer for a transcript that the vault has. At a higher level than the old note, that note is held there.

    ``trusted``: what the caller named or a check of the host found, never the default level. ``label``: what
    the file says about itself; the owner can dismiss that."""
    from ..classification import rank

    floors = [(trusted, "tierguard_verdict")] if trusted else []
    if label and (not trusted or rank(label) > rank(trusted)):
        floors.append((label, "untrusted_label"))
    held = hold_existing(
        Path(core.vault), note_id, floors, original_sha=original_sha,
        incoming_name=path.name, index=getattr(core, "index", None))
    result = {"ok": True, "duplicate": True, "existing_id": note_id, "file": str(path)}
    return result if held is None else {**result, "tier_conflict": True, "classification": held["effective_tier"]}


def _existing_note_result(
    core: Any,
    *,
    trusted: str | None,
    label: str | None,
    note_path: Path,
    body_sha: str,
    slug: str,
    path: Path,
    original_sha: str,
    vault: Path,
    manifest: dict[str, str],
) -> dict[str, Any] | None:
    """Resolve an id collision, returning ``None`` when no note exists."""
    if not note_path.exists():
        return None
    from .. import frontmatter as fm

    # Raises when the note cannot be read: unknown content is not a collision.
    existing_meta, _ = fm.parse_text(read_note_text(note_path, vault))
    if str(existing_meta.get("sha256", "")) != body_sha:
        return {
            "ok": False,
            "reason": "note_id_collision",
            "detail": f"raw/{slug}.md already exists with different content",
        }
    result = _duplicate_result(core, slug, path, trusted, label, original_sha)
    manifest[original_sha] = slug  # after the hold: with this line a repeat no longer looks for the reason of it
    _pipeline._save_manifest(vault, manifest)
    return result


def ingest_transcript(
    core: Any, path: str | Path, *, origin: str, language: str | None = None,
    document_date: str | None = None, classification: str | None = None,
) -> dict[str, Any]:
    """Promote one transcript through the audited raw-note write path. No ``classification`` means Internal."""
    path = Path(path)
    vault = core.vault
    loaded = _read_transcript(path)
    if isinstance(loaded, dict):
        return loaded
    raw_bytes, text = loaded
    # SEC-05, as in the drop zone: refused before anything is written.
    verdict = injection_scan.scan(text)
    if injection_scan.should_quarantine(verdict):
        markers = ", ".join(sorted({str(m.get("marker")) for m in verdict["concealment"]}))
        return {"ok": False, "reason": injection_scan.QUARANTINE_REASON,
                "detail": f"the file hides an instruction from a reader ({markers}); review it by hand"}
    original_sha = hashlib.sha256(raw_bytes).hexdigest()
    from .import_record import ensure_import_record, waiting_floor

    ensure_import_record(vault)
    manifest = _pipeline._load_manifest(vault)
    from ..classification import TIERS, rank as _rank
    from ..graph import autolink
    from .pipeline_common import declared_classification

    trusted, declared = classification, declared_classification(text)
    classification = classification or "Internal"
    if declared and _rank(declared) > _rank(classification):
        classification = declared  # the file's own label is a floor, never lowered
    if original_sha in manifest:
        return _duplicate_result(core, manifest[original_sha], path, trusted, declared, original_sha)
    today = _dt.date.today().isoformat()
    stem = _pipeline._slugify_stem(path.stem)
    slug = safe_slug(f"{today}-{stem}")
    archive_subdir = vault / "raw" / "originals" / f"{today}-{stem}"
    archive_path = archive_subdir / _pipeline._sanitize_archive_name(path.name)
    raised_why, why = "", []
    if _rank(classification) < _rank(TIERS[-1]):
        audit_log = getattr(getattr(core, "audit", None), "log_path", None)
        known_floor = waiting_floor(
            vault, raw_bytes, own=archive_path, slug=slug, why=why, audit_log=audit_log)
        if known_floor and _rank(known_floor) > _rank(classification):
            raised_why = f"; raised {classification} -> {known_floor}: {why[0]}" if why else ""
            classification = known_floor  # not `trusted`: for a note that is there, the known file is its own original
    arch_status = _pipeline._create_exclusive_or_collision(archive_path, raw_bytes, known_sha=original_sha)
    if arch_status == "collision":
        return {
            "ok": False, "reason": "archive_collision",
            "detail": f"archived-original target already holds different content: {archive_path}",
        }
    text, autolink_added = autolink.apply_autolinks(
        text, title=path.stem, origin=origin, vault=vault,
    )
    # Owner ruling 2026-09-11: a top-tier ring term raises a transcript to the
    # top tier, as `tierguard`'s keyword leg does on the drop zone. This route
    # has no guard to stamp "could not check", so an unreadable ring fails
    # CLOSED to the top tier; the signed write reason says which one happened.
    # The ring is read through its host-private pin (F21), so a term the live
    # ring has lost still raises.
    from .tierguard_ring_pin import pinned_top_tier_term, ring_why

    ring = pinned_top_tier_term(text, vault)
    trusted = TIERS[-1] if ring.term else trusted  # also when the level is that high for another reason
    if (ring.term or ring.errors) and _rank(classification) < _rank(TIERS[-1]):
        raised_why = (f"; raised {classification} -> {TIERS[-1]}: "
                      + (ring_why(ring, f"overlay keyword {ring.term!r}") if ring.term else
                         f"overlay keyword ring unreadable ({', '.join(ring.errors)})"))
        classification = TIERS[-1]
    body_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    lang = language or detect_language(path.name)
    meta = _transcript_meta(
        slug=slug, today=today, origin=origin, body_sha=body_sha,
        classification=classification, language=lang, document_date=document_date,
    ) | injection_scan.assessment_meta(verdict)
    note_rel = f"raw/{slug}.md"
    note_path = vault / note_rel
    existing = _existing_note_result(
        core, trusted=trusted, label=declared, note_path=note_path, body_sha=body_sha, slug=slug, path=path,
        original_sha=original_sha, vault=vault, manifest=manifest,
    )
    if existing is not None:
        return existing
    content = _pipeline._build_frontmatter(meta, text)
    core.write_note(
        note_rel, content,
        reason=f"ingest-transcript {path.name} -> raw/{slug}.md (origin={origin}){raised_why}",
        subtree="raw",
    )
    manifest[original_sha] = slug
    _pipeline._save_manifest(vault, manifest)
    return {
        "ok": True, "duplicate": False, "id": slug, "note": note_rel,
        "archived": str(archive_path.relative_to(vault)),
        "classification": classification, "origin": origin, "language": lang,
        "file": str(path), "autolink_added": autolink_added,
    }
