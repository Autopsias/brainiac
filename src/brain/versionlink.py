"""VER-01 — deduce version links from EMAIL CONTEXT (propose-first, never auto).

When a newly committed document looks like a newer version of one already in
the vault, this module says so **with the evidence that triggered it** — and
says nothing at all when the evidence is thin or self-contradictory. It never
writes: :mod:`brain.cos` turns each candidate into an owner-batch proposal
(VER-02), and only an owner ACCEPT reaches the audited ``core.supersede``.

Two automatic tiers already exist and are deliberately left alone:

* **sha256-identical duplicates** — ``maintenance.auto_dedup_tier1`` (DDP-01);
* **explicit ``…-vN`` id families** — ``maintenance.auto_version_chains``
  (VER-01's arithmetic half), whose decline-on-ambiguity discipline this
  module mirrors.

This is the third, DEDUCED tier, and it starts propose-only.

The decision rule (deliberately narrower than "≥2 signals, ≥1 metadata")
--------------------------------------------------------------------------
A pair is proposed only when ALL of these hold:

1. **Direction** — the candidate successor's valid date is strictly newer.
   ONE exception, the **format twin** (2026-08-25): a shared name stem, two
   DIFFERENT original formats, no advancing marker — one version rendered
   twice, landed together, so no date can order it. Direction is then by
   ``versionlink_stages.FORMAT_PREFERENCE`` (the ``.md`` stays, the ``.pdf``
   retires under it) and near-duplicate content is REQUIRED (a deck's pdf
   and md measured shingle 0.53 — a name match alone proves nothing).
2. **A LINK** — one of exactly two, never both:

   * ``FAMILY_EMAIL`` — a **HOST-VERIFIED** email link: the two notes share a
     ``provenance.conversation_id`` or a ``provenance.sender``, and BOTH sides
     carry ``provenance.verified: true``. A VM-authored subject, display name
     or filename is a CLAIM (see :mod:`brain.provenance`); it may corroborate a
     proposal but can never produce one. This is what stops a spoofed
     sender/subject/filename from reaching the owner batch as a supersede
     proposal at all.
   * ``FAMILY_NAME`` (CUR-01) — a shared document NAME, and ONLY for a pair
     where neither side carries ANY ``provenance.*`` email keys. An ordinary
     vault document ("contract Draft" / "contract Final") has no email
     provenance to join on, so the email class can never see it. A note that
     DOES have email provenance never reaches this join: VERIFIED provenance
     saying "different counterparty" is negative evidence, and UNVERIFIED
     provenance means the note came through an untrusted lane, which makes its
     title and filename claims too. Recurring generated artifacts (``daily-*``,
     transcripts — ``index._boilerplate_patterns``, the same list DDP-01 uses)
     and trust-mismatched pairs are excluded from this join in
     :func:`generate`.

3. **An identity signal** — the two normalized name stems match, or both sides
   carry an ordinal version marker that advances. Without one of these, a pair
   is two DIFFERENT documents that happen to share a thread. (A ``FAMILY_NAME``
   pair has this by construction — the name IS the join.)
4. **An evidence signal** — near-duplicate content, or that same advancing
   version marker.

Both classes are **propose-only**. Nothing here ever writes a supersession:
:mod:`brain.cos` stages each candidate, one aggregated owner question per run
carries them, and only an ACCEPT reaches the audited ``core.supersede``.

Why not "content similarity + one metadata signal"? Because that is the
measured precision trap: two distinct agreements cut from one boilerplate
template, sent by the same counterparty, sit in the same 0.82-0.92 (and often
higher) similarity band as two genuine versions of one document. Requiring a
NAME identity signal is what separates them — the template siblings have
different names and no version markers. Similarity alone never proposes, and
here it cannot even nominate.

**Similarity is measured on stripped bodies.** Email boilerplate — quoted
reply chains, forward headers, signature blocks — dominates raw cosine between
any two messages in a thread (measured on this module's own fixtures: two
unrelated one-line replies under one quoted chain score 0.996). Bodies go
through :func:`similarity_text` before embedding, and the vectors are computed
from the stripped body ALONE — no title/zone contextual prefix, which would
inflate agreement between two notes that merely share a title.

Ambiguity DECLINES rather than guessing, exactly like ``auto_version_chains``:
version markers that disagree with the dates (or that do not advance at all)
end as ``ambiguous``, are logged once, and are never proposed.
"""
from __future__ import annotations

import hashlib
import re
import unicodedata
from pathlib import Path
from typing import Any, Iterable, Mapping

from . import frontmatter, provenance
from ._support.regular_file import read_regular_bytes
from .index import _boilerplate_patterns, _matches_boilerplate_pattern
from .notes import sha256_text

