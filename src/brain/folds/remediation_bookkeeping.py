"""Shadow mode, application, and the host-private book-keeping for the
FIX-01/FIX-02 remediation umbrella fold.

Split out of :mod:`brain.folds.remediation` (the ``RemediationFoldsMixin``
stays there; this holds the free functions it calls) purely to keep that file
under the file-size ratchet — no behaviour change. See that module's
docstring for the umbrella's own design rationale.
"""

from __future__ import annotations

import datetime
from pathlib import Path
from typing import Any

from .. import remediation
from ..remediation import folds as rf
from ..remediation import branches as rb
from ..remediation import state as rs
from ..remediation.extract_retry import contained_file_under
from ..remediation.image_pdf import image_pdf


def registry_shadow_nights(key: str) -> int:
    try:
        remedy = remediation.resolve(key)
    except remediation.RegistryError:
        return 0
    return int(getattr(remedy, "shadow_nights", 0) or 0) if remedy else 0


def in_shadow(row: dict[str, Any], key: str) -> bool:
    """Whether this run must be report-only. Seeds the countdown on first sight."""
    remaining = row.get("shadow_nights_remaining")
    if not isinstance(remaining, int):
        remaining = registry_shadow_nights(key)
        row["shadow_nights_remaining"] = remaining
    return remaining > 0


def record_shadow(
    row: dict[str, Any], intents: list[rf.Intent], today: datetime.date,
) -> None:
    """Count a shadow night down — but only one, and only one that proved
    something.

    Three separate reasons not to decrement, and the FIRST one is what the
    window is actually specified in. The registry says ``shadow_nights=3`` and
    this fold rides the HOURLY daily flow, so a per-invocation countdown makes
    the acceptance window three HOURS: a vault with targets at 09:00 would be
    signing notes and raising classifications by noon (adversarial review round
    2, 2026-08-21). ``shadow_last_night`` is the same date guard
    :func:`heal_streaks` already applies for the same reason — at most one
    night is consumed per calendar day, whatever the hourly job does in
    between.

    The other two: a night with no targets advances nothing (a zero-target
    shadow run is not evidence the branch does the right thing), and neither
    does a night whose intended actions contain a write class nobody
    expected. Both are checked BEFORE the day is claimed — a run that claimed
    the day and then declined to count would silently eat that night."""
    if not intents:
        return
    if any(i.write_class not in rf.EXPECTED_WRITE_CLASSES for i in intents):
        return
    if not rs.once_per_day(row, "shadow_nights", today):
        return
    row["shadow_nights_remaining"] = max(
        0, int(row.get("shadow_nights_remaining", 0) or 0) - 1)


def apply_intents(
    core: Any, outcome: rf.BranchOutcome, intents: list[rf.Intent],
) -> None:
    """Do the repairs.

    An ordinary refusal is a SKIP — never a crash, never a retry: one note
    that would lower a tier or sits behind a symlink must not block the
    repairs queued behind it.

    A :class:`rf.RedirectedWrite` is NOT ordinary and does not continue. It
    means a write landed somewhere other than the path it was signed for while
    this fold held the writer lock, so every remaining target in the batch
    would be writing into the same race. The batch stops, the target is
    recorded, and ``_run_remediation_branch`` turns it into an owner-class
    exception — which is what ``remediation_folds``' own docstring has always
    said this control does (llm-review, 2026-08-21: the code said otherwise)."""
    for intent in intents:
        try:
            rf.audited_write(core, intent.target, intent.content,
                             f"remediation/{outcome.branch}: {intent.detail}",
                             write_class=intent.write_class)
        except rf.RedirectedWrite as exc:
            outcome.redirected = intent.target
            outcome.skipped.append({"target": intent.target,
                                    "reason": f"BATCH STOPPED — {exc}"})
            return
        except Exception as exc:  # noqa: BLE001 — one refusal must not stop the batch
            outcome.skipped.append({"target": intent.target,
                                    "reason": f"{type(exc).__name__}: {exc}"})
            continue
        outcome.healed.append(intent.target)


#: The only two trees an ``extract_retry`` copy may read from.
_RETRY_SOURCE_DIRS = (("raw", "originals"), ("inbox", "_quarantine"))


class _SourceUnreadable(OSError):
    """The retry source was refused or could not be read (nothing written)."""


