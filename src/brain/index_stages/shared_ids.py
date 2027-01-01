"""Name the files that are not in the search (TRUE-02).

The index holds one row for each id, so of two files with one id `sync` keeps
one. This module only reports that: it changes no row of a note.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..classification import rank
from .floors import _chain_key, _strictest_tier

if TYPE_CHECKING:
    from ..index.protocols import IndexHost
    from ..notes import Note

COUNT_KEY = "shared_id_files"


def _name(path: str, vault: Path) -> str:
    """The file as the owner sees it: a link keeps its own name, not its target's."""
    try:
        return Path(path).relative_to(vault).as_posix()
    except ValueError:
        return _chain_key(path, vault)


def conflict_level(vault: Path) -> Callable[[str, str | None], str | None]:
    """The level that an open conflict sets for a file; the rows of the index can lack it."""
    from ..runtime.tier_conflicts import effective_conflict_policy, floor_for_note

    policy = effective_conflict_policy(vault)
    return lambda note_id, path: (
        floor_for_note(note_id, _chain_key(path, vault), "", *policy) if path else None)


def report_unlisted(
    index: IndexHost, on_disk: dict[str, Note], refused: list[dict], *, vault: Path,
) -> dict[str, list[dict]]:
    """Run after the upsert, in its transaction. Only the COUNT goes into the
    index: the snapshot copies the index to the shared folder."""
    floor = conflict_level(vault)
    rows = index.conn.execute("SELECT path, id, classification FROM notes").fetchall()
    row_id = {str(p): str(i) for p, i, _tier in rows}
    holder: dict[str, str] = {}
    tiers: dict[str, list[str]] = {}
    for path, note_id, tier in rows:
        holder.setdefault(str(note_id), str(path))
        tiers.setdefault(str(note_id), []).append(tier or "")
    by_file: dict[str, list[tuple[str, Note]]] = {}  # a file and each link to it
    for path, note in on_disk.items():
        by_file.setdefault(_chain_key(path, vault), []).append((path, note))

    refused_files = []
    for record in {record["path"]: record for record in refused}.values():
        for path, note in by_file[record["path"]]:
            held_by = None if path in row_id else holder.get(note.id)
            refused_files.append({
                "path": _name(path, vault), "file": record["path"], "reason": record["reason"], "id": note.id,
                "stored_id": row_id.get(path),
                "holder": _chain_key(held_by, vault) if held_by else None,
                "classification": _strictest_tier(
                    [record["from"], record["to"], *tiers.get(note.id, []),
                     floor(note.id, path), floor(note.id, held_by)]),
            })

    skip = {record["path"] for record in refused}
    groups: dict[str, list[tuple[str, Note]]] = {}
    for path, note in on_disk.items():
        if path not in row_id and _chain_key(path, vault) not in skip:
            groups.setdefault(note.id, []).append((path, note))
    shared = []
    for note_id, lost in groups.items():
        found = holder.get(note_id)
        shared.append({
            "id": note_id,
            "found": _name(found, vault) if found else None,
            "not_found": [_name(path, vault) for path, _note in lost],
            "no_id_line": [_name(path, vault) for path, note in lost if not note.meta.get("id")],
            "classification": _strictest_tier(
                [*tiers.get(note_id, []), *(note.classification for _path, note in lost),
                 *(floor(note_id, path) for path in (found, *(path for path, _note in lost)))]),
        })
    index._set_meta(COUNT_KEY, str(sum(len(lost) for lost in groups.values())))
    return {"shared_ids": shared, "refused_files": refused_files}


def apply_reader_level(res: dict[str, Any], max_tier: str) -> None:
    """Take out of a `sync`/`rebuild` report each name above the reader's level;
    the number of files stays, so no file is lost without a message."""
    cap = rank(max_tier)
    for key, count_key in (("shared_ids", "shared_ids_withheld"),
                           ("refused_files", "refused_withheld")):
        entries = res.get(key) or []
        hidden = [e for e in entries if rank(e["classification"]) > cap]
        if not hidden:
            continue
        res[key] = [e for e in entries if e not in hidden]
        res[count_key] = sum(
            len(e["not_found"]) + bool(e["found"]) if "not_found" in e else 1
            for e in hidden)
        if key == "refused_files":
            paths = {e.get("file", e["path"]) for e in hidden}  # a rebuild has no "file"
            res["refused_downgrades"] = [
                r for r in res.get("refused_downgrades") or [] if r["path"] not in paths]


