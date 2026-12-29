"""The five detectors behind the owner-interview lane (INT-01, `interview`).

Every detector is a signal the vault ALREADY computes for another purpose —
the dossier's tensions, the decision-capture scan, the commitment radar, the
linking lane's worklist, curation's revisit sample — turned into one
decidable question each. A detector yields rows lazily, so an expensive one
(only `dossier` needs the embedder) runs only as far as the day's budget asks.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

from .. import classification as _cls
from .. import config
from .._support.containment import contained_in as _contained_in
from .._support.regular_file import read_regular_text
from ..atomic_temp import atomic_temp_path
from ..notes import _vault_root_id, read_note_text_safe
from ..notes import sha256_text as _sha256_text
from ..retrieval.review_relevance import (
    RELATION_RANK,
    _norm_text,
    _read_note_safe,
    classify_tension, NoteCache,
    review_relevance_enabled,
)
from ..frontmatter import normalize_identity, parse_text
from ..interview import (EXPIRE_DAYS, OPTIONS, SKIP, OPEN, blocked, is_loop_id,
                        note_excerpt, question_key, state_path)
from ..provenance import sanitize_value

_FRONTMATTER_RE = re.compile(r"\A---\n.*?\n---\n", re.S)

HELD_BACK_FILENAME = "held-back-reviews.json"

#: COS mail-thread records: the bulk of `brain/resources/` and never the
#: note an orphan "belongs with".
_MAIL_RECORD_PREFIX = "cosbridge-"


def rel_path(vault: Any, path: str) -> str:
    """A hit's path as the vault-relative form `write_note` takes; an absolute
    path outside the vault comes back unchanged (and later refused there)."""
    if not path:
        return ""
    p = Path(path)
    if p.is_absolute():
        try:
            return p.resolve().relative_to(Path(vault).resolve()).as_posix()
        except ValueError:
            return str(path)
    return str(path)


def _index_conn(core: Any) -> Any:
    import sqlite3  # noqa: PLC0415

    index = getattr(core, "index", None)
    conn = getattr(index, "conn", None) if index is not None else None
    return conn if isinstance(conn, sqlite3.Connection) else None


def read_note_content_state(core: Any, note_id: str, rel_p: str = "") -> dict[str, Any]:
    """Read authoritative content digest and body for ``note_id`` from disk
    and/or the host index, flagging any drift between the two."""
    disk_digest = ""
    disk_body: str | None = None
    vault = getattr(core, "vault", None)
    if isinstance(vault, (str, Path)) and rel_p:
        vpath = Path(vault)
        target = vpath / rel_p
        if any(_contained_in(target, vpath / z) for z in ("brain", "raw")) and target.is_file():
            try:
                raw_text = read_regular_text(target)
                disk_digest = _sha256_text(raw_text)
                disk_body = _FRONTMATTER_RE.sub("", raw_text, count=1)
            except (OSError, UnicodeDecodeError):
                pass
    idx_digest = ""
    idx_body: str | None = None
    has_index = False
    indexed = False
    conn = _index_conn(core)
    if conn is not None:
        try:
            row = conn.execute(
                "SELECT content_hash, body FROM notes WHERE id=? LIMIT 1",
                (note_id,),
            ).fetchone()
            has_index = True
            if row:
                indexed = True
                idx_digest = str(row[0] or "")
                idx_body = str(row[1] or "")
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if "no such column" not in msg and "no such table" not in msg:
                has_index = True  # real DB error -> fail closed (drift=True)
        except Exception:  # noqa: BLE001 — real DB error fails closed
            has_index = True
    if has_index:
        drift = (
            not indexed
            or not idx_digest
            or not disk_digest
            or disk_digest != idx_digest
        )
    else:
        drift = False
    return {
        "digest": disk_digest or idx_digest,
        "body": disk_body if disk_body is not None else idx_body,
        "drift": drift,
        "has_index": has_index,
        "indexed": indexed,
    }


def _verified_excerpt(state: dict[str, Any] | None, n: int = 300) -> str:
    """Format an excerpt strictly from a verified content state (never reopens disk)."""
    if not state or state.get("drift") or state.get("body") is None:
        return ""
    return re.sub(r"\s+", " ", str(state["body"])).strip()[:n]


def verify_sources(
    core: Any, note_ids: list[str],
) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, Any]]] | None:
    """Verify every required source id against the index and disk, returning
    ``(provenance_map, content_states)`` or ``None`` if any required source
    fails verification (lookup error, missing record, drift, or blank digest)."""
    prov: dict[str, dict[str, str]] = {}
    states: dict[str, dict[str, Any]] = {}
    strict_index = _index_conn(core) is not None
    seen: set[str] = set()
    for nid in note_ids:
        if not nid or nid in seen:
            continue
        seen.add(nid)
        try:
            hits = core.bases_query({"id": nid}, k=1)
        except Exception:  # noqa: BLE001 — fail closed on lookup failure
            return None
        rec = hits[0] if isinstance(hits, list) and hits and isinstance(hits[0], dict) else None
        if rec is None or rec.get("id") != nid:
            if strict_index:
                return None
            continue
        rp = rel_path(core.vault, str(rec.get("path") or "")) if getattr(core, "vault", None) else str(rec.get("path") or "")
        state = read_note_content_state(core, nid, rp)
        if state["drift"]:
            return None
        if strict_index and not state["digest"]:
            return None
        states[nid] = state
        if state["digest"]:
            prov[nid] = {
                "path": rp,
                "digest": state["digest"],
                "classification": _cls.normalize(rec.get("classification")),
            }
    return prov, states


def build_source_provenance(core: Any, note_ids: list[str]) -> dict[str, dict[str, str]] | None:
    """Bind each required note ID to its verified source path, content
    digest, and classification at row-generation time; returns None on any
    verification failure so callers reject drifted or unverified rows."""
    verified = verify_sources(core, note_ids)
    return verified[0] if verified is not None else None


def _row(shape: str, *, evidence: list[dict[str, str]], target: dict[str, str],
         question: str, change: str, today: _dt.date,
         options: list[tuple[str, str]] | None = None,
         context: str = "",
         source_provenance: dict[str, dict[str, str]] | None = None) -> dict[str, Any]:
    opts = options if options is not None else OPTIONS[shape]
    row: dict[str, Any] = {
        "key": question_key(shape, [e["id"] for e in evidence]),
        "shape": shape, "asked_on": today.isoformat(),
        "expires_on": (today + _dt.timedelta(days=EXPIRE_DAYS)).isoformat(),
        "question": question, "evidence": evidence, "context": context,
        "options": [{"action": a, "label": lbl} for a, lbl in opts],
        "default": SKIP, "target": target, "change": change,
        "answer": "", "note": "", "status": OPEN,
    }
    if source_provenance:
        row["source_provenance"] = source_provenance
    return row


def note_path(core: Any, note_id: str) -> str:
    try:
        hits = core.bases_query({"id": note_id}, k=1)
    except Exception:  # noqa: BLE001 — a detector never kills the lane
        return ""
    return rel_path(core.vault, str(hits[0].get("path") or "")) if hits else ""


def indexed_source(core: Any, sid: str) -> tuple[str, str] | None:
    """``(title, vault-relative path)`` of source ``sid`` as the HOST's index
    holds it, or None when the index has no such note (F42).

    The lane file is on the mount a Cowork VM writes: it may NOMINATE an id,
    but its title and path are never copied into a row, because a row's text
    reaches the sheet, the interview record and a signed `## Sources` line
    under the owner's name. Whatever the index holds is one line and capped."""
    try:
        hit = (core.bases_query({"id": sid}, k=1) or [None])[0]
    except Exception:  # noqa: BLE001 — a detector never kills the lane
        return None
    if hit is None:
        return None
    return (sanitize_value(hit.get("title")) or sid,
            rel_path(core.vault, str(hit.get("path") or "")))


