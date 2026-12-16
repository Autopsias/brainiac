"""Seeded sample notes for a freshly initialized vault (ONB-02)."""
from __future__ import annotations

import datetime as _dt
import hashlib
import os
import re
import secrets
from typing import Any

from .. import config

# --------------------------------------------------------------------------
# ONB-02: seed a brand-new (empty) vault with generic sample notes
# --------------------------------------------------------------------------
# Fully generic content -- zero proper nouns (the release contamination scan
# is a hard gate). Plain filesystem writes, same posture as scaffold_overlay
# above: installer scaffolding, not captured content, so it never needs to go
# through the audited write_note path (a hand-authored note added directly to
# vault/brain/ is always valid -- Markdown+YAML is the substrate's single
# source of truth, the index is a derived cache). Host-only: the VM leg never
# writes directly into vault/brain/ even out-of-band (AGENTS.md §6 write
# split) -- run_full_init below skips this on client == "cowork".
_GENERATED_BRAIN_FILENAMES = {"backlinks.md", "catalog.md"}


def _existing_brain_note_count(vault: str | os.PathLike[str] | None) -> int:
    """Notes under ``vault/brain/`` excluding the top-level index.md and any
    generated file (backlinks.md, catalog.md) -- the "is this vault actually
    empty" check ``seed_sample_notes`` gates on."""
    brain_dir = config.vault_root(vault, allow_missing=True) / "brain"
    if not brain_dir.is_dir():
        return 0
    count = 0
    for p in brain_dir.rglob("*.md"):
        if p.name in _GENERATED_BRAIN_FILENAMES:
            continue
        if p.name == "index.md" and p.parent == brain_dir:
            continue
        count += 1
    return count


def _sample_notes(today: str) -> dict[str, str]:
    """``id -> full Markdown content`` for the 3 seeded sample notes: a
    welcome note (shape), a ``concept`` note (type + Counter-Arguments
    section), and their wikilinked partner (the "linked pair")."""
    return {
        "welcome-to-your-second-brain": f"""---
id: welcome-to-your-second-brain
title: "Welcome to your second brain"
type: note
classification: Internal
created: {today}
updated: {today}
tags: []
---

# Welcome to your second brain

This is a sample note showing the note shape every file under `vault/brain/`
follows: YAML frontmatter (an `id`, a `title`, a `type`, a `classification`,
and `created`/`updated` dates) up top, then a Markdown body below the second
`---`.

Notes stay flat inside their PARA folder (`projects/`, `areas/`,
`resources/`, `archive/`) -- no nesting, no numbering. Structure comes from
**wikilinks**, not folders or tags: see [[example-linked-note]] for a small
worked pair, and [[example-concept]] for the `concept` note type.

Delete these three sample notes whenever you like -- they exist only to show
the shape before you write your own.
""",
        "example-concept": f"""---
id: example-concept
title: "Example concept note"
type: concept
classification: Internal
created: {today}
updated: {today}
tags: []
---

# Example concept note

## Definition

A `concept` note captures one idea worth naming and reusing across other
notes -- a definition, a mental model, a recurring pattern.

## Context & Application

Link to a concept from wherever the idea applies, instead of re-explaining it
each time. See [[welcome-to-your-second-brain]] for the note-shape overview
this sample set demonstrates.

## Counter-Arguments

Reasons this concept might be wrong, incomplete, or context-dependent -- a
concept note without this section is warn-flagged by the validator as a
quality nudge. This sample note's own counter-argument: it isn't a real
concept, just a placeholder.

## Related Concepts

[[example-linked-note]]

## Sources
""",
        "example-linked-note": f"""---
id: example-linked-note
title: "Example linked note"
type: note
classification: Internal
created: {today}
updated: {today}
tags: []
---

# Example linked note

This note and [[welcome-to-your-second-brain]] link to each other -- a small
worked example of the wikilink-first structure this vault uses instead of
folders or tags. It also links to [[example-concept]] to show a `note`
pointing at a `concept`.
""",
    }


