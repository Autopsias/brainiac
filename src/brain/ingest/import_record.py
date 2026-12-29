"""DATA-01 — make the private import record again when this Mac has none.

One rule holds for each note, original, shared record and audit log: "cannot be read",
"partly missing" and "other bytes" are never "absent" or "there". So the record is
complete only when each note that can get a link was accounted for: one that an import
wrote, and not a transcript. Until then it stays marked
``rebuild`` with the reason, and each run tries again. An import never waits for the record.
:func:`waiting_floor` keeps the level of a known file, also when the record lost its entry.
``receipts.reconcile_receipts`` uses the same rules to match a note to an original.
"""
from __future__ import annotations

import os
import re
import stat
import sys
from pathlib import Path, PurePath
from typing import Any, Iterator, NamedTuple

from .. import classification as cls
from .. import config
from .. import frontmatter as fm
from .._support.regular_file import read_regular_text
from . import pipeline_files as files
from .handlers.text import TextHandler, decode_text

_ARCHIVE = "raw/originals"
_ARCHIVED_AT = "(original archived at "  # ``archived_at`` puts it in the signed reason
_DRAFT = "drain-on-invoke promote "  # the signed reason of ``drafts/drain.py``
_OLDER = "older import "  # in place of a sha256, for an entry that has none
#: What ``graph/autolink.py`` adds to the text of a note.
_ADDED_LINE = re.compile(r"^(?:## Related[ \t]*|- \[\[[^\]\n]+\]\])$", re.MULTILINE)
_LOG_MISSING = "the audit log is missing or does not know all the imported notes"
_NOTE_MISSING = "an imported note is missing"
_ORIGINAL_MISSING = ("original files are missing from the archive, "
                     "or other files are in their place")
_RAW_UNREAD = "a file or folder under raw/ cannot be read"
_SHARED_UNREAD = "the shared import record cannot be read"
#: Only for these reasons each imported original has its place in the archive, so a new
#: file can be compared with all of them. For each other reason it can be a known one.
_COMPARABLE = frozenset({_NOTE_MISSING, _RAW_UNREAD, _SHARED_UNREAD})
#: Why the compare raised a level. Both go into the signed log: never a file name in them.
SAME_AS_KEPT = "identical to a kept original with no entry in the import list"
NOT_COMPARED = "an entry in the archive of originals cannot be compared"


class _SignedRaw(NamedTuple):
    """What the verified audit chain says about ``raw/``."""

    hashes: dict[str, str]        # raw_relpath -> signed content sha256
    transcripts: frozenset[str]   # raw_relpaths that ``transcript.py`` wrote
    drafts: frozenset[str]        # raw_relpaths that began as a draft: no import wrote them
    mentioned: frozenset[str]     # every path in the chain, also one without a hash
    deleted: frozenset[str]       # paths whose last entry is a signed delete
    originals: dict[str, set[str]]  # raw_relpath of each import -> its archived originals
    places: dict[str, dict[str, str]]  # original -> {its sha256, or ``_OLDER...``: raw_relpath}
    unread: list[str]             # collects what exists and could not be read
    seen: dict[str, str | None]   # original -> its sha256 on disk: one read for one pass
    written: frozenset[str] = frozenset()  # paths with a completed write or delete in the chain
    log_present: bool = False     # True only when a verified non-empty audit log exists on disk


def archived_at(origin: PurePath, sha256: str) -> str:
    """What the signed reason of an import says about its archived original."""
    return f"{_ARCHIVED_AT}{origin.as_posix()}, sha256 {sha256})"


def _archive_path(origin: str) -> str:
    """``origin`` with "/" when it names an archived original, else "".

    Each origin that is read passes here: Windows writes "\\" in a note and in an older
    log entry. No archived name has one (``pipeline_files.sanitize_archive_name``)."""
    path = re.sub(r"[\\/]+", "/", origin)
    # No file name can have these: the system call raises ValueError, not OSError.
    if re.search("[\0\ud800-\udfff]", path):
        return ""
    return path if path.startswith(f"{_ARCHIVE}/") and ".." not in path.split("/") else ""


