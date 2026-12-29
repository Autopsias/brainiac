"""The ``inbox/_deliverables/`` drop lane (DLV-09).

Moved here from ``brain.ingest.deliverables``: the lane calls the
declared-supersession and the ingested-record modules, which sit above
``brain.ingest``. The ingest pipeline does not import this module; the caller
(``BrainCore.ingest_dropzone``) passes it in as ``run_ingest(..., lane=...)``.

Dropping a finished output in one folder is the whole capture gesture. The lane
ingests the payload exactly as the ordinary drop zone does, and ADDITIONALLY
writes one brain-zone anchor note carrying ``deliverable: true``, the project
taken from the subfolder name, and ``source: [[raw/<id>]]``.

Four properties this module exists to hold, each one a hardening finding:

* **Payload and anchor land together or not at all.** A raw source with no
  anchor is invisible to the shelf; a stranded anchor points at nothing. The
  archived original, the signed raw note and the anchor are three separate
  ordered stages, so a HOST-PRIVATE journal spans them and the NEXT run
  finishes what a kill interrupted. ``raw/`` is immutable, so recovery is
  FORWARD only — finish the anchor, never roll the archived original back. The
  journal is host-private for the supersede journal's reason: it is replayed
  through the audited ``write_note``, so a VM-writable one is an unsigned host
  write command. Beside it, ``anchor_for`` keeps a host-private sha256 -> raw id
  record (F33, ``deliverables_ingested``): the absorb driver's "already ingested",
  since the mount's VM-writable ``ingest-manifest.json`` no longer decides that.

* **The lane declares its own classification, and it governs ADMISSION.**
  ``pipeline._meta`` declares ``Internal`` for every drop-zone ingest and
  ``tierguard`` only ever RAISES against an existing higher-tier twin — so a
  UNIQUE synthesis would be admitted at ``Internal`` whatever any downstream
  note recorded, and the raw source is independently retrievable, so an
  Internal-capped reader (the Cowork VM) reaches it. The declared tier is read
  from a ``.classification`` control file and applied to the raw source AND the
  anchor BEFORE the guard runs. No file, or an unreadable one, means **MNPI**.

* **A byte-identical twin already sitting LOWER is refused, never quietly
  deduplicated.** The ordinary duplicate path files the drop aside and leaves
  the existing low copy exactly where it is — reachable at its low tier.

* **A failed import keeps the tier and the project (SEC-07).** A claim sits in a
  folder whose path names both (``brain.ingest.deliverable_claims``). After an
  error or a kill it stays there and the next run tries it again; one that cannot
  be imported moves to ``inbox/_held/``. Neither ever goes to the ordinary inbox.
"""
from __future__ import annotations

import hashlib

from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import classification as CLS
from .. import supersede_declared as SUP
from .._support.regular_file import read_regular_bytes, read_regular_text
from ..ingest import deliverable_claims as claims
from ..ingest import pipeline_files as files
from ..ingest.deliverables_anchor import (  # re-exported as DLV.*
    _ANCHOR_SUBTREE, PRODUCED_BY as PRODUCED_BY, anchor_id, anchor_rel, existing_anchor_rel)
from ..supersession import durable_journal
from . import ingested
from .ingested import journal_path as journal_path

if TYPE_CHECKING:  # the stage record
    from ..ingest.pipeline_stages import ClaimRecord

#: The drop folder, and one optional level of ``<project>/`` beneath it.
DELIVERABLES_DIRNAME = "_deliverables"
#: The per-folder tier declaration. Most specific wins; absent/unreadable ⇒ MNPI.
CLASSIFICATION_FILENAME = ".classification"
#: Fails to the most restrictive tier, NOT to the drop zone's ``Internal``.
DEFAULT_CLASSIFICATION = "MNPI"



# ---------------------------------------------------------------------------
# scan + declared classification
# ---------------------------------------------------------------------------