def _sample_index(today: str) -> str:
    """A minimal top-level ``brain/index.md`` -- ``tools/validate.py`` hard-
    requires this file to exist (``vault/brain/index.md missing`` is an
    error, not a warning), and nothing else in the install path creates it
    for a genuinely brand-new vault, so seeding is the one place that can
    satisfy that gate. Create-if-absent only (see ``seed_sample_notes``) --
    never overwrites an owner's own index.md."""
    return f"""---
id: index
title: "Index"
type: index
classification: Internal
created: {today}
updated: {today}
tags: []
---

# Index

Map of this vault. Start here, then follow the wikilinks.

## Sample notes

- [[welcome-to-your-second-brain]] -- the note shape (frontmatter, PARA folders, wikilinks)
- [[example-concept]] -- the `concept` note type
- [[example-linked-note]] -- a small wikilinked pair
"""


def _write(path: Any, text: str) -> None:
    """Write the exact UTF-8 bytes (O_BINARY: no CRLF on Windows) through a
    fresh temporary file, so an interrupt never leaves a partial note. The
    name is random and opened O_EXCL, so a planted file or link is never
    followed; ``os.replace`` swaps a link at ``path`` itself, not its target."""
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                 | getattr(os, "O_BINARY", 0), 0o666)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(text.encode("utf-8"))
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


# Host-private setup records (index dir, out of the VM's reach), each holding
# the vault's real path. Progress is recorded positively: a lost record only
# makes a retry redo idempotent work, never skip unfinished work.
#   seed-in-progress  a seed run started writing and has not finished. The ONLY
#                     evidence that lets a retry CREATE a missing sample:
#                     without it a missing sample is the owner's deletion.
#   seed-done         every sample was written once: never seed this vault again.
#   setup-ready       index built, samples signed, search proved (written last).
SEED_IN_PROGRESS, SEED_DONE, SETUP_READY = "seed-in-progress", "seed-done", "setup-ready"


def _seed_marker(vault: str | os.PathLike[str] | None,
                 name: str = SEED_IN_PROGRESS) -> Any:
    return config.index_dir(vault) / name


def _set_mark(vault: str | os.PathLike[str] | None, v: Any, name: str) -> None:
    m = _seed_marker(vault, name)
    m.parent.mkdir(parents=True, exist_ok=True)
    m.write_text(os.path.realpath(v), encoding="utf-8")


_TMP = re.compile(r"\.(.+)\.[0-9a-f]{16}[.]tmp")


def _finish_seed(vault: str | os.PathLike[str] | None, v: Any) -> None:
    """Record the seed as done and drop the in-progress marker, and the temp
    files of a run killed inside ``_write`` (only ``_write``'s own names:
    ``.<sample>.<16 hex>.tmp``)."""
    brain_dir = v / "brain"
    for name in ["index.md", *(f"resources/{nid}.md" for nid in _sample_notes("x"))]:
        path = brain_dir / name
        for tmp in path.parent.glob(f".{path.name}.*.tmp"):
            m = _TMP.fullmatch(tmp.name)
            if m and m.group(1) == path.name:
                tmp.unlink(missing_ok=True)
    _set_mark(vault, v, SEED_DONE)
    _seed_marker(vault).unlink(missing_ok=True)


def _marked(vault: str | os.PathLike[str] | None, v: Any,
            name: str = SEED_IN_PROGRESS) -> bool:
    m = _seed_marker(vault, name)
    return m.is_file() and m.read_text(encoding="utf-8") == os.path.realpath(v)


def _mid_write(vault: str | os.PathLike[str] | None, v: Any) -> bool:
    """A seed write that never finished. ``seed-done`` wins over a leftover
    in-progress record (a stop between the two record writes)."""
    return _marked(vault, v) and not _marked(vault, v, SEED_DONE)


def record_setup_ready(vault: str | os.PathLike[str] | None, ready: bool) -> None:
    """Set after the index build, the signing and the search proof all
    passed; cleared when a later proof fails, so the guided install retries."""
    if ready:
        _set_mark(vault, config.vault_root(vault, allow_missing=True), SETUP_READY)
    else:
        _seed_marker(vault, SETUP_READY).unlink(missing_ok=True)


