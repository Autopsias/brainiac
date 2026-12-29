"""Apply the owner's sheet answers (INT-01, the write half).

The answers ride the marks file the owner already saves off the morning
sheet, land on the consumed-sheets ledger (host-private, the same row that
carries ``feedback_text``), and are applied HERE, on the next night, before
the new questions are drawn. Every action is mechanical and named on the
sheet before the owner answers: an owner-review line, an owner-update
section, a new decision note anchored to its source, a Sources line, or a
commitment event. A skip changes nothing and silences the evidence for
``interview.SUPPRESS_DAYS``.

What was answered is also written as a signed ``raw/`` source at the strictest
tier of the notes it summarizes (SEC-04) and never below Internal (TRUST-01), so
the interview itself is searchable and citable without lowering anything it quotes.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import re
from pathlib import Path
from typing import Any

from .. import interview as _iv
from ..classification import DEFAULT_DENY_TIER, RANK, normalize, rank
from ..frontmatter import parse_text as _parse_text
from ..frontmatter import yaml_scalar as _yaml_scalar
from ..provenance import sanitize_value as _sanitize_value
from .interview_detect import read_note_content_state as _read_note_content_state
from .interview_detect import rel_path as _rel_path
from .interview_names import named_note_ids as _named_note_ids
from .interview_names import normalize_wikilink_id as _normalize_wikilink_id
from .interview_names import plainly_named_ids as _plainly_named_ids

_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_UPDATED_RE = re.compile(r"^updated:.*$", re.M)


# --------------------------------------------------------------------------
# what the owner answered
# --------------------------------------------------------------------------
def pending_answers(vault: Any, state: dict[str, Any]) -> list[dict[str, Any]]:
    """The answers on consumed sheets whose question is still open. The
    newest consumed row wins when a key was answered twice. Without a
    registered host hook there are no sheets to read."""
    from .. import host_hooks as _host_hooks  # noqa: PLC0415

    hooks = _host_hooks.providers_with(
        _host_hooks.load_host_hooks(vault=Path(vault)), "interview_pending_answers",
    )
    out: list[dict[str, Any]] = []
    for provider in hooks:
        got = _host_hooks.call_hook_method(
            provider, "interview_pending_answers", Path(vault), state, default=[],
        )
        if isinstance(got, list):
            out.extend(got)
        elif isinstance(got, dict) and isinstance(got.get("answers"), list):
            out.extend(got["answers"])
    return out


# --------------------------------------------------------------------------
# the mechanical edits
# --------------------------------------------------------------------------
def _bump_updated(text: str, today: _dt.date) -> str:
    if text.startswith("---\n") and _UPDATED_RE.search(text):
        return _UPDATED_RE.sub(f'updated: "{today.isoformat()}"', text, count=1)
    return text


def _interview_writer_lock(core: Any, *, verb: str) -> Any:
    """Return ``vault_writer_lock`` for real host cores, else a no-op context."""
    from contextlib import nullcontext  # noqa: PLC0415

    vault = getattr(core, "vault", None)
    audit = getattr(core, "audit", None)
    if (
        isinstance(vault, (str, Path))
        and audit is not None
        and isinstance(getattr(audit, "log_path", None), (str, Path))
    ):
        from ..lock import vault_writer_lock  # noqa: PLC0415

        return vault_writer_lock(Path(vault), verb=verb)
    return nullcontext()


def append_section(core: Any, path: str, heading: str, lines: list[str],
                   today: _dt.date, reason: str, *,
                   base_text: str | None = None,
                   expected_raw_sha: str = "",
                   instead_of: re.Pattern[str] | None = None) -> str:
    """Add ``lines`` under ``heading`` in a brain/ note (creating the heading
    at the end when absent), or put them in place of group 2 of ``instead_of``.
    Bump ``updated``, and commit through ``write_note`` under the writer lock so
    the edit is signed and audited. EVERY interview edit of an existing note passes
    here, so a note that changed after its last signature is refused here."""
    if not path:
        raise ValueError("no note path to edit")
    # The path comes from a VM-writable state.json: only an existing brain/
    # note may be edited, never raw/, .brain/ or anything outside (F34/F48).
    from .._support.containment import contained_in as _contained_in  # noqa: PLC0415
    from ..notes import _read_note_bytes, _UnsafeNote  # noqa: PLC0415
    from ..remediation.folds import sign_reason  # noqa: PLC0415

    vault = Path(core.vault)
    target = vault / path
    if target.is_symlink() or not _contained_in(target, vault / "brain"):
        raise ValueError(f"refusing to edit outside brain/: {path}")
    with _interview_writer_lock(core, verb="interview-edit"):
        try:
            raw = _read_note_bytes(target, vault)
            on_disk = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError, _UnsafeNote) as exc:
            raise ValueError(
                f"interview target {path!r} unreadable before commit: {type(exc).__name__}"
            ) from exc
        if expected_raw_sha and hashlib.sha256(raw).hexdigest() != expected_raw_sha:
            raise ValueError(f"interview target {path!r} changed on disk before commit")
        text = (on_disk.replace("\r\n", "\n").replace("\r", "\n")
                if base_text is None else base_text)
        block = "\n".join(lines)
        marker = f"\n{heading}\n"
        if instead_of:
            text = instead_of.sub(lambda m: f"{m[1]}{block}", text)
        elif marker in text:
            head, tail = text.split(marker, 1)
            text = f"{head}{marker}{block}\n{tail}"
        else:
            text = text.rstrip("\n") + f"\n\n{heading}\n{block}\n"
        text = _bump_updated(text, today)
        core.write_note(path, text, reason=sign_reason(core, path, on_disk, text, reason))
    return path


def _slug(text: str, n: int = 60) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:n].rstrip("-") or "decision"


_WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")


def _authoritative_rel_path(core: Any, raw_path: Any) -> str:
    text = str(raw_path or "").strip()
    if not text:
        return ""
    vault = getattr(core, "vault", None)
    if not isinstance(vault, (str, Path)):
        return text
    return _rel_path(vault, text)


def _verify_decision_row_shape(row: dict[str, Any]) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    """Validate that a decision row's target, evidence, and question all name
    the same source id before querying the authoritative index."""
    target = row.get("target")
    if not isinstance(target, dict):
        raise ValueError("decision row missing target source record")
    src = target.get("id")
    if not isinstance(src, str) or not src.strip():
        raise ValueError("decision row missing target source id")
    evidence = row.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        raise ValueError(f"decision row for {src} missing evidence list")
    for entry in evidence:
        if not isinstance(entry, dict):
            raise ValueError(f"decision row for {src} has malformed evidence entry")
        ev_id = entry.get("id")
        if not isinstance(ev_id, str) or not ev_id.strip():
            raise ValueError(f"decision row for {src} has evidence entry without source id")
        if ev_id != src:
            raise ValueError(
                f"decision target {src!r} does not match evidence source {ev_id!r}"
            )
    cited = {_normalize_wikilink_id(m) for m in _WIKILINK_RE.findall(str(row.get("question") or ""))}
    foreign = sorted(c for c in cited if c and c != src)
    if foreign:
        raise ValueError(
            f"decision question cites source(s) {foreign} differing from target {src!r}"
        )
    return src, target, evidence


def _verify_decision_body_matches(row: dict[str, Any], src: str, body: str) -> None:
    """Confirm cached decision passage and quoted phrase appear in ``body``."""
    norm_body = " ".join(body.split())
    passage = str(row.get("context") or "").strip("… ").strip()
    if passage and " ".join(passage.split()) not in norm_body:
        raise ValueError(
            f"cached interview passage for {src} does not match current source content"
        )
    q = str(row.get("question") or "")
    phrase = q.split('"')[1].strip() if q.count('"') >= 2 else ""
    if phrase and " ".join(phrase.split()).casefold() not in norm_body.casefold():
        raise ValueError(
            f"cached interview phrase for {src} does not match current source content"
        )


def _verify_decision_provenance(
    core: Any, row: dict[str, Any], src: str, rec_path: str, cur_tier: str,
) -> None:
    """Reject stale cached interview passages after a source replacement or
    redaction (PROTECT-01). When ``source_provenance`` is bound, require exact
    digest match and non-weaker current classification; always verify any
    cached passage/phrase against the verified source body when available."""
    content = _read_note_content_state(core, src, rec_path)
    if content["drift"]:
        raise ValueError(
            f"cached interview evidence for {src} is stale: source on disk differs from index"
        )
    prov_map = row.get("source_provenance")
    if "source_provenance" in row:
        if not isinstance(prov_map, dict) or src not in prov_map:
            raise ValueError(f"cached interview provenance missing target {src!r}")
        prov = prov_map[src]
        if not isinstance(prov, dict):
            raise ValueError(f"cached interview provenance for {src} is malformed")
        prov_path = _authoritative_rel_path(core, prov.get("path"))
        if prov_path and rec_path and prov_path != rec_path:
            raise ValueError(
                f"cached interview provenance path {prov_path!r} does not match "
                f"authoritative path {rec_path!r} for {src!r}"
            )
        prov_digest = str(prov.get("digest") or "").strip()
        prov_tier = str(prov.get("classification") or "").strip()
        if not prov_digest or prov_tier not in RANK:
            raise ValueError(f"cached interview provenance for {src} is incomplete")
        if not content["digest"] or content["digest"] != prov_digest:
            raise ValueError(
                f"cached interview evidence for {src} is stale: source digest changed"
            )
        if rank(cur_tier) < rank(prov_tier):
            raise ValueError(
                f"cached interview evidence for {src} was captured under stricter "
                f"classification {prov_tier} than current {cur_tier}"
            )
        if content["body"] is None:
            raise ValueError(
                f"cached interview evidence for {src} cannot be verified: source body unavailable"
            )
    if content["body"] is not None:
        _verify_decision_body_matches(row, src, content["body"])


def _verify_decision_row(core: Any, row: dict[str, Any]) -> tuple[str, str]:
    """Verify decision target, evidence, and question links against one
    authoritative source record in the index. Fails closed on any mismatch,
    missing source, lookup error, stale provenance, or unrecognized classification."""
    src, target, evidence = _verify_decision_row_shape(row)
    try:
        hit = core.bases_query({"id": src}, k=1)
    except Exception as exc:  # noqa: BLE001 — fail closed on lookup failure
        raise ValueError(
            f"cannot resolve source classification for {src}: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    if not isinstance(hit, list) or not hit or not isinstance(hit[0], dict):
        raise ValueError(
            f"cannot resolve source classification for {src}: source not found in index"
        )
    rec = hit[0]
    if rec.get("id") != src:
        raise ValueError(
            f"cannot resolve source classification for {src}: "
            f"authoritative index returned mismatched id {rec.get('id')!r}"
        )
    rec_path = _authoritative_rel_path(core, rec.get("path"))
    for label, entry in (("target", target), *(("evidence", e) for e in evidence)):
        claimed = _authoritative_rel_path(core, entry.get("path"))
        if rec_path and claimed and claimed != rec_path:
            raise ValueError(
                f"decision {label} path {claimed!r} does not match authoritative "
                f"source path {rec_path!r} for {src!r}"
            )
    raw = rec.get("classification")
    if not isinstance(raw, str) or raw.strip() not in RANK:
        raise ValueError(
            f"cannot resolve source classification for {src}: "
            f"missing or unrecognized classification {raw!r}"
        )
    cur_tier = raw.strip()
    _verify_decision_provenance(core, row, src, rec_path, cur_tier)
    return src, cur_tier


def _read_verified_disk_note(
    core: Any, nid: str, rec_path: str,
) -> tuple[str | None, str, str]:
    """Read an existing note ONCE via contained bytes, checking frontmatter ``id``.

    Returns ``(normalized_text, raw_sha256, content_digest)`` or ``(None, "", "")``
    when the target is absent on disk (non-disk unit mocks).
    """
    vault = getattr(core, "vault", None)
    if not isinstance(vault, (str, Path)) or not rec_path:
        return None, "", ""
    vpath = Path(vault)
    target = vpath / rec_path
    if target.is_symlink():
        raise ValueError(f"interview target {rec_path!r} is a symlink")
    if not target.is_file():
        return None, "", ""
    from ..notes import _read_note_bytes, _UnsafeNote, note_from_text, sha256_text  # noqa: PLC0415

    try:
        raw = _read_note_bytes(target, vpath)
        text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        parsed = note_from_text(text, target, vpath)
    except (OSError, UnicodeDecodeError, _UnsafeNote) as exc:
        raise ValueError(f"interview target {rec_path!r} unreadable: {type(exc).__name__}") from exc
    if parsed is not None and parsed.id != nid:
        raise ValueError(
            f"interview target {rec_path!r} belongs to {parsed.id!r}, not {nid!r}"
        )
    return text, hashlib.sha256(raw).hexdigest(), sha256_text(text)


def _check_index_drift(core: Any, nid: str, disk_digest: str) -> str:
    """Verify ``disk_digest`` against ``notes.content_hash`` when an index exists."""
    import sqlite3  # noqa: PLC0415

    index = getattr(core, "index", None)
    conn = getattr(index, "conn", None) if index is not None else None
    if not isinstance(conn, sqlite3.Connection):
        return disk_digest
    try:
        row = conn.execute(
            "SELECT content_hash FROM notes WHERE id=? LIMIT 1", (nid,),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        if "no such column" in msg or "no such table" in msg:
            return disk_digest
        raise ValueError(f"interview target {nid} cannot be verified against index") from exc
    except Exception as exc:  # noqa: BLE001 — fail closed on DB error
        raise ValueError(f"interview target {nid} cannot be verified against index") from exc
    idx_digest = str(row[0] or "") if row else ""
    if not row or not idx_digest or not disk_digest or disk_digest != idx_digest:
        raise ValueError(
            f"interview target {nid} is stale: source on disk differs from index"
        )
    return disk_digest


def _verify_note_provenance(
    core: Any, row: dict[str, Any], nid: str, rec_path: str, cur_tier: str,
) -> tuple[str | None, str]:
    """Reject drifted or provenance-mismatched notes before signing an interview edit.

    Reads the on-disk file ONCE and returns ``(verified_text, raw_sha256)`` so
    the caller transforms the verified buffer without reopening disk.
    """
    verified_text, raw_sha, disk_digest = _read_verified_disk_note(core, nid, rec_path)
    effective_digest = _check_index_drift(core, nid, disk_digest)
    if row.get("shape") in ("tension", "stale"):
        cited = {
            _normalize_wikilink_id(m)
            for m in _WIKILINK_RE.findall(str(row.get("question") or ""))
        }
        if cited and nid not in cited:
            raise ValueError(
                f"interview target {nid!r} is not named in question wikilinks"
            )
    prov_map = row.get("source_provenance")
    if not isinstance(prov_map, dict) or nid not in prov_map:
        raise ValueError(
            f"interview target {nid!r} is missing from bound source_provenance"
        )
    prov = prov_map[nid]
    if not isinstance(prov, dict):
        raise ValueError(f"interview provenance for {nid} is malformed")
    prov_path = _authoritative_rel_path(core, prov.get("path"))
    if prov_path and rec_path and prov_path != rec_path:
        raise ValueError(
            f"interview provenance path {prov_path!r} does not match "
            f"authoritative path {rec_path!r} for {nid!r}"
        )
    prov_digest = str(prov.get("digest") or "").strip()
    prov_tier = str(prov.get("classification") or "").strip()
    if not prov_digest or prov_tier not in RANK:
        raise ValueError(f"interview provenance for {nid} is incomplete")
    if not effective_digest or effective_digest != prov_digest:
        raise ValueError(f"interview target {nid} is stale: source digest changed")
    if cur_tier in RANK and rank(cur_tier) < rank(prov_tier):
        raise ValueError(
            f"interview target {nid} was captured under stricter "
            f"classification {prov_tier} than current {cur_tier}"
        )
    return verified_text, raw_sha


def _verify_brain_edit_target(
    core: Any,
    row: dict[str, Any],
    *,
    target_id: str | None = None,
    claimed_path: str | None = None,
) -> tuple[str, str | None, str]:
    """Resolve and verify an authoritative ``brain/`` target before editing."""
    if target_id is None:
        target = row.get("target")
        if not isinstance(target, dict):
            raise ValueError("interview row missing target record")
        raw_id = target.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise ValueError("interview row missing target id")
        target_id = raw_id.strip()
        claimed_path = _authoritative_rel_path(core, target.get("path"))
    try:
        hit = core.bases_query({"id": target_id}, k=1)
    except Exception as exc:  # noqa: BLE001 — fail closed on lookup failure
        raise ValueError(
            f"cannot verify interview target {target_id}: {type(exc).__name__}: {exc}"
        ) from exc
    if not isinstance(hit, list) or not hit or not isinstance(hit[0], dict):
        raise ValueError(f"interview target {target_id!r} not found in index")
    rec = hit[0]
    if rec.get("id") != target_id:
        raise ValueError(
            f"authoritative index returned mismatched id {rec.get('id')!r} for {target_id!r}"
        )
    rec_path = _authoritative_rel_path(core, rec.get("path"))
    if not rec_path or not rec_path.startswith("brain/"):
        raise ValueError(f"refusing to edit non-brain interview target: {rec_path!r}")
    if claimed_path and claimed_path != rec_path:
        raise ValueError(
            f"interview target path {claimed_path!r} does not match authoritative "
            f"path {rec_path!r} for {target_id!r}"
        )
    cur_tier = str(rec.get("classification") or "").strip()
    verified_text, raw_sha = _verify_note_provenance(core, row, target_id, rec_path, cur_tier)
    return rec_path, verified_text, raw_sha


def _decision_candidate_taken(core: Any, candidate: str) -> bool:
    """True when ``candidate`` collides with an existing file, id, signed note, or floor."""
    import sqlite3  # noqa: PLC0415

    rel = f"brain/resources/{candidate}.md"
    vault = getattr(core, "vault", None)
    if isinstance(vault, (str, Path)):
        dest = Path(vault) / rel
        if dest.exists() or dest.is_symlink():
            return True
    index = getattr(core, "index", None)
    conn = getattr(index, "conn", None) if index is not None else None
    if index is not None and isinstance(conn, sqlite3.Connection):
        try:
            if isinstance(index.get(candidate), dict):
                return True
            from ..index_stages.floors import load_classification_floors  # noqa: PLC0415

            by_id, by_path = load_classification_floors(conn)
            if candidate in by_id or rel in by_path:
                return True
        except Exception:  # noqa: BLE001 — fail closed on unreadable index
            return True
    audit = getattr(core, "audit", None)
    if audit is not None and isinstance(getattr(audit, "log_path", None), (str, Path)):
        from ..drafts.update import unindexed_signed_id_exists  # noqa: PLC0415

        if unindexed_signed_id_exists(core, candidate):
            return True
    return False


def _unique_decision_stem(core: Any, base_stem: str) -> tuple[str, str]:
    """Allocate a non-colliding decision note stem/path under ``brain/resources/``."""
    if not _decision_candidate_taken(core, base_stem):
        return base_stem, f"brain/resources/{base_stem}.md"
    for suffix in range(2, 1000):
        candidate = f"{base_stem}-{suffix}"
        if not _decision_candidate_taken(core, candidate):
            return candidate, f"brain/resources/{candidate}.md"
    raise ValueError(f"cannot allocate unique decision note path for {base_stem!r}")


def write_decision_note(core: Any, row: dict[str, Any], note: str,
                        today: _dt.date) -> str:
    """A decision note from a source that carried decision language, in the
    kernel template's shape, anchored to the source (TMP-05)."""
    with _interview_writer_lock(core, verb="interview-decision"):
        src, _ = _verify_decision_row(core, row)
        # Evidence comes from a VM-writable state.json: never let it add YAML keys.
        src_yaml = _yaml_scalar(f"[[{src}]]")
        doc_date = str(row["evidence"][0].get("date") or "")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", doc_date):
            doc_date = today.isoformat()
        phrase = row["question"].split('"')[1] if row["question"].count('"') >= 2 else ""
        # 2026-09-13/15: an empty note titled the note from the bare quote
        # ("approved on 2", "formally approved"); the passage says what it was.
        passage = str(row.get("context") or "").strip("… ")
        title = (note.strip().splitlines()[0] if note.strip()
                 else passage or phrase or src)
        if len(title) > 120:
            title = title[:120].rsplit(" ", 1)[0]
        # The title sits inside a double-quoted YAML scalar; a quote in the
        # passage (a quoted procedure name) would end it early.
        title = re.sub(r'["\\]', "'", " ".join(title.split()))
        # The owner's words may name a stricter note than the source (SEC-04), and
        # a source file must state its own id before its label counts.
        cls = _record_tier(core, [{"row": row, "note": note}], f"{note}\n{passage}\n{phrase}")
        base_stem = f"decision-{today.isoformat()}-{_slug(title)}"
        stem, rel = _unique_decision_stem(core, base_stem)
        body = "\n".join([
            "---", f'id: "{stem}"', f'title: "Decision - {title}"', "type: decision",
            f"classification: {_yaml_scalar(cls)}", f'created: "{today.isoformat()}"',
            f'updated: "{today.isoformat()}"', "tags: []",
            f'document_date: "{doc_date}"',
            f'effective_date: "{today.isoformat()}"', 'context: ""', 'project: ""',
            "stakeholders: []", f"source: {src_yaml}", "related: []", "---", "",
            f"# Decision - {title}", "", "## Context", "",
            f"Recorded from [[{src}]], which carries the decision language "
            f"\"{phrase}\"; confirmed by the owner on {today.isoformat()} "
            "(owner interview).", "", "## Decision", "",
            note.strip() or passage or phrase or "See the source.", "", "## Rationale", "",
            "See [[" + src + "]].", "", "## Consequences", "", "", "",
        ])
        core.write_note(rel, body, reason=f"owner interview {today.isoformat()}")
    return rel


