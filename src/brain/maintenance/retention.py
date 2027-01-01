"""Quarantine and duplicate-retention fold (CUT-02)."""
from __future__ import annotations

import datetime
import hashlib
import itertools as itertools
import json as json
import logging as logging
import re as re
import shlex as shlex
from pathlib import Path
from typing import Any
import os
import stat
import time

from .healthlog import pending_file_state
from .._support.regular_file import read_regular_text


# ---------------------------------------------------------------------------
# CUT-02 — quarantine & duplicate retention fold. The ingest pipeline
# (``ingest/pipeline.py``) parks two kinds of leftovers under ``inbox/`` that
# used to grow forever with nobody looking:
#   - ``_duplicate/`` — content that hashed identical to something already
#     promoted into ``raw/``. Safe to prune after a grace period, but ONLY
#     once the full provenance chain re-confirms the redundancy (see
#     ``_verify_duplicate_provenance`` — HARDENED:codex, a manifest hit alone
#     is not proof: the manifest's ``sha256`` key is the ORIGINAL file's hash,
#     but a raw note's own ``sha256:`` frontmatter is the EXTRACTED
#     MARKDOWN's hash, not the original's — the only thing that can prove
#     "this parked file's bytes truly live elsewhere" is the archived
#     original under ``raw/originals/`` the note's ``origin:`` points at).
#   - ``_quarantine/`` — content that could NOT be safely processed (bad
#     encoding, missing handler, collision, ...). NEVER auto-deleted: it may
#     be the only copy. Instead it gets a non-destructive monthly triage
#     summary queued to ``hot.md`` (see ``quarantine_triage_summary`` /
#     ``render_quarantine_summary_hot_entry`` / ``quarantine_summary_due``).
# ---------------------------------------------------------------------------
DUPLICATE_RETENTION_DAYS_ENV = "BRAIN_DUPLICATE_RETENTION_DAYS"
DEFAULT_DUPLICATE_RETENTION_DAYS = 30
# Mirrors the sidecar convention ``ingest/pipeline.py``'s ``_process_claimed``
# writes alongside every parked duplicate (``<file>.duplicate-of.txt``).
_DUPLICATE_SIDECAR_SUFFIX = ".duplicate-of.txt"