def setup_unfinished(vault: str | os.PathLike[str] | None) -> bool:
    """True while ``brain init --full --apply`` has setup work left here: a
    seed write that stopped, or untouched sample notes whose index, signing
    and search proof never finished. Read-only; an owner's collection (any
    other note, or an edited sample) is never unfinished."""
    v = config.vault_root(vault, allow_missing=True)
    return _mid_write(vault, v) or (
        _scan_samples(v) is not None and not _marked(vault, v, SETUP_READY))


def _signed_hashes(vault: str | os.PathLike[str] | None) -> dict[str, str]:
    """Path -> newest sha256 the audit chain signed for it ({} without a chain)."""
    from ..auditing.chain import AuditChain

    log = config.index_dir(vault) / "audit_chain.jsonl"
    return AuditChain(log).latest_signed_hashes() if log.is_file() else {}


def seed_sample_notes(vault: str | os.PathLike[str] | None) -> dict[str, Any]:
    """Write the 3 sample notes into ``vault/brain/resources/`` -- ONLY when
    the vault carries no real notes yet (idempotent: a second run against a
    now-populated vault is always a no-op, never a clobber). Also writes a
    minimal top-level ``brain/index.md`` create-if-absent (never overwrites
    an existing one) so the freshly seeded vault passes
    ``tools/validate.py``'s hard ``index.md missing`` gate.

    Like the rest of the seed, this runs on every ``init --full`` (``--apply``
    governs the OS installer, index build and signing, not the scaffold)."""
    v = config.vault_root(vault, allow_missing=True)
    existing = _existing_brain_note_count(v)
    if existing > 0:
        resume = _interrupted_seed(v, vault)
        if resume is not None:
            return {"performed": False, "resumed": True,
                    "reason": f"found {len(resume['pending'])} sample note(s) "
                              "from an earlier `brain init`",
                    **resume}
        return {"performed": False,
                "reason": f"vault/brain/ already has {existing} note(s)",
                "created": []}
    if _marked(vault, v, SEED_DONE):
        return {"performed": False, "created": [],
                "reason": "the sample notes were removed after an earlier `brain init`"}
    today = _dt.date.today().isoformat()
    _set_mark(vault, v, SEED_IN_PROGRESS)  # before any write
    brain_dir = v / "brain"
    dest_dir = brain_dir / "resources"
    dest_dir.mkdir(parents=True, exist_ok=True)
    # tools/validate.py hard-requires vault/raw/ to exist too (`vault/raw/
    # missing` is an error) -- an empty dir is a no-op to create and nothing
    # else in the install path creates it for a genuinely brand-new vault.
    (v / "raw").mkdir(parents=True, exist_ok=True)
    created: list[str] = []
    digests: dict[str, str] = {}   # sha256 of the exact bytes written (F53)

    def _digest(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    index_path = brain_dir / "index.md"
    if not index_path.exists():
        index_text = _sample_index(today)
        _write(index_path, index_text)
        created.append("index.md")
        digests["index.md"] = _digest(index_text)
    else:
        # An earlier run that stopped right after index.md: sign it too.
        index_raw = _as_generated(index_path, _sample_index)
        if index_raw is not None:
            created.append("index.md")
            digests["index.md"] = hashlib.sha256(index_raw).hexdigest()

    for note_id, content in _sample_notes(today).items():
        path = dest_dir / f"{note_id}.md"
        if path.exists():  # defensive: the emptiness gate above already
            continue        # implies these shouldn't exist yet
        _write(path, content)
        created.append(f"resources/{note_id}.md")
        digests[f"resources/{note_id}.md"] = _digest(content)
    _finish_seed(vault, v)  # every file is on disk: nothing left to create
    return {"performed": True, "created": created, "digests": digests}


_CREATED = re.compile(r"^created: (\d{4}-\d{2}-\d{2})$", re.M)
_SAMPLES = {f"resources/{nid}.md": nid for nid in _sample_notes("x")}
WELCOME = "resources/welcome-to-your-second-brain.md"


def sample_title(rel: str) -> str:
    """The title a sample note carries, for the search that proves it."""
    m = re.search(r'^title: "(.+)"$', _sample_notes("x")[_SAMPLES[rel]], re.M)
    return m.group(1) if m else _SAMPLES[rel]


def _as_generated(path: Any, render: Any) -> bytes | None:
    """The file's bytes when they are exactly what the seeder writes for the
    date the file itself carries (its provenance), else None. The date is
    read, never refreshed: an authentic historical date stays as it is. A
    link is never the seeder's (``_write`` writes regular files only). The
    CRLF rendering an older ``write_text`` left on Windows counts too, and its
    own bytes are kept and signed."""
    if path.is_symlink() or not path.is_file():
        return None
    raw = path.read_bytes()
    day = _CREATED.search(raw.decode("utf-8", "replace").replace("\r\n", "\n"))
    if day is None:
        return None
    want = render(day.group(1)).encode("utf-8")
    return raw if raw in (want, want.replace(b"\n", b"\r\n")) else None


def _scan_samples(v: Any) -> dict[str, bytes] | None:
    """Read-only: ``rel -> bytes`` of the sample notes when every note under
    ``brain/`` is one of them, byte for byte as the seeder generates it. Any
    other note, or any edit to a sample, makes it the owner's collection:
    None."""
    brain_dir = v / "brain"
    if not brain_dir.is_dir():
        return None
    notes = [p for p in brain_dir.rglob("*.md")
             if p.name not in _GENERATED_BRAIN_FILENAMES
             and not (p.name == "index.md" and p.parent == brain_dir)]
    if not notes or any(p.relative_to(brain_dir).as_posix() not in _SAMPLES
                        for p in notes):
        return None
    found: dict[str, bytes] = {}
    for p in notes:
        rel = p.relative_to(brain_dir).as_posix()
        raw = _as_generated(p, lambda day, nid=_SAMPLES[rel]: _sample_notes(day)[nid])
        if raw is None:
            return None
        found[rel] = raw
    return found


def _interrupted_seed(
    v: Any, vault: str | os.PathLike[str] | None,
) -> dict[str, Any] | None:
    """Tell an interrupted first run from an existing collection.

    None for an owner's collection (see ``_scan_samples``): nothing is resumed
    there. Otherwise ``pending`` is every sample present, for indexing,
    signing and the search proof; finishing them never depends on a marker.
    Only CREATING a missing sample (or index.md) does: it happens only when
    the in-progress marker says an earlier run stopped while writing, with
    today's date, and ``created`` lists it. Without the marker a missing file
    is the owner's deletion and stays missing. ``digests`` holds the verified
    bytes so signing can refuse later edits.
    """
    found = _scan_samples(v)
    if found is None:
        return None
    brain_dir = v / "brain"
    index_path = brain_dir / "index.md"
    created: list[str] = []
    if _mid_write(vault, v):
        today = _dt.date.today().isoformat()
        if not (index_path.exists() or index_path.is_symlink()):
            _write(index_path, _sample_index(today))
            created.append("index.md")
        for rel, nid in _SAMPLES.items():
            if rel not in found:
                text = _sample_notes(today)[nid]
                _write(brain_dir / rel, text)
                created.append(rel)
                found[rel] = text.encode("utf-8")
        (v / "raw").mkdir(parents=True, exist_ok=True)
        _finish_seed(vault, v)
    index_raw = _as_generated(index_path, _sample_index)
    # An owner's own index.md is never signed as host-generated.
    ordered = ([("index.md", index_raw)] if index_raw is not None else []) + [
        (rel, found[rel]) for rel in _SAMPLES if rel in found]
    return {"created": created,
            "pending": [rel for rel, _ in ordered],
            "digests": {rel: hashlib.sha256(raw).hexdigest() for rel, raw in ordered}}