def _ev_links(row: dict[str, Any]) -> str:
    return ", ".join(f"[[{e['id']}]] ({e.get('date')})" for e in row["evidence"])


def _fits_label(core: Any, entries: list[dict[str, Any]], lines: list[str],
                target_text: str | None, verified: dict[str, str]) -> bool:
    """False when ``lines`` need a stricter label than the note they would be
    written into: its readers must not get what the record hides (SEC-04)."""
    label = _parse_text(target_text or "")[0].get("classification")
    return rank(_record_tier(core, entries, "\n".join(lines), verified)) <= rank(label)


def _own_label(row: dict[str, Any], target_text: str | None) -> dict[str, str]:
    """The edit target's label, from the buffer its digest check already verified."""
    return {row["target"]["id"].strip():
            _parse_text(target_text or "")[0].get("classification") or ""}


def _kept_apart(today: _dt.date) -> str:
    """What the note says until its record exists: it names no record (TRUST-01)."""
    return f"The details of {today} are kept apart, under a stricter label."


def _name_record(core: Any, row: dict[str, Any], day: _dt.date, today: _dt.date) -> None:
    """The record of ``day`` exists now: let the note that waits for it name it.
    Only the whole lines that this module wrote change, never a quotation of one."""
    waits = re.compile(rf"^(- {day}: stands as decided \(owner interview\)\. |The owner says this "
                       r"changed\. |The owner marked this note outdated\. )"
                       rf"({re.escape(_kept_apart(day))})$", re.M)
    nid = str(row["target"]["id"]).strip()
    with _interview_writer_lock(core, verb="interview-record-name"):
        known = _indexed_source_with_tier(core, nid)
        text, raw_sha, _ = _read_verified_disk_note(core, nid, known[1] if known else "")
        if not known or not waits.search(text or ""):
            return
        append_section(
            core, known[1], "",
            [f"The details are in the owner interview record of {day}, under a stricter label."],
            today, f"owner interview {day}: the record exists",
            base_text=text, expected_raw_sha=raw_sha, instead_of=waits)