def _open_pinned(path: Path) -> int:
    """Open the resolved, absolute ``path`` for reading with no component of it
    followable: walk from ``/`` one directory at a time (``O_NOFOLLOW``, each
    opened relative to the one before), then the file (``O_NONBLOCK``, so a
    FIFO cannot hang the host). A component swapped for a link after the
    caller's containment check fails with ELOOP/ENOTDIR. Needs only SEARCH on
    each directory, as a path open does: ``O_RDONLY`` first, a search-only open
    when that is denied. Without directory handles (Windows) it is a plain open.
    """
    import os

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if not (hasattr(os, "O_DIRECTORY") and os.open in os.supports_dir_fd
            and path.is_absolute()):
        return os.open(path, flags)
    dflags = os.O_DIRECTORY | os.O_NOFOLLOW
    search = getattr(os, "O_SEARCH", getattr(os, "O_PATH", None))
    fd = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            try:
                nxt = os.open(part, os.O_RDONLY | dflags, dir_fd=fd)
            except PermissionError:
                if search is None:
                    raise
                nxt = os.open(part, search | dflags, dir_fd=fd)
            old, fd = fd, nxt
            os.close(old)
        return os.open(path.name, flags, dir_fd=fd)
    finally:
        os.close(fd)


def _read_meta(vault: Path, rel: str) -> dict[str, Any]:
    from .. import frontmatter as fm
    from ..notes import read_note_text_safe

    try:
        meta, _body = fm.parse_text(read_note_text_safe(vault / rel, vault) or "")
    except ValueError:
        meta = {}
    if not meta:
        raise _SourceUnreadable(f"the level and project in {rel} cannot be read")
    return meta


def _effective_level(vault: Path, target: str, meta: dict[str, Any]) -> str:
    """The level of the raw note ``target``: the one it stores, or a higher conflict floor."""
    from .. import classification as cls
    from ..runtime.tier_conflicts import effective_tier_for

    try:
        return effective_tier_for(
            vault, note_id=Path(target).stem, rel_path=target, zone="raw",
            base_tier=cls.normalize(meta.get("classification")))
    except (OSError, RuntimeError, ValueError) as exc:  # fail closed: no retry
        raise _SourceUnreadable(f"the level of {target} cannot be computed: {exc}") from exc


def note_levels(vault: Path, targets: list[str]) -> str:
    """The level of each raw note for an owner text; MNPI for one that cannot be computed."""
    shown = []
    for target in sorted(targets)[:5]:
        try:
            level = _effective_level(vault, target, _read_meta(vault, target))
        except _SourceUnreadable:
            level = "MNPI"
        shown.append(f"`{target}` {level}")
    return ", ".join(shown) + (", any other MNPI" if len(targets) > 5 else "")


def _retry_claim(vault: Path, target: str) -> tuple[tuple[str, str | None] | None, str | None]:
    """Where a new try of ``target`` goes, as ``(claim, known_as)`` (SEC-07).

    ``claim`` is the effective level and the project of a deliverable, which gets a claim folder;
    with ``None`` the copy goes to the ordinary inbox. ``known_as`` is the id of an
    ordinary note above ``Internal``: the drain finds the level of that note by the
    manifest (``_manifest_gate``), so the manifest must name it for these bytes.

    Raises ``_SourceUnreadable`` while the level cannot be computed or the project
    cannot be known: the drop lane wrote the note but its anchor, the only place with
    the project, is missing.
    """
    from .. import classification as cls
    from ..ingest.deliverables_anchor import PRODUCED_BY, existing_anchor_rel

    if not target.startswith("raw/"):
        return None, None

    note = _read_meta(vault, target)
    level = _effective_level(vault, target, note)
    anchor = existing_anchor_rel(vault, Path(target).stem)
    if anchor is None:
        if note.get("provenance.produced_by") == PRODUCED_BY:
            raise _SourceUnreadable("this deliverable has no anchor note yet, so its project is not known")
        return None, Path(target).stem if cls.rank(level) > cls.rank("Internal") else None
    project = str(_read_meta(vault, anchor).get("project") or "")
    if project.startswith(".") or set(project) & set("/\\\0"):
        raise _SourceUnreadable("the project in the anchor note is not a folder name")
    return (level, project or None), None


def _publish_retry_copy(part: Path, dest: Path) -> None:
    """Give the complete copy its inbox name in one rename that never replaces a file."""
    import os

    from ..ingest import pipeline_files as files
    from ..maintenance.sweep import _restore_renamed_at

    if os.path.lexists(dest) and not dest.is_file():
        raise FileExistsError(f"{dest} is not a regular file")
    with (files.pinned_parent(part, 4, create=False) as (_, src_fd),
          files.pinned_parent(dest, 1) as (_, dst_fd)):
        if src_fd is None or dst_fd is None:  # Windows: a rename refuses a taken name
            os.rename(part, files.unique_destination(dest.parent, dest.name))
        else:   # a taken name gets a number
            _restore_renamed_at(src_fd, part.name, dst_fd, dest.name)


