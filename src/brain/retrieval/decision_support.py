"""Decision support grading and post-egress insufficiency outcomes (MEMORY-14).

Lives in ``brain.retrieval`` (below ``brain.core``, ``brain.cli_cmds`` and
``brain.mcp_tools``) so every transport shares one stateless classifier and the
package DAG stays acyclic.
"""
from __future__ import annotations

import json
import math
import os
import re
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable

from .. import classification as cls
from .. import config
from .. import egress
from .._support.regular_file import read_regular_text
from ..notes import MACHINE_OUTPUT_DIRS, _scan_exclusion, load_note, sha256_text
from ..provenance import TRUNCATED_KEY, parse_index_frontmatter
from . import embed as embed_mod
from . import rerank as rerank_mod
from .note_hashes import NoteHashes
from .decision_summary import (
    COMPACT_DOSSIER_LIMIT_BYTES as COMPACT_DOSSIER_LIMIT_BYTES,
    CompactDossierTooLarge as CompactDossierTooLarge,
    annotate_decision_provenance as _annotate_decision_provenance,
    build_compact_summary as _build_compact_summary,
    build_version_comparison as _build_version_comparison,
    enforce_compact_limit as _enforce_compact_limit,
    json_bytes as _json_bytes,
)

DECISION_SUPPORT_ENV = "BRAIN_DECISION_SUPPORT_DISABLED"
SNAPSHOT_STALE_SECONDS_DEFAULT = 86400.0  # 24h

_EXACT_EVIDENCE = frozenset({
    "alias_hit",
    "exact_title_match",
    "title_phrase_match",
})

_TOP_LEVEL_SKIP_DIRS = frozenset({".brain", "inbox", "overlay"}) | frozenset(MACHINE_OUTPUT_DIRS)

# Stopwords + generic interrogative/frame words that should not count as
# subject-matter overlap between a question and a decision note.
_QUESTION_STOPWORDS = frozenset({
    # EN
    "the", "and", "for", "that", "this", "with", "from", "have", "has", "had",
    "was", "were", "are", "not", "but", "our", "your", "their", "its", "into",
    "about", "over", "under", "must", "should", "will", "would", "could",
    "shall", "may", "might", "can", "all", "any", "each", "some", "been",
    "being", "also", "just", "only", "very", "more", "most", "other", "than",
    "then", "when", "where", "which", "while", "what", "who", "whom", "whose",
    "how", "why", "did", "does", "do", "many", "much", "long", "often", "after",
    "before", "during", "until", "between", "within", "need", "needs", "used",
    "day", "days", "year", "years", "month", "months", "week", "weeks",
    "hour", "hours", "time", "times", "date", "policy", "rule", "decision",
    # PT
    "que", "com", "para", "por", "uma", "uns", "umas", "dos", "das", "nos",
    "nas", "pelo", "pela", "pelos", "pelas", "como", "mais", "mas", "nao",
    "sim", "este", "esta", "isto", "esse", "essa", "isso", "aqui", "hoje",
    "cada", "todos", "todas", "sobre", "entre", "apos", "antes", "depois",
    "durante", "devemos", "deve", "devem", "ser", "foi", "sao", "tem", "ter",
    "qual", "quais", "quando", "onde", "quem", "quanto", "quanta", "quantos",
    "quantas", "ate", "partir", "preciso", "precisa", "pode", "podem",
    "hora", "horas", "dia", "dias", "ano", "anos", "mes", "meses", "semana",
    "semanas", "prazo", "regra", "decisao", "politica",
})

_LANG_MARKERS: dict[str, frozenset[str]] = {
    "en": frozenset({
        "the", "with", "from", "must", "should", "for", "and", "our",
        "how", "what", "when", "where", "which", "who", "does", "did", "are",
    }),
    "pt": frozenset({
        "para", "com", "dos", "das", "pelo", "pela", "nao", "sao", "devemos",
        "qual", "quais", "quando", "onde", "quem", "quantos", "quantas", "ate",
        "uma", "que",
    }),
}