def scan(inbox: Path) -> dict[Path, str | None]:
    """Payloads under ``_deliverables/``, each mapped to its project (or None).

    ONE level of nesting: ``_deliverables/<file>`` carries no project,
    ``_deliverables/<project>/<file>`` takes the folder name. Anything deeper is
    simply not seen — the premise is a folder an owner can scan in Finder, and a
    recursive walk here would silently ingest whole trees a drag-and-drop
    dropped by accident.
    """
    root = inbox / DELIVERABLES_DIRNAME
    if not root.is_dir() or root.is_symlink():
        return {}
    found: dict[Path, str | None] = {}
    for entry in sorted(root.iterdir()):
        if entry.name.startswith("."):
            continue
        if _ingestable(entry):
            found[entry] = None
        elif entry.is_dir() and not entry.is_symlink():
            for child in sorted(entry.iterdir()):
                if not child.name.startswith(".") and _ingestable(child):
                    found[child] = entry.name
    return found


def _ingestable(path: Path) -> bool:
    return (path.is_file() and not path.is_symlink()
            and not path.name.endswith(SUP.SIDECAR_SUFFIX))  # SUP-01: a control file


def control_file(path: Path, inbox: Path) -> Path | None:
    """The control file that DECIDES this drop's tier, or ``None`` if none does.

    Own folder first, then ``_deliverables/`` — the FIRST one that exists
    decides; :func:`classification_for` says why a broken one may not fall
    through to a permissive one.
    """
    for directory in (path.parent, inbox / DELIVERABLES_DIRNAME):
        control = directory / CLASSIFICATION_FILENAME
        if control.is_file():
            return control
    return None


def classification_for(path: Path, inbox: Path) -> str:
    """The tier THIS drop is admitted at — the most specific declaration wins.

    The FIRST control file that exists decides, even when its contents are
    unreadable or not a known tier: falling through a broken project-level
    declaration to a permissive root-level one would silently downgrade the drop
    it was written to protect (EXC-01 — a bad label is the ABSENCE of one, never
    an assertion of a lower tier).

    STATED LIMIT, and it is why :func:`note_declassification` exists: a
    well-formed LOWER value IS honoured, from a file in the same drop tree the
    payload arrives in. Raise-only cannot fix it — ``MNPI`` is the top tier, so
    this file exists only to declassify. Owner ruling 2026-08-26: honour it and
    REPORT it. Full reasoning in ``docs/security-acceptances.md`` A-04.
    """
    if (origin := claims.origin_of(path)) is not None:  # a retry: declared when it was claimed
        return origin.level
    control = control_file(path, inbox)
    if control is None:
        return DEFAULT_CLASSIFICATION
    try:
        declared = read_regular_text(control).strip()
    except OSError:
        return DEFAULT_CLASSIFICATION
    return declared if declared in CLS.TIERS else DEFAULT_CLASSIFICATION


def note_declassification(report: dict[str, Any], tier: str) -> None:
    """Record a drop admitted BELOW the lane default (A-04).

    The TIER only — never the folder, never the filename; see
    ``maintenance_retention.deliverable_declassification_findings`` for why the
    operator-facing text may carry no document identity at all.
    """
    if CLS.RANK[tier] >= CLS.RANK[DEFAULT_CLASSIFICATION]:
        return
    report.setdefault("declassified", []).append({"tier": tier})


# ---------------------------------------------------------------------------
# the stage hooks — the whole lane lives here, `pipeline_stages` calls them
# through `DrainRecord.lane`
# ---------------------------------------------------------------------------

def declare_tier(record: "ClaimRecord") -> None:
    """Put the LANE's declared tier on the frontmatter BEFORE the guard runs.

    ``pipeline._meta`` declares ``Internal`` for every drop-zone ingest and the
    guard only ever RAISES against an existing higher-tier twin, so a UNIQUE
    synthesis would otherwise be admitted at ``Internal`` however sensitive it
    is — and its raw source is independently retrievable, so an Internal-capped
    reader reaches it whatever the anchor says.
    """
    record.meta["classification"] = record.requested_classification
    record.meta["provenance.produced_by"] = PRODUCED_BY
    SUP.stamp(record)


