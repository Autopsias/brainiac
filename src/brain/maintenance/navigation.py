"""Nightly navigation regeneration fold."""
from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any

from ..classification import RANK, VM_DEFAULT_MAX_TIER, normalize
from .organization import _PARA_ZONES, iter_wikilinks


def _load_navigation_notes(vault: Path) -> list[dict[str, Any]]:
    from .. import frontmatter as fm
    from ..notes import _vault_root_id, read_note_text_safe

    notes: list[dict[str, Any]] = []
    root = _vault_root_id(vault) if vault.is_dir() else None
    brain_dir = vault / "brain"
    raw_dir = vault / "raw"
    for base, zone in ((raw_dir, "raw"), (brain_dir, "brain")):
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.md")):
            if path.name in ("backlinks.md", "catalog.md"):
                continue
            # The index's reader: refuses a FIFO or a link out of the vault, never blocks.
            text = read_note_text_safe(path, vault, root)
            if text is None:
                continue
            try:
                meta, body = fm.parse_text(text)
            except Exception:  # noqa: BLE001 — a broken note never kills navigation
                continue
            notes.append({"meta": meta, "body": body, "path": path, "zone": zone})
    return notes


def _one_line(line: str) -> str:
    """``line`` with every line break made a space, so a note's title cannot forge a heading or a row.
    Mirrored in tools/validate.py."""
    from .. import frontmatter as fm

    return line.translate(fm._LINE_BREAKS)


def _write_if_changed(path: Path, text: str, levels: int) -> bool:
    """Write ``text`` to ``path`` only when bytes differ so unchanged hourly runs
    keep mtime and index state intact.

    The VM can write here: the last ``levels`` folders are pinned (a link there
    raises ``UnsafeVaultDir``), and a link or FIFO at the page itself is replaced
    by the new file, never opened. A regular page keeps its permissions."""
    from ..atomic_temp import _replace_bytes
    from ..ingest.pipeline_files import ReadRefused, pinned_parent, read_nofollow

    data = text.encode("utf-8")
    with pinned_parent(path, levels) as (name, dir_fd):
        try:
            if read_nofollow(name, max_bytes=len(data), dir_fd=dir_fd) == data:
                return False
        except (OSError, ReadRefused):
            pass  # missing, longer than ``data``, or not a plain file: replace it
        try:
            st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            mode = st.st_mode & 0o777 if stat.S_ISREG(st.st_mode) else None
        except FileNotFoundError:
            mode = None
        _replace_bytes(path, data, mode=mode, dir_fd=dir_fd)
    return True


def _write_navigation_backlinks(
    brain_dir: Path, notes: list[dict[str, Any]],
) -> int:
    ids = {note["meta"].get("id") for note in notes if note["meta"].get("id")}
    backlinks: dict[str, set[str]] = {}
    for note in notes:
        source = note["meta"].get("id")
        for match in iter_wikilinks(note["body"]):
            target = match.group(1).strip()
            if target in ids:
                backlinks.setdefault(target, set()).add(source)
    title_by_id = {
        note["meta"].get("id"): note["meta"].get("title", note["meta"].get("id"))
        for note in notes
    }
    lines = [
        "---", "id: backlinks", "title: \"Backlinks (generated)\"",
        "type: index", "classification: Internal", "---", "",
        "# Backlinks (generated — do not hand-edit)", "",
    ]
    for target in sorted(backlinks):
        lines.append(_one_line(f"## [[{target}]]"))
        for source in sorted(link for link in backlinks[target] if link):
            lines.append(_one_line(f"- [[{source}|{title_by_id.get(source, source)}]]"))
        lines.append("")
    _write_if_changed(brain_dir / "backlinks.md", "\n".join(lines) + "\n", 1)
    return len(backlinks)


def _write_navigation_catalogs(
    brain_dir: Path, notes: list[dict[str, Any]],
) -> tuple[dict[str, int], int]:
    by_zone: dict[str, list[dict[str, Any]]] = {zone: [] for zone in _PARA_ZONES}
    for note in notes:
        if note["zone"] != "brain":
            continue
        relative = note["path"].relative_to(brain_dir).parts
        if len(relative) > 1 and relative[0] in by_zone:
            by_zone[relative[0]].append(note)
    changed = 0
    for zone in _PARA_ZONES:
        catalog = [
            "---", f"id: catalog-{zone}",
            f"title: \"{zone.capitalize()} catalog (generated)\"",
            "type: index", "classification: Internal", "---", "",
            f"# {zone.capitalize()} catalog (generated — do not hand-edit)", "",
            f"(Notes above the {VM_DEFAULT_MAX_TIER} tier are not listed here; "
            "use the search tools at your tier.)", "",
            "| id | title | type | updated | classification |",
            "|---|---|---|---|---|",
        ]
        # The catalog is stamped Internal and indexed for the Internal-capped VM leg,
        # so list only notes at or below that ceiling (missing/unrecognised ranks MNPI).
        # Mirrored in tools/validate.py build_zone_catalog.
        listed = [n for n in by_zone[zone] if
                  RANK[normalize(n["meta"].get("classification"))] <= RANK[VM_DEFAULT_MAX_TIER]]
        for note in sorted(listed, key=lambda item: item["meta"].get("id") or ""):
            meta = note["meta"]
            catalog.append(_one_line(
                f"| [[{meta.get('id', '')}]] | {meta.get('title', '')} | "
                f"{meta.get('type', '')} | {meta.get('updated', '')} | {meta.get('classification', '')} |"
            ))
        catalog.append("")
        if _write_if_changed(brain_dir / zone / "catalog.md", "\n".join(catalog) + "\n", 2):
            changed += 1
    return {zone: len(by_zone[zone]) for zone in _PARA_ZONES}, changed


def refresh_navigation(vault: Path) -> dict[str, Any]:
    """NAV-01: regenerate the human navigation surfaces nightly —
    ``brain/backlinks.md`` + one ``catalog.md`` per PARA zone. Byte-compatible
    with ``tools/validate.py --backlinks --catalogs`` (same formats, both
    deterministic, no wall-clock timestamps), so either producer yields a
    no-op diff over an unchanged vault."""
    brain_dir = vault / "brain"
    notes = _load_navigation_notes(vault)
    backlink_targets = _write_navigation_backlinks(brain_dir, notes)
    catalog_counts, catalogs_changed = _write_navigation_catalogs(brain_dir, notes)
    return {
        "backlink_targets": backlink_targets,
        "catalog_counts": catalog_counts,
        "catalogs_changed": catalogs_changed,
    }