def _sha256_file(path: Path, dir_fd: int | None = None) -> str:
    """Streaming sha256 (review finding [5]: a parked duplicate AND its archived
    original are BOTH hashed per aged candidate, and raw/originals are exactly
    the large binaries — never load a whole PDF/video into memory). Refuses a
    link or FIFO at ``path`` with ``ReadRefused``; never follows or blocks on one."""
    from ..ingest.pipeline_files import _open_regular_nofollow

    digest = hashlib.sha256()
    with os.fdopen(_open_regular_nofollow(path, dir_fd), "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _verify_duplicate_provenance(
    dup_file: Path, vault: Path, manifest: dict[str, str], *, dir_fd: int | None = None,
) -> tuple[bool, str]:
    """The FULL provenance chain a parked duplicate must clear before it is
    ever deleted (HARDENED:codex — the naive "a manifest entry exists" guard
    is insufficient, see the module docstring above):

    1. hash the PARKED file itself (its bytes are the original bytes, moved
       verbatim into ``_duplicate/`` — never re-encoded);
    2. that hash must be a key in the ingest manifest (``sha256(original) ->
       raw-note-id``);
    3. resolve the manifest's target ``raw/<id>.md`` note;
    4. read ITS ``origin:`` frontmatter — the archived-original's path;
    5. confirm that archived file still exists under ``raw/originals/`` AND
       still hashes to the SAME original sha.

    Only step 5 passing proves the parked bytes are truly redundant. Returns
    ``(True, "verified")`` on success, else ``(False, <specific reason>)`` —
    every failure reason is precise enough to explain a skip without
    re-deriving it, since a failed chain is reported, never silently dropped.
    With ``dir_fd``, ``dup_file`` is a name inside that pinned directory."""
    from ..ingest.pipeline_files import ReadRefused

    try:
        dup_sha = _sha256_file(dup_file, dir_fd)
    except (OSError, ReadRefused) as exc:
        return False, f"parked file unreadable: {exc}"
    existing_id = manifest.get(dup_sha)
    if existing_id is None:
        return False, "no ingest-manifest entry for this file's content hash"
    # F62: the manifest is VM-writable, so the id must be ONE plain filename
    # component — an absolute or `..` id would walk out of raw/.
    if (not isinstance(existing_id, str) or existing_id in ("", "..")
            or Path(existing_id).name != existing_id or "\0" in existing_id):
        return False, "manifest target is not a plain raw note id"
    note_path = vault / "raw" / f"{existing_id}.md"
    if not note_path.is_file():
        return False, f"manifest target raw/{existing_id}.md does not exist"
    from .. import frontmatter as fm

    try:
        meta, _ = fm.parse_text(read_regular_text(note_path))
    except Exception as exc:  # noqa: BLE001 — review finding [3]: a malformed raw
        # note (invalid UTF-8 = UnicodeDecodeError, or a YAML parse error — both
        # ValueError, not OSError) must SKIP this one candidate, never propagate
        # and abort the whole fold (which would starve pruning of every other
        # verifiable duplicate). Fail-safe: an unverifiable note is never pruned.
        return False, f"could not read/parse raw/{existing_id}.md: {exc}"
    origin = meta.get("origin")
    if not origin:
        return False, f"raw/{existing_id}.md has no origin: provenance"
    # F62: `origin:` is frontmatter a VM draft can write — contain it to
    # raw/originals/ (never `vault / origin`: an absolute origin replaces the
    # vault). One neutral reason for missing / outside / symlink, and the
    # attacker's path is never echoed, so it is no file-existence oracle.
    from ..remediation.extract_retry import contained_file_under

    origin_path = Path(str(origin))
    archive_path = None
    if not (origin_path.is_absolute() or ".." in origin_path.parts or "\0" in str(origin)):
        archive_path = contained_file_under(vault / origin_path, vault.resolve() / "raw" / "originals")
    if archive_path is None:
        return False, (f"raw/{existing_id}.md origin: archived original is missing "
                       "or not a plain file under raw/originals/")
    try:
        archive_sha = _sha256_file(archive_path)
    except (OSError, ReadRefused) as exc:
        return False, f"could not hash archived original: {exc}"
    if archive_sha != dup_sha:
        return False, "archived original's hash no longer matches the parked duplicate"
    return True, "verified"


def _prune_duplicate(p: Path, vault: Path, manifest: Any, dir_fd: int | None,
                     dry_run: bool, report: dict[str, Any]) -> None:
    """Verify, then delete, one due duplicate; record the outcome in ``report``.
    ``p`` is a name inside ``dir_fd``, or a full path where that is ``None`` (Windows)."""
    # Per-candidate isolation (review finding [3]): any unexpected error in
    # the verify chain skips THIS candidate, never aborts the fold.
    try:
        ok, reason = _verify_duplicate_provenance(p, vault, manifest, dir_fd=dir_fd)
    except Exception as exc:  # noqa: BLE001 — defensive; verify is fail-safe
        report["skipped"].append(
            {"file": p.name, "kind": "provenance", "reason": f"verify error: {exc}"})
        return
    if not ok:
        report["skipped"].append({"file": p.name, "kind": "provenance", "reason": reason})
        return
    if dry_run:
        report["pruned"].append({"file": p.name, "would_delete": True})
        return
    # Delete the primary FIRST (the data-safe step, since provenance
    # verified the bytes are archived). Review finding [2]: only a PRIMARY
    # delete failure is a "not pruned" skip — a sidecar-unlink failure AFTER
    # the primary is gone must NOT be misreported as a provenance failure
    # (the file IS pruned); record the orphaned sidecar separately instead.
    sidecar = p.with_name(f"{p.name}{_DUPLICATE_SIDECAR_SUFFIX}")
    try:
        os.unlink(p, dir_fd=dir_fd)
    except OSError as exc:
        report["skipped"].append(
            {"file": p.name, "kind": "delete", "reason": f"delete failed: {exc}"})
        return
    entry: dict[str, Any] = {"file": p.name}
    try:
        os.unlink(sidecar, dir_fd=dir_fd)
    except FileNotFoundError:
        pass
    except OSError as exc:
        entry["orphaned_sidecar"] = f"{sidecar.name}: {exc}"
    report["pruned"].append(entry)