def open_journal(record: "ClaimRecord") -> None:
    """Record the intent BEFORE the first of the three writes (archived
    original, signed raw note, anchor), so a kill anywhere across them leaves a
    forward-recovery record. ``anchor_for`` closes it on success; an entry whose
    raw note never landed is dropped by ``recover``."""
    journal_open(record.drain.vault, record.slug, _payload(record))


def rename_journal(record: "ClaimRecord", old_slug: str) -> None:
    """Move this file's entry to the id its raw note will really have."""
    vault = record.drain.vault
    pending = _load(vault)
    _store(vault, {k: v for k, v in pending.items()
                   if (v.get("slug"), v.get("original_sha")) != (old_slug, record.original_sha)})
    open_journal(record)


def anchor_for(record: "ClaimRecord", entry: dict[str, Any]) -> None:
    """Write the brain-zone anchor beside the raw source it marks.

    A failure here is DEFERRED, never raised: the raw note already landed and
    saying otherwise would misreport the run. The journal entry survives, so the
    next drain finishes the anchor — or reports the payload unanchored.
    """
    # FIRST, so a kill in or after the anchor write still leaves it: the signed bytes'
    # sha -> final id. Unguarded, like ``journal_open`` in the same drain's private
    # dir. A kill before this line falls back to the drain's visible ``duplicates``.
    ingested.remember(record.drain.vault, record.original_sha, record.slug)
    try:
        entry["deliverable_anchor"] = write_anchor(record.drain.core, _payload(record))
    except Exception as exc:  # noqa: BLE001 — reported, and retried next run
        entry["deliverable_anchor"] = f"deferred:{type(exc).__name__}: {exc}"
        return SUP.note_declaration(record, entry)
    SUP.note_declaration(record, entry)
    entry["project"] = record.project
    journal_close(record.drain.vault, record.slug)


def _payload(record: "ClaimRecord") -> dict[str, Any]:
    return {
        "slug": record.slug,
        "title": record.orig_name,
        "project": record.project,
        "classification": record.classification,
        "created": record.drain.today,
        "original_sha": record.original_sha,
    }


# ---------------------------------------------------------------------------
# the cross-tier refusal
# ---------------------------------------------------------------------------

def low_twin_tier(vault: Path, existing_id: str, declared: str) -> str | None:
    """The existing note's tier when a byte-identical twin sits BELOW
    ``declared`` — the cross-tier conflict, named. ``None`` means no conflict.

    ONE definition, because two callers reach the same situation by different
    routes: the drain below, which quarantines the drop, and the absorption
    driver's already-present branch, which never drains at all and so would
    otherwise report the leak as a success.

    An existing note carrying NO recognised classification is a conflict too (a
    missing label is not an assertion that the twin is already high enough) and
    is reported as ``""`` — a conflict, not an absence of one.
    """
    existing = files.existing_note_classification(vault, existing_id)
    if existing in CLS.TIERS and CLS.rank(existing) >= CLS.rank(declared):
        return None
    return existing or ""


def refuse_low_twin(record: "ClaimRecord", existing_id: str) -> "ClaimRecord | None":
    """Refuse a drop whose byte-identical twin sits BELOW its declared tier.

    ``None`` means "not a conflict — handle it as the ordinary duplicate it is".

    The ordinary duplicate path files the drop aside and leaves the existing
    note untouched, which keeps the low copy independently retrievable at its
    low tier — the exact leak the declared classification exists to prevent.
    Raising an already-signed note's tier is an audited owner act
    (``brain write``), never something a drop-zone scan performs by itself, so
    the lane refuses and names both sides instead.

    An existing note carrying NO recognised classification is a conflict too: a
    missing label is not an assertion that the twin is already high enough.

    A retry of a scan is no conflict: nobody declared its tier. It is the level of
    the twin itself, which a conflict floor can hold above the stored label.
    """
    assert record.claimed is not None
    existing = low_twin_tier(
        record.drain.vault, existing_id, record.requested_classification)
    if existing is None or claims.is_retry(record.claimed):
        return None
    reason = "deliverable_tier_conflict"
    record.held = files.quarantine_claim(record.claimed, record.drain.quarantine_dir, reason, [
        f"identical content is already ingested as raw/{existing_id}.md at "
        f"{existing or '(no classification)'}, below this drop's declared "
        f"{record.requested_classification}. Ingesting now would file this drop "
        f"aside and leave the lower copy independently retrievable. Raise the "
        f"existing note through the audited path first, then re-drop.",
    ])
    record.append("quarantined", {
        "file": record.claimed.name,
        "reason": reason,
        "existing_id": existing_id,
        "existing_classification": existing,
        "declared_classification": record.requested_classification,
    })
    record.terminal = True
    return record