def _archived_in(reason: str, note: str) -> tuple[str, str]:
    """The original and its sha256 from a signed reason; an older reason has no sha256.

    ``note`` is the raw_relpath before it: it has a "/", so no file name can look like it."""
    text = reason.rpartition(f"{note} {_ARCHIVED_AT}")[2].removesuffix(")")
    match = re.fullmatch(r"(.+), sha256 ([0-9a-f]{64})", text, re.DOTALL)
    return (_archive_path(match[1]), match[2]) if match else (_archive_path(text), "")


def _sha_on_disk(vault: Path, origin: str, signed: _SignedRaw) -> str | None:
    """``None`` when it cannot be read or is missing; "" for a link or a folder."""
    if origin not in signed.seen:
        try:
            signed.seen[origin] = files.sha256_nofollow(vault / origin, sys.maxsize)
        except (files.ReadFailed, OSError):
            signed.seen[origin] = None
        except files.ReadRefused:
            signed.seen[origin] = ""
    return signed.seen[origin]


def _is_the_original(vault: Path, origin: str, signed: _SignedRaw) -> bool:
    """The file has the bytes that each signed import put at this name.

    An older entry signed no sha256. It is not proved when a second import signed the same
    name: the archive never replaces a file, so the first one was lost before. It is also
    not proved when the words of a text file are not those of its note.

    Accepted (A-21): in each other case any readable file at the place of an older entry is
    enough. The log and the note have no hash and no size of it, and its file time proves
    nothing, because a restore can give each file a new time. To wait would never end."""
    sha, imports = _sha_on_disk(vault, origin, signed), signed.places.get(origin, {})
    if not sha or imports.keys() <= {sha}:
        return bool(sha)
    older = next(iter(imports))
    return (len(imports) == 1 and older.startswith(_OLDER)
            and not _has_other_words(vault, imports[older], origin, signed))


def _has_other_words(vault: Path, rel: str, origin: str, signed: _SignedRaw) -> bool:
    """A text file that is not the one that the import copied into its signed note.

    Only for ``handlers/text.py``: a later release can read another format differently."""
    if (Path(origin).suffix.lower() not in TextHandler.extensions
            or not _has_signed_bytes(vault / rel, rel, signed)):
        return False
    try:
        body = fm.parse_text(read_regular_text(vault / rel))[1]
        text = decode_text(files.read_nofollow(
            vault / origin, max_bytes=files.common.MAX_INGEST_BYTES)) or ""
    except (files.ReadRefused, OSError, UnicodeDecodeError):
        signed.unread.append(origin)   # it was readable directly before: try again later
        return True
    return _ADDED_LINE.sub("", text).split() != _ADDED_LINE.sub("", body).split()


def _track_write_state(verb: Any, path: str, pending: set[str], written: set[str]) -> None:
    """Record whether ``path`` ever had a completed write or delete in the chain."""
    if verb == "write_failed":
        pending.discard(path)
        return
    if path in pending:
        written.add(path)
    if verb == "write":
        pending.add(path)
    else:
        written.add(path)


def _update_raw_hash(
    verb: Any, path: str, csha: Any,
    hashes: dict[str, str], prev_hashes: dict[str, str | None],
) -> None:
    """Track latest signed ``content_sha256`` for ``raw/*.md`` entries.

    A ``write_failed`` rolls back only the paired in-flight ``write``, keeping the
    hash of any earlier completed write for ``path``.
    """
    if not (path.startswith("raw/") and path.endswith(".md")):
        return
    if verb == "write_failed":
        if path in prev_hashes:
            prior = prev_hashes.pop(path)
            if prior is None:
                hashes.pop(path, None)
            else:
                hashes[path] = prior
        return
    if verb in ("write", "ingest", "bind") and isinstance(csha, str):
        if verb == "write":
            prev_hashes[path] = hashes.get(path)
        else:
            prev_hashes.pop(path, None)
        if csha:
            hashes[path] = csha
        else:
            hashes.pop(path, None)
    elif verb == "delete":
        prev_hashes.pop(path, None)
        hashes.pop(path, None)