# -- explicit document versions (``…-v12``, ``…-v12-preview``) -----------------
# The nightly VER-01 fold (``maintenance.organization``) chains these; it
# re-exports the names from here, so one rule serves the fold and this lane.
#: A RENDITION marker: the same document version in another format
#: (``…_v52_PREVIEW.pdf`` beside ``…_v52.md``). Closed list, one word so far —
#: measured 2026-08-25: 11 preview renders of one memo landed in a day, all
#: live, and took 8 of 10 slots on the memo's own query. A rendition is
#: retired under its primary (same family, same number, no marker), never
#: chained as a version of its own.
RENDITION_MARKERS = ("preview",)
_VERSION_ID_RE = re.compile(
    r"^(?P<base>.+?)-v(?P<num>\d{1,3})"
    r"(?:-(?P<rendition>" + "|".join(RENDITION_MARKERS) + r"))?$")
_LEADING_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-")
_DATE_ONLY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def parse_version_id(note_id: str) -> tuple[str, int, str] | None:
    """(family, version, rendition) for an id that names an explicit document
    version (``…-v12``, ``…-v12-preview``), else None. ``rendition`` is ``""``
    for the primary copy. See :func:`version_family_key` for the family rule."""
    m = _VERSION_ID_RE.match(note_id)
    if not m:
        return None
    base = _LEADING_DATE_RE.sub("", m.group("base"), count=1)
    if not base or _DATE_ONLY_RE.fullmatch(base):
        return None  # `2026-07-11-v17`: a date is not a family name
    return base, int(m.group("num")), m.group("rendition") or ""


def version_family_key(note_id: str) -> tuple[str, int] | None:
    """(family, version) for an id that names an explicit document version
    (``…-v12``), else None. The family key strips ONE leading capture-date
    prefix so re-captures of the same document line up
    (``2026-07-09-…-annex-v12`` and ``2026-05-27-…-annex-v10`` are one
    family). Deliberately conservative: only a trailing ``-v<digits>``
    counts — ``-v4-0``, ``-vf``, ``-vcomentada-26`` never chain. A trailing
    rendition marker (``-v12-preview``) keys to the SAME (family, 12)."""
    parsed = parse_version_id(note_id)
    return None if parsed is None else (parsed[0], parsed[1])

# -- owner-tunable knobs ------------------------------------------------------
#: cosine floor for the near-duplicate content signal. Default matches `brain
#: integrity`'s near-dup default (0.95). Documented range: 0.90-0.99 — below
#: 0.90 template siblings start clearing it even after boilerplate stripping;
#: above 0.99 only byte-near-identical bodies qualify (which DDP-01 already
#: handles).
DEFAULT_MIN_SIMILARITY = 0.95

#: how far back a note counts as "recently committed" (the successor side).
DEFAULT_WINDOW_DAYS = 14

#: The graduation key's ruleset component (mirrors the producer's
#: ``extraction_rules_version``): bump ONLY when the signal rules above change,
#: which resets this class's accumulated owner evidence. See cos.category_stats.
RULES_VERSION = "vl-3"

#: Which JOIN produced a pair — recorded on every proposal so a run's log line
#: says what the currency layer is actually seeing.
FAMILY_EMAIL = "email"   # a HOST-VERIFIED shared conversation or sender
FAMILY_NAME = "name"     # CUR-01: a shared document name, no email provenance
#: the ingest-taxonomy category every version-link verdict accrues against, so
#: the class rides the S05 ledger with no special-case code.
CATEGORY = "version-link"

# ponytail: bounded scan, not an incremental index. The corpus-wide near-dup
# backend (index.near_dup) embeds EVERY note; this fold instead nominates pairs
# from cheap metadata and embeds only the survivors (<= MAX_PAIRS * 2 texts per
# run, memoised per note). Upgrade path if a vault outgrows it: persist the
# stripped-body vectors beside the chunk vectors and look them up.
MAX_PARTNERS = 25          # candidate predecessors considered per new note
MAX_PAIRS = 200            # similarity computations per fold run
MAX_BODY_CHARS = 20_000    # embed input cap — a version diff is near the top


def min_similarity() -> float:
    return DEFAULT_MIN_SIMILARITY


def window_days() -> int:
    return DEFAULT_WINDOW_DAYS


# -- name normalization (NFC FIRST — macOS readdir hands back NFD) ------------
_EXT_RE = re.compile(r"\.[a-z0-9]{1,5}$")
_DATE_TOKEN_RE = re.compile(r"\b(?:\d{4}[-_.]?\d{2}[-_.]?\d{2})\b")
_COPY_SUFFIX_RE = re.compile(r"\(\s*\d+\s*\)")
_SEP_RE = re.compile(r"[\W_]+", re.UNICODE)
#: Ordinal WORD markers, lowest rank first — iteration order decides an
#: ambiguous name ("final draft" reads as the lower, more conservative rank).
#: EN + PT/ES, because the reference corpus is trilingual and a `rascunho`
#: family is the same family as a `draft` one. `vf` is the "version final"
#: shorthand `version_family_key` deliberately refuses to chain.
_MARKER_WORDS = {"draft": 0, "rascunho": 0, "borrador": 0,
                 "final": 100, "vf": 100}