# ---------------------------------------------------------------------------
# the anchor note
# ---------------------------------------------------------------------------

# Extensions a produced document actually arrives with. Deliberately a closed
# list: a title like "Exec Review v4.1" has a dot-suffix too, and stripping
# ".1" from it would be worse than the filename it replaced.
_DOC_SUFFIXES = frozenset({
    ".md", ".txt", ".pdf", ".doc", ".docx", ".xls", ".xlsx",
    ".ppt", ".pptx", ".html", ".htm", ".csv", ".rtf", ".odt",
})


def display_title(raw: str, slug: str) -> str:
    """A readable title for an anchor whose only name is a source FILENAME.

    The drop lane and the absorption driver both title an anchor from the file
    it came from, so the shelf README rendered `NORTHWIND2210_Rollout_Memo.docx` in
    the same column as written sentences. This turns the filename into prose
    WITHOUT inventing anything: the extension goes, `_` becomes a space, runs of
    whitespace collapse. Nothing else — the identifier in `NORTHWIND2210` is the part
    an owner searches for, so case and digits are left exactly as they are.

    A title that is not filename-shaped is returned untouched, so the 76 notes
    that carry a written title keep it.
    """
    text = (raw or "").strip()
    if not text:
        return slug
    stem, dot, suffix = text.rpartition(".")
    if dot and stem and f".{suffix.lower()}" in _DOC_SUFFIXES:
        text = stem
    text = " ".join(text.replace("_", " ").split())
    return text or slug


def anchor_text(entry: dict[str, Any]) -> str:
    """The anchor note's bytes.

    The BODY carries a bare ``[[<raw-id>]]`` citation, not the ``[[raw/<id>]]``
    form — that one belongs in ``source:`` frontmatter and creates no graph edge
    (BAK-04), so a body using it would leave the source counted as unlinked.
    """
    from .. import frontmatter as fm

    slug = str(entry["slug"])
    # ONE derivation for both the frontmatter title and the body heading — they
    # were separate expressions, and fixing only the first left the filename
    # rendering as the note's H1.
    title = display_title(str(entry.get("title") or ""), slug)
    project = entry.get("project")
    lines = [
        "---",
        f"id: {fm.yaml_scalar(anchor_id(slug))}",
        f"title: {fm.yaml_scalar(title)}",
        # Orthogonal to `type:`, never a member of its vocabulary — `type` is
        # single-valued and load-bearing (`type: decision` IS the decision
        # layer), so a produced document keeps whatever type it really is.
        "type: note",
        f"classification: {fm.yaml_scalar(entry['classification'])}",
        f"created: {fm.yaml_date(entry['created'])}",
        f"updated: {fm.yaml_date(entry['created'])}",
        "deliverable: true",
    ]
    if project:
        lines.append(f"project: {fm.yaml_scalar(project)}")
    lines.append(f"source: {fm.yaml_scalar(f'[[raw/{slug}]]')}")
    lines.append(f"provenance.produced_by: {fm.yaml_scalar(PRODUCED_BY)}")
    lines.append("---")
    body = [
        "",
        f"# {title}",
        "",
        "A final output produced from vault content — the payload is the",
        "immutable archived original; this note carries the marker and any",
        "commentary the output needs.",
        "",
    ]
    if project:
        body.append(f"Project: [[{project}]]")
    # ponytail: a drop with no `<project>/` subfolder links only the raw source,
    # which is outside the brain-zone knowledge graph — so it registers as a
    # graph orphan (GRH-01). Using the project subfolder is the fix; inventing a
    # link target here would trade an orphan for a dangling link.
    body.append(f"Source: [[{slug}]]")
    body.append("")
    return "\n".join(lines) + "\n".join(body)