def _apply_tension(core, row, action, note, today, reason):
    if action not in ("stands", "changed"):
        return None
    with _interview_writer_lock(core, verb="interview-tension"):
        path, verified_text, raw_sha = _verify_brain_edit_target(core, row)
        own = _own_label(row, verified_text)
        if action == "stands":
            lines = [f"- {today}: stands as decided, checked against {_ev_links(row)} "
                     "(owner interview)."]
            if note.strip():
                lines.append(f"  - owner's note: {note.strip()}")
            if not _fits_label(core, [{"row": row, "note": note}], lines, verified_text, own):
                lines = [f"- {today}: stands as decided (owner interview). "
                         f"{_kept_apart(today)}"]
            append_section(
                core, path, "## Owner review", lines, today, reason,
                base_text=verified_text, expected_raw_sha=raw_sha,
            )
            return "owner-review line added: stands"
        body = [f"The owner says this changed after {_ev_links(row)}."]
        if note.strip():
            body.append(note.strip())
        if not _fits_label(core, [{"row": row, "note": note}], body, verified_text, own):
            body = [f"The owner says this changed. {_kept_apart(today)}"]
        append_section(
            core, path, f"## Owner update ({today})", body, today, reason,
            base_text=verified_text, expected_raw_sha=raw_sha,
        )
        return "owner-update section added: changed"