def read_held_back_reviews(vault: Any) -> dict[str, Any]:
    """Read the latest host-private held-back review counts (no note content)."""
    empty = {"date": "", "total": 0, "by_reason": {}, "rule_active": review_relevance_enabled()}
    try:
        p = state_path(vault).parent / HELD_BACK_FILENAME
    except (config.HostPathUnsafe, OSError, TypeError):
        return empty
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(data, dict) or not isinstance(data.get("by_reason"), dict):
        return empty
    return {
        "date": str(data.get("date") or ""),
        "total": int(data.get("total") or 0),
        "by_reason": {str(k): int(v) for k, v in data["by_reason"].items()},
        "rule_active": bool(data.get("rule_active", True)),
    }


def _record_held_back_reviews(
    vault: Any,
    state: dict[str, Any],
    today: _dt.date,
    by_reason: dict[str, int],
    *,
    rule_active: bool,
) -> dict[str, Any]:
    """Record held-back review counts in state and host-private storage (no note content)."""
    clean_reasons = {str(k): int(v) for k, v in sorted(by_reason.items()) if int(v) > 0}
    summary = {
        "date": today.isoformat(),
        "total": sum(clean_reasons.values()),
        "by_reason": clean_reasons,
        "rule_active": rule_active,
    }
    state["held_back_reviews"] = summary
    if not vault:
        return summary
    try:
        p = state_path(vault).parent / HELD_BACK_FILENAME
        p.parent.mkdir(parents=True, exist_ok=True)
        config.secure_file_permissions(p.parent, 0o700)
        tmp = atomic_temp_path(p)
        tmp.write_text(json.dumps(summary, sort_keys=True, indent=1) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    except (config.HostPathUnsafe, OSError, TypeError):
        pass
    return summary


def _dedup_tensions(
    core: Any,
    tensions: list[dict[str, Any]],
    sources_by_id: dict[str, dict[str, Any]],
    note_cache: dict[str, tuple[dict[str, Any], str]],
    *,
    dedup_body: bool,
) -> list[dict[str, Any]]:
    """Remove duplicate tension IDs and, when enabled, identical duplicate bodies.

    When deduplicating identical bodies, keep the oldest ``(date, id)`` copy so
    a forwarded duplicate never changes the question key of an answered review,
    while preserving the highest strength across copies.
    """
    seen_ids: set[str] = set()
    unique: list[dict[str, Any]] = []
    for t in tensions:
        tid = str(t.get("id") or "")
        if not tid or tid in seen_ids or is_loop_id(tid):
            continue
        seen_ids.add(tid)
        unique.append(t)
    if not dedup_body:
        return unique
    by_body: dict[str, dict[str, Any]] = {}
    out: list[dict[str, Any]] = []
    for t in unique:
        tid = str(t.get("id") or "")
        spath = str((sources_by_id.get(tid) or {}).get("path") or "") or note_path(core, tid)
        _, body = _read_note_safe(core.vault, spath, note_cache)
        norm_body = _norm_text(body)
        if not norm_body:
            out.append(t)
            continue
        prev = by_body.get(norm_body)
        if prev is None:
            copy = dict(t)
            by_body[norm_body] = copy
            out.append(copy)
            continue
        prev_key = (str(prev.get("date") or ""), str(prev.get("id") or ""))
        cur_key = (str(t.get("date") or ""), tid)
        best_strength = max(int(prev.get("strength") or 0), int(t.get("strength") or 0))
        if cur_key < prev_key:
            prev.clear()
            prev.update(t)
        prev["strength"] = best_strength
    return out


def _annotate_tensions(
    core: Any,
    decision: dict[str, Any],
    d_date: str,
    tensions: list[dict[str, Any]],
    sources_by_id: dict[str, dict[str, Any]],
    note_cache: dict[str, tuple[dict[str, Any], str]],
) -> list[dict[str, Any]]:
    """Attach relation/eligibility when not already supplied by ``core.dossier``."""
    d_meta, d_body = _read_note_safe(core.vault, str(decision.get("path") or ""), note_cache)
    annotated: list[dict[str, Any]] = []
    for t in tensions:
        t_date = str(t.get("date") or "")
        if d_date and t_date and t_date <= d_date:
            continue
        tid = str(t["id"])
        if "relation" in t and "review_eligible" in t:
            annotated.append(dict(t))
            continue
        src = sources_by_id.get(tid) or {"id": tid, "title": ""}
        spath = str(src.get("path") or "") or note_path(core, tid)
        s_meta, s_body = _read_note_safe(core.vault, spath, note_cache)
        if not d_body and not s_body and not str(src.get("title") or ""):
            annotated.append(dict(t, relation="possible_change", review_eligible=True))
            continue
        verdict = classify_tension(
            decision,
            src,
            decision_meta=d_meta,
            decision_body=d_body,
            source_meta=s_meta,
            source_body=s_body,
            query_targets_decision=True, memo=getattr(note_cache, "memo", None),
        )
        annotated.append(dict(t, relation=verdict["relation"],
                              review_eligible=verdict["review_eligible"],
                              strength=verdict["strength"]))
    return annotated


def _dossier_ungraded(core: Any, query: str, k: int = 12) -> dict[str, Any]:
    """Call ``core.dossier`` without decision-support reranking when supported."""
    try:
        return core.dossier(query, k=k, grade_support=False)
    except TypeError:
        return core.dossier(query, k=k)


def _legacy_tension_candidates(
    core: Any,
    state: dict[str, Any],
    today: _dt.date,
    decisions: list[dict[str, Any]],
    limit: int,
):
    """Exact pre-MEMORY-11 date-only detector restored by ``BRAIN_REVIEW_RELEVANCE_DISABLED=1``."""
    swept = 0
    try:
        for d in decisions:
            if swept >= limit:
                return
            did = str(d.get("id") or "")
            if not did or is_loop_id(did) or blocked(state, "", did, today):
                continue
            swept += 1
            sweep = _dossier_ungraded(core, str(d.get("title") or did), k=12)
            titles = {str(s.get("id")): str(s.get("title") or "")
                      for s in sweep.get("sources") or []}
            mine = next((x for x in sweep.get("decisions") or []
                         if str(x.get("id")) == did), None)
            tensions = [t for t in (mine or {}).get("tensions") or []
                        if not is_loop_id(t.get("id"))]
            if not tensions:
                continue
            tensions.sort(key=lambda t: str(t.get("date") or ""), reverse=True)
            evidence = [{"id": str(t["id"]), "date": str(t.get("date") or ""),
                         "title": titles.get(str(t["id"]), "")} for t in tensions[:4]]
            newest = evidence[0]
            when = str((mine or {}).get("date") or d.get("updated") or "")[:10]
            dpath = rel_path(core.vault, str(d.get("path") or ""))
            verified = verify_sources(core, [did] + [e["id"] for e in evidence])
            if verified is None:
                continue
            prov, states = verified
            said = _verified_excerpt(states.get(did), 300)
            against = _verified_excerpt(states.get(newest["id"]), 300)
            context = "\n".join(
                ([f"The decision: {said}"] if said else [])
                + ([f"The newest source ({newest['id']}): {against}"] if against else []))
            yield _row("tension", evidence=evidence, today=today, context=context,
                       source_provenance=prov,
                       target={"id": did, "path": dpath,
                               "title": str(d.get("title") or did)},
                       question=(f"You decided [[{did}]] on {when}: "
                                 f"{d.get('title') or did}. {len(tensions)} newer "
                                 f"source(s) touch it, the latest [[{newest['id']}]] "
                                 f"({newest['date']}). Does the decision still stand?"),
                       change=f"[[{did}]] gets an owner-review line, or an owner-update "
                              "section naming what changed.")
    finally:
        _record_held_back_reviews(core.vault, state, today, {}, rule_active=False)


def _tension_row(
    core: Any,
    d: dict[str, Any],
    did: str,
    when: str,
    evidence: list[dict[str, str]],
    total_eligible: int,
    today: _dt.date,
) -> dict[str, Any] | None:
    lead = evidence[0]
    dpath = rel_path(core.vault, str(d.get("path") or ""))
    verified = verify_sources(core, [did] + [e["id"] for e in evidence])
    if verified is None:
        return None
    prov, states = verified
    said = _verified_excerpt(states.get(did), 300)
    against = _verified_excerpt(states.get(lead["id"]), 300)
    context = "\n".join(
        ([f"The decision: {said}"] if said else [])
        + ([f"The leading source ({lead['id']}): {against}"] if against else []))
    return _row("tension", evidence=evidence, today=today, context=context,
                source_provenance=prov,
                target={"id": did, "path": dpath,
                        "title": str(d.get("title") or did)},
                question=(f"You decided [[{did}]] on {when}: "
                          f"{d.get('title') or did}. {total_eligible} newer "
                          f"source(s) touch it, led by [[{lead['id']}]] "
                          f"({lead['date']}). Does the decision still stand?"),
                change=f"[[{did}]] gets an owner-review line, or an owner-update "
                       "section naming what changed.")


def _tension_candidates(core: Any, state: dict[str, Any], today: _dt.date,
                        limit: int = 2, max_sweeps: int | None = None):
    """Latest decisions with NEWER sources against them (``dossier`` tensions).
    ``limit`` caps yielded questions while ``max_sweeps`` + a rotating cursor
    bounds embedder calls without starving older decisions."""
    decisions = core.bases_query({"type": "decision"}, k=60, latest_only=True)
    decisions.sort(key=lambda d: (str(d.get("updated") or ""), str(d.get("id") or "")), reverse=True)
    if not review_relevance_enabled():
        yield from _legacy_tension_candidates(core, state, today, decisions, limit)
        return
    sweep_cap = max_sweeps if max_sweeps is not None else max(limit * 4, 8)
    start = int(state.get("tension_cursor") or 0) % len(decisions) if decisions else 0
    ordered_decisions = decisions[start:] + decisions[:start] if decisions else []
    yielded = swept = inspected = 0
    by_reason: dict[str, int] = {}
    note_cache = NoteCache()
    try:
        for d in ordered_decisions:
            if yielded >= limit or swept >= sweep_cap:
                return
            inspected += 1
            did = str(d.get("id") or "")
            if not did or is_loop_id(did) or blocked(state, "", did, today):
                continue
            swept += 1
            sweep = _dossier_ungraded(core, str(d.get("title") or did), k=12)
            sources_by_id = {str(s.get("id")): s for s in sweep.get("sources") or [] if s.get("id")}
            titles = {sid: str(s.get("title") or "") for sid, s in sources_by_id.items()}
            mine = next((x for x in sweep.get("decisions") or []
                         if str(x.get("id")) == did), None)
            raw_tensions = _dedup_tensions(
                core, list((mine or {}).get("tensions") or []), sources_by_id,
                note_cache, dedup_body=False,
            )
            if not raw_tensions:
                continue
            when = str((mine or {}).get("date") or d.get("updated") or "")[:10]
            annotated = _annotate_tensions(core, d, when, raw_tensions, sources_by_id, note_cache)
            if not annotated:
                continue
            eligible = [t for t in annotated if t.get("review_eligible")]
            if not eligible:
                primary = min(
                    (str(t.get("relation") or "related_update") for t in annotated),
                    key=lambda r: RELATION_RANK.get(r, 99),
                )
                by_reason[primary] = by_reason.get(primary, 0) + 1
                _record_held_back_reviews(core.vault, state, today, by_reason, rule_active=True)
                continue
            eligible.sort(key=lambda t: str(t.get("date") or ""), reverse=True)
            eligible.sort(key=lambda t: -int(t.get("strength") or 0))
            ordered = _dedup_tensions(
                core, eligible, sources_by_id, note_cache, dedup_body=True,
            )
            evidence = [{"id": str(t["id"]), "date": str(t.get("date") or ""),
                         "title": titles.get(str(t["id"]), "")} for t in ordered[:4]]
            key = question_key("tension", [e["id"] for e in evidence])
            if blocked(state, key, did, today):
                continue
            row = _tension_row(core, d, did, when, evidence, len(ordered), today)
            if row is None:
                continue
            yielded += 1
            yield row
    finally:
        if decisions:
            state["tension_cursor"] = (start + inspected) % len(decisions)
        _record_held_back_reviews(core.vault, state, today, by_reason, rule_active=True)


def _decision_candidates(core: Any, state: dict[str, Any], today: _dt.date):
    """Fresh sources carrying decision language and no decision note (the
    ``decision_capture_scan`` the daily fold already runs)."""
    from .organization import _DECISION_LANGUAGE_RE, decision_capture_scan  # noqa: PLC0415
    for c in decision_capture_scan(core.index.conn, today):
        sid = str(c.get("id") or "")
        if (not sid or is_loop_id(sid)
                or blocked(state, question_key("decision", [sid]), sid, today)):
            continue
        verified = verify_sources(core, [sid])
        if verified is None:
            continue
        prov, states = verified
        verified_body = (states.get(sid) or {}).get("body")
        if verified_body is None:
            continue
        body_text = str(verified_body)
        m = _DECISION_LANGUAGE_RE.search(body_text)
        if not m:
            continue
        phrase = m.group(0).strip()
        start = max(0, m.start() - 80)
        snippet = " ".join((body_text[start:m.end() + 120]).split())
        tpath = (prov.get(sid) or {}).get("path") or note_path(core, sid)
        yield _row("decision", today=today,
                   context=f"…{snippet or phrase}…",
                   source_provenance=prov,
                   evidence=[{"id": sid, "date": str(c.get("date") or ""),
                              "title": sid}],
                   target={"id": sid, "path": tpath, "title": sid},
                   question=(f"[[{sid}]] ({c.get('date')}) says \"{phrase}\" and "
                             "no decision note records it. Is this a decision to "
                             "record?"),
                   change="A new decision note is written from the source and "
                          "your words, anchored to it.")


def _late_commitment_row(core: Any, c: dict[str, Any], today: _dt.date) -> dict[str, Any] | None:
    """Format one raw commitment dict into a ``late`` interview row."""
    cid = str(c.get("id") or "")
    who = str(c.get("counterparty") or "someone")
    owed = (f"you owe {who}" if c.get("direction") == "owed_by_me"
            else f"{who} owes you")
    age = int(float(c.get("age_days") or 0))
    text = re.sub(r"\s+", " ", str(c.get("text") or "")).strip()[:140]
    source_ref = str(c.get("source_ref") or "")
    if source_ref:
        verified = verify_sources(core, [source_ref])
        if verified is None:
            return None
        prov, states = verified
        context = _verified_excerpt(states.get(source_ref), 300)
    else:
        prov, context = None, ""
    return _row("late", today=today, context=context,
                source_provenance=prov,
                evidence=[{"id": cid, "date": str(c.get("due") or "")[:10],
                           "title": text}],
                target={"id": cid, "path": "", "title": text},
                question=(f"A commitment {owed} was due {str(c.get('due'))[:10]} "
                          f"({age} days ago) and is still open: \"{text}\". "
                          "What happened?"),
                change="The commitment is closed, cancelled or moved to the "
                       "date you give.")


def _late_candidates(core: Any, state: dict[str, Any], today: _dt.date):
    """Commitments past their date (the commitment-spine radar). The spine is
    COS's; without it there are none (ADR 0013)."""
    from .. import host_hooks as _host_hooks  # noqa: PLC0415

    hooks = _host_hooks.providers_with(
        _host_hooks.load_core_hooks(core), "interview_late_candidates",
    )
    if hooks:
        collected: list[Any] = []
        for provider in hooks:
            collected = _host_hooks.call_hook_method(
                provider, "interview_late_candidates", Path(core.vault), collected,
                default=collected,
            ) or collected
        for row in collected:
            if not isinstance(row, dict):
                continue
            if "key" in row and isinstance(row.get("target"), dict):
                cid = str(row["target"].get("id") or "")
                key = str(row.get("key") or (question_key("late", [cid]) if cid else ""))
                if (not cid or not key
                        or blocked(state, key, cid, today)
                        or blocked(state, question_key("late", [cid]), cid, today)):
                    continue
                yield row
            else:
                cid = str(row.get("id") or "")
                if not cid or blocked(state, question_key("late", [cid]), cid, today):
                    continue
                built = _late_commitment_row(core, row, today)
                if built is not None:
                    yield built


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", normalize_identity(text))


def _named_targets(vault: Any, sid: str) -> list[tuple[str, str]]:
    """Project and area notes whose title or alias NAMES the orphan's topic.

    THE SEARCH NEVER READ ALIASES (sheet 2026-09-30). A workplan source whose
    id carried its project's name was offered three unrelated topics; the
    owner skipped and typed the project's name, and the project note carried
    exactly that name as an alias yet was not in the search's top 20. A name
    counts when its words, less a leading "project", run in order inside the
    orphan's id."""
    have = " " + " ".join(_words(sid)) + " "
    out: list[tuple[str, str]] = []
    root = Path(vault)
    vault_id = _vault_root_id(root)
    for area in ("projects", "areas"):
        for p in sorted((root / "brain" / area).glob("*.md")):
            text = read_note_text_safe(p, root, vault_id)
            if text is None:
                continue
            meta, _ = parse_text(text)
            for name in [meta.get("title")] + list(meta.get("aliases") or []):
                w = _words(str(name or ""))
                w = w[1:] if w[:1] == ["project"] and len(w) > 1 else w
                if w and f" {' '.join(w)} " in have:
                    hid = str(meta.get("id") or p.stem)
                    out.append((hid, str(meta.get("title") or hid)))
                    break
    return out


def _link_targets(core: Any, query: str, sid: str,
                  limit: int = 3) -> list[tuple[str, str]]:
    """The notes an orphan could belong with: a project or area note that
    NAMES its topic first, then brain-zone notes near it (project or area
    first), never a source and never a mail record."""
    ranked: list[tuple[int, str, str]] = [
        (-1, hid, title) for hid, title in _named_targets(core.vault, sid)
        if hid != sid]
    for i, h in enumerate(core.hybrid_search(query, k=20)):
        hd = h.to_dict() if hasattr(h, "to_dict") else dict(h)
        hid = str(hd.get("id") or "")
        path = rel_path(core.vault, str(hd.get("path") or ""))
        if (not hid or hid == sid or hd.get("type") == "source"
                or not path.startswith("brain/")
                or hid.startswith(_MAIL_RECORD_PREFIX)):
            continue
        tier = 0 if path.startswith(("brain/projects/", "brain/areas/")) else 1
        ranked.append((tier * 100 + i, hid, str(hd.get("title") or hid)))
    ranked.sort()
    first_by_id: dict[str, tuple[int, str, str]] = {}
    for r in ranked:
        first_by_id.setdefault(r[1], r)
    ranked = list(first_by_id.values())
    return [(f"link:{hid}", f"Belongs with: {title[:70]}")
            for _, hid, title in ranked[:limit]]


_ISO_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_SERIES_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}-")
_SERIES_NUMBER = re.compile(r"-\d+$")