def write_anchor(core: Any, entry: dict[str, Any]) -> str:
    """Commit the anchor through the audited host write path. Returns its path."""
    rel = anchor_rel(str(entry["slug"]))
    core.write_note(
        rel,
        anchor_text(entry),
        reason=(
            f"deliverable anchor for raw/{entry['slug']}.md "
            f"(dropped in inbox/{DELIVERABLES_DIRNAME}/)"
        ),
        subtree=_ANCHOR_SUBTREE,
    )
    return rel


# ---------------------------------------------------------------------------
# the host-private recovery journal — see supersession/durable_journal.py
#
# On disk: one entry per file beside ``v`` and ``checksum``. The key is the slug,
# or ``slug~sha256`` while another file holds the slug. A slug starts with its
# date, so it can be neither. Flat on purpose: an older engine, which an update
# can roll back to, still finds every entry under a slug and drops the other keys.
# ---------------------------------------------------------------------------

JOURNAL_V = 1


class DropJournalUnreadable(RuntimeError):
    """The drop lane's journal exists but cannot be trusted. The file is KEPT:
    it is the only list of payloads whose anchor note may be missing."""


def _is_unsigned_journal(record: Any) -> bool:
    """Whether ``record`` is what an engine before the checksum wrote: only
    complete entries, neither ``v`` nor ``checksum``.

    Accepting it is safe here, and was not for the supersession journal. That
    one was read from a path the VM can write and holds the note text to sign.
    This one is read only from the host-private path, and ``recover`` anchors
    an entry only when the raw note itself says this lane wrote it. A torn file
    does not parse, and a cut or edited new one fails here or in ``verify``."""
    return isinstance(record, dict) and all(
        isinstance(entry, dict) and entry.get("slug") == slug
        and isinstance(entry.get("title"), str)
        and isinstance(entry.get("created"), str)
        and isinstance(entry.get("project"), (str, type(None)))
        and entry.get("classification") in CLS.TIERS
        for slug, entry in record.items())


def _load(vault: Any) -> dict[str, dict[str, Any]]:
    path = journal_path(vault)
    try:
        record = durable_journal.load(path)
        if record is None:
            return {}
        if not _is_unsigned_journal(record):
            durable_journal.verify(record, version=JOURNAL_V)
    except durable_journal.JournalUnreadable as exc:
        raise DropJournalUnreadable(
            f"the deliverables journal at {path} is unreadable ({exc}). It lists "
            "drops whose anchor note may be missing, so it was kept and no "
            "deliverable was taken in. Check that each recent deliverable in "
            "raw/ has its anchor note in brain/, then move the journal away to "
            "unblock the lane.") from exc
    return {k: v for k, v in record.items() if k not in ("v", "checksum")}


def _store(vault: Any, pending: dict[str, dict[str, Any]]) -> None:
    if pending:
        durable_journal.write_best_effort(journal_path(vault), pending, version=JOURNAL_V)
    else:
        durable_journal.clear_best_effort(journal_path(vault))


def journal_open(vault: Any, slug: str, entry: dict[str, Any]) -> None:
    """Record the intent BEFORE the first of the three writes."""
    pending = _load(vault)
    sha = entry.get("original_sha")
    key = next((k for k, v in pending.items()
                if (v.get("slug"), v.get("original_sha")) == (slug, sha)),
               f"{slug}~{sha}" if slug in pending else slug)
    pending[key] = entry
    _store(vault, pending)