def _verified_signed_raw_notes(
    vault: Path, audit_log: Path | None = None,
) -> _SignedRaw | None:
    """The signed raw notes, or ``None`` while the chain cannot be verified."""
    from ..audit import AuditChain

    log = audit_log or config.default_audit_log(vault)
    chain = AuditChain(log, vault=vault)
    try:
        status, entries = chain.verified_entries()
    except Exception:  # noqa: BLE001 — fail closed if chain cannot verify or snapshot fails
        return None
    if status != "ok" and not (status == "empty" and files.gone(log)):
        return None
    hashes: dict[str, str] = {}
    prev_hashes: dict[str, str | None] = {}
    transcripts: set[str] = set()
    drafts: set[str] = set()
    mentioned: set[str] = set()
    deleted: set[str] = set()
    pending: set[str] = set()
    written: set[str] = set()
    originals: dict[str, set[tuple[str, str]]] = {}
    for entry in entries:
        verb = entry.get("verb")
        reason, path = str(entry.get("reason") or ""), str(entry.get("path") or "")
        _update_raw_hash(verb, path, entry.get("content_sha256"), hashes, prev_hashes)
        _track_write_state(verb, path, pending, written)
        # Only the first entry shows it: a log that starts again can begin a note that an
        # import wrote with another change of it.
        if reason.startswith(_DRAFT) and (path not in mentioned or path in deleted):
            drafts.add(path)
        mentioned.add(path)
        if verb == "delete":
            deleted.add(path)
            originals.pop(path, None)
            continue
        deleted.discard(path)
        if reason.startswith("ingest-transcript "):
            transcripts.add(path)
        elif reason.startswith("ingest "):  # a later import under the same id
            transcripts.discard(path)
            drafts.discard(path)
            origin, sha = _archived_in(reason, path)
            imported = originals.setdefault(path, set())
            if origin:
                imported.add((origin, sha or _OLDER + str(
                    entry.get("content_sha256") or entry.get("prev_hash"))))
    places: dict[str, dict[str, str]] = {}
    for path, imported in originals.items():
        for origin, sha in imported:
            places.setdefault(origin, {})[sha] = path
    return _SignedRaw(hashes, frozenset(transcripts), frozenset(drafts), frozenset(mentioned),
                      frozenset(deleted),
                      {path: {o for o, _ in imported} for path, imported in originals.items()},
                      places, [], {}, frozenset(written | pending), status == "ok")


def _signed_meta(vault: Path, rel: str, signed: _SignedRaw) -> dict[str, Any] | None:
    """The frontmatter of a raw note whose bytes are the signed ones."""
    from ..notes import sha256_file

    note_path = vault / rel
    if rel not in signed.hashes or files.gone(note_path):
        return None
    try:
        if sha256_file(note_path) != signed.hashes[rel]:
            return None
        return fm.parse_text(read_regular_text(note_path))[0]
    except UnicodeDecodeError:
        return None
    except OSError:
        signed.unread.append(rel)
        return None


def _original_of(
    vault: Path, rel: str, meta: dict[str, Any], signed: _SignedRaw,
) -> tuple[str, str] | None:
    """``(sha256, origin)`` of the original that a signed note was made from.

    Never for a transcript: its ``origin`` names the recording, not the archived text.
    Never for a draft: its ``origin`` is only what the draft says."""
    origin = _archive_path(str(meta.get("origin") or ""))
    if rel in signed.transcripts or rel in signed.drafts or not origin:
        return None
    sha = _sha_on_disk(vault, origin, signed)
    if sha is None and not files.gone(vault / origin):
        signed.unread.append(origin)
    if not sha:
        return None
    # This import signed these bytes, or nothing shows that they are not the original.
    if signed.places.get(origin, {}).get(sha) == rel or _is_the_original(vault, origin, signed):
        return sha, origin
    return None


def _note_rank(vault: Path, rel: str, meta: dict[str, Any]) -> int:
    from .tier_conflicts import effective_tier_for

    return cls.rank(effective_tier_for(
        vault, note_id=Path(rel).stem, rel_path=rel, zone="raw",
        base_tier=cls.normalize(meta.get("classification"))))


_Note = tuple[str, str, dict[str, Any]]  # rel, origin, frontmatter