def _apply_decision(core, row, action, note, today, reason):
    if action == "record":
        rel = write_decision_note(core, row, note, today)
        return f"decision note written: {rel}"
    if action == "no":
        return "not a decision (recorded, never asked again)"
    return None


def _apply_confirmed(res: Any) -> bool:
    """True only when a hook explicitly confirmed that the commitment changed."""
    if res is True:
        return True
    if isinstance(res, str):
        return bool(res.strip())
    if isinstance(res, dict):
        if any(res.get(flag) is False for flag in ("updated", "applied", "ok")):
            return False
        return any(res.get(flag) is True for flag in ("updated", "applied", "ok"))
    return False


def _apply_late_via_hooks(core, row, action, note, today, reason, hooks):
    from .. import host_hooks as _host_hooks  # noqa: PLC0415

    outcomes = {
        "done": "commitment completed",
        "dropped": "commitment cancelled",
    }
    if action not in outcomes and action != "reschedule":
        return None
    cid = row["target"]["id"]
    payload: dict[str, Any] = {
        "commitment_id": cid, "note": note, "reason": reason,
        "today": today.isoformat(),
    }
    if action == "reschedule":
        m = _DATE_RE.search(note)
        if not m:
            raise ValueError("no YYYY-MM-DD date in the note; left open")
        payload["due"] = m.group(1)
    for provider in hooks:
        res = _host_hooks.call_hook_method(
            provider, "interview_on_apply", core, action, payload, default=None,
        )
        if _apply_confirmed(res):
            if isinstance(res, str) and res.strip():
                return res.strip()
            if isinstance(res, dict) and isinstance(res.get("line"), str) and res["line"].strip():
                return res["line"].strip()
            return (
                f"commitment moved to {payload['due']}"
                if action == "reschedule"
                else outcomes[action]
            )
    raise ValueError("no host hook confirmed the commitment update; left open")