#: The prefixes an ORDINAL NUMBER can hang off. Longest first: Python's
#: alternation is first-match-wins at a position, and `v` would otherwise
#: shadow `versao` on every backtrack-free engine reading of this pattern.
_NUMERIC_MARKER_WORDS = ("revisión", "revisão", "revisao", "revision",
                         "versión", "versão", "versao", "version",
                         "rev", "ver", "v")
#: Everything a family STEM must lose before two names can be compared. The
#: rendition markers come from the nightly fold (`…_v52_PREVIEW.pdf` is the
#: same version as `…_v52.md`, not a different document) — one list, so the
#: lane and the fold agree on what a rendition is.
_MARKER_STRIP_WORDS = (*_MARKER_WORDS, "clean", "copy", "comentada",
                       *RENDITION_MARKERS, "marked[ _-]?up")
_NUMERIC_MARKER_RE = re.compile(
    r"\b(?:" + "|".join(_NUMERIC_MARKER_WORDS) + r")[ ._-]*(\d{1,3})\b",
    re.IGNORECASE)
_MARKER_STRIP_RE = re.compile(
    r"\b(?:" + "|".join(_NUMERIC_MARKER_WORDS) + r")[ ._-]*\d{1,3}\b"
    r"|\b(?:" + "|".join(_MARKER_STRIP_WORDS) + r")\b", re.IGNORECASE)
#: a stem shorter than this is not a distinguishing name ("doc", "att")
MIN_FAMILY_STEM = 4


def nfc(value: Any) -> str:
    """NFC-normalize before ANY name comparison.

    macOS ``readdir`` returns NFD, frontmatter written elsewhere is NFC, and a
    byte-exact compare silently fails on every accented name — the exact bug
    this repo has already been burned by. Every stem/marker helper below
    normalizes first.
    """
    return unicodedata.normalize("NFC", str(value or ""))


def family_stem(name: Any) -> str:
    """The name stem two versions of one document share, or ``""``.

    Strips one file extension, capture/document date tokens, ``(2)`` copy
    suffixes and version markers, then folds separators and case. Returns
    ``""`` when what is left is too short to distinguish anything.
    """
    text = nfc(name).strip().casefold()
    if not text:
        return ""
    text = _EXT_RE.sub("", text)
    text = _COPY_SUFFIX_RE.sub(" ", text)
    # Date tokens go BEFORE separators are folded (`2026-07-01` is a date,
    # `2026 07 01` is three numbers); markers go AFTER (`_v2` carries no word
    # boundary until the underscore is a space).
    text = _DATE_TOKEN_RE.sub(" ", text)
    text = _spaced(text)
    stem = " ".join(_MARKER_STRIP_RE.sub(" ", text).split())
    return stem if len(stem.replace(" ", "")) >= MIN_FAMILY_STEM else ""


def _spaced(text: str) -> str:
    """Separators folded to single spaces, so ``\\b``-anchored marker patterns
    see ``_v2`` / ``-final`` as words."""
    return " ".join(t for t in _SEP_RE.split(text) if t)


def version_marker(name: Any) -> tuple[str, int] | None:
    """``("num", n)`` / ``("word", rank)`` for an ordinal version marker, else
    ``None``. Numeric wins when both are present (``"contract v2 final"`` is
    version 2), and the two scales are NEVER compared — a numeric marker on one
    side and a word marker on the other is ambiguity, not an ordering."""
    text = _spaced(nfc(name).casefold())
    if not text:
        return None
    nums = _NUMERIC_MARKER_RE.findall(text)
    if nums:
        return "num", int(nums[-1])
    for word, rank in _MARKER_WORDS.items():
        if re.search(rf"\b{word}\b", text):
            return "word", rank
    return None


# -- provenance reading (HOST-VERIFIED ONLY) ----------------------------------
_ADDR_RE = re.compile(r"<([^<>]+)>")


def _truthy(value: Any) -> bool:
    return value is True or str(value).strip().casefold() == "true"


def sender_key(value: Any) -> str:
    """The comparable identity of a sender: the bare address when the value is
    a ``Display Name <a@b>`` pair, else the whole value, NFC + casefolded.
    Display names are attacker-chosen even on a verified header; the address is
    what the host actually parsed."""
    text = nfc(value).strip()
    if not text:
        return ""
    m = _ADDR_RE.search(text)
    return (m.group(1) if m else text).strip().casefold()