def _copy_retry_source(
    vault: Path, source: Path, claim: tuple[str, str | None] | None = None,
    known_as: str | None = None,
) -> tuple[str, str | None]:
    """Copy ``source`` into ``inbox/``, or into a claim folder at the level and
    project in ``claim``; return the sha256 of the source bytes, plus the sha256
    of the image-only PDF written instead, when one was. Refuses when the manifest
    does not name these bytes as the note ``known_as``.

    Containment is re-checked here, not trusted from the planner, because
    both source trees sit on the VM-writable mount; and the hash and the copy
    read ONE descriptor, so a source FILE swapped for a link after planning is
    refused. That descriptor is opened on the path the check approved, walked
    from ``/`` one ``O_NOFOLLOW`` directory at a time (:func:`_open_pinned`),
    so a parent directory swapped for a link in the instant between the check
    and the open is refused too. The copy is created at 0600 in a new folder that
    no run reads, then given the source's mode, as ``shutil.copy2`` did, and gets
    its name when it is complete; a file that waits under that name stays. Raises
    ``_SourceUnreadable`` before any byte is written, ``OSError`` after."""
    import hashlib
    import os
    import shutil
    import stat

    from ..ingest import deliverable_claims as claims
    from ..ingest import pipeline_files as files

    real = vault.resolve()
    approved = next((r for d in _RETRY_SOURCE_DIRS if (
        r := contained_file_under(source, real.joinpath(*d)))), None)
    if approved is None:
        raise _SourceUnreadable(f"{source} is a link, missing, or outside "
                                "raw/originals/ and inbox/_quarantine/")
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fh = os.fdopen(_open_pinned(approved), "rb")
    except OSError as exc:
        raise _SourceUnreadable(str(exc)) from exc
    with fh:
        try:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise _SourceUnreadable(f"{source} is not a regular file")
            digest = hashlib.sha256()
            for blk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(blk)
            fh.seek(0)
        except _SourceUnreadable:
            raise
        except OSError as exc:
            raise _SourceUnreadable(str(exc)) from exc
        content_hash = digest.hexdigest()
        if known_as and files.load_manifest(vault).get(content_hash) != known_as:
            raise _SourceUnreadable("the ingest manifest does not name this note for these bytes, "
                                    "so the new note would lose its level")
        # A quarantined file's parent dir IS its reason; an image-only PDF
        # lets the PDF handler's own OCR read what the original hides.
        converted = image_pdf(fh, source, source.parent.name)
        name = source.name if converted is None else f"{source.stem}.pdf"
        name = f"retry-{content_hash[:12]}-{name}"
        inbox = vault / "inbox"
        part = files.new_claim_part(inbox, claims.RETRY_PREFIX)
        # A planted link refuses, and the copy is made through the pinned directory.
        with files.pinned_parent(part, 4) as (target, dir_fd):
            out_fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow,
                             0o600, dir_fd=dir_fd)
            with os.fdopen(out_fd, "wb") as out:
                if converted is None:
                    shutil.copyfileobj(fh, out)
                else:
                    out.write(converted)
                if hasattr(os, "fchmod"):  # absent on Windows
                    os.fchmod(out.fileno(), stat.S_IMODE(st.st_mode))  # keep 0600 private
            # as shutil.copy2 kept them
            os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns), dir_fd=dir_fd)
        if claim:
            claims.release(files.publish_claim(part, *claim, name))
        else:
            _publish_retry_copy(part, inbox / name)
    return content_hash, (None if converted is None
                          else hashlib.sha256(converted).hexdigest())