def _apply_late(core, row, action, note, today, reason):
    from .. import host_hooks as _host_hooks  # noqa: PLC0415

    hooks = _host_hooks.providers_with(
        _host_hooks.load_core_hooks(core), "interview_on_apply",
    )
    if hooks:
        return _apply_late_via_hooks(core, row, action, note, today, reason, hooks)
    raise ValueError("the commitment spine is not installed in this build; left open")


def _indexed_source_with_tier(core: Any, sid: str) -> tuple[str, str, str] | None:
    """Return ``(sanitized_title, rel_path, classification)`` for ``sid`` or None."""
    try:
        hit = (core.bases_query({"id": sid}, k=1) or [None])[0]
    except Exception:  # noqa: BLE001 — fail closed on lookup error
        return None
    if not isinstance(hit, dict) or hit.get("id") != sid:
        return None
    vault = getattr(core, "vault", None)
    raw_path = str(hit.get("path") or "")
    rel = _rel_path(vault, raw_path) if isinstance(vault, (str, Path)) else raw_path
    return (
        _sanitize_value(hit.get("title")) or sid,
        rel,
        str(hit.get("classification") or "").strip(),
    )


def _apply_orphan(core, row, action, note, today, reason):
    if action.startswith("link:"):
        target_id = action[5:]
        with _interview_writer_lock(core, verb="interview-orphan"):
            path, verified_text, raw_sha = _verify_brain_edit_target(
                core, row, target_id=target_id, claimed_path=None,
            )
            src = row["target"]
            # The row's id/title began as a VM-writable lane file's (F42): cite the
            # source only as the host's own index names it, one line and capped.
            known = _indexed_source_with_tier(core, src["id"])
            if known is None:
                raise ValueError("the source is no longer in the index; left open")
            src_title, src_path, src_tier = known
            _verify_note_provenance(core, row, src["id"], src_path, src_tier)
            lines = [f"- [[{src['id']}]] — {src_title} (linked by the owner, {today})"]
            if not _fits_label(core, [], lines, verified_text, {src["id"]: src_tier}):
                return f"recorded only: [[{target_id}]] has a lower label than the source"
            append_section(
                core, path, "## Sources", lines, today, reason,
                base_text=verified_text, expected_raw_sha=raw_sha,
            )
            return f"cited from [[{target_id}]]"
    if action == "noise":
        return "noise (never asked again)"
    return None