def verified_provenance(meta: Mapping[str, Any]) -> dict[str, str]:
    """The email provenance of ``meta`` **iff the host verified it**.

    ``provenance.verified`` is host-earned (S04): set only by the ingest
    pipeline from the archived original's own headers, stripped from every
    VM-writable surface, and fail-closed at the drain. An unverified claim
    returns ``{}`` — it never becomes a version-deduction signal.
    """
    if not _truthy(meta.get(provenance.VERIFIED_KEY)):
        return {}
    out: dict[str, str] = {}
    conv = nfc(meta.get(provenance.CONVERSATION_KEY)).strip()
    if conv:
        out["conversation_id"] = conv
    sender = sender_key(meta.get(provenance.SENDER_KEY))
    if sender:
        out["sender"] = sender
    sent = nfc(meta.get(provenance.SENT_KEY)).strip()
    if sent:
        out["sent"] = sent
    return out


# -- one note, as this module needs it ----------------------------------------
class NoteView:
    """The projection of one in-scope note the signal rules read."""

    __slots__ = ("id", "title", "path", "zone", "classification", "content_hash",
                 "body_sha", "meta", "prov", "valid_date", "commit_date",
                 "names", "stems", "marker", "retired", "has_predecessor", "body",
                 "email_linkable", "email_claimed", "untrusted", "ext")

    def __init__(self, *, row: Mapping[str, Any], meta: Mapping[str, Any],
                 body: str) -> None:
        self.id = str(row["id"])
        self.title = str(row.get("title") or self.id)
        self.path = str(row.get("path") or "")
        self.zone = str(row.get("zone") or "")
        self.classification = str(row.get("classification") or "")
        self.content_hash = str(row.get("content_hash") or "")
        self.meta = dict(meta)
        self.body = body
        self.body_sha = str(meta.get("sha256") or "")
        self.prov = verified_provenance(meta)
        #: does this note carry a HOST-VERIFIED link another note can join on?
        self.email_linkable = bool(
            self.prov.get("conversation_id") or self.prov.get("sender"))
        #: does it carry an email provenance story AT ALL, verified or not?
        #: CUR-01's name families are for the notes that carry NONE. A note
        #: with UNVERIFIED `provenance.*` claims arrived through an untrusted
        #: lane, which makes its title/filename attacker-chosen too — it must
        #: not sidestep the verification gate by falling back to the name join.
        self.email_claimed = self.email_linkable or any(
            str(meta.get(k) or "").strip() for k in provenance.CLAIM_KEYS)
        #: DDP-01's trust guard, same two keys: a `status: draft` or
        #: `provenance.trust: untrusted` note must never be OFFERED as the
        #: successor that retires a trusted one. Propose-only is not a licence
        #: to put a spoofable "Contract FINAL" draft in front of the owner.
        self.untrusted = (
            str(meta.get("status", "")).strip().casefold() == "draft"
            or str(meta.get("provenance.trust", "")).strip().casefold() == "untrusted")
        self.retired = (
            bool(str(meta.get("superseded_by") or "").strip())
            or str(meta.get("is_latest_version", "")).strip().casefold() == "false")
        self.has_predecessor = bool(
            str(meta.get("previous_version") or meta.get("replaces") or "").strip())
        self.valid_date = _valid_date(row, meta, self.prov)
        self.commit_date = max(str(row.get("created") or ""),
                               str(row.get("updated") or ""))
        # Every name this DOCUMENT can be identified by: its own id/title plus
        # the archived original's filename (`origin:` — what the counterparty
        # actually called the file).
        origin = nfc(meta.get("origin")).strip()
        origin_name = Path(origin).name if origin else ""
        #: the archived original's format — what tells a format twin apart
        self.ext = Path(origin_name).suffix.casefold() if origin_name else ""
        self.names = tuple(n for n in (origin_name, self.title, self.id) if n)
        self.stems = {s for s in (family_stem(n) for n in self.names) if s}
        # The SUBJECT is deliberately excluded from the identity stems and used
        # only for ordinal markers ("…— v2 attached"). A subject belongs to a
        # THREAD, not a document: every attachment in one conversation shares
        # it, so treating it as identity makes "same thread" and "same
        # document" the same test — which is exactly how two different
        # agreements sent under one subject line become a false supersede.
        subject = nfc(meta.get(provenance.SUBJECT_KEY)).strip() if self.prov else ""
        self.marker = next(
            (m for m in (version_marker(n) for n in self.names + ((subject,) if subject else ()))
             if m is not None), None)


def _valid_date(row: Mapping[str, Any], meta: Mapping[str, Any],
                prov: Mapping[str, str]) -> str:
    """The date this note's content is valid AT — same precedence
    ``auto_version_chains`` uses, with the HOST-VERIFIED sent date slotted in
    ahead of the capture date (a re-capture months later is not a new version).
    """
    for value in (row.get("effective_date"), row.get("document_date"),
                  meta.get("effective_date"), meta.get("document_date"),
                  prov.get("sent"), row.get("created"), meta.get("captured")):
        text = str(value or "").strip()
        if text:
            return text[:10]
    return ""