def _prune_due_duplicates(vault: Path, dup_dir: Path, cutoff_ts: float,
                          dry_run: bool, report: dict[str, Any]) -> None:
    """Prune every aged duplicate through one pinned handle on ``inbox/_duplicate``.

    The VM can write ``inbox/``: a link at either folder raises ``UnsafeVaultDir``,
    and one swapped in later cannot redirect a read or a delete."""
    from ..ingest.pipeline import _load_manifest as _load_ingest_manifest
    from ..ingest.pipeline_files import pinned_parent
    from ..ingest.pipeline_move_rescue import list_pinned

    manifest = _load_ingest_manifest(vault)
    with pinned_parent(dup_dir / "entry", 2, create=False) as (_, dir_fd):
        for name in list_pinned(dup_dir, dir_fd):
            if name.endswith(_DUPLICATE_SIDECAR_SUFFIX):
                continue  # sidecars are handled alongside their primary file
            p = dup_dir / name if dir_fd is None else Path(name)
            try:
                st = os.stat(p, dir_fd=dir_fd, follow_symlinks=False)
            except OSError as exc:
                report["considered"] += 1
                report["skipped"].append({"file": name, "kind": "stat", "reason": f"stat failed: {exc}"})
                continue
            if stat.S_ISDIR(st.st_mode):
                continue
            report["considered"] += 1
            if not stat.S_ISREG(st.st_mode):
                report["skipped"].append(
                    {"file": name, "kind": "stat", "reason": "not a regular file — refused"})
            elif st.st_mtime > cutoff_ts:
                report["not_due"] += 1
            else:
                _prune_duplicate(p, vault, manifest, dir_fd, dry_run, report)


def _prune_expired_mcp_tasks(vault: Path, *, dry_run: bool = False) -> int:
    """Prune expired host-private MCP task records (JOBS-01) under ``index_dir/mcp-tasks``."""
    from .. import config

    state_dir = config.index_dir(vault) / "mcp-tasks"
    if not state_dir.is_dir():
        return 0
    now = time.time()
    removed = 0
    for path in list(state_dir.glob("tsk_*.json")):
        try:
            data = json.loads(read_regular_text(path))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        try:
            expired = now >= float(data.get("expires_at", 0.0))
        except (TypeError, ValueError):
            continue
        if expired:
            if not dry_run:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    continue
            removed += 1
    return removed