def _apply_stale(core, row, action, note, today, reason):
    if action not in ("current", "outdated"):
        return None
    claimed_path = str(row["target"].get("path") or "")
    if not claimed_path.startswith("brain/"):
        # A question drawn before 2026-10-01 may still name a raw/ source,
        # which is never edited; the interview record keeps the answer.
        return f"recorded only: {action} (a source is never edited)"
    with _interview_writer_lock(core, verb="interview-stale"):
        path, verified_text, raw_sha = _verify_brain_edit_target(core, row)
        if action == "current":
            append_section(
                core, path, "## Owner review",
                [f"- {today}: reviewed by the owner, still current."],
                today, reason,
                base_text=verified_text, expected_raw_sha=raw_sha,
            )
            return "owner-review line added: current"
        body = [note.strip() or "The owner marked this note outdated."]
        if not _fits_label(core, [{"row": row, "note": note}], body, verified_text,
                           _own_label(row, verified_text)):
            body = [f"The owner marked this note outdated. {_kept_apart(today)}"]
        append_section(
            core, path, f"## Owner update ({today})", body, today, reason,
            base_text=verified_text, expected_raw_sha=raw_sha,
        )
        return "owner-update section added: outdated"


_APPLY = {"tension": _apply_tension, "decision": _apply_decision,
          "late": _apply_late, "orphan": _apply_orphan, "stale": _apply_stale}


def apply_one(core: Any, row: dict[str, Any], action: str, note: str,
              today: _dt.date) -> str | None:
    """Execute one answer. Returns the applied line, or None for a skip."""
    if action == _iv.SKIP:
        return None
    if action not in {o["action"] for o in row["options"]}:
        raise ValueError("answer is not one of the question's options")
    reason = f"owner interview {today.isoformat()}"
    return _APPLY[row["shape"]](core, row, action, note, today, reason)


# --------------------------------------------------------------------------
# the record — the interview itself becomes a raw/ source
# --------------------------------------------------------------------------
def record_text(entries: list[dict[str, Any]], today: _dt.date) -> str:
    """The body only: ``_drop_record`` adds the one frontmatter block."""
    parts = [f"# Owner interview — {today.isoformat()}", "",
             f"Interview: brain-interview · Questions answered: {len(entries)}",
             ""]
    for i, e in enumerate(entries, 1):
        r = e["row"]
        parts += [f"## Q{i} · {r['shape']} · [[{r['target']['id']}]]",
                  f"**Asked:** {r['question']}",
                  f"**Evidence:** {_ev_links(r)}",
                  f"**Answer:** {e['label']}"]
        if e["note"].strip():
            parts.append(f"**Note (verbatim):** {e['note'].strip()}")
        parts += [f"**Applied:** {e['line']}", ""]
    return "\n".join(parts)