# -- the decision rule --------------------------------------------------------
def pair_key(a: str, b: str) -> str:
    """Direction-INDEPENDENT identity of a pair. A rejected pair is never
    re-asked, not even with the two notes swapped."""
    lo, hi = sorted((str(a), str(b)))
    return f"{lo}::{hi}"


# -- similarity ---------------------------------------------------------------
_SIGNATURE_CUT_RE = re.compile(r"^\s*(?:--\s*|__+|-{5,})$")
# Copy of `cos._FORWARD_WRAPPER_RE`; `tests/test_core_without_cos.py` pins them equal.
_FORWARD_WRAPPER_RE = re.compile(
    r"^(?:-{2,}\s*(?:original message|forwarded message)\s*-{2,}"
    r"|begin forwarded message:"
    r"|(?:from|sent|to|cc|bcc|subject|date|reply-to)\s*:.*"
    r"|on\b.{0,160}\bwrote:)$",
    re.IGNORECASE)


def similarity_text(body: str) -> str:
    """The material a body actually contributes: quoted reply chains, forward
    headers and the signature block REMOVED.

    Deliberately not ``cos.canonical_evidence_text``, which de-quotes and KEEPS
    those lines (correct for a content fingerprint, wrong here): email
    boilerplate otherwise dominates cosine between any two messages in one
    thread, and two unrelated one-line replies under a long quoted chain score
    ~0.996. The forward-header pattern is a copy of that function's (ADR 0013:
    core does not import COS); a test keeps the two identical.
    """
    kept: list[str] = []
    for raw in str(body or "").splitlines():
        if _SIGNATURE_CUT_RE.match(raw):
            break
        line = raw.strip()
        if not line or line.startswith(">") or _FORWARD_WRAPPER_RE.match(line):
            continue
        kept.append(line)
    return " ".join(" ".join(kept).split()).casefold()[:MAX_BODY_CHARS]


def _similarity(index: Any, cache: dict[str, list[float]],
                a: NoteView, b: NoteView) -> float | None:
    from .retrieval.vectors import cosine

    vecs = []
    for note in (a, b):
        if note.id not in cache:
            text = similarity_text(note.body)
            if not text:
                cache[note.id] = []
            else:
                cache[note.id] = index.embedder.embed_batch(
                    [text], is_query=False)[0]
        vecs.append(cache[note.id])
    if not vecs[0] or not vecs[1]:
        return None
    # float() is LOAD-BEARING, not cosmetic. `vectors.cosine` is annotated
    # `-> float` but returns whatever arithmetic on its inputs produces, and the
    # REAL embedder hands back numpy `float32` rows — so the score, and every
    # signal dict it lands in, becomes a `numpy.float32` that `json.dumps`
    # refuses. That killed the whole fold at its first serialization
    # (`TypeError: Object of type float32 is not JSON serializable`, measured
    # 2026-07-31 on the deployed engine against real ingested .eml pairs), and
    # the test suite never saw it because every fixture pins
    # `BRAIN_EMBEDDER=hash`, whose vectors are plain Python floats. One
    # conversion here, at the ONE place a similarity enters this module.
    return float(cosine(vecs[0], vecs[1]))


# -- CUR-01: the curated-coverage metric --------------------------------------
#: Notes carrying REAL supersession frontmatter — a link that actually landed,
#: through `core.supersede`, on disk. Membership of a DETECTED family is
#: deliberately NOT counted: a vault of Draft/Final pairs would read ~90%
#: "covered" on day one with not one link written, and the number would then
#: report success for a proposal queue nobody ever drained. The two are
#: reported side by side and never added together.
_COVERAGE_SQL = (
    "SELECT COUNT(*), SUM(CASE WHEN COALESCE(superseded_by, '') <> '' "
    "OR COALESCE(previous_version, '') <> '' "
    "OR LOWER(COALESCE(is_latest_version, '')) = 'false' THEN 1 ELSE 0 END) "
    "FROM notes")


def coverage(conn: Any) -> dict[str, Any]:
    """How much of the vault the CURRENCY layer can actually see, per run.

    ``notes`` is every indexed note; ``linked`` is how many carry supersession
    frontmatter (``superseded_by``, ``previous_version``, or a retired
    ``is_latest_version``); ``ratio`` is the two divided. Pure — one COUNT.
    """
    total, linked = conn.execute(_COVERAGE_SQL).fetchone()
    total = int(total or 0)
    linked = int(linked or 0)
    return {"notes": total, "linked": linked,
            "ratio": round(linked / total, 4) if total else 0.0}


# -- the generator ------------------------------------------------------------
_SCOPE_SQL = (
    "SELECT id, title, path, zone, classification, content_hash, created, "
    "updated, document_date, effective_date, is_latest_version, superseded_by "
    "FROM notes WHERE zone = 'raw' OR type IN ('source', 'source-derived')")