def _series(sid: str) -> str:
    """`2026-09-14-safety-environment-week-33` -> `safety-environment-week-#`.

    ONLY A TRAILING NUMBER, so `doc-48367-1-signed` stays its own series: a
    numbered document is not a sibling of another numbered document."""
    return _SERIES_NUMBER.sub("-#", _SERIES_DATE.sub("", sid))


def noise_series(state: dict[str, Any], min_answers: int = 2) -> set[str]:
    """Numbered series the owner has answered `noise` on at least twice.

    Sheet 2026-10-09: ten `noise` answers on weekly HSSEQ reports (weeks 24-32)
    and the lane still asked weeks 33, 34 and 36, because each answer silenced
    one source and a new week arrives every week. Two answers, not one, so a
    single noise answer never hides a sibling the owner has not seen."""
    counts: dict[str, int] = {}
    for r in state["rows"]:
        if (r.get("shape") == "orphan" and r.get("answer") == "noise"
                and _SERIES_NUMBER.search(str((r.get("target") or {}).get("id") or ""))):
            key = _series(str(r["target"]["id"]))
            counts[key] = counts.get(key, 0) + 1
    return {k for k, n in counts.items() if n >= min_answers}


def _verify_orphan_links(core: Any, links: list[Any], prov: dict[str, Any]) -> list[Any]:
    verified_links: list[Any] = []
    for opt in links:
        act = str(opt[0] if isinstance(opt, tuple) else opt.get("action") or "")
        if act.startswith("link:"):
            hid = act[5:].strip()
            lv = verify_sources(core, [hid]) if hid else None
            if lv is None:
                continue
            prov.update(lv[0])
        verified_links.append(opt)
    return verified_links