def retention_fold(vault: Path, today: datetime.date, *, dry_run: bool = False) -> dict[str, Any]:
    """CUT-02: prune ``inbox/_duplicate/`` entries older than
    ``BRAIN_DUPLICATE_RETENTION_DAYS`` (default 30, mtime-based). Safe by
    construction ONLY because every candidate is re-verified through
    ``_verify_duplicate_provenance`` right before deletion — a manifest hit
    is necessary but not sufficient (see the module docstring); anything
    that fails the chain is left in place and reported, never deleted on an
    unverified chain. Deletes the parked file + its ``.duplicate-of.txt``
    sidecar together, as one lot. Never touches ``inbox/_quarantine/`` (see
    ``quarantine_triage_summary`` for that lifecycle instead)."""
    from ..ingest.pipeline_files import UnsafeVaultDir
    from ..ingest.receipt_store import expire_receipts_and_temp, receipt_store_dir

    # Review finding [1]: a non-integer $BRAIN_DUPLICATE_RETENTION_DAYS must not
    # raise (which would block the whole fold and silently disable pruning) —
    # fall back to the default on any bad value.
    try:
        retention_days = int(os.environ.get(
            DUPLICATE_RETENTION_DAYS_ENV, DEFAULT_DUPLICATE_RETENTION_DAYS))
    except (TypeError, ValueError):
        retention_days = DEFAULT_DUPLICATE_RETENTION_DAYS
    dup_dir = vault / "inbox" / "_duplicate"
    report: dict[str, Any] = {
        "retention_days": retention_days, "dry_run": dry_run,
        "considered": 0, "not_due": 0, "pruned": [], "skipped": [],
    }
    if receipt_store_dir(vault, create=False).is_dir():
        utc_now = datetime.datetime.now(datetime.timezone.utc)
        if today == utc_now.date():
            receipt_now = utc_now
        else:
            receipt_now = datetime.datetime(
                today.year, today.month, today.day, 0, 0, 0, tzinfo=datetime.timezone.utc,
            )
        report["receipts"] = expire_receipts_and_temp(
            vault, now=receipt_now, dry_run=dry_run,
        )
    task_prune = _prune_expired_mcp_tasks(vault, dry_run=dry_run)
    if task_prune:
        report["mcp_tasks_pruned"] = task_prune
    if not dup_dir.is_dir():
        return report

    cutoff_ts = time.mktime(today.timetuple()) - retention_days * 86400.0
    try:
        _prune_due_duplicates(vault, dup_dir, cutoff_ts, dry_run, report)
    except UnsafeVaultDir as exc:  # kind "stat": the maintain run shows it to the owner
        report["skipped"].append({"file": "inbox/_duplicate", "kind": "stat", "reason": str(exc)})
    return report


#: Quarantine reasons whose fix is an operator action on THIS host: the table
#: now lives in `_support.quarantine_remedy` (ADR-0016 prep, s12) so
#: `remediation` can read it without importing this module. Same object.
from .._support.quarantine_remedy import _QUARANTINE_REMEDY  # noqa: E402,F401

#: Reasons whose file can NEVER be read on this host as it is, with the words the
#: finding uses. Kept OUT of `_QUARANTINE_REMEDY` on purpose (2026-09-27): a
#: test pins that table's keys EQUAL to
#: `remediation.ALLOWED_MECHANICAL_QUARANTINE_REASONS`, the extract_retry
#: allow-list, and the generic fallback below — "move it back to `inbox/`" —
#: is wrong advice for a file no retry can open. SOURCE-NEUTRAL: ingest also
#: takes hand drops, and the public build has no mail lane.
_QUARANTINE_TERMINAL = {
    "office_encrypted":
        "encrypted — the vault cannot read it; keep the original where it "
        "came from. Nothing to retry: save an unlocked copy into `inbox/` only "
        "if its text should be in the vault, else move the file to "
        "`_quarantine/_resolved/`",
    "python_too_old_for_images":
        "Brainiac does not open pictures or PowerPoint files on Python 3.10, because "
        "its image library has known security faults there. Reinstall Brainiac with "
        "Python 3.11 or later, then move the file back to `inbox/` and run `brain sync`",
}