def _entry_note_ids(entry: dict[str, Any]) -> set[str]:
    """The notes behind an answered entry that its record text may not name:
    target, evidence, link options, bound sources and the quoted context."""
    row = entry["row"]
    ids = {str(row["target"].get("id") or "")}
    ids.update(str(e.get("id") or "") for e in row["evidence"])
    ids.update(o["action"][5:].strip() for o in row["options"]
               if o["action"].startswith("link:"))
    ids.update(row.get("source_provenance") or {})
    ids.update(_named_note_ids(f"{row.get('context') or ''}\n{row.get('question') or ''}"))
    return ids


def _note_tier(core: Any, nid: str) -> str:
    """The stricter of a note's indexed and on-disk label; MNPI when either is
    missing, unknown or unreadable, or the file does not itself state this id."""
    if not nid:
        return DEFAULT_DENY_TIER
    try:
        known = _indexed_source_with_tier(core, nid)
        if known is None:
            return DEFAULT_DENY_TIER
        meta = _parse_text(_read_verified_disk_note(core, nid, known[1])[0] or "")[0]
    except Exception:  # noqa: BLE001 — a note that cannot be inspected has no known tier
        return DEFAULT_DENY_TIER
    # The parser falls back to the file name, which proves nothing about the content.
    if str(meta.get("id") or "") != nid:
        return DEFAULT_DENY_TIER
    return max(normalize(known[2]), normalize(meta.get("classification")), key=rank)


def _record_tier(core: Any, entries: list[dict[str, Any]], text: str,
                 verified: dict[str, str] | None = None) -> str:
    """The strictest tier among every note that ``text`` links, that the owner's words
    (``note``) name without a link or that the answers rest on, the tiers bound when the
    questions were drawn, and the owner's top-tier keyword ring (SEC-04). ``verified`` holds labels the caller already checked."""
    from ..ingest.tierguard_ring_pin import pinned_top_tier_term  # noqa: PLC0415

    ring = pinned_top_tier_term(text, core.vault)
    if ring.term or ring.errors:
        return DEFAULT_DENY_TIER
    said = "\n".join(e.get("note") or "" for e in entries)
    named = _named_note_ids(text) | _plainly_named_ids(core, said)
    verified = verified or {}
    tiers = [normalize(verified[nid]) if nid in verified else _note_tier(core, nid)
             for nid in sorted(named.union(*map(_entry_note_ids, entries)))]
    tiers += [normalize(p.get("classification") if isinstance(p, dict) else None)
              for e in entries for p in (e["row"].get("source_provenance") or {}).values()]
    return max(tiers + [normalize(e["floor"]) for e in entries if "floor" in e], key=rank, default=DEFAULT_DENY_TIER)


def _scan_hidden(text: str) -> dict[str, Any]:
    """The drop zone's hidden-instruction check (SEC-05), which a direct write
    does not pass through. Raises on a concealed instruction."""
    from ..security import injection_scan  # noqa: PLC0415

    verdict = injection_scan.scan(text)
    if injection_scan.should_quarantine(verdict):
        markers = ", ".join(sorted({str(m.get("marker")) for m in verdict["concealment"]}))
        raise ValueError(f"{injection_scan.QUARANTINE_REASON}: {markers}")
    return injection_scan.assessment_meta(verdict)


def _drop_record(core: Any, entries: list[dict[str, Any]], today: _dt.date) -> dict[str, Any]:
    """Sign the interview record into ``raw/`` at its own tier, at least Internal: it
    holds the owner's own words. It never passes through ``inbox/``."""
    from ..ingest.pipeline_common import _build_frontmatter  # noqa: PLC0415

    text = record_text(entries, today)
    assessment = _scan_hidden(text)
    with _interview_writer_lock(core, verb="interview-record"):
        # raw/ is immutable: a second record in the same second takes the next free one.
        when = _dt.datetime.now()
        while True:
            nid = f"{today}-owner-interview-{today}-{when:%H%M%S}"
            dest = Path(core.vault) / "raw" / f"{nid}.md"
            if not (dest.exists() or dest.is_symlink()):
                break
            when += _dt.timedelta(seconds=1)
        tier = max("Internal", _record_tier(core, entries, text), key=rank)
        for e in entries:  # a failed write keeps this label for the retry
            e["floor"] = tier
        meta = {
            "id": nid, "type": "source",
            "classification": tier,
            "captured": today.isoformat(), "origin": "owner-interview",
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "immutable": True, **assessment,
        }
        core.write_note(f"raw/{nid}.md", _build_frontmatter(meta, text),
                        reason=f"owner interview {today.isoformat()}", subtree="raw")
    return {"ingested": 1, "quarantined": 0}


def _settle(core: Any, state: dict[str, Any], row: dict[str, Any], action: str,
            note: str, today: _dt.date) -> dict[str, Any] | None:
    """Apply one answer to one open row and close it in ``state``. Raises when
    the action fails, leaving the row open."""
    label = next((o["label"] for o in row["options"] if o["action"] == action),
                 action)
    if action != _iv.SKIP:  # before the answer reaches any note or commitment
        _scan_hidden(record_text([{"row": row, "label": label, "note": note, "line": ""}], today))
    line = apply_one(core, row, action, note, today)
    row["answer"], row["note"] = action, note
    row["closed_on"] = today.isoformat()
    if line is None:
        row["status"] = _iv.SKIPPED
        return None
    row["status"] = _iv.ANSWERED
    state["last_answer_on"] = today.isoformat()
    state["applied"].append({
        "date": today.isoformat(), "key": row["key"],
        "line": f"{row['target'].get('title') or row['target']['id']}: {line}",
        "unrecorded": {"label": label, "line": line}})  # until _finish writes it
    state["applied"] = [a for a in state["applied"][:-20] if not isinstance(a, dict) or {"unrecorded", "unnamed"} & set(a)] + state["applied"][-20:]
    return {"row": row, "label": label, "note": note, "line": line}