def apply_extract_retry_intents(
    core: Any, outcome: rf.BranchOutcome, intents: list[rf.Intent],
    row: dict[str, Any], today: datetime.date,
) -> None:
    """FIX-03's own apply step: COPY (never move) the retried bytes into
    ``inbox/`` for the existing ingest retry lane (26dbd97) to pick up. The scan
    of a deliverable goes to a claim folder at its level and project instead
    (``_retry_claim``).

    Never goes through ``rf.audited_write`` — ``inbox/`` is the drop zone,
    not the audited ``vault/brain``/``vault/raw`` zone, so nothing here signs
    anything or touches the index. The source (a quarantined file, or an
    archived original under ``raw/originals/``) is never deleted or moved;
    only a copy is written, so a failed retry leaves the original exactly
    where it was for the next attempt or an owner to find by hand."""
    vault = Path(core.vault)
    for intent in intents:
        try:
            content_hash, converted_hash = _copy_retry_source(
                vault, Path(intent.content), *_retry_claim(vault, intent.target))
        except _SourceUnreadable as exc:
            outcome.skipped.append({"target": intent.target,
                                    "reason": f"source unreadable: {exc}"})
            continue
        except OSError as exc:
            outcome.skipped.append({"target": intent.target,
                                    "reason": f"copy failed: {exc}"})
            continue
        entry = rb._attempt_entry(row, content_hash)
        # Through the shared day-claim primitive (audit A, `once_per_day`'s
        # class): the planner already excludes a target retried today from
        # ever reaching an intent, so this claim is expected to succeed every
        # time it is reached — but the INCREMENT itself is what the class
        # guard requires route through here, not a hand-rolled date compare.
        if rs.once_per_day(entry, "count", today):
            entry["count"] = int(entry.get("count", 0) or 0) + 1
        entry["target"] = intent.target
        if converted_hash:
            # The converted copy has its own bytes: remember them, so its
            # success resolves this target and its re-quarantine is skipped.
            entry.setdefault("converted_hashes", []).append(converted_hash)
        outcome.healed.append(intent.target)


def record_failure(
    row: dict[str, Any], outcome: rf.BranchOutcome, today: datetime.date,
) -> None:
    """Count ONE failed day, not one failed hour.

    ``branch_liveness`` compares this against the registry's
    ``escalate_after``, which is declared in runs at the branch's CADENCE
    (1 day) — so on this hourly fold a bare increment raised the
    unsuppressible ``branch-escalate:`` banner after three hours. Third site
    of the class ``once_per_day`` now owns; the error text is a full-state
    overwrite and is refreshed every run regardless."""
    row["last_error"] = outcome.error
    if rs.once_per_day(row, "consecutive_failures", today):
        row["consecutive_failures"] = int(
            row.get("consecutive_failures", 0) or 0) + 1


def record_run(
    row: dict[str, Any], outcome: rf.BranchOutcome, today: datetime.date,
) -> None:
    """Persist one run into the branch's host-private row."""
    row["cadence"] = remediation.BRANCH_CADENCE_DAYS.get(outcome.branch, 1)
    row["last_attempt"] = today.isoformat()
    row["last_cost_usd"] = outcome.cost_usd   # a MEASURED value, design-freeze (d)
    if not outcome.available:
        record_failure(row, outcome, today)
        return
    row["last_run"] = today.isoformat()
    # Through the primitive, so the day claim is RELEASED with the counter:
    # fail -> success -> fail on one day left the marker standing and the
    # second failure did not count until tomorrow (llm-review, final).
    rs.reset_daily(row, "consecutive_failures")
    row["consecutive_skips"] = 0   # per-invocation by design — audit A, row 6
    row.pop("writer_busy_since", None)
    healed = set(outcome.healed)
    remaining = [t for t in outcome.targets if t not in healed]
    _record_convergence(row, outcome, remaining, today)
    row["heal_streaks"] = heal_streaks(
        row.get("heal_streaks"), outcome.healed, today)


def record_extract_retry_run(
    row: dict[str, Any], outcome: rf.BranchOutcome, today: datetime.date,
) -> None:
    """``record_run``, minus ``heal_streaks``.

    ``extract_retry`` already carves an exhausted target out of the branch
    population via its OWN content-hash attempt counter and its OWN owner
    exception (``BranchOutcome.exhausted``, reported by
    ``_report_extract_exhaustions``). Feeding its retry ATTEMPTS into the
    generic ``THRASH_NIGHTS`` detector too would raise a SECOND, less
    specific owner question ("this branch keeps re-healing the same target")
    about the exact file the first question already named with its own
    remedy — retrying a target for up to ``EXTRACT_RETRY_MAX_ATTEMPTS``
    consecutive nights is this branch's designed behaviour, not thrashing."""
    row["cadence"] = remediation.BRANCH_CADENCE_DAYS.get(outcome.branch, 1)
    row["last_attempt"] = today.isoformat()
    row["last_cost_usd"] = outcome.cost_usd
    if not outcome.available:
        record_failure(row, outcome, today)
        return
    row["last_run"] = today.isoformat()
    rs.reset_daily(row, "consecutive_failures")
    row["consecutive_skips"] = 0
    row.pop("writer_busy_since", None)
    healed = set(outcome.healed)
    remaining = [t for t in outcome.targets if t not in healed]
    _record_convergence(row, outcome, remaining, today)