def ingest_quarantine_findings(
    ingest_report: dict[str, Any], vault: Path
) -> list[dict[str, Any]]:
    """One ``action_required`` item per quarantine reason in ONE ingest run.

    A quarantined drop is a document the owner meant to ingest and did not
    get. Neither existing surface reports it in time: the ``quarantine``
    health-trend metric compares against a trailing median and returns early
    on a zero baseline (so a vault's FIRST quarantine — the one that matters
    most — is structurally unalertable), and the triage summary fires at most
    once per calendar month. This reports the event on the run it happens.
    Pure: shapes an already-computed report, reads no files."""
    from .outcomes import action_required_item
    quarantined = ingest_report.get("quarantined") or []
    if not quarantined:
        return []
    by_reason: dict[str, list[str]] = {}
    for entry in quarantined:
        if isinstance(entry, dict) and not entry.get("held"):  # held_deliverable_findings
            by_reason.setdefault(str(entry.get("reason", "unknown")), []).append(
                str(entry.get("file", "?")))
    findings = []
    for reason, files in sorted(by_reason.items(), key=lambda kv: -len(kv[1])):
        # A COUNT, NOT THE NAMES (2026-08-25, Codex cloud security round). This
        # text used to list the first five quarantined filenames, and it does
        # not stay in the log: `record_current_findings` persists every
        # finding's text into `.brain/notify-sent/current.json`, which the
        # Cowork Linux VM can read. Quarantined drops are attacker-supplied or
        # confidential documents, so their NAMES alone carry PII, client names
        # and deal titles straight past the classification gate — the one place
        # the whole egress design says nothing may cross uninspected.
        #
        # The names were never what made this finding actionable. The directory
        # is already named below, the owner opens it to triage either way, and
        # five of forty names told them nothing the count does not.
        item = action_required_item(
            f"{len(files)} dropped file(s) quarantined as `{reason}` and NOT "
            f"ingested (names withheld — they are unclassified document titles; "
            f"open the directory below to see them)",
            "a quarantined file never reaches `raw/` and is never retrievable — "
            "it is not in the vault, and nothing else reports this within the month",
            _QUARANTINE_REMEDY.get(reason) or _QUARANTINE_TERMINAL.get(
                reason, "inspect the file and its `.reason.txt` sidecar, fix the "
                        "cause, then move it back to `inbox/` and run `brain sync`"),
            str(vault / "inbox" / "_quarantine" / reason),
        )
        # Reaches `brain alerts` at session start, not just the maintain log —
        # a finding only a launchd log carries is a finding nobody reads.
        # Keyed per REASON so it dedups once a day, not once per file.
        item["notify_key"] = f"quarantine:{reason}"
        findings.append(item)
    return findings


def held_deliverable_findings(
    ingest_report: dict[str, Any], vault: Path
) -> list[dict[str, Any]]:
    """One ``action_required`` item when ONE ingest run held deliverables (SEC-07).

    Not a quarantine finding: that one says to move the file back to ``inbox/``,
    where a deliverable would lose its level and project. Counts and reasons ONLY,
    for the reason :func:`ingest_quarantine_findings` gives."""
    from .outcomes import action_required_item
    held = [e for bucket in ("quarantined", "skipped") for e in ingest_report.get(bucket) or []
            if isinstance(e, dict) and e.get("held")]
    if not held:
        return []
    reasons = ", ".join(f"`{r}`" for r in sorted({str(e.get("reason", "unknown")) for e in held}))
    item = action_required_item(
        f"{len(held)} deliverable(s) could not be imported ({reasons}) and are held "
        f"(names withheld — open the directory below to see them)",
        "a held deliverable is not in the vault, and nothing retries it",
        "read the `.reason.txt` beside each file, fix the cause, then drop the file again "
        "into the `inbox/_deliverables/` folder that it names — never into `inbox/`, "
        "where it would lose its level and project",
        str(vault / "inbox" / "_held"),
    )
    item["notify_key"] = "deliverable-held"
    return [item]