def _orphan_candidates(core: Any, state: dict[str, Any], today: _dt.date,
                       per_night: int = 3, max_searches: int = 10):
    """Sources nothing cites, from the linking lane's own worklist, with the
    nearest notes offered as the places they could belong.

    ``per_night`` counts QUESTIONS, ``max_searches`` bounds the searches. Until
    2026-09-26 one counter did both, so the lane's first three notes, which had
    nowhere to link, spent the budget every night and the lane asked nothing
    from 2026-09-23 on while notes 7 and 8 each had three places to go."""
    from ..invariants.coverage import LINK_LANE_RELPATH  # noqa: PLC0415
    try:
        lane = json.loads(read_regular_text(Path(core.vault) / LINK_LANE_RELPATH))
    except (OSError, ValueError):
        return
    yielded = searched = 0
    silenced = noise_series(state)
    for c in lane.get("candidates") or []:
        if yielded >= per_night or searched >= max_searches:
            return
        sid = str(c.get("id") or "")
        if not sid or blocked(state, question_key("orphan", [sid]), sid, today):
            continue
        if _series(sid) in silenced:
            continue
        searched += 1
        known = indexed_source(core, sid)
        if known is None:
            continue
        title, path = known
        created = str(c.get("created") or "")[:10]
        if not _ISO_DAY.fullmatch(created):
            created = ""
        verified = verify_sources(core, [sid])
        if verified is None:
            continue
        prov, states = verified
        excerpt = _verified_excerpt(states.get(sid), 300)
        query = (title + " " + excerpt[:200]).strip()
        links = _link_targets(core, query, sid)
        verified_links = _verify_orphan_links(core, links, prov)
        if not verified_links:
            continue
        yielded += 1
        yield _row("orphan", today=today, options=verified_links + OPTIONS["orphan"],
                   context=excerpt,
                   source_provenance=prov,
                   evidence=[{"id": sid, "date": created, "title": title}],
                   target={"id": sid, "path": path, "title": title},
                   question=(f"[[{sid}]] ({created}) landed and nothing "
                             "cites it. Where does it belong?"),
                   change="The note you pick gets a Sources line citing it; "
                          "noise is never asked again.")


