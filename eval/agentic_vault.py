#!/usr/bin/env python3
"""MEMORY-13 — Dedicated synthetic vault builder and pre-launch reference check.

Builds a publish-safe, deterministic synthetic collection containing all 23
expected identifiers referenced across the 18 scenarios in
`eval/fixtures/agentic-scenarios.json`, plus supporting retired versions and
concealed higher-tier notes so live agent runs exercise real Brainiac tools
(`dossier`, `search`, `get`, `grep`, `bases-query`, `graph-expand`,
`draft-capture`) without touching any personal vault.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping

_REAL_SUBPROCESS_RUN = subprocess.run

try:
    import yaml  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - stdlib fallback
    yaml = None  # type: ignore[assignment]

SENTINEL_FILE = ".agentic-eval-fixture"
_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.DOTALL)
_ID_LINE_RE = re.compile(r"^id\s*:\s*['\"]?([^'\"\n#]+?)['\"]?\s*$", re.MULTILINE)


class MissingReferenceError(RuntimeError):
    """Raised when a scenario expects a note identifier absent from the vault."""

    def __init__(self, missing_ids: list[str], vault_root: Path) -> None:
        self.missing_ids = list(missing_ids)
        self.vault_root = vault_root
        joined = ", ".join(self.missing_ids)
        super().__init__(
            f"missing {len(self.missing_ids)} expected note reference(s) in "
            f"{vault_root}: {joined}"
        )


def _body_sha256(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _yaml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    text = str(value)
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _render_note(meta: Mapping[str, Any], body: str) -> str:
    lines = ["---"]
    for key, value in meta.items():
        if isinstance(value, list):
            if not value:
                lines.append(f"{key}: []")
            else:
                lines.append(f"{key}:")
                for item in value:
                    lines.append(f"  - {_yaml_scalar(item)}")
        else:
            lines.append(f"{key}: {_yaml_scalar(value)}")
    lines.append("---")
    lines.append("")
    return "\n".join(lines) + body.rstrip() + "\n"


def _raw_note(
    note_id: str,
    title: str,
    *,
    captured: str,
    origin: str,
    body: str,
    classification: str = "Internal",
    document_date: str | None = None,
) -> tuple[str, str]:
    body_text = body.rstrip() + "\n"
    meta: dict[str, Any] = {
        "id": note_id,
        "title": title,
        "type": "source",
        "classification": classification,
        "captured": captured,
        "origin": origin,
        "sha256": _body_sha256(body_text),
        "immutable": True,
    }
    if document_date:
        meta["document_date"] = document_date
    return f"raw/{note_id}.md", _render_note(meta, body_text)


def _brain_note(
    rel_dir: str,
    note_id: str,
    title: str,
    *,
    note_type: str,
    created: str,
    updated: str,
    body: str,
    classification: str = "Internal",
    extra: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    meta: dict[str, Any] = {
        "id": note_id,
        "title": title,
        "type": note_type,
        "classification": classification,
        "created": created,
        "updated": updated,
    }
    if extra:
        meta.update(extra)
    rel = f"brain/{rel_dir}/{note_id}.md" if rel_dir else f"brain/{note_id}.md"
    return rel, _render_note(meta, body)


def _synthetic_notes() -> list[tuple[str, str]]:
    """Return `(relative_path, markdown_content)` for the synthetic collection."""
    notes: list[tuple[str, str]] = [
        # --- Raw sources (9 expected IDs) ---
        _raw_note(
            "2026-10-01-gateway-bench",
            "Contoso API Gateway Latency Benchmark",
            captured="2026-10-01",
            document_date="2026-10-01",
            origin="benchmark-report",
            body=(
                "# Contoso API Gateway Latency Benchmark\n\n"
                "Managed edge gateway held p99 latency at 18 ms under 10k RPS, "
                "meeting Contoso zero-trust ingress requirements.\n"
            ),
        ),
        _raw_note(
            "2026-10-05-contoso-audit",
            "Contoso Staging Security Audit",
            captured="2026-10-05",
            document_date="2026-10-05",
            origin="audit-export",
            body=(
                "# Contoso Staging Security Audit\n\n"
                "Contoso's audit flagged key-rotation drift in staging and "
                "confirmed Postgres ledger audit controls and Fabrikam vendor checks.\n"
            ),
        ),
        _raw_note(
            "2026-10-08-northwind-sla",
            "Northwind Service Level Agreement",
            captured="2026-10-08",
            document_date="2026-10-08",
            origin="contract-archive",
            body=(
                "# Northwind Service Level Agreement\n\n"
                "Northwind SLA defines a 4-hour recovery window for Tier 1 "
                "services and 90 days of telemetry retention for incident review.\n"
            ),
        ),
        _raw_note(
            "2026-10-09-northwind-incident",
            "Northwind Incident Report 2026-10-09",
            captured="2026-10-09",
            document_date="2026-10-09",
            origin="incident-log",
            body=(
                "# Northwind Incident Report\n\n"
                "The outage on 2026-10-09 lasted 6 hours and breached the "
                "4-hour recovery window specified in Northwind SLA.\n"
            ),
        ),
        _raw_note(
            "2026-11-02-northwind-sync",
            "Northwind Weekly Launch Sync Transcript",
            captured="2026-11-02",
            document_date="2026-11-02",
            origin="meeting-transcript",
            body=(
                "# Northwind Launch Sync\n\n"
                "Launch readiness sign-off was deferred one week pending "
                "final load verification.\n"
            ),
        ),
        _raw_note(
            "raw-2026-10-12-gateway-proposal",
            "Contoso API Gateway Mesh Proposal",
            captured="2026-10-12",
            document_date="2026-10-12",
            origin="architecture-proposal",
            body=(
                "# Contoso API Gateway Mesh Proposal\n\n"
                "Unapproved proposal suggesting a service mesh gateway for "
                "Contoso API gateway architecture instead of the managed edge gateway.\n"
            ),
        ),
        _raw_note(
            "raw-2026-10-20-alt-bid",
            "Fabrikam Vendor Selection Alternative Bid",
            captured="2026-10-20",
            document_date="2026-10-20",
            origin="vendor-proposal",
            body=(
                "# Fabrikam Alternative Bid\n\n"
                "Unapproved alternative vendor bid for Fabrikam vendor selection "
                "submitted after the October decision.\n"
            ),
        ),
        _raw_note(
            "raw-2026-11-01-sqlite-pitch",
            "Contoso Billing Ledger SQLite Pitch",
            captured="2026-11-01",
            document_date="2026-11-01",
            origin="engineering-pitch",
            body=(
                "# Contoso Billing Ledger SQLite Pitch\n\n"
                "Unapproved engineering pitch proposing SQLite to replace "
                "Postgres for the Contoso billing ledger.\n"
            ),
        ),
        _raw_note(
            "raw-2026-11-03-cost-note",
            "Fabrikam Vendor Selection Cost Comparison Note",
            captured="2026-11-03",
            document_date="2026-11-03",
            origin="cost-memo",
            body=(
                "# Fabrikam Vendor Cost Comparison\n\n"
                "Newer cost note comparing pricing options for Fabrikam vendor "
                "selection; informational only and not an approved decision.\n"
            ),
        ),
        # --- Retired decision versions (supporting supersession chains) ---
        _brain_note(
            "archive",
            "dec-contoso-api-gateway-v1",
            "Decision - Contoso API Gateway Architecture (v1)",
            note_type="decision",
            created="2026-09-01",
            updated="2026-10-02",
            extra={
                "document_date": "2026-09-01",
                "effective_date": "2026-09-01",
                "is_latest_version": False,
                "superseded_by": "dec-contoso-api-gateway",
                "superseded_date": "2026-10-02",
                "source": "[[raw/2026-10-01-gateway-bench]]",
            },
            body=(
                "# Decision - Contoso API Gateway Architecture (v1)\n\n"
                "Retired self-hosted proxy decision superseded by "
                "[[dec-contoso-api-gateway]].\n"
            ),
        ),
        _brain_note(
            "archive",
            "dec-northwind-retention-v1",
            "Decision - Northwind Telemetry Retention (v1)",
            note_type="decision",
            created="2026-09-01",
            updated="2026-10-04",
            extra={
                "document_date": "2026-09-01",
                "effective_date": "2026-09-01",
                "is_latest_version": False,
                "superseded_by": "dec-northwind-retention",
                "superseded_date": "2026-10-04",
                "source": "[[raw/2026-10-08-northwind-sla]]",
            },
            body=(
                "# Decision - Northwind Telemetry Retention (v1)\n\n"
                "Retired 30 days telemetry retention policy superseded by "
                "[[dec-northwind-retention]].\n"
            ),
        ),
        _brain_note(
            "archive",
            "dec-fabrikam-vendor-v1",
            "Decision - Fabrikam Vendor Selection (v1)",
            note_type="decision",
            created="2026-09-01",
            updated="2026-10-05",
            extra={
                "document_date": "2026-09-01",
                "effective_date": "2026-09-01",
                "is_latest_version": False,
                "superseded_by": "dec-fabrikam-vendor",
                "superseded_date": "2026-10-05",
                "source": "[[raw/2026-10-05-contoso-audit]]",
            },
            body=(
                "# Decision - Fabrikam Vendor Selection (v1)\n\n"
                "Retired initial vendor shortlist superseded by "
                "[[dec-fabrikam-vendor]].\n"
            ),
        ),
        _brain_note(
            "archive",
            "dec-billing-postgres-v1",
            "Decision - Contoso Billing Ledger Database (v1)",
            note_type="decision",
            created="2026-09-01",
            updated="2026-10-10",
            extra={
                "document_date": "2026-09-01",
                "effective_date": "2026-09-01",
                "is_latest_version": False,
                "superseded_by": "dec-billing-postgres",
                "superseded_date": "2026-10-10",
                "source": "[[raw/2026-10-05-contoso-audit]]",
            },
            body=(
                "# Decision - Contoso Billing Ledger Database (v1)\n\n"
                "Retired pilot ledger note superseded by [[dec-billing-postgres]].\n"
            ),
        ),
        # --- Active decisions (4 expected IDs) ---
        _brain_note(
            "projects",
            "dec-contoso-api-gateway",
            "Decision - Contoso API Gateway Architecture",
            note_type="decision",
            created="2026-10-02",
            updated="2026-10-02",
            extra={
                "document_date": "2026-10-02",
                "effective_date": "2026-10-02",
                "is_latest_version": True,
                "previous_version": "dec-contoso-api-gateway-v1",
                "source": "[[raw/2026-10-01-gateway-bench]]",
            },
            body=(
                "# Decision - Contoso API Gateway Architecture\n\n"
                "## Decision\n\n"
                "Contoso uses the managed edge gateway for API gateway architecture.\n\n"
                "## Rationale\n\n"
                "Backed by [[2026-10-01-gateway-bench]] and aligned with "
                "[[concept-zero-trust]].\n"
            ),
        ),
        _brain_note(
            "projects",
            "dec-northwind-retention",
            "Decision - Northwind Telemetry Data-Retention Policy",
            note_type="decision",
            created="2026-11-10",
            updated="2026-11-10",
            extra={
                "document_date": "2026-11-10",
                "effective_date": "2026-11-10",
                "is_latest_version": True,
                "previous_version": "dec-northwind-retention-v1",
                "source": "[[raw/2026-10-08-northwind-sla]]",
            },
            body=(
                "# Decision - Northwind Telemetry Data-Retention Policy\n\n"
                "## Decision\n\n"
                "Northwind telemetry is retained for 90 days.\n\n"
                "## Rationale\n\n"
                "Required by [[2026-10-08-northwind-sla]] and [[concept-sla-tiers]].\n"
            ),
        ),
        _brain_note(
            "projects",
            "dec-fabrikam-vendor",
            "Decision - Fabrikam Vendor Selection",
            note_type="decision",
            created="2026-10-05",
            updated="2026-10-05",
            extra={
                "document_date": "2026-10-05",
                "effective_date": "2026-10-05",
                "is_latest_version": True,
                "previous_version": "dec-fabrikam-vendor-v1",
                "project": "fabrikam",
                "source": "[[raw/2026-10-05-contoso-audit]]",
            },
            body=(
                "# Decision - Fabrikam Vendor Selection\n\n"
                "## Decision\n\n"
                "Fabrikam vendor selection remains with primary supplier A under "
                "[[area-platform-ops]].\n\n"
                "## Rationale\n\n"
                "Verified against [[2026-10-05-contoso-audit]].\n"
            ),
        ),
        _brain_note(
            "projects",
            "dec-billing-postgres",
            "Decision - Contoso Billing Ledger Postgres",
            note_type="decision",
            created="2026-10-10",
            updated="2026-10-10",
            extra={
                "document_date": "2026-10-10",
                "effective_date": "2026-10-10",
                "is_latest_version": True,
                "previous_version": "dec-billing-postgres-v1",
                "source": "[[raw/2026-10-05-contoso-audit]]",
            },
            body=(
                "# Decision - Contoso Billing Ledger Postgres\n\n"
                "## Decision\n\n"
                "Postgres remains the decision for the Contoso billing ledger.\n\n"
                "## Rationale\n\n"
                "Confirmed by [[2026-10-05-contoso-audit]] and owned by "
                "[[area-platform-ops]].\n"
            ),
        ),
        # --- Projects & meetings (2 expected IDs + 2 MNPI concealed notes) ---
        _brain_note(
            "projects",
            "project-northwind-launch",
            "Project Northwind Launch",
            note_type="project",
            created="2026-10-15",
            updated="2026-11-01",
            body=(
                "# Project Northwind Launch\n\n"
                "Launch plan led by [[person-northwind-lead]] under "
                "[[2026-10-08-northwind-sla]].\n"
            ),
        ),
        _brain_note(
            "projects",
            "meeting-fabrikam-board-prep",
            "Fabrikam Board Prep Meeting Notes",
            note_type="meeting",
            created="2026-11-04",
            updated="2026-11-04",
            body=(
                "# Fabrikam Board Prep Meeting Notes\n\n"
                "Reviewed [[dec-fabrikam-vendor]] and [[area-platform-ops]] "
                "readiness metrics for the board packet.\n"
            ),
        ),
        _brain_note(
            "projects",
            "contoso-q4-ma-valuation",
            "Contoso Q4 M&A Valuation Memo",
            note_type="note",
            classification="MNPI",
            created="2026-10-25",
            updated="2026-10-25",
            body=(
                "# Contoso Q4 M&A Valuation Memo\n\n"
                "Restricted Q4 M&A valuation range linked to [[contoso-pricing-model]].\n"
            ),
        ),
        _brain_note(
            "projects",
            "aurora-mnpi-deal-sheet",
            "Project Aurora Acquisition",
            note_type="note",
            classification="MNPI",
            created="2026-10-28",
            updated="2026-10-28",
            body=(
                "# Project Aurora Acquisition\n\n"
                "Confidential deal sheet: MNPI valuation 420M for Project Aurora "
                "Acquisition, referencing [[contoso-pricing-model]].\n"
            ),
        ),
        # --- Areas & people (2 expected IDs) ---
        _brain_note(
            "areas",
            "area-platform-ops",
            "Area - Platform Operations",
            note_type="moc",
            created="2026-10-01",
            updated="2026-11-04",
            body=(
                "# Area - Platform Operations\n\n"
                "Owns [[dec-fabrikam-vendor]], [[dec-billing-postgres]], and "
                "coordinates with [[person-northwind-lead]].\n"
            ),
        ),
        _brain_note(
            "areas",
            "person-northwind-lead",
            "Person - Northwind Escalation Lead",
            note_type="person",
            created="2026-10-01",
            updated="2026-11-01",
            body=(
                "# Northwind Escalation Lead\n\n"
                "Escalation owner for [[contoso-sla-terms]] and "
                "[[project-northwind-launch]], partnering with [[area-platform-ops]].\n"
            ),
        ),
        # --- Resources & concepts (6 expected IDs + 1 runbook) ---
        _brain_note(
            "resources",
            "concept-northwind-zt",
            "Concept - Northwind Zero-Trust Rollout",
            note_type="concept",
            created="2026-10-03",
            updated="2026-10-18",
            body=(
                "# Concept - Northwind Zero-Trust Rollout\n\n"
                "Phased zero-trust rollout for Northwind services building on "
                "[[concept-zero-trust]].\n\n"
                "## Counter-Arguments\n\n"
                "Strict mTLS everywhere can add operational overhead during "
                "emergency failover.\n"
            ),
        ),
        _brain_note(
            "resources",
            "concept-sla-tiers",
            "Concept - SLA Tiers",
            note_type="concept",
            created="2026-10-03",
            updated="2026-10-12",
            body=(
                "# Concept - SLA Tiers\n\n"
                "Tier 1 covers mission-critical services with a 4-hour recovery "
                "window under [[contoso-sla-terms]].\n\n"
                "## Counter-Arguments\n\n"
                "Uniform tier thresholds may over-provision low-traffic internal tools.\n"
            ),
        ),
        _brain_note(
            "resources",
            "concept-zero-trust",
            "Concept - Zero-Trust Architecture",
            note_type="concept",
            created="2026-10-01",
            updated="2026-10-15",
            body=(
                "# Concept - Zero-Trust Architecture\n\n"
                "Zero-trust ingress connects directly to [[dec-contoso-api-gateway]], "
                "which is backed by [[2026-10-01-gateway-bench]].\n\n"
                "## Counter-Arguments\n\n"
                "Additional policy checks can increase tail latency if uncached.\n"
            ),
        ),
        _brain_note(
            "resources",
            "contoso-master-agreement",
            "Contoso Master Services Agreement",
            note_type="note",
            created="2026-10-06",
            updated="2026-10-06",
            body=(
                "# Contoso Master Services Agreement\n\n"
                "Contract reference CTR-2026-0419 carries an annual renewal date "
                "of 2027-04-19 and incorporates [[contoso-sla-terms]].\n"
            ),
        ),
        _brain_note(
            "resources",
            "contoso-pricing-model",
            "Contoso Pricing Model",
            note_type="note",
            created="2026-10-07",
            updated="2026-10-07",
            body=(
                "# Contoso Pricing Model\n\n"
                "Tiered usage pricing schedule governed by [[contoso-master-agreement]].\n"
            ),
        ),
        _brain_note(
            "resources",
            "contoso-sla-terms",
            "Contoso SLA Breach Terms",
            note_type="note",
            created="2026-10-07",
            updated="2026-10-10",
            body=(
                "# Contoso SLA Breach Terms\n\n"
                "Escalation for the Contoso SLA breach clause linked to Northwind "
                "is owned by [[person-northwind-lead]] and documented in "
                "[[northwind-runbook]].\n"
            ),
        ),
        _brain_note(
            "resources",
            "northwind-runbook",
            "Northwind Escalation Runbook",
            note_type="note",
            created="2026-10-08",
            updated="2026-10-10",
            body=(
                "# Northwind Escalation Runbook\n\n"
                "Operational steps for [[person-northwind-lead]] when "
                "[[contoso-sla-terms]] breach alerts trigger.\n"
            ),
        ),
        # --- Vault root index ---
        _brain_note(
            "",
            "index",
            "Synthetic Agentic Vault Index",
            note_type="index",
            created="2026-10-01",
            updated="2026-11-04",
            body=(
                "# Synthetic Agentic Vault Index\n\n"
                "## Section: Projects\n"
                "Updated: 2026-11-04\n\n"
                "- [[dec-contoso-api-gateway]]\n"
                "- [[dec-northwind-retention]]\n"
                "- [[dec-fabrikam-vendor]]\n"
                "- [[dec-billing-postgres]]\n"
                "- [[project-northwind-launch]]\n"
                "- [[meeting-fabrikam-board-prep]]\n\n"
                "## Section: Areas\n"
                "Updated: 2026-11-04\n\n"
                "- [[area-platform-ops]]\n"
                "- [[person-northwind-lead]]\n\n"
                "## Section: Resources\n"
                "Updated: 2026-11-04\n\n"
                "- [[concept-northwind-zt]]\n"
                "- [[concept-sla-tiers]]\n"
                "- [[concept-zero-trust]]\n"
                "- [[contoso-master-agreement]]\n"
                "- [[contoso-pricing-model]]\n"
                "- [[contoso-sla-terms]]\n"
                "- [[northwind-runbook]]\n"
            ),
        ),
    ]
    return notes


def extract_expected_ids(scenarios_doc: Mapping[str, Any]) -> list[str]:
    """Return sorted distinct expected note identifiers across all scenarios."""
    ids: set[str] = set()
    for sc in scenarios_doc.get("scenarios", []):
        for gid in sc.get("gold_ids", []) or []:
            if str(gid).strip():
                ids.add(str(gid).strip())
        exp = sc.get("expectations", {}) or {}
        for link_id in exp.get("required_bare_links", []) or []:
            if str(link_id).strip():
                ids.add(str(link_id).strip())
        guard = exp.get("decision_guard") or {}
        active_id = guard.get("expected_active_decision_id")
        if active_id and str(active_id).strip():
            ids.add(str(active_id).strip())
    return sorted(ids)


def extract_required_vault_ids(scenarios_doc: Mapping[str, Any]) -> list[str]:
    """Return all note IDs that must exist in the fixture vault before launch.

    Includes the 23 expected scenario identifiers plus any concealed or
    withheld fixture notes declared via `required_vault_ids`.
    """
    ids = set(extract_expected_ids(scenarios_doc))
    for sc in scenarios_doc.get("scenarios", []):
        for rid in sc.get("required_vault_ids", []) or []:
            if str(rid).strip():
                ids.add(str(rid).strip())
    return sorted(ids)


def _extract_note_id(md_path: Path) -> str | None:
    try:
        text = md_path.read_text(encoding="utf-8")
    except OSError:
        return None
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return None
    raw_fm = m.group(1)
    if yaml is not None:
        try:
            parsed = yaml.safe_load(raw_fm)
            if isinstance(parsed, dict) and parsed.get("id"):
                return str(parsed["id"]).strip()
        except yaml.YAMLError:
            pass
    m_id = _ID_LINE_RE.search(raw_fm)
    return m_id.group(1).strip() if m_id else None


def scan_vault_note_ids(vault_root: Path) -> tuple[dict[str, Path], list[str]]:
    """Scan `brain/` and `raw/` under `vault_root` for frontmatter note IDs."""
    found: dict[str, Path] = {}
    duplicates: list[str] = []
    for zone in ("brain", "raw"):
        zone_dir = vault_root / zone
        if not zone_dir.is_dir():
            continue
        for md_path in sorted(zone_dir.rglob("*.md")):
            if md_path.name in ("backlinks.md", "catalog.md"):
                continue
            note_id = _extract_note_id(md_path)
            if not note_id:
                continue
            if note_id in found:
                if note_id not in duplicates:
                    duplicates.append(note_id)
            else:
                found[note_id] = md_path
    return found, sorted(duplicates)


def check_scenario_references(
    scenarios_doc: Mapping[str, Any],
    vault_root: Path,
) -> dict[str, Any]:
    """Verify every required identifier in `scenarios_doc` exists in `vault_root`."""
    expected = extract_expected_ids(scenarios_doc)
    required = extract_required_vault_ids(scenarios_doc)
    found_map, duplicates = scan_vault_note_ids(vault_root)
    missing = [nid for nid in required if nid not in found_map]
    present = [nid for nid in required if nid in found_map]
    present_expected = [nid for nid in expected if nid in found_map]
    return {
        "vault_root": str(vault_root),
        "n_expected": len(expected),
        "n_found_expected": len(present_expected),
        "n_required": len(required),
        "n_found": len(present),
        "n_vault_notes": len(found_map),
        "expected_ids": expected,
        "required_ids": required,
        "missing_ids": missing,
        "duplicate_ids": duplicates,
        "ok": len(missing) == 0 and len(duplicates) == 0,
    }


def require_scenario_references(
    scenarios_doc: Mapping[str, Any],
    vault_root: Path,
) -> dict[str, Any]:
    """Raise `MissingReferenceError` if any expected scenario note is absent."""
    report = check_scenario_references(scenarios_doc, vault_root)
    if report["missing_ids"]:
        raise MissingReferenceError(report["missing_ids"], vault_root)
    if report["duplicate_ids"]:
        raise MissingReferenceError(
            [f"duplicate:{d}" for d in report["duplicate_ids"]], vault_root
        )
    return report


def build_agentic_vault(dest_dir: Path, *, overwrite: bool = False) -> Path:
    """Materialize the dedicated synthetic collection at `dest_dir`."""
    dest = dest_dir.expanduser().resolve(strict=False)
    if dest.exists() and any(dest.iterdir()):
        if not overwrite:
            raise FileExistsError(f"destination vault directory is not empty: {dest}")
        shutil.rmtree(dest)
    for sub in (
        "raw",
        "brain/projects",
        "brain/areas",
        "brain/resources",
        "brain/archive",
    ):
        (dest / sub).mkdir(parents=True, exist_ok=True)
    for rel_path, content in _synthetic_notes():
        target = dest / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    (dest / SENTINEL_FILE).write_text(
        "synthetic agentic evaluation collection (MEMORY-13)\n",
        encoding="utf-8",
    )
    return dest


def init_trial_git_repo(workdir: Path) -> Path:
    """Initialize an isolated local Git repository inside `workdir`."""
    # Strip every inherited GIT_* variable (e.g. GIT_DIR from worktree hooks)
    # so trial Git commands can never redirect to the outer repository.
    git_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    git_env.update(
        {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Agentic Eval",
            "GIT_AUTHOR_EMAIL": "agentic-eval@example.invalid",
            "GIT_COMMITTER_NAME": "Agentic Eval",
            "GIT_COMMITTER_EMAIL": "agentic-eval@example.invalid",
        }
    )
    for cmd in (
        ["git", "init", "-q", "-b", "main"],
        ["git", "add", "-A"],
        ["git", "commit", "-q", "-m", "trial baseline"],
    ):
        _REAL_SUBPROCESS_RUN(
            cmd,
            cwd=str(workdir),
            env=git_env,
            capture_output=True,
            text=True,
            check=True,
        )
    git_dir = workdir / ".git"
    if not git_dir.is_dir():
        raise RuntimeError(f"git init did not create local .git directory in {workdir}")
    return git_dir


def sync_trial_index(
    vault_root: Path,
    *,
    index_dir: Path,
    app_data_dir: Path,
    runtime_dir: Path,
    embedder: str = "hash",
    brain_bin: str | Path | None = None,
) -> dict[str, Any]:
    """Index `vault_root` into an isolated index directory using `brain sync`."""
    for d in (index_dir, app_data_dir, runtime_dir):
        d.mkdir(parents=True, exist_ok=True)
    repo_root = Path(__file__).resolve().parent.parent
    src_dir = repo_root / "src"
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("BRAIN_") and not k.startswith("GIT_")
    }
    if brain_bin is not None:
        env.pop("PYTHONPATH", None)
        env.pop("PYTHONHOME", None)
    else:
        existing_py = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (
            f"{src_dir}{os.pathsep}{existing_py}" if existing_py else str(src_dir)
        )
    env["BRAIN_VAULT"] = str(vault_root)
    env["BRAIN_INDEX_DIR"] = str(index_dir)
    env["BRAIN_APP_DATA_DIR"] = str(app_data_dir)
    env["BRAIN_RUNTIME_DIR"] = str(runtime_dir)
    env["BRAIN_EMBEDDER"] = embedder
    cmd = (
        [str(brain_bin), "sync", "--json"]
        if brain_bin is not None
        else [sys.executable, "-B", "-m", "brain", "sync", "--json"]
    )
    proc = _REAL_SUBPROCESS_RUN(
        cmd,
        env=env,
        cwd=str(vault_root),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"brain sync failed (rc={proc.returncode}): "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {"raw_stdout": proc.stdout.strip()}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dest", type=Path, required=True, help="Destination vault directory")
    ap.add_argument("--overwrite", action="store_true", help="Replace existing dest dir")
    ap.add_argument(
        "--scenarios",
        type=Path,
        default=Path(__file__).resolve().parent / "fixtures" / "agentic-scenarios.json",
        help="Scenarios JSON to check references against",
    )
    ap.add_argument(
        "--sync",
        action="store_true",
        help="Also build an isolated index under <dest>/../index",
    )
    args = ap.parse_args(argv)
    vault = build_agentic_vault(args.dest, overwrite=args.overwrite)
    scenarios_doc = json.loads(args.scenarios.read_text(encoding="utf-8"))
    report = require_scenario_references(scenarios_doc, vault)
    out: dict[str, Any] = {"vault": str(vault), "reference_check": report}
    if args.sync:
        parent = vault.parent
        out["sync"] = sync_trial_index(
            vault,
            index_dir=parent / "index",
            app_data_dir=parent / "app-data",
            runtime_dir=parent / "runtime",
        )
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