def apply_reader_level_nested(res: Any, max_tier: str) -> None:
    """``apply_reader_level`` for each sync report inside a larger command result."""
    if isinstance(res, list):
        for item in res:
            apply_reader_level_nested(item, max_tier)
    if not isinstance(res, dict):
        return
    for value in res.values():
        apply_reader_level_nested(value, max_tier)
    if "shared_ids" in res or "refused_files" in res:
        apply_reader_level(res, max_tier)


def _join(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _shared_line(group: dict) -> str:
    lost, found, note_id = group["not_found"], group["found"], group["id"]
    listed = ", ".join(f"{path} (not found)" for path in lost)
    if found:
        both = "both use" if len(lost) == 1 else "they all use"
        line = (f"Only one of these files is in the search, because {both} the id "
                f"{note_id}: {found} (found), {listed}.")
    else:
        line = f"No file with the id {note_id} is in the search: {listed}."
    bare = group["no_id_line"]
    declared = [path for path in lost if path not in bare]
    steps = []
    if bare:
        steps.append(f"Add an `id:` line to {_join(bare)}")
    if declared:
        which = "one of them" if len(lost) == 1 else "all but one of them"
        steps.append(f"Give {_join(declared) if bare else which} another id")
    return f"{line} {'. '.join(steps)}, then run `brain sync`."


def _refused_lines(entries: list[dict], *, rebuilt: bool) -> list[str]:
    triage = ("triage via `brain verify-audit --check-content` "
              "or rewrite through `brain write`")
    lines: list[str] = []
    lowered = [e for e in entries if e["reason"] != "unexplained-id-reassignment"]
    moved = [e for e in entries if e["reason"] == "unexplained-id-reassignment"]
    if lowered and rebuilt:
        lines.append(
            f"KEPT the old label on {len(lowered)} note(s) after a classification "
            f"downgrade outside the audit chain ({triage}):")
        lines += [f"  {e['path']}" for e in lowered]
    elif lowered:
        lines.append(
            f"REFUSED {len(lowered)} unexplained classification downgrade(s) "
            f"(index unchanged; {triage}):")
        lines += [_refused_file(e) for e in lowered]
    if moved:
        lines.append(
            f"REFUSED {len(moved)} changed id(s). The cause is an id that changed "
            f"outside Brainiac, or another file with the same id ({triage}):")
        for e in moved:
            if rebuilt:
                lines.append(
                    f"  {e['path']}: the index has the new text of this file, with "
                    f"the stricter of the two levels, under the id {e['stored_id']}.")
            else:
                lines.append(_refused_file(e))
    return lines


def _refused_file(entry: dict) -> str:
    path, note_id = entry["path"], entry["id"]
    if entry["stored_id"] is not None:
        return (f"  {path}: the index keeps the old text of this file, "
                f"under the id {entry['stored_id']}.")
    if entry["holder"]:
        return f"  {path}: not in the search. {entry['holder']} holds the id {note_id}."
    return f"  {path}: not in the search. No file with the id {note_id} is in the search."


def message_lines(res: dict[str, Any]) -> list[str]:
    """The text of a `sync` or `rebuild` report about refused and unlisted files."""
    # A rebuild result has no "mode"; a sync that escalated says "rebuild(...)".
    rebuilt = str(res.get("mode", "rebuild")).startswith("rebuild")
    lines = _refused_lines(res.get("refused_files") or [], rebuilt=rebuilt)
    lines += [_shared_line(group) for group in res.get("shared_ids") or []]
    for count_key, what in (("shared_ids_withheld", "file(s) that share an id"),
                            ("refused_withheld", "refused file(s)")):
        if res.get(count_key):
            lines.append(
                f"{res[count_key]} {what} are above your level, so they are not "
                "named. A higher $BRAIN_DEFAULT_MAX_TIER names them.")
    return lines