def import_record_findings(vault: Path) -> list[dict[str, Any]]:
    """Findings for the import record (DATA-01): waiting for evidence, blocked
    archive entries that stop the compare, or one-time notice after a rebuild."""
    from ..config_hostpaths import HostPathUnsafe
    from ..ingest.import_record import blocked_archive_entries
    from ..ingest.pipeline_files import (
        private_record_path, read_private_record, take_unlinked_notice)
    from .outcomes import action_required_item
    try:
        reason = (read_private_record(vault) or {}).get("rebuild")
        if reason:
            item = action_required_item(
                f"the import record is not complete: {reason}",
                "imports continue; a new file that can be a known one gets the highest level, "
                "because its old level is not proved",
                "restore the audit log or the folder raw/ from the backup, or make the named "
                "files readable; the next import then completes the record. If that is not "
                "possible, delete the file below: the next import accepts the record as it is",
                str(private_record_path(vault)),
            )
            item["notify_key"] = "import-record-waiting"
            return [item]
        blocked = blocked_archive_entries(vault)
        count = take_unlinked_notice(vault)
    except (OSError, HostPathUnsafe):
        return []  # the ingest report of this run already carries the error
    findings: list[dict[str, Any]] = []
    if blocked:
        blocked_item = action_required_item(
            f"{blocked} entry(ies) under raw/originals/ cannot be compared with new files "
            "(names withheld — a folder name is a document title; open raw/originals/ to see them)",
            "while such an entry is there, a link, special file or unlistable folder gives every "
            "new file MNPI, and an unreadable regular file gives same-size new files MNPI, "
            "because Brainiac cannot rule out a known original",
            "open raw/originals/ and its subfolders, move any link or special file out without "
            "deleting it, or make the unreadable folder or file readable; new files then get "
            "their usual level, and files already imported keep MNPI",
            str(vault / "raw" / "originals"),
        )
        blocked_item["notify_key"] = "import-record-blocked"
        findings.append(blocked_item)
    if count:
        rebuilt_item = action_required_item(
            f"the import record was rebuilt, and {count} archived original(s) have no link to a note",
            "the record was missing or unreadable, and no signed note proves these links; "
            "if you drop an identical file again, Brainiac compares it with raw/originals/ and "
            "imports it at MNPI (a re-saved copy with other bytes, or a file whose kept original "
            "was removed or changed, gets the usual level)",
            "nothing is lost and nothing is needed now; if you drop such a file again and it "
            "comes in at MNPI, check whether you want to lower its level",
            str(vault / "raw" / "originals"),
        )
        rebuilt_item["notify_key"] = "import-record-rebuilt"
        findings.append(rebuilt_item)
    return findings


def deliverable_declassification_findings(
    ingest_report: dict[str, Any], vault: Path
) -> list[dict[str, Any]]:
    """One ``action_required`` item per tier a deliverable was admitted BELOW.

    The deliverables lane admits a drop at MNPI unless a ``.classification``
    control file says otherwise, and that file sits in the same drop tree the
    payload arrives in — so anything able to write the vault can plant one and
    hold a folder below the default indefinitely, with every later drop SIGNED
    BY THE HOST at that tier. The owner ruled visibility rather than prevention
    (2026-08-26, Codex round finding "Untrusted deliverable tier marker can
    downgrade ingestion"): refusing every lower value would delete the feature,
    because MNPI is the top tier and the control file exists only to declassify.

    So the tier is honoured and the DECLASSIFICATION is reported on the run it
    happens — the operator sees a legitimate one and recognises it, and sees an
    illegitimate one they did not make. Pure: shapes an already-computed report.

    Counts and tiers ONLY. This text is persisted verbatim into
    ``.brain/notify-sent/current.json``, which a Cowork VM session can read, and
    a ``_deliverables/<project>/`` folder name is exactly where a client name
    sits — the same escalation the quarantine banner carried until 2026-08-25.
    """
    from ..deliverables.drop_lane import DEFAULT_CLASSIFICATION as default_tier
    from .outcomes import action_required_item
    declassified = ingest_report.get("declassified") or []
    if not declassified:
        return []
    by_tier: dict[str, int] = {}
    for entry in declassified:
        if isinstance(entry, dict):
            tier = str(entry.get("tier", "unknown"))
            by_tier[tier] = by_tier.get(tier, 0) + 1
    findings = []
    for tier, count in sorted(by_tier.items(), key=lambda kv: -kv[1]):
        item = action_required_item(
            f"{count} deliverable drop(s) admitted at `{tier}`, BELOW the "
            f"lane's `{default_tier}` default (names withheld — "
            f"a project folder is a document title; open the directory below)",
            "a `.classification` file in the drop tree lowered the tier, and "
            "the host SIGNED the note at it — if you did not write that file, "
            "sensitive content is now readable by every reader capped at "
            f"`{tier}`, including the Cowork sandbox",
            "confirm you created the `.classification` file for that folder; "
            "if not, delete it, then `brain supersede` the affected notes to "
            "correctly-tiered replacements — editing a signed note in place "
            "leaves the low copy in the chain",
            str(vault / "inbox" / "_deliverables"),
        )
        # Same channel as the quarantine banner: without a notify_key this stays
        # in the maintain result and never reaches `brain alerts`. Keyed per
        # TIER so it dedups once a day, not once per file.
        item["notify_key"] = f"deliverable-declassified:{tier.lower()}"  # an alert key has no capitals
        findings.append(item)
    return findings