def _notes_by_original(
    vault: Path, signed: _SignedRaw, only: str | None = None,
) -> dict[str, list[_Note]]:
    found: dict[str, list[_Note]] = {}
    for rel in signed.hashes:
        meta = _signed_meta(vault, rel, signed)
        original = _original_of(vault, rel, meta, signed) if meta is not None else None
        if meta is not None and original is not None and only in (None, original[0]):
            found.setdefault(original[0], []).append((rel, original[1], meta))
    return found


def _best_note(vault: Path, notes: list[_Note]) -> _Note:
    """The note with the highest level, then the newest (the last one signed on that day)."""
    if len(notes) == 1:
        return notes[0]
    return max(reversed(notes),
               key=lambda n: (_note_rank(vault, n[0], n[2]), str(n[2].get("captured") or "")))


def _match_signed_note_for_original_sha(
    vault: Path, original_sha: str, signed_raw: _SignedRaw,
) -> tuple[str, str, str] | None:
    """Find ``(slug, origin_rel, classification)`` for ``original_sha`` backed by a signed raw note."""
    notes = _notes_by_original(vault, signed_raw, original_sha).get(original_sha)
    if not original_sha or not notes:
        return None
    rel, origin, meta = _best_note(vault, notes)
    return Path(rel).stem, origin, str(meta.get("classification") or cls.DEFAULT_DENY_TIER)


def _may_link(
    vault: Path, sha: str, note_id: str, current: str | None, signed: _SignedRaw,
) -> bool:
    """Whether the import record may name ``note_id`` for ``sha`` in place of ``current``."""
    proved = _proved_origin(vault, sha, note_id, signed)
    return proved is not None and (
        current is None or _may_replace(vault, current, f"raw/{note_id}.md", proved[1], signed))


def _proved_origin(
    vault: Path, sha: str, note_id: str, signed: _SignedRaw,
) -> tuple[str, dict[str, Any]] | None:
    """The original and the frontmatter of a note that the signed log connects to ``sha``."""
    rel = f"raw/{note_id}.md"
    meta = _signed_meta(vault, rel, signed)
    original = _original_of(vault, rel, meta, signed) if meta is not None else None
    if meta is None or original is None or original[0] != sha:
        return None
    return original[1], meta


def _may_replace(
    vault: Path, current: str, rel: str, meta: dict[str, Any], signed: _SignedRaw,
) -> bool:
    """Only when the note of ``current`` is proved to be deleted, or to have a lower level.

    A note that is missing, changed, unsigned or unreadable has an unknown level: it stays."""
    current_rel = f"raw/{current}.md"
    if current_rel in signed.deleted and files.gone(vault / current_rel):
        return True
    current_meta = _signed_meta(vault, current_rel, signed)
    return current_meta is not None and (
        _note_rank(vault, current_rel, current_meta) < _note_rank(vault, rel, meta))


def _archived_originals(
    vault: Path, unread: list[str], *, include_ds_store: bool = False,
) -> Iterator[Path]:
    """Each file in the archive; ``unread`` collects each folder that cannot be listed."""
    root = vault / _ARCHIVE
    if files.gone(root):
        return
    if root.is_symlink():
        unread.append(_ARCHIVE)
        return
    for folder, dirs, names in os.walk(root, onerror=lambda exc: unread.append(str(exc.filename))):
        unread.extend(name for name in dirs if Path(folder, name).is_symlink())
        yield from (
            Path(folder, name)
            for name in names
            if include_ds_store or name != ".DS_Store"
        )


def _archived_origin(note: Path) -> str | None:
    """The archived original that a raw note names, or ""; ``None`` when it cannot be read."""
    try:
        return _archive_path(str(fm.parse_text(read_regular_text(note))[0].get("origin") or ""))
    except (OSError, UnicodeDecodeError):
        return None


def _has_signed_bytes(note: Path, rel: str, signed: _SignedRaw) -> bool:
    from ..notes import sha256_file

    try:
        return sha256_file(note) == signed.hashes.get(rel)
    except OSError:
        return False


def _archived_shas(vault: Path, signed: _SignedRaw) -> set[str | None]:
    """The sha256 of each file in the archive, as ``_sha_on_disk`` gives it."""
    return {_sha_on_disk(vault, path.relative_to(vault).as_posix(), signed)
            for path in _archived_originals(vault, [])}