def _write_records(core: Any, state: dict, applied: list, failed: list, today: _dt.date) -> dict:  # new, then marked
    keyed = [[x for x in state[n] if isinstance(x, dict) and isinstance(x.get("key"), str)] for n in ("rows", "applied")]
    rows = {r["key"]: r for r in keyed[0]}
    marked = {a["key"]: a for a in keyed[1] if "unrecorded" in a}
    groups = ([applied] if applied else []) + [[a] for k, a in marked.items() if k not in {e["row"]["key"] for e in applied}]
    written = 0
    for group in groups:  # grows when a refused record is split
        entries: list[dict[str, Any]] = []
        day = today
        try:
            entries = [{"floor": None, **e["unrecorded"], "row": (r := rows[e["key"]]), "note": r["note"]} if "unrecorded" in e else e for e in group]
            if "unrecorded" in group[0]:
                day = _dt.date.fromisoformat(group[0]["date"])  # the date the note names
            _drop_record(core, entries, day)
        except Exception as exc:  # noqa: BLE001 — the answers are applied; report the lost record
            if len(group) > 1 and isinstance(exc, ValueError):
                groups.extend([e] for e in group)  # each passed the check alone
                continue
            failed.append(f"record: {type(exc).__name__}: {exc}")
            for e in [e for e in entries if e["row"]["key"] in marked]:  # no floor rates MNPI
                marked[e["row"]["key"]]["unrecorded"]["floor"] = e.get("floor")
            continue
        written += 1
        for a in [a for a in keyed[1] if a["key"] in {e["row"]["key"] for e in entries}]:
            a.pop("unrecorded", None)
            if rows[a["key"]]["shape"] in ("tension", "stale"):
                a["unnamed"] = True  # until the note names the record: a refused name is tried again
    for a in [a for a in keyed[1] if "unnamed" in a]:
        try:  # a note names its records of one day together, when none of them still waits
            row = rows[a["key"]]
            if not any("unrecorded" in b and b.get("date") == a["date"] and b["key"] in rows
                       and rows[b["key"]]["target"]["id"] == row["target"]["id"] for b in keyed[1]):
                _name_record(core, row, _dt.date.fromisoformat(a["date"]), today)
                del a["unnamed"]
        except Exception as exc:  # noqa: BLE001 — the note stays true without the name; report it
            failed.append(f"note: {type(exc).__name__}: {exc}")
    return {"ingested": written, "quarantined": 0} if written else {}


def _finish(core: Any, state: dict[str, Any], applied: list[dict[str, Any]],
            skipped: int, failed: list[str], today: _dt.date) -> dict[str, Any]:
    try:
        record = _write_records(core, state, applied, failed, today)
    finally:  # the answers are applied: save that whatever the record step raised
        _iv.write_state(core.vault, state)
    return {"date": today.isoformat(), "applied": len(applied), "skipped": skipped, "failed": failed, "record": record,
            "lines": [e["line"] for e in applied], "line_keys": [e["row"]["key"] for e in applied]}


def apply_answers(core: Any, today: _dt.date | None = None, *,
                  verify_row: Any = None) -> dict[str, Any]:
    """Apply every pending answer, close its question, capture the record.
    A failing action closes nothing: the question stays open and the line
    says why, so the next sheet shows it again rather than losing it."""
    today = today or _dt.date.today()
    state = _iv.read_state(core.vault)
    applied: list[dict[str, Any]] = []
    failed: list[str] = []
    skipped = 0
    rows = {r["key"]: r for r in _iv.open_rows(state)}
    for a in pending_answers(core.vault, state):
        try:
            row = rows[a["key"]]
            if verify_row is not None and a["action"] != _iv.SKIP and not verify_row(row):
                raise ValueError("interview target failed verification against authoritative sources")
            entry = _settle(core, state, row, a["action"], a["note"], today)
        except Exception as exc:  # noqa: BLE001 — one bad answer must not stop the others
            failed.append(f"{a['key']}: {type(exc).__name__}: {exc}")
            continue
        if entry is None:
            skipped += 1
        else:
            applied.append(entry)
    return _finish(core, state, applied, skipped, failed, today)


def apply_answer(core: Any, key: str, action: str, note: str = "",
                 today: _dt.date | None = None) -> dict[str, Any]:
    """One answer given in a session rather than on the sheet (the
    `/brain-grill` fallback and `brain interview --answer`). Same path, same
    record, applied now."""
    today = today or _dt.date.today()
    state = _iv.read_state(core.vault)
    row = next((r for r in _iv.open_rows(state) if r["key"] == key), None)
    if row is None:
        raise ValueError(f"no open interview question with key {key}")
    entry = _settle(core, state, row, action, note, today)
    return _finish(core, state, [entry] if entry else [], 0 if entry else 1, [], today)


__all__ = ["pending_answers", "append_section", "write_decision_note",
           "apply_one", "record_text", "apply_answers", "apply_answer"]