def journal_close(vault: Any, slug: str) -> None:
    """Drop every entry for ``slug``: its anchor exists, so none has work left."""
    pending = _load(vault)
    left = {k: v for k, v in pending.items() if v.get("slug", k) != slug}
    if len(left) != len(pending):
        _store(vault, left)


def recover(core: Any, report: dict[str, Any]) -> None:
    """Finish any anchor a kill interrupted, or report the payload unanchored.

    Forward only. Three outcomes per journal entry:

    * the raw note never landed, or was not written by THIS lane (a re-drop
      deduplicated against an older ordinary ingest, an id collision) — nothing
      to finish, the entry is dropped;
    * the anchor already exists — the entry is dropped;
    * otherwise the anchor is written now, or the payload is reported
      ``anchored: false`` with the reason and the entry is KEPT for the next run.

    Raises :class:`DropJournalUnreadable` when the journal cannot be trusted.
    """
    from .. import frontmatter as fm

    vault = core.vault
    pending = _load(vault)
    if not pending:
        return
    done: list[str] = []
    for key, entry in sorted(pending.items()):
        slug = str(entry.get("slug") or key)
        if not _lane_wrote(fm, vault / "raw" / f"{slug}.md"):
            done.append(key)
            continue
        if existing_anchor_rel(vault, slug):
            done.append(key)
            continue
        if not _same_original(fm, vault, slug, entry):
            report.setdefault("deliverables", []).append({
                "id": slug, "anchored": False, "reason": "original_differs_from_raw_note"})
            continue
        try:
            rel = write_anchor(core, entry)
        except Exception as exc:  # noqa: BLE001 — reported, never swallowed
            report.setdefault("deliverables", []).append({
                "id": slug,
                "anchored": False,
                "reason": f"anchor_write_failed:{type(exc).__name__}: {exc}",
            })
            continue
        done.append(key)
        report.setdefault("deliverables", []).append({
            "id": slug, "note": rel, "anchored": True, "recovered": True,
        })
    if done:
        pending = _load(vault)
        for key in done:
            pending.pop(key, None)
        _store(vault, pending)


def recover_or_hold(core: Any, report: dict[str, Any],
                    drops: dict[Path, str | None]) -> dict[Path, str | None]:
    """:func:`recover` for a drain that also carries unrelated files. Returns
    the drops this run may take: all, or NONE while the journal is unreadable.

    Stopped BEFORE the claim: each one stays in its folder, under its own tier,
    and every run names it."""
    try:
        recover(core, report)
    except DropJournalUnreadable as exc:
        report["skipped"] += [
            {"file": journal_path(core.vault).name, "failed": True,
             "reason": f"deliverables_journal_unreadable: {exc}"},
            *({"file": path.name, "failed": True, **claims.claim_fields(path),
               "reason": "deliverables_journal_unreadable"} for path in sorted(drops))]
        return {}
    return drops


def _same_original(fm: Any, vault: Path, slug: str, entry: dict[str, Any]) -> bool:
    """Whether the raw note ``slug`` was made from the file this entry is about.
    An entry from an engine before the hash has nothing to compare."""
    sha = entry.get("original_sha")
    if not sha:
        return True
    try:
        meta, _ = fm.parse_text(read_regular_text(vault / "raw" / f"{slug}.md"))
        original = read_regular_bytes(vault / str(meta.get("origin") or ""))
    except (OSError, ValueError):  # ValueError: a NUL in ``origin``
        return False
    return hashlib.sha256(original).hexdigest() == sha


def _lane_wrote(fm: Any, note: Path) -> bool:
    """Whether ``note`` is a raw source THIS lane signed — read from its own
    ``provenance.produced_by`` stamp rather than from the journal's say-so, so a
    journal entry can never make the recovery pass anchor somebody else's note."""
    try:
        meta, _ = fm.parse_text(read_regular_text(note))
    except OSError:
        return False
    return str(meta.get("provenance.produced_by") or "") == PRODUCED_BY