_RECENT_SQL = (
    "SELECT COUNT(*) FROM notes "
    "WHERE (zone = 'raw' OR type IN ('source', 'source-derived')) "
    "AND MAX(COALESCE(created, ''), COALESCE(updated, '')) >= ?")


def _signed_hashes(core: Any) -> dict[str, str]:
    """Vault-relative path -> the newest content hash the HOST audit chain
    signed for it. The chain lives off the VM-writable mount; no chain (the VM
    leg) or an unreadable one gives ``{}``, so nothing counts as verified."""
    audit = getattr(core, "audit", None)
    try:
        return audit.latest_signed_hashes() if audit is not None else {}
    except Exception:  # noqa: BLE001 — unreadable chain: fail closed
        return {}


def _load(core: Any) -> list[NoteView]:
    from .index_stages.sync import _chain_key

    cols = ("id", "title", "path", "zone", "classification", "content_hash",
            "created", "updated", "document_date", "effective_date",
            "is_latest_version", "superseded_by")
    out: list[NoteView] = []
    signed: dict[str, str] | None = None     # read once, and only if a note claims it
    for row in core.index.conn.execute(_SCOPE_SQL).fetchall():
        rec = dict(zip(cols, row))
        path = Path(str(rec["path"]))
        if not path.is_absolute():
            path = Path(core.vault) / path
        # ONE read: the bytes hashed below are the bytes parsed, so a mount
        # writer cannot swap the file between the check and the use.
        try:
            raw = read_regular_bytes(path)
            # read_text's universal newlines, so content_hash below is unchanged
            text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        except (OSError, UnicodeDecodeError):
            continue
        meta, body = frontmatter.parse_text(text)
        # F96: `provenance.verified` is host-earned but this file sits on the
        # VM-writable mount. Honour it only while the bytes are the ones the
        # host chain signed; else it is an unverified claim (drift).
        if provenance.VERIFIED_KEY in meta:
            if signed is None:
                signed = _signed_hashes(core)
            if (signed.get(_chain_key(str(path), Path(core.vault)))
                    != hashlib.sha256(raw).hexdigest()):
                meta = provenance.without_host_only(meta)
        rec["path"] = str(path)
        # The hash of what is ON DISK NOW, not the index column: this fold runs
        # BEFORE the umbrella's sync, so the indexed hash can lag the file. A
        # lagging hash would become a proposal precondition that fails at apply
        # time for no real reason.
        rec["content_hash"] = sha256_text(text)
        out.append(NoteView(row=rec, meta=meta, body=body))
    return out


# -- the proposal stages (moved from maintenance/versionlink_stages.py, which
# re-exports them: this lane sits below brain.maintenance) -------------------
#: Which format of ONE version is the primary when a pair are format twins:
#: earlier wins. The curated text extraction first, the render last; a format
#: not listed ranks after every listed one, and two unlisted formats never
#: orient (no rule, no proposal).
FORMAT_PREFERENCE = (".md", ".txt", ".docx", ".doc", ".pptx", ".ppt",
                     ".xlsx", ".xls", ".html", ".htm", ".pdf")


def format_rank(ext: str) -> int:
    """Position in :data:`FORMAT_PREFERENCE`; ``len`` for an unlisted one."""
    try:
        return FORMAT_PREFERENCE.index(ext.casefold())
    except ValueError:
        return len(FORMAT_PREFERENCE)


def _direction_signals(old: Any, new: Any) -> tuple[dict[str, Any], dict[str, Any] | None]:
    signals: dict[str, Any] = {}
    if not (old.valid_date and new.valid_date and new.valid_date > old.valid_date):
        return signals, {"verdict": "skip", "reason": "no strictly newer valid date",
                         "signals": signals}
    signals["newer_date"] = {"old": old.valid_date, "new": new.valid_date}
    return signals, None


def _rendition_signals(old: Any, new: Any, signals: dict[str, Any]) -> bool:
    """The format-twin exception to the date rule: a shared name stem, two
    DIFFERENT original formats, no advancing version marker, and ``new`` the
    preferred format. Sets ``signals["rendition"]`` and returns True; a pair
    that fails any part is left to the date rule's verdict."""
    if old.email_claimed or new.email_claimed:
        return False
    if not (old.stems & new.stems) or not old.ext or not new.ext or old.ext == new.ext:
        return False
    if old.marker != new.marker:
        return False  # an advancing marker is a version, not a rendition
    if format_rank(new.ext) >= format_rank(old.ext):
        return False
    signals["rendition"] = {"old_format": old.ext, "new_format": new.ext}
    return True


