"""Nightly navigation regeneration fold."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..classification import RANK, VM_DEFAULT_MAX_TIER, normalize
from .organization import _PARA_ZONES, iter_wikilinks


def _load_navigation_notes(vault: Path) -> list[dict[str, Any]]:
    from .. import frontmatter as fm

    notes: list[dict[str, Any]] = []
    brain_dir = vault / "brain"
    raw_dir = vault / "raw"
    for base, zone in ((raw_dir, "raw"), (brain_dir, "brain")):
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.md")):
            if path.name in ("backlinks.md", "catalog.md"):
                continue
            try:
                meta, body = fm.parse_text(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001 — a broken note never kills navigation
                continue
            notes.append({"meta": meta, "body": body, "path": path, "zone": zone})
    return notes


def _write_if_changed(path: Path, text: str) -> bool:
    """Write ``text`` to ``path`` only when bytes differ so unchanged hourly runs
    keep mtime and index state intact."""
    data = text.encode("utf-8")
    try:
        if path.is_file() and path.read_bytes() == data:
            return False
    except OSError:
        pass
    path.write_bytes(data)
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
        lines.append(f"## [[{target}]]")
        for source in sorted(link for link in backlinks[target] if link):
            lines.append(f"- [[{source}|{title_by_id.get(source, source)}]]")
        lines.append("")
    brain_dir.mkdir(parents=True, exist_ok=True)
    _write_if_changed(brain_dir / "backlinks.md", "\n".join(lines) + "\n")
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
        zone_dir = brain_dir / zone
        zone_dir.mkdir(parents=True, exist_ok=True)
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
            catalog.append(
                f"| [[{meta.get('id', '')}]] | {meta.get('title', '')} | "
                f"{meta.get('type', '')} | {meta.get('updated', '')} | {meta.get('classification', '')} |"
            )
        catalog.append("")
        if _write_if_changed(zone_dir / "catalog.md", "\n".join(catalog) + "\n"):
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