def _needed_for(
    vault: Path, rel: str, named: str, links: dict[str, str], signed: _SignedRaw,
) -> set[str] | None:
    """The original that must be there for this note, or ``None`` when nothing proves the note."""
    if _has_signed_bytes(vault / rel, rel, signed):
        return {named}
    # The links of an import of a wait, which a restored log does not know.
    own = {sha for sha, note_id in links.items() if note_id == Path(rel).stem}
    sha = _sha_on_disk(vault, named, signed)
    if sha in own:   # its bytes are proved
        signed.places.setdefault(named, {})[sha] = rel
    elif rel not in signed.mentioned:
        # A transcript of the wait has its text in the archive; ``named`` is only the recording.
        return None if own.isdisjoint(_archived_shas(vault, signed)) else set()
    return {named}


def _missing_evidence(
    vault: Path, signed: _SignedRaw | None, links: dict[str, str], before: str,
) -> str:
    """Why the notes, the archive and the audit log do not show every import, or "".

    Judged for each note on its own: an original that is there says nothing about another,
    and a file that has its name is not it when the bytes are not the signed ones.
    ``links`` are the private ones: they know the imports of a wait, a restored log does not.
    ``before`` is the reason of the last run."""
    if signed is None:
        return "the audit log cannot be verified"
    try:
        on_disk = {f"raw/{name}" for name in os.listdir(vault / "raw") if name.endswith(".md")}
    except FileNotFoundError:
        on_disk = set()
    except OSError:
        return "the folder raw/ cannot be read"
    note_missing = False
    needed = set(signed.places)
    for rel in sorted({*signed.hashes, *signed.originals, *on_disk}):
        note = vault / rel
        missing = files.gone(note)
        # These never get a link: to wait for them, or for the file that they name, would
        # prove nothing.
        if rel in signed.transcripts or rel in signed.drafts:
            continue
        note_missing |= missing and rel in signed.hashes
        named = None if missing else _archived_origin(note)
        if named is None and not signed.originals.get(rel):
            return "an imported note cannot be read, and its original is not known"
        if not named:
            continue
        needs = _needed_for(vault, rel, named, links, signed)
        if needs is None:
            return _LOG_MISSING
        needed |= needs
    if not all(_is_the_original(vault, origin, signed) for origin in needed):
        return _ORIGINAL_MISSING
    # A log that starts again knows no import, or only those of the wait.
    imported = {Path(rel).stem for rel in (*signed.originals, *signed.transcripts)}
    if (not imported or before == _LOG_MISSING and imported <= set(links.values())) and (
            _archived_shas(vault, signed) - links.keys()):
        return _LOG_MISSING
    return _NOTE_MISSING if note_missing else ""


def _rebuild_links(
    vault: Path, private: dict[str, str], known: dict[str, str], before: str,
) -> tuple[dict[str, str], int, str]:
    """The link of each archived original, how many have none, and why it must wait."""
    unread: list[str] = []
    signed = _verified_signed_raw_notes(vault)
    reason = _missing_evidence(vault, signed, private, before)
    if reason or signed is None:
        return {}, 0, reason
    by_original = _notes_by_original(vault, signed)
    links: dict[str, str] = {}
    unlinked = 0
    for path in _archived_originals(vault, unread):
        sha = _sha_on_disk(vault, path.relative_to(vault).as_posix(), signed)
        if sha is None:
            unread.append(path.as_posix())
        elif sha in by_original:
            rel, _, meta = _best_note(vault, by_original[sha])
            if sha not in private or _may_replace(vault, private[sha], rel, meta, signed):
                links[sha] = Path(rel).stem
        elif sha not in known:
            unlinked += 1
    if unread or signed.unread:
        return {}, 0, _RAW_UNREAD
    return links, unlinked, ""