def _add_family_signals(old: Any, new: Any, signals: dict[str, Any]) -> bool:
    shared = sorted(old.stems & new.stems)
    if shared:
        signals["name_family"] = shared[0]
    if old.prov.get("conversation_id") and (
            old.prov["conversation_id"] == new.prov.get("conversation_id")):
        signals["conversation"] = old.prov["conversation_id"]
    if old.prov.get("sender") and old.prov["sender"] == new.prov.get("sender"):
        signals["sender"] = old.prov["sender"]
    if signals.get("conversation") or signals.get("sender"):
        signals["family_class"] = FAMILY_EMAIL
    elif signals.get("name_family") and not (old.email_claimed or new.email_claimed):
        signals["family_class"] = FAMILY_NAME
    else:
        return False
    return True


def _marker_result(
    old: Any, new: Any, signals: dict[str, Any], similarity: float | None,
    threshold: float,
) -> tuple[bool, dict[str, Any] | None]:
    marker_ok = False
    if signals.get("rendition"):
        return False, None  # equal markers are expected on one version twice
    if old.marker and new.marker:
        signals["version_markers"] = {"old": list(old.marker), "new": list(new.marker)}
        same_scale = old.marker[0] == new.marker[0]
        if same_scale and new.marker[1] > old.marker[1]:
            marker_ok = True
        elif signals.get("name_family") or (
                similarity is not None and similarity >= threshold):
            reason = (
                "version markers do not advance with the dates "
                f"({old.marker[0]}:{old.marker[1]} dated {old.valid_date} vs "
                f"{new.marker[0]}:{new.marker[1]} dated {new.valid_date})"
                if same_scale else
                "version markers are on different scales "
                f"({old.marker[0]} vs {new.marker[0]})")
            return False, {"verdict": "ambiguous", "reason": reason,
                           "signals": signals}
    if marker_ok:
        signals["version_advance"] = {"old": old.marker[1], "new": new.marker[1]}
    return marker_ok, None


def analyze(old: "NoteView", new: "NoteView", *, similarity: float | None,
            threshold: float) -> dict[str, Any]:
    """Verdict for ONE oriented pair (``new`` is the later-dated side).

    Returns ``{"verdict": "propose"|"ambiguous"|"skip", "reason": str,
    "signals": {...}}``. ``signals`` records WHICH signals fired and their
    values — evidence the owner sees, never a bare confidence number.
    """
    signals, early = _direction_signals(old, new)
    if early and not _rendition_signals(old, new, signals):
        return early
    if not _add_family_signals(old, new, signals):
        return {"verdict": "skip",
                "reason": "no HOST-VERIFIED shared conversation or sender, and "
                          "no shared document name on two notes without one",
                "signals": signals}
    marker_ok, early = _marker_result(old, new, signals, similarity, threshold)
    if early:
        return early
    if similarity is not None:
        signals["similarity"] = round(similarity, 6)
    near_dup = similarity is not None and similarity >= threshold
    if not (signals.get("name_family") or marker_ok):
        return {"verdict": "skip",
                "reason": "no name-identity signal (different documents in one "
                          "thread look exactly like this)", "signals": signals}
    if not (near_dup or marker_ok):
        return {"verdict": "skip",
                "reason": f"content similarity {similarity!r} below "
                          f"{threshold} and no advancing version marker",
                "signals": signals}
    if signals.get("rendition") and not near_dup:
        return {"verdict": "skip",
                "reason": f"format twin by name, but content similarity "
                          f"{similarity!r} below {threshold}: the two formats "
                          "may not carry the same text", "signals": signals}
    if near_dup:
        signals["near_duplicate"] = {"score": round(similarity or 0.0, 6),
                                      "threshold": threshold}
    return {"verdict": "propose",
            "reason": ("another format of the same version"
                       if signals.get("rendition") else "deduced from email context"),
            "signals": signals}


def _has_recent_successor(core: Any, cutoff: str) -> bool:
    return bool(core.index.conn.execute(
        _RECENT_SQL, (cutoff,)).fetchone()[0])


def _build_groups(notes: list["NoteView"]) -> dict[tuple[str, str], list[str]]:
    boilerplate = _boilerplate_patterns()
    groups: dict[tuple[str, str], list[str]] = {}
    for note in notes:
        if note.email_claimed:
            for field in ("conversation_id", "sender"):
                value = note.prov.get(field)
                if value:
                    groups.setdefault((field, value), []).append(note.id)
            continue
        if _matches_boilerplate_pattern(note.id, boilerplate):
            continue
        for stem in note.stems:
            groups.setdefault(("stem", stem), []).append(note.id)
    return groups


def _partner_ids(
    note: "NoteView", groups: dict[tuple[str, str], list[str]], by_id: dict[str, "NoteView"],
) -> list[str]:
    if note.email_claimed:
        keys = [("conversation_id", note.prov.get("conversation_id") or ""),
                ("sender", note.prov.get("sender") or "")]
    else:
        keys = [("stem", stem) for stem in sorted(note.stems)]
    partners: list[str] = []
    for key in keys:
        for partner_id in groups.get(key, ()):
            if partner_id != note.id and partner_id not in partners:
                partners.append(partner_id)
    partners.sort(key=lambda partner_id: (
        by_id[partner_id].valid_date, by_id[partner_id].commit_date, partner_id),
        reverse=True)
    return partners