def quarantine_summary_due(marker: dict[str, Any] | None, today: datetime.date) -> bool:
    """True when the monthly quarantine-triage summary is due: never fired,
    or last fired in an earlier calendar month than ``today`` — "due since
    last run" catch-up (mirrors every other monthly ``maintain`` branch),
    not a strict "only on the 1st" calendar check."""
    if not marker:
        return True
    return marker.get("last_month") != today.strftime("%Y-%m")


def quarantine_triage_summary(vault: Path, today: datetime.date | None = None) -> dict[str, Any]:
    """A non-destructive snapshot of ``inbox/_quarantine/`` — counts by
    reason (the reason subdirectory ``_quarantine()`` files each candidate
    into, see ``ingest/pipeline.py``'s ``_quarantine``), oldest item's age in
    days, and total size. Never deletes anything: a quarantined file may be
    the only copy of its content (that's exactly why it never reached
    ``raw/`` in the first place). Held deliverables count as one reason,
    ``_held``: their folders name the project."""

    qdir, held = vault / "inbox" / "_quarantine", vault / "inbox" / "_held"
    result: dict[str, Any] = {
        "total": 0, "by_reason": {}, "oldest_age_days": None, "total_bytes": 0,
    }
    reason_dirs = sorted(p for p in qdir.iterdir() if p.is_dir()
                         and not p.name.startswith("_resolved")) if qdir.is_dir() else []
    reason_dirs += [held] if held.is_dir() else []

    now_ts = time.mktime(today.timetuple()) if today else time.time()
    oldest_mtime: float | None = None
    for reason_dir in reason_dirs:
        count = 0
        for f in reason_dir.rglob("*"):
            if pending_file_state(f, reason_dir) != "pending":
                continue
            count += 1
            try:
                st = f.stat()
            except OSError:
                continue
            result["total_bytes"] += st.st_size
            if oldest_mtime is None or st.st_mtime < oldest_mtime:
                oldest_mtime = st.st_mtime
        if count:
            result["by_reason"][reason_dir.name] = count
            result["total"] += count
    if oldest_mtime is not None:
        result["oldest_age_days"] = max(0, int((now_ts - oldest_mtime) // 86400))
    return result


def render_quarantine_summary_hot_entry(summary: dict[str, Any], today: datetime.date) -> str:
    """The monthly quarantine-aging hot-queue entry — never silent, never a
    prompt to delete anything (see ``retention_fold``'s docstring for why
    quarantine is excluded from auto-pruning)."""
    lines = [f"## {today.isoformat()} — Monthly quarantine triage"]
    total = summary.get("total", 0)
    if not total:
        lines.append("- **Context:** `inbox/_quarantine/` is empty. Nothing to triage.")
        return "\n".join(lines) + "\n"
    size_mb = round(summary.get("total_bytes", 0) / (1024 * 1024), 1)
    lines.append(
        f"- **Context:** {total} quarantined file(s), {size_mb} MB total, "
        f"oldest {summary.get('oldest_age_days')} day(s) old."
    )
    for reason, count in sorted(summary.get("by_reason", {}).items(), key=lambda kv: -kv[1]):
        lines.append(f"  - `{reason}`: {count}")
    lines.append(
        "- **Owner input needed:** review `inbox/_quarantine/` (and `inbox/_held/`, "
        "the deliverables that were not imported) and fix or "
        "discard each reason bucket by hand — quarantined files are NEVER "
        "auto-deleted; a file here may be the only copy of its content."
    )
    return "\n".join(lines) + "\n"

# Cross-section binds, deferred past this module's own defs.