def _stale_candidates(core: Any, state: dict[str, Any], today: _dt.date,
                      per_night: int = 2):
    """Central notes gone stale (curation's revisit sample, PageRank-weighted).

    The sample ranks an UNDATED note as the most overdue on purpose (curation
    must see it), and this lane skips undated notes, so a sample of 10 was
    9 undated rows on 2026-09-26 and the lane asked nothing for days. 60 reaches
    well past the 23 undated notes the reference vault carries."""
    taken = 0
    for r in core.index.revisit_sample(today=today, k=60):
        if taken >= per_night:
            return
        nid = str(r.get("id") or "")
        # ONLY A brain/ NOTE CAN GO STALE (2026-10-01). The sample also ranks
        # dated sources; a "current" answer then appended a review section to
        # four raw/ files, which are never edited. A source is a snapshot.
        if (not nid or r.get("updated_unparseable")
                or not rel_path(core.vault, str(r.get("path") or "")).startswith("brain/")
                or blocked(state, question_key("stale", [nid]), nid, today)):
            continue
        verified = verify_sources(core, [nid])
        if verified is None:
            continue
        prov, states = verified
        taken += 1
        age = int(float(r.get("age_days") or 0))
        yield _row("stale", today=today,
                   context=_verified_excerpt(states.get(nid), 300),
                   source_provenance=prov,
                   evidence=[{"id": nid, "date": str(r.get("updated") or "")[:10],
                              "title": str(r.get("title") or nid)}],
                   target={"id": nid, "path": rel_path(core.vault, str(r.get("path") or "")),
                           "title": str(r.get("title") or nid)},
                   question=(f"[[{nid}]] is a central note last updated "
                             f"{str(r.get('updated'))[:10]} ({age} days ago): "
                             f"{r.get('title') or nid}. Is it still current?"),
                   change="It gets an owner-review line, or an owner-update "
                          "section with what changed.")


DETECTORS = {
    "tension": _tension_candidates, "decision": _decision_candidates,
    "late": _late_candidates, "orphan": _orphan_candidates,
    "stale": _stale_candidates,
}


__all__ = ["DETECTORS", "build_source_provenance", "indexed_source", "note_excerpt", "note_path", "read_held_back_reviews", "read_note_content_state", "rel_path", "verify_sources"]