def _orient(a: "NoteView", b: "NoteView") -> tuple["NoteView", "NoteView"]:
    """(predecessor, successor). Dates order a pair when they can; a pair the
    dates cannot order (equal, or one missing) is oriented by format
    preference so a format twin's PRIMARY is the successor, then by id."""
    if a.valid_date and b.valid_date and a.valid_date != b.valid_date:
        return (a, b) if a.valid_date < b.valid_date else (b, a)
    ra, rb = format_rank(a.ext), format_rank(b.ext)
    if ra != rb:
        return (a, b) if ra > rb else (b, a)
    return (a, b) if (a.valid_date, a.id) <= (b.valid_date, b.id) else (b, a)


def _skip_pair(old: "NoteView", new: "NoteView", proposed_ids: set[str]) -> bool:
    if old.retired or old.id == new.id:
        return True
    old_family = version_family_key(old.id)
    new_family = version_family_key(new.id)
    if old_family and new_family and old_family[0] == new_family[0]:
        return True
    if old.body_sha and old.body_sha == new.body_sha:
        return True
    if not (old.email_claimed or new.email_claimed) and old.untrusted != new.untrusted:
        return True
    first, second = _orient(old, new)
    return (first.id in proposed_ids or second.id in proposed_ids
            or second.has_predecessor)


def _append_verdict(
    report: dict[str, Any], verdict: dict[str, Any], first: "NoteView", second: "NoteView",
    key: str,
) -> None:
    if verdict["verdict"] == "propose":
        report["candidates"].append({
            "old_id": first.id, "new_id": second.id, "pair_key": key,
            "old_title": first.title, "new_title": second.title,
            "old_sha256": first.content_hash, "new_sha256": second.content_hash,
            "old_classification": first.classification,
            "new_classification": second.classification,
            "signals": verdict["signals"],
        })
    elif verdict["verdict"] == "ambiguous":
        report["ambiguous"].append({
            "old_id": first.id, "new_id": second.id, "pair_key": key,
            "reason": verdict["reason"], "signals": verdict["signals"],
        })


def _process_partner(
    core: Any, report: dict[str, Any], old: "NoteView", new: "NoteView",
    threshold: float, seen: set[str], proposed_ids: set[str],
    cache: dict[str, list[float]],
) -> bool:
    key = pair_key(old.id, new.id)
    if key in seen or _skip_pair(old, new, proposed_ids):
        return False
    if report["pairs_examined"] >= MAX_PAIRS:
        return True
    report["pairs_examined"] += 1
    seen.add(key)
    first, second = _orient(old, new)
    similarity = _similarity(core.index, cache, first, second)
    verdict = analyze(first, second, similarity=similarity, threshold=threshold)
    _append_verdict(report, verdict, first, second, key)
    if verdict["verdict"] == "propose":
        proposed_ids.update({first.id, second.id})
    return False


def _generate_report(
    core: Any, notes: list["NoteView"], *, cutoff: str, threshold: float,
    exclude: Iterable[str], report: dict[str, Any],
) -> dict[str, Any]:
    by_id = {note.id: note for note in notes}
    groups = _build_groups(notes)
    cache: dict[str, list[float]] = {}
    seen: set[str] = set(exclude)
    proposed_ids: set[str] = set()
    for new in sorted(notes, key=lambda note: (note.commit_date, note.id), reverse=True):
        if new.commit_date < cutoff or new.retired:
            continue
        partners = _partner_ids(new, groups, by_id)
        for partner_id in partners[:MAX_PARTNERS]:
            if _process_partner(
                    core, report, by_id[partner_id], new, threshold, seen,
                    proposed_ids, cache):
                report["truncated"] = True
                break
        if report["truncated"]:
            break
    return report


def generate(core: Any, *, cutoff: str, exclude: Iterable[str] = (),
             threshold: float | None = None) -> dict[str, Any]:
    """Nominate version-link candidates over the in-scope corpus.

    ``cutoff`` is an ISO date: only notes committed on or after it are
    considered as SUCCESSORS (predecessors may be arbitrarily old). ``exclude``
    is the set of :func:`pair_key` values already decided (proposed, rejected,
    applied or declined) — never re-asked.

    Pure: reads the index + note files, writes nothing.
    """
    selected_threshold = (
        min_similarity() if threshold is None else threshold)
    report: dict[str, Any] = {"candidates": [], "ambiguous": [],
                              "pairs_examined": 0, "truncated": False}
    if not _has_recent_successor(core, cutoff):
        return report
    notes = _load(core)
    return _generate_report(
        core, notes, cutoff=cutoff, threshold=selected_threshold,
        exclude=exclude, report=report)