def _record_convergence(
    row: dict[str, Any], outcome: rf.BranchOutcome, remaining: list[str],
    today: datetime.date,
) -> None:
    digest = rf.target_set_hash(remaining)
    if outcome.mode == "live":
        # Non-convergence is a property of a branch that IS writing. A shadow
        # night deliberately changes nothing, so counting it would escalate
        # every branch exactly as it earns promotion.
        _count_unchanged(row, outcome, remaining, digest, today)
    else:
        row.setdefault("unchanged_runs", 0)
    row["remaining_target_hash"] = digest
    row["remaining_target_count"] = len(remaining)
    covered = dict(row.get("covered") or {})
    remaining_set = set(remaining)
    # ``by_key`` is FIX-03's addition: extract_retry serves four registry
    # keys from one branch row, so its per-key convergence is recorded here
    # too rather than once for the branch as a whole. Every other branch
    # leaves ``by_key`` empty and falls back to its single ``key`` exactly as
    # before this existed.
    for key, key_targets in (outcome.by_key or {outcome.key: outcome.targets}).items():
        previous = covered.get(key)
        previous_remaining = (int(previous.get("remaining", 0) or 0)
                              if isinstance(previous, dict) else len(key_targets))
        key_remaining = [t for t in key_targets if t in remaining_set]
        covered[key] = {
            "detector_generation": rf.DETECTOR_GENERATION,
            "target_set_hash": rf.target_set_hash(key_targets),
            "remaining": len(key_remaining),
            "previous_remaining": previous_remaining,
            # Written HONESTLY on every run, including a rehearsal, and CHECKED by
            # `binding_matches`. Recording the mode beats omitting the row: an
            # absent row is indistinguishable from a branch that never ran, while
            # a row stamped `shadow` says exactly what happened and still cannot
            # suppress anything (audit B, 2026-08-21).
            "mode": outcome.mode,
        }
    row["covered"] = covered


def _count_unchanged(
    row: dict[str, Any], outcome: rf.BranchOutcome, remaining: list[str],
    digest: str, today: datetime.date,
) -> None:
    """Advance ``unchanged_runs`` at most once per CALENDAR DAY.

    Second site of the class ``remediation_state.once_per_day`` owns; only the
    INCREMENT is gated (see ``reset_daily``). PROGRESS means healing
    something, not merely a different leftover set: a run that healed a target
    while the remainder happened to hash the same is converging, and counting
    it would report a working branch as stuck. Found by this fix's own
    probe."""
    if outcome.healed or not remaining or row.get(
            "remaining_target_hash") != digest:
        rs.reset_daily(row, "unchanged_runs")
        return
    if rs.once_per_day(row, "unchanged_runs", today):
        row["unchanged_runs"] = int(row.get("unchanged_runs", 0) or 0) + 1


def heal_streaks(
    previous: Any, healed: list[str], today: datetime.date,
) -> dict[str, dict[str, Any]]:
    """Per-target heal history, pruned, for ``remediation_state.thrashing_targets``."""
    iso, out = today.isoformat(), {}
    yesterday = (today - datetime.timedelta(days=1)).isoformat()
    cutoff = (today - datetime.timedelta(days=rf.HEAL_STREAK_RETENTION_DAYS)).isoformat()
    for target, row in (previous or {}).items():
        if isinstance(row, dict) and str(row.get("last") or "") >= cutoff:
            out[str(target)] = dict(row)
    for target in healed:
        prior = out.get(target) or {}
        last, nights = str(prior.get("last") or ""), int(prior.get("nights", 0) or 0)
        if last == iso:
            continue                      # the fold runs hourly; one night, one night
        out[target] = {"last": iso,
                       "nights": nights + 1 if last == yesterday else 1}
    return out


def render_hot_entry(reports: list[dict[str, Any]], today: datetime.date) -> str:
    """ONE dated block per run — a log, never a queue item."""
    lines = [f"## {today.isoformat()} — Remediation branches"]
    for report in reports:
        verb = "would repair" if report["mode"] == "shadow" else "repaired"
        lines.append(
            f"- **{report['branch']}** ({report['mode']}): {verb} "
            f"{len(report['intents']) if report['mode'] == 'shadow' else report['healed']}"
            f", skipped {report['skipped']}, remaining {report['remaining']} "
            f"of {report['targets']}")
        for intent in report["intents"][:5]:
            lines.append(f"  - `{intent['target']}` [{intent['write_class']}] "
                         f"{intent['detail']}")
    lines.append("- **Next:** nothing. A branch that stops converging, dies, or "
                 "is shown targets it has not processed banners on its own.")
    return "\n".join(lines) + "\n"