def ensure_import_record(vault: Path) -> None:
    """Make the private copy of the import record when this Mac has none.

    From a readable shared record; else from the signed notes, as soon as all the
    evidence can be read."""
    if files.private_record_path(vault) is None:
        return
    damaged = False
    try:
        record = files.read_private_record(vault)
    except files.ImportRecordDamaged:
        record, damaged = None, True
    if record is not None and not record["rebuild"]:
        return
    shared = files.read_shared_record(vault)
    if shared.links is not None and record is None and not damaged:
        files.merge_private_record(vault, shared.links, rebuild="")
        return
    private = record["links"] if record else {}
    known = {**(shared.links or {}), **private}
    links, unlinked, reason = _rebuild_links(
        vault, private, known, record["rebuild"] if record else "")
    if not reason:
        links = {**known, **links}
        if shared.unread:  # it can hold more links
            reason, unlinked = _SHARED_UNREAD, 0
    files.merge_private_record(vault, links, rebuild=reason, unlinked=unlinked)
    # The owner's way out needs a usable shared record; a finished rebuild fills it.
    if shared.links is None or not reason:
        files.save_manifest(vault, {})


def _regular_originals(vault: Path, blocked: list[str]) -> Iterator[tuple[Path, int]]:
    """Each regular file in the archive with its size; ``blocked`` collects all else."""
    for path in _archived_originals(vault, blocked, include_ds_store=True):
        try:
            info = os.lstat(path)
        except OSError:
            blocked.append(str(path))
            continue
        if stat.S_ISREG(info.st_mode):
            yield path, info.st_size
        else:
            blocked.append(str(path))


def blocked_archive_entries(vault: Path) -> int:
    """How many entries of the archive stop the compare of each new file."""
    blocked: list[str] = []
    for path, _ in _regular_originals(vault, blocked):
        try:
            # One byte proves that it can be read; the hourly job must not read 2 GB again.
            # shortcut: a fault later in the file shows only at the compare, which gives MNPI
            files.sha256_nofollow(path, 1)
        except (files.ReadRefused, OSError):
            blocked.append(str(path))
    return len(blocked)


def _not_counted(
    vault: Path, sha: str, note_id: str, own: Path | None, slug: str,
    audit_log: Path | None = None,
) -> set[Path]:
    """The originals that do not show that this file lost its entry.

    ``note_id`` is the entry of a file that is read a second time: its original, when the
    signed log connects the two. ``own`` is the place where this import puts its original:
    a failed first try left it there when no note has an id that this import can take,
    and the verified audit log shows no completed write for any of those ids."""
    passed: set[Path] = set()
    candidates: tuple[str, ...] = ()
    if own is not None and slug and not files.gone(own):
        ext = own.suffix.casefold().lstrip(".")
        names = (slug, f"{slug}-{ext}") if ext else (slug,)  # ``rendition_slug``
        if all(files.gone(vault / "raw" / f"{name}.md") for name in names):
            candidates = tuple(f"raw/{name}.md" for name in names)
    signed = _verified_signed_raw_notes(vault, audit_log) if (note_id or candidates) else None
    if note_id and signed is not None:
        proved = _proved_origin(vault, sha, note_id, signed)
        if proved is not None:
            passed.add(vault / proved[0])
    if (own is not None and candidates and signed is not None
            and signed.log_present and not signed.unread):
        if all(rel not in signed.written for rel in candidates):
            passed.add(own)
    return passed


def waiting_floor(
    vault: Path, original: bytes, *, note_id: str = "", own: Path | None = None,
    slug: str = "", why: list[str] | None = None, audit_log: Path | None = None,
) -> str:
    """The highest level for a file that can be a known one; else "".

    While the record waits, it cannot be one only when every original has its place, and
    each was compared. Else it is one when a kept original has the same bytes, except those
    of ``_not_counted``. ``why`` collects the reason when the compare gave the level."""
    record = files.read_private_record(vault)
    waits = record["rebuild"] if record else ""
    if waits and waits not in _COMPARABLE:
        return cls.TIERS[-1]
    sha = files.sha256_bytes(original)
    passed = set() if waits else _not_counted(vault, sha, note_id, own, slug, audit_log)
    reason = ""
    blocked: list[str] = []
    for path, size in _regular_originals(vault, blocked):
        if size != len(original) or path in passed:
            continue
        try:
            if files.sha256_nofollow(path, sys.maxsize) == sha:
                reason = SAME_AS_KEPT
                break
        except (files.ReadRefused, OSError):
            blocked.append(str(path))
    reason = reason or (NOT_COMPARED if blocked else "")
    if reason and why is not None:
        why.append(reason)
    return cls.TIERS[-1] if reason else ""