# Calibrated on eval/fixtures/second-brain-heldout.json (calibration block ONLY)
# across 21, 300, and 1,000 note vaults.
_RR_POSITIVE_FLOOR = 0.0
_RR_STRONG_FLOOR = 0.5
_RR_MARGINAL_FLOOR = -0.40
_RR_MARGINAL_GAP_NEXT = 1.0
_RR_MARGINAL_GAP_BG = 1.5
_LEXICAL_COVERAGE_MIN = 0.5
_DENSE_XL_FLOOR = 0.48
_DENSE_XL_GAP_NEXT = 0.06
_DENSE_XL_GAP_BG = 0.08


def decision_support_enabled() -> bool:
    """Return False when the rollback env switch restores legacy dossier output."""
    val = os.environ.get(DECISION_SUPPORT_ENV, "").strip().lower()
    return val not in {"1", "true", "yes", "on"}


def _norm_text(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", str(text or ""))
    stripped = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", stripped.lower()).strip()


def _stem(token: str) -> str:
    if len(token) <= 4:
        return token
    for suf, rep in (
        ("ies", "y"), ("oes", "ao"), ("eis", "el"), ("ais", "al"),
        ("amos", ""), ("emos", ""), ("imos", ""), ("ado", ""), ("ada", ""),
        ("idos", ""), ("idas", ""), ("ing", ""), ("ment", ""), ("tion", "t"),
        ("cao", "c"), ("es", ""), ("ed", ""), ("s", ""),
    ):
        if token.endswith(suf) and len(token) - len(suf) + len(rep) >= 4:
            return token[: -len(suf)] + rep
    return token


def _content_stems(text: str) -> set[str]:
    norm = _norm_text(text)
    stems: set[str] = set()
    for tok in re.findall(r"[^\W_\d]+", norm):
        if len(tok) < 3 or tok in _QUESTION_STOPWORDS:
            continue
        st = _stem(tok)
        if st not in _QUESTION_STOPWORDS:
            stems.add(st)
    return stems


def _guess_lang(text: str) -> str | None:
    toks = set(re.findall(r"[^\W_\d]+", _norm_text(text)))
    if not toks:
        return None
    scores = {lang: len(toks & words) for lang, words in _LANG_MARKERS.items()}
    best_lang, best_count = max(scores.items(), key=lambda kv: kv[1])
    if best_count == 0:
        return None
    runner_up = max(v for k, v in scores.items() if k != best_lang)
    return best_lang if best_count > runner_up else None


def _local_overlap_ok(query_stems: set[str], title: str, body: str, needed: int) -> bool:
    """Require >=``needed`` query stems to co-occur in the title or one sentence."""
    if len(query_stems & _content_stems(title)) >= needed:
        return True
    title_stems = _content_stems(title)
    for chunk in re.split(r"[.!?\n]+", body or ""):
        if chunk.strip() and len(query_stems & (title_stems | _content_stems(chunk))) >= needed:
            return True
    return False


def addresses_question(query: str, title: str, body: str) -> dict[str, Any]:
    """Check whether a decision note's title/body addresses the query subject."""
    q_stems = _content_stems(query)
    d_stems = _content_stems(f"{title}\n{body}")
    overlap = q_stems & d_stems
    q_count = len(q_stems)
    coverage = (len(overlap) / q_count) if q_count else 0.0
    q_lang = _guess_lang(query)
    d_lang = _guess_lang(f"{title}\n{body}")
    cross_lingual = bool(q_lang and d_lang and q_lang != d_lang)
    if q_count == 0:
        matched = False
    elif q_count == 1:
        matched = len(overlap) == 1
    elif q_count == 2:
        matched = len(overlap) == 2 and _local_overlap_ok(q_stems, title, body, 2)
    else:
        matched = (
            len(overlap) >= 2
            and coverage >= _LEXICAL_COVERAGE_MIN
            and _local_overlap_ok(q_stems, title, body, 2)
        )
    return {
        "matched": matched,
        "coverage": round(coverage, 3),
        "overlap_count": len(overlap),
        "query_terms": q_count,
        "cross_lingual": cross_lingual,
    }


def _note_text(index: Any, hit: dict[str, Any]) -> tuple[str, str]:
    title = str(hit.get("title") or "")
    body = ""
    try:
        rid = index._rowid_of(str(hit.get("id") or ""))
        if rid >= 0:
            row = index._note_row(rid) or {}
            title = str(row.get("title") or title)
            body = str(row.get("body") or "")
    except Exception:  # noqa: BLE001 — stub indexes in unit tests may lack _rowid_of
        body = str(hit.get("snippet") or "")
    if not body:
        body = str(hit.get("snippet") or "")
    return title, body


def score_decision_candidates(
    index: Any,
    query: str,
    candidates: list[dict[str, Any]],
) -> tuple[list[float] | None, str]:
    """Score decision candidates with the shared per-index cross-encoder."""
    if not rerank_mod.rerank_enabled():
        return None, "disabled"
    if os.environ.get("BRAIN_RERANKER_PREFER", "").strip().lower() == "noop":
        return None, "disabled"
    try:
        reranker = rerank_mod.resolve_cached_reranker(index)
    except Exception:  # noqa: BLE001 — the dossier reports the reranker as errored
        return None, "error"
    if isinstance(reranker, rerank_mod.NoopReranker):
        if (
            os.environ.get("BRAIN_EMBEDDER", "").strip().lower() == "hash"
            and os.environ.get("BRAIN_RERANKER_PREFER", "").strip().lower() != "onnx"
        ):
            return None, "disabled"
        return None, "unavailable"
    if not candidates:
        return [], "applied"
    passages = [f"{t}\n{b}"[:2000] for t, b in (_note_text(index, h) for h in candidates)]
    return rerank_mod.run_reranker_bounded(
        index, reranker, query, passages, warn_on_failure=False,
    )


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return (dot / (na * nb)) if (na > 0 and nb > 0) else 0.0


def _dense_cross_lingual_scores(
    index: Any, query: str, texts: list[tuple[str, str]],
) -> list[float] | None:
    """Compute dense cosine similarity when reranking is disabled on cross-lingual queries."""
    embedder = getattr(index, "embedder", None)
    if embedder is None or isinstance(embedder, embed_mod.HashEmbedder):
        return None
    if not hasattr(embedder, "embed") or not hasattr(embedder, "embed_batch"):
        return None
    try:
        q_vec = embedder.embed(query, is_query=True)
        passages = [f"{t}\n{b}"[:2000] for t, b in texts]
        d_vecs = embedder.embed_batch(passages, is_query=False)
        if len(d_vecs) != len(texts):
            return None
        return [_cosine(q_vec, dv) for dv in d_vecs]
    except Exception:  # noqa: BLE001 — no scores; grading continues without them
        return None


def _score_gaps(scores: list[float], idx: int) -> tuple[float | None, float | None]:
    others = sorted(s for j, s in enumerate(scores) if j != idx)
    if not others:
        return None, None
    return scores[idx] - others[-1], scores[idx] - others[len(others) // 2]


def _grade_reranked(
    rr: float,
    gap_next: float | None,
    gap_bg: float | None,
    count: int,
    addr: dict[str, Any],
) -> tuple[bool, str]:
    has_gap = (
        (gap_next is not None and gap_next >= _RR_MARGINAL_GAP_NEXT)
        or (gap_bg is not None and gap_bg >= _RR_MARGINAL_GAP_BG)
        or count == 1
    )
    if addr["matched"]:
        if rr >= _RR_POSITIVE_FLOOR:
            return True, ""
        if rr >= _RR_MARGINAL_FLOOR and has_gap:
            return True, ""
        return False, "low_relevance_score" if rr < _RR_MARGINAL_FLOOR else "insufficient_score_gap"
    if addr["cross_lingual"] or addr["overlap_count"] >= 1:
        if rr >= _RR_POSITIVE_FLOOR and has_gap:
            return True, ""
        if rr < _RR_POSITIVE_FLOOR:
            return False, "low_relevance_score"
        return False, "insufficient_score_gap"
    if rr >= _RR_STRONG_FLOOR and has_gap:
        return True, ""
    if rr < _RR_MARGINAL_FLOOR:
        return False, "low_relevance_score"
    return False, "insufficient_score_gap" if rr >= _RR_STRONG_FLOOR else "subject_not_addressed"


def _grade_candidate(
    idx: int,
    scores: list[float] | None,
    dense_scores: list[float] | None,
    rerank_status: str,
    addr: dict[str, Any],
) -> tuple[bool, str]:
    if scores is not None:
        gap_next, gap_bg = _score_gaps(scores, idx)
        return _grade_reranked(scores[idx], gap_next, gap_bg, len(scores), addr)
    if rerank_status in {"timeout", "error", "unavailable"}:
        return False, f"reranker_{rerank_status}"
    if addr["matched"]:
        return True, ""
    if addr["cross_lingual"] and dense_scores is not None:
        d_next, d_bg = _score_gaps(dense_scores, idx)
        d_gap = (
            (d_next is not None and d_next >= _DENSE_XL_GAP_NEXT)
            or (d_bg is not None and d_bg >= _DENSE_XL_GAP_BG)
            or len(dense_scores) == 1
        )
        ok = dense_scores[idx] >= _DENSE_XL_FLOOR and d_gap
        return ok, "" if ok else "subject_not_addressed"
    return False, "subject_not_addressed"


def partition_decisions(
    index: Any,
    query: str,
    candidates: list[dict[str, Any]],
    *,
    limit: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    """Split visible decision candidates into ``(supported, unconfirmed, rerank_status)``.

    Never drops a visible candidate: exact-evidence matches are always kept in
    ``supported``, and overflow or low-confidence candidates move into
    ``unconfirmed`` with an explicit ``support_reason``.
    """
    scores, rerank_status = score_decision_candidates(index, query, candidates)
    if not candidates:
        return [], [], rerank_status

    texts = [_note_text(index, hit) for hit in candidates]
    addrs = [addresses_question(query, title, body) for title, body in texts]
    dense_scores: list[float] | None = None
    if rerank_status == "disabled" and any(
        a["cross_lingual"] and not a["matched"] for a in addrs
    ):
        dense_scores = _dense_cross_lingual_scores(index, query, texts)

    order = list(range(len(candidates)))
    if scores is not None:
        order.sort(key=lambda i: scores[i], reverse=True)

    exact_indices = [i for i in order if str(candidates[i].get("evidence") or "") in _EXACT_EVIDENCE]
    other_indices = [i for i in order if str(candidates[i].get("evidence") or "") not in _EXACT_EVIDENCE]
    supported: list[dict[str, Any]] = [dict(candidates[i]) for i in exact_indices]
    unconfirmed: list[dict[str, Any]] = []

    for i in other_indices:
        hit = dict(candidates[i])
        ok, reason = _grade_candidate(i, scores, dense_scores, rerank_status, addrs[i])
        if ok and len(supported) < limit:
            supported.append(hit)
        else:
            hit["support_reason"] = "below_rank_limit" if ok else reason
            unconfirmed.append(hit)

    return supported, unconfirmed, rerank_status


def _snapshot_stale_seconds() -> float:
    raw = os.environ.get("BRAIN_SNAPSHOT_STALE_SECONDS", "").strip()
    if raw:
        try:
            v = float(raw)
            if v > 0:
                return v
        except ValueError:
            pass
    return SNAPSHOT_STALE_SECONDS_DEFAULT


def _walk_vault_notes(vault_path: Path) -> list[Path]:
    """Pruned walk matching ``scan_vault`` scope without entering ``raw/originals/``."""
    found: list[Path] = []
    for root_str, dirnames, filenames in os.walk(vault_path):
        root = Path(root_str)
        try:
            rel_parts = root.relative_to(vault_path).parts
        except ValueError:
            rel_parts = ()
        if not rel_parts:
            dirnames[:] = sorted(d for d in dirnames if d not in _TOP_LEVEL_SKIP_DIRS)
        elif rel_parts == ("raw",):
            dirnames[:] = sorted(d for d in dirnames if d != "originals")
        else:
            dirnames.sort()
        for fname in sorted(filenames):
            if not fname.endswith(".md"):
                continue
            p = root / fname
            if _scan_exclusion(p, vault_path) is None:
                found.append(p)
    return found


def _vault_rel_key(path_str: str, vault_resolved: Path) -> str:
    """Normalize an indexed or on-disk path to a vault-relative POSIX key so
    relocated mounts / copied vaults compare identically."""
    p = Path(path_str)
    try:
        return p.resolve().relative_to(vault_resolved).as_posix()
    except (OSError, ValueError):
        pass
    posix = p.as_posix()
    for marker in ("/brain/", "/raw/"):
        idx = posix.rfind(marker)
        if idx != -1:
            return posix[idx + 1 :]
    return posix


def _vm_snapshot_is_stale(vault_path: Path) -> bool:
    try:
        manifest_path = config.snapshot_dir(vault_path) / config.SNAPSHOT_MANIFEST
        text = read_regular_text(manifest_path, max_chars=config.SNAPSHOT_MANIFEST_MAX_CHARS)
        created_epoch = json.loads(text)["created_epoch"]
        return time.time() - float(created_epoch) > _snapshot_stale_seconds()
    except Exception:  # noqa: BLE001 — a missing or unreadable manifest is not proof of staleness
        return False


def _disk_notes_differ(vault_path: Path, rows: list[tuple[Any, Any]], kept: dict[str, Any] | None = None) -> bool:
    try:
        disk_paths = _walk_vault_notes(vault_path)
    except OSError:
        return False
    vault_resolved = vault_path.resolve()
    # The walk never enters a linked folder, so only a linked note needs resolve().
    rel_of = {
        str(p): p.relative_to(vault_path).as_posix()
        for p in disk_paths if not p.is_symlink()
    }
    indexed_rel = {
        rel_of.get(str(p)) or _vault_rel_key(str(p), vault_resolved): str(h or "")
        for p, h in rows
    }
    on_disk: dict[str, Path] = {}
    for p in disk_paths:
        rel_key = rel_of.get(str(p)) or _vault_rel_key(str(p), vault_resolved)
        if rel_key not in indexed_rel:
            if load_note(p, vault_path) is not None:
                return True
            continue
        on_disk[rel_key] = p
    if set(indexed_rel) - set(on_disk):
        return True
    kept_rel = {rel_of.get(p) or _vault_rel_key(p, vault_resolved): r for p, r in (kept or {}).items()}
    hashes = NoteHashes(vault_path, sha256_text)
    try:
        for rel_key, path in on_disk.items():
            if not indexed_rel.get(rel_key):
                if _kept_row_differs(vault_path, path, kept_rel.get(rel_key)):
                    return True
                continue
            try:
                digest = hashes.hash(path)
            except OSError:
                return True
            if digest != indexed_rel.get(rel_key, ""):
                return True
        return False
    finally:
        hashes.save({str(p) for p in on_disk.values()})


def _kept_row_differs(vault_path: Path, path: Path, row: dict[str, Any] | None) -> bool:
    """A row with no hash is one where Brainiac kept a stricter level or an older id:
    compare what the index holds with what the file says now, level, id and hash aside.
    A change no column shows (a frontmatter comment) is not stale: same content."""
    try:
        note = load_note(path, vault_path)
        if row is None or note is None:
            return True
        now = note.to_row()
        if parse_index_frontmatter(now["frontmatter"]).get(TRUNCATED_KEY):
            return True
        skip = {"id", "classification", "content_hash", "path", "zone"}
        return any(row.get(col) != val for col, val in now.items() if col not in skip)
    except Exception:  # noqa: BLE001 — a row that cannot be compared counts as changed
        return True


def _index_is_stale(core: Any) -> bool:
    """Return True if indexable vault notes on disk differ from the index or VM snapshot is stale.

    Never returns filenames or note IDs so above-ceiling notes cannot leak.
    """
    vault = getattr(core, "vault", None)
    index = getattr(core, "index", None)
    if not vault or index is None:
        return False
    vault_path = Path(vault)
    if getattr(core, "role", "host") == "vm":
        return _vm_snapshot_is_stale(vault_path)
    conn = getattr(index, "conn", None)
    if not vault_path.is_dir() or conn is None:
        return False
    try:
        rows = conn.execute("SELECT path, content_hash FROM notes").fetchall()
        kept: dict[str, dict[str, Any]] = {}
        if any(not h for _, h in rows):
            cur = conn.execute("SELECT * FROM notes WHERE content_hash = ''")
            names = [d[0] for d in cur.description]
            kept = {r["path"]: r for r in (dict(zip(names, v)) for v in cur.fetchall())}
    except Exception:  # noqa: BLE001 — an unreadable index gives no staleness claim
        return False
    return _disk_notes_differ(vault_path, rows, kept)


def _embedder_problem(core: Any) -> bool:
    """Return True when the index's vectors do not match the live embedder."""
    fn = getattr(core, "embedder_pending", None)
    if not callable(fn):
        return False
    try:
        return bool(fn())
    except Exception:  # noqa: BLE001 — a failing probe counts as a problem
        return True


def _withheld_decisions_hint(count: int, max_tier: str, *, suppress_elevation: bool, surface: str) -> str:
    hint = f"{count} decision note(s) were withheld above the {max_tier} cap"
    if max_tier == cls.TIERS[-1] or suppress_elevation:
        return f"{hint}."
    tier_arg = "max_tier" if surface == "mcp" else "--max-tier"
    return f"{hint} — re-run with a higher {tier_arg} before concluding no decision exists."


def build_dossier_outcome(
    *,
    core: Any,
    decisions: list[dict[str, Any]],
    unconfirmed: list[dict[str, Any]],
    decision_withheld: int,
    rerank_status: str,
    max_tier: str,
    suppress_elevation_hint: bool = False,
    surface: str = "cli",
    count_note: str = "",
) -> dict[str, Any]:
    """Classify the post-egress dossier outcome without naming hidden notes."""
    base: dict[str, Any] = {
        "supported_decisions": len(decisions),
        "unconfirmed_decisions": len(unconfirmed),
    }
    is_vm = getattr(core, "role", "host") == "vm"
    if is_vm and _index_is_stale(core):   # only its age is known, so the status stays
        base["warning"] = (
            f"This copy of the vault is more than {_snapshot_stale_seconds() / 3600:g} hours "
            "old, so newer decisions can be missing. The host computer must be on to update it."
        )
    model_reasons: list[str] = []
    if _embedder_problem(core):
        model_reasons.append("embedder_pending")
    if rerank_status in {"timeout", "error", "unavailable"}:
        model_reasons.append(f"reranker_{rerank_status}")
    if model_reasons:
        return {
            **base,
            "status": "model_failure",
            "reason": "+".join(model_reasons),
            "hint": (
                "The local retrieval model is unavailable, pending, or timed out — "
                "run `brain warmup` then `brain sync`, or retry before treating "
                "evidence as missing."
            ),
        }

    if not is_vm and _index_is_stale(core):
        return {
            **base,
            "status": "stale_index",
            "reason": "index_out_of_sync",
            "hint": (
                "The index is behind the files on disk — run `brain sync` "
                "before concluding no decision exists."
            ),
        }

    if decisions or decision_withheld > 0:
        found = (
            {"status": "supported", "reason": "supported_decision_found"} if decisions
            else {"status": "restricted_access", "reason": "withheld_above_max_tier"}
        )
        if decision_withheld > 0:  # a found decision does not say that this is the last one
            found["hint"] = _withheld_decisions_hint(
                decision_withheld, max_tier, suppress_elevation=suppress_elevation_hint, surface=surface,
            )
        elif count_note:
            found["hint"] = count_note.rstrip()
        return {**base, **found}

    return {
        **base,
        "status": "insufficient_evidence",
        "reason": "no_supported_decision" if unconfirmed else "no_visible_decision",
        "hint": (
            f"{count_note}No recorded decision clearly answers this question. "
            "Check unconfirmed_decisions or sources for exploratory leads."
        ),
    }


def merge_dossier_egress(
    reports: list[dict[str, Any]],
    *,
    max_tier: str,
    include_hint: bool = False,
    suppress_elevation_hint: bool = False,
    include_casing_warnings: bool = True,
    warning: str | None = None,
) -> dict[str, Any]:
    """Merge egress gate reports across decisions, unconfirmed decisions, and sources."""
    merged: dict[str, Any] = {
        key: sum(int(r.get(key, 0) or 0) for r in reports)
        for key in ("total", "surfaced", "withheld", "withheld_unlabelled_default_deny")
    }
    merged["max_tier"] = reports[0]["max_tier"] if reports else max_tier
    if include_casing_warnings:
        casing = sorted({w for r in reports for w in (r.get("casing_mismatch_warnings") or [])})
        if casing:
            merged["casing_mismatch_warnings"] = casing
    if (
        include_hint
        and merged["withheld"] > 0
        and max_tier != cls.TIERS[-1]
        and not suppress_elevation_hint
    ):
        merged["hint"] = (
            f"{merged['withheld']} note(s) withheld above the "
            f"{max_tier} cap — re-run with a higher --max-tier."
        )
    if warning:
        merged["warnings"] = [warning]
    return merged


def _surface_reserve(
    payload: dict[str, Any], reports: list[dict[str, Any]], *, max_tier: str,
    outcome_hint: str, warning: str | None,
) -> int:
    """Bytes from this surface's reply to the widest wording of either surface.

    Each part that one surface words or carries alone is BUILT in its widest form
    and measured, never searched for: caller text may hold the same words. It is
    built from this reply alone, so measuring reads no note. The freshness hint is
    left out, because it leaves with its block."""
    widest = {"egress": merge_dossier_egress(
        reports, max_tier=max_tier, include_hint=True, warning=warning)}
    variants = payload.get("variants")
    if variants is not None:
        used = variants["used"]
        widest["variants"] = {**variants, "issued": used, "fanout": len(used) > 1}
    outcome = payload.get("outcome") or {}
    status = outcome.get("status")
    if status in {"restricted_access", "supported"} and outcome.get("hint", outcome_hint) != outcome_hint and outcome_hint[:2] != "0 ":
        widest["outcome"] = {**outcome, "hint": outcome_hint}
        # The summary repeats this hint: as one whole warning and, with no decision to
        # read, as the next action.
        summary = payload["decision_summary"]
        widest["decision_summary"] = {
            **summary,
            "safety_warnings": [
                outcome_hint if warning == outcome["hint"] else warning
                for warning in summary["safety_warnings"]
            ],
            "next_action": outcome_hint if status == "restricted_access" else summary["next_action"],
        }
    return sum(_json_bytes(part) - _json_bytes(payload[key]) for key, part in widest.items())


def finalize_dossier(
    core: Any,
    query: str,
    raw: dict[str, Any],
    *,
    max_tier: str,
    gate_fn: Any,
    k: int = 12,
    include_egress_hint: bool = False,
    suppress_elevation_hint: bool = False,
    surface: str = "cli",
    compact: bool = False,
    variants_summary: dict[str, Any] | None = None,
    coverage_limit: dict[str, Any] | None = None,
    compact_limit_bytes: int = COMPACT_DOSSIER_LIMIT_BYTES,
    add_signals: Callable[[dict[str, Any]], int] | None = None,
) -> dict[str, Any]:
    """Apply egress gating FIRST, then grade visible decisions, tensions, and outcome.

    Shared by CLI ``_run_dossier`` and MCP ``dispatch_dossier`` so both surfaces
    emit identical decisions, unconfirmed_decisions, egress counts, and outcomes
    without letting withheld above-ceiling decisions influence ranking or gaps.
    ``add_signals`` sees the complete gated rows, before the one byte-limit trim,
    and returns the ``freshness_reserve`` of that trim.
    """
    visible_decisions, drep = gate_fn(raw.get("decisions", []), max_tier)
    sources, srep = gate_fn(raw.get("sources", []), max_tier)
    pre_partitioned = "unconfirmed_decisions" in raw or "rerank_status" in raw
    support_on = pre_partitioned or decision_support_enabled()

    if pre_partitioned:
        decisions = visible_decisions
        unconfirmed, urep = gate_fn(raw.get("unconfirmed_decisions", []), max_tier)
        rerank_status = str(raw.get("rerank_status") or "disabled")
        decision_withheld = int(drep.get("withheld", 0) or 0) + int(urep.get("withheld", 0) or 0)
        reports = [drep, srep, urep]
    elif support_on and getattr(core, "index", None) is not None:
        decision_limit = int(raw.get("decision_limit") or max(5, k // 2))
        decisions, unconfirmed, rerank_status = partition_decisions(
            core.index, query, visible_decisions, limit=decision_limit,
        )
        decision_withheld = int(drep.get("withheld", 0) or 0)
        reports = [drep, srep]
    else:
        decisions = visible_decisions
        unconfirmed = []
        rerank_status = "disabled"
        decision_withheld = int(drep.get("withheld", 0) or 0)
        reports = [drep, srep]

    egress.gate_dossier_tensions(decisions + unconfirmed, sources)
    _annotate_decision_provenance(core, decisions + unconfirmed)
    core.annotate_create_safety(query, decisions + unconfirmed + sources, max_tier)
    own_outputs = egress.own_outputs(sources)
    report = merge_dossier_egress(
        reports,
        max_tier=max_tier,
        include_hint=include_egress_hint,
        suppress_elevation_hint=suppress_elevation_hint,
        include_casing_warnings=(surface == "mcp"),
        warning=raw.get("_egress_warning"),
    )
    payload: dict[str, Any] = {
        "query": raw["query"],
        "decisions": decisions,
        "sources": sources,
        "own_outputs": own_outputs,
        "retired_excluded": raw["retired_excluded"],
        "egress": report,
    }
    if support_on:
        payload["unconfirmed_decisions"] = unconfirmed
        payload["outcome"] = build_dossier_outcome(
            core=core,
            decisions=decisions,
            unconfirmed=unconfirmed,
            decision_withheld=decision_withheld,
            rerank_status=rerank_status,
            max_tier=max_tier,
            suppress_elevation_hint=suppress_elevation_hint,
            surface=surface,
            count_note=raw.get("_count_note", ""),
        )
    if variants_summary is not None:
        payload["variants"] = variants_summary
    comparison: dict[str, Any] | None = None
    if isinstance(raw.get("_compare_candidates"), dict):
        comparison = _build_version_comparison(
            core, raw["_compare_candidates"], max_tier=max_tier, gate_fn=gate_fn,
        )
        payload["comparison"] = comparison
    if compact:
        payload["decision_summary"] = {}  # keeps its place before the signals
    freshness_reserve = add_signals(payload) if add_signals is not None else 0
    if compact:
        payload["decision_summary"] = _build_compact_summary(
            core,
            payload,
            limit_bytes=compact_limit_bytes,
            coverage_limit=coverage_limit,
            comparison=comparison,
        )
        _enforce_compact_limit(
            payload, compact_limit_bytes,
            reserve=_surface_reserve(
                payload, reports, max_tier=max_tier, warning=raw.get("_egress_warning"),
                # "cli" words this hint the longest: ``--max-tier``, not ``max_tier``.
                outcome_hint=_withheld_decisions_hint(
                    decision_withheld, max_tier,
                    suppress_elevation=suppress_elevation_hint, surface="cli",
                ),
            ),
            freshness_reserve=freshness_reserve,
        )
    return payload
