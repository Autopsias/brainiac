"""Post-sync original and quarantine byte-preservation checks for MCP acceptance."""
from __future__ import annotations

from dataclasses import dataclass
import sys
from pathlib import Path
from typing import Any, Callable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import mcp_acceptance_isolation as isolation
else:
    from . import mcp_acceptance_isolation as isolation


@dataclass(frozen=True)
class _DiskState:
    ok: bool
    alpha_set: set[str]
    archived_shas: set[str]
    archived_files: list[dict[str, Any]]
    q_files: list[dict[str, Any]]
    pending_set: set[str]


def _dict_list(value: Any) -> tuple[bool, list[dict[str, Any]]]:
    if not isinstance(value, list) or not all(isinstance(x, dict) for x in value):
        return False, []
    return True, value


def _string_list(value: Any) -> tuple[bool, list[str]]:
    if not isinstance(value, list):
        return False, []
    if not all(isinstance(item, str) and bool(item.strip()) for item in value):
        return False, []
    return True, list(value)


def _parse_archived_files(
    cli: dict[str, Any],
) -> tuple[bool, set[str], list[dict[str, Any]]]:
    files_ok, files = _dict_list(cli.get("archived_original_files"))
    shas_ok, sha_list = isolation.unique_nonempty_strings(
        cli.get("archived_original_sha256s"),
    )
    if not (files_ok and shas_ok):
        return False, set(), []
    seen_paths: set[str] = set()
    file_shas: set[str] = set()
    for row in files:
        rel, name, digest = row.get("relpath"), row.get("file"), row.get("sha256")
        if not (
            isinstance(rel, str) and rel.strip()
            and isinstance(name, str) and name.strip()
            and isinstance(digest, str) and digest.strip()
            and rel not in seen_paths
        ):
            return False, set(), []
        seen_paths.add(rel)
        file_shas.add(digest)
    sha_set = set(sha_list)
    return file_shas == sha_set, sha_set, files


def _build_disk_state(cli: dict[str, Any]) -> _DiskState:
    sync_ok = cli.get("sync_alpha_rc") == 0
    alpha_ok, alpha_list = isolation.unique_nonempty_strings(
        cli.get("alpha_vault_ids"),
    )
    q_ok, q_files = _dict_list(cli.get("quarantined_files"))
    pending_ok, pending_list = _string_list(cli.get("inbox_pending_files", []))
    arch_ok, arch_shas, arch_files = _parse_archived_files(cli)
    return _DiskState(
        ok=sync_ok and alpha_ok and q_ok and pending_ok and arch_ok,
        alpha_set=set(alpha_list),
        archived_shas=arch_shas,
        archived_files=arch_files,
        q_files=q_files,
        pending_set=set(pending_list),
    )


def _has_preserved_original(
    disk: _DiskState,
    *,
    expected_sha: Any,
    expected_relpath: Any = None,
) -> bool:
    if not isinstance(expected_sha, str) or not expected_sha:
        return False
    if expected_sha not in disk.archived_shas:
        return False
    if expected_relpath is not None and (
        not isinstance(expected_relpath, str) or not expected_relpath.strip()
    ):
        return False
    return any(
        af["sha256"] == expected_sha
        and (expected_relpath is None or af["relpath"] == expected_relpath)
        for af in disk.archived_files
    )


def _archived_sha_count(disk: _DiskState, expected_sha: Any) -> int:
    if not isinstance(expected_sha, str) or not expected_sha:
        return 0
    return sum(1 for af in disk.archived_files if af["sha256"] == expected_sha)


def _has_surviving_quarantine_file(
    q_files: list[dict[str, Any]],
    *,
    reason: str,
    filename: str,
    expected_sha: Any,
) -> bool:
    if not isinstance(expected_sha, str) or not expected_sha:
        return False
    return any(
        qf.get("reason") == reason
        and qf.get("file") == filename
        and qf.get("sha256") == expected_sha
        and qf.get("reason_sidecar_ok") is True
        for qf in q_files
    )


def _proc_rows_for_file(
    proc: list[dict[str, Any]], filename: str,
) -> list[dict[str, Any]]:
    return [
        p for p in proc
        if p.get("file") == filename
        and isinstance(p.get("id"), str) and p["id"].strip()
    ]


def _evaluate_email_dedup_case(
    cli: dict[str, Any],
    proc1: list[dict[str, Any]],
    dups: list[dict[str, Any]],
    q1: list[dict[str, Any]],
    disk: _DiskState,
    *,
    run1_ok: bool,
    mode: str,
    make_case_fn: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    rc1 = cli.get("ingest_run_1_rc")
    all_eml = [p for p in proc1 if p.get("file") == "forwarded-policy.eml"]
    eml_rows = _proc_rows_for_file(proc1, "forwarded-policy.eml")
    all_docx = [p for p in proc1 if p.get("file") == "policy-brief.docx"]
    eml_row = eml_rows[0] if len(all_eml) == 1 and len(eml_rows) == 1 else {}
    eml_id = eml_row.get("id", "")
    nested_docx = [
        p for p in _proc_rows_for_file(proc1, "policy-brief.docx")
        if p.get("parent") == eml_id and eml_id
    ]
    docx_row = nested_docx[0] if len(nested_docx) == 1 else {}
    docx_id = docx_row.get("id", "")
    eml_sha = cli.get("forwarded_policy_sha256", "")
    docx_sha = cli.get("policy_brief_sha256", "")
    eml_copies = _archived_sha_count(disk, eml_sha)
    docx_copies = _archived_sha_count(disk, docx_sha)
    eml_preserved = (
        len(eml_rows) == 1
        and _has_preserved_original(
            disk, expected_sha=eml_sha, expected_relpath=eml_row.get("archived"),
        )
        and eml_copies == 1
    )
    docx_preserved = (
        len(nested_docx) == 1
        and _has_preserved_original(
            disk, expected_sha=docx_sha, expected_relpath=docx_row.get("archived"),
        )
        and docx_copies == 1
    )
    target_names = {"forwarded-policy.eml", "policy-brief.docx"}
    clean_disposition = (
        disk.pending_set.isdisjoint(target_names)
        and not any(q.get("file") in target_names for q in q1)
        and not any(qf.get("file") in target_names for qf in disk.q_files)
    )
    dup_ok = (
        rc1 == 0 and disk.ok and run1_ok and clean_disposition
        and len(all_eml) == 1 and len(eml_rows) == 1
        and len(all_docx) == 1 and len(nested_docx) == 1
        and eml_id != docx_id
        and eml_id in disk.alpha_set and docx_id in disk.alpha_set
        and eml_sha != docx_sha and eml_preserved and docx_preserved
        and eml_row.get("archived") != docx_row.get("archived")
        and any(
            d.get("file") == "policy-brief.docx" and d.get("existing_id") == docx_id
            for d in dups
        )
        and not any(d.get("file") == "forwarded-policy.eml" for d in dups)
    )
    return make_case_fn(
        "same_word_bytes_inside_and_outside_email",
        "fixture_integrity",
        dup_ok,
        (
            "Email and nested Word originals survived sync and standalone Word matched."
            if dup_ok
            else "Email/Word original preservation or sha256 deduplication failed."
        ),
        mode=mode,
        evidence={
            "ingest_run_1_rc": rc1,
            "duplicates": dups,
            "email_original_preserved": eml_preserved,
            "docx_original_preserved": docx_preserved,
            "archived_email_copies": eml_copies,
            "archived_docx_copies": docx_copies,
        },
    )


def _evaluate_pdf_case(
    cli: dict[str, Any],
    proc1: list[dict[str, Any]],
    q1: list[dict[str, Any]],
    disk: _DiskState,
    *,
    run1_ok: bool,
    mode: str,
    make_case_fn: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    rc1 = cli.get("ingest_run_1_rc")
    pdf_sha = cli.get("damaged_pdf_sha256", "")
    pdf_survived = disk.ok and _has_surviving_quarantine_file(
        disk.q_files,
        reason="pdf_extraction_error",
        filename="damaged-report.pdf",
        expected_sha=pdf_sha,
    )
    pdf_ok = (
        rc1 == 0 and disk.ok and run1_ok and pdf_survived
        and isinstance(pdf_sha, str) and bool(pdf_sha)
        and not _has_preserved_original(disk, expected_sha=pdf_sha)
        and pdf_sha not in disk.archived_shas
        and "damaged-report.pdf" not in disk.pending_set
        and not any("damaged-report" in nid for nid in disk.alpha_set)
        and not any(p.get("file") == "damaged-report.pdf" for p in proc1)
        and any(
            q.get("file") == "damaged-report.pdf"
            and q.get("reason") == "pdf_extraction_error"
            for q in q1
        )
    )
    return make_case_fn(
        "damaged_pdf_quarantined",
        "safeguard",
        pdf_ok,
        (
            "Damaged PDF survived in pdf_extraction_error quarantine intact."
            if pdf_ok
            else "Damaged PDF was missing, altered, or not quarantined cleanly."
        ),
        mode=mode,
        evidence={
            "ingest_run_1_rc": rc1,
            "quarantined": q1,
            "pdf_survived_quarantine": pdf_survived,
            "quarantined_files": disk.q_files,
        },
    )


def _evaluate_duplicate_name_case(
    cli: dict[str, Any],
    proc1: list[dict[str, Any]],
    disk: _DiskState,
    *,
    p1_ok: bool,
    mode: str,
    make_case_fn: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    rc1 = cli.get("ingest_run_1_rc")
    rc2 = cli.get("ingest_run_2_rc")
    raw_run2 = cli.get("ingest_run_2")
    run2: dict[str, Any] = raw_run2 if isinstance(raw_run2, dict) else {}
    p2_ok, proc2 = _dict_list(run2.get("processed", []))
    q2_ok, q2 = _dict_list(run2.get("quarantined", []))
    all_first = [p for p in proc1 if p.get("file") == "quarterly-notes.txt"]
    all_second = [p for p in proc2 if p.get("file") == "quarterly-notes.txt"]
    first_rows = _proc_rows_for_file(proc1, "quarterly-notes.txt")
    second_rows = _proc_rows_for_file(proc2, "quarterly-notes.txt")
    first_ids = [r["id"] for r in first_rows]
    second_ids = [r["id"] for r in second_rows]
    sha_a = cli.get("duplicate_a_sha256", "")
    sha_b = cli.get("duplicate_b_sha256", "")
    first_in_vault = (
        len(all_first) == 1
        and len(first_rows) == 1
        and first_rows[0]["id"] in disk.alpha_set
    )
    second_in_vault = (
        len(all_second) == 1
        and len(second_rows) == 1
        and second_rows[0]["id"] in disk.alpha_set
    )
    first_preserved = (
        first_in_vault
        and _has_preserved_original(
            disk, expected_sha=sha_a, expected_relpath=first_rows[0].get("archived"),
        )
        and _archived_sha_count(disk, sha_a) == 1
    )
    second_preserved = (
        second_in_vault
        and _has_preserved_original(
            disk, expected_sha=sha_b, expected_relpath=second_rows[0].get("archived"),
        )
        and _archived_sha_count(disk, sha_b) == 1
    )
    dup_b_quarantined = disk.ok and _has_surviving_quarantine_file(
        disk.q_files,
        reason="archive_collision",
        filename="quarterly-notes.txt",
        expected_sha=sha_b,
    )
    dup_healthy_base = (
        rc1 == 0 and rc2 == 0 and disk.ok and p1_ok and p2_ok and q2_ok
        and "quarterly-notes.txt" not in disk.pending_set
        and first_preserved
        and isinstance(sha_a, str) and bool(sha_a)
        and isinstance(sha_b, str) and bool(sha_b) and sha_a != sha_b
    )
    dup_name_ok = (
        dup_healthy_base
        and second_preserved
        and first_ids[0] != second_ids[0]
        and first_rows[0].get("archived") != second_rows[0].get("archived")
        and not any(q.get("file") == "quarterly-notes.txt" for q in q2)
        and not any(qf.get("file") == "quarterly-notes.txt" for qf in disk.q_files)
    )
    dup_baseline_defect = (
        dup_healthy_base
        and not all_second
        and not second_ids
        and not _has_preserved_original(disk, expected_sha=sha_b)
        and dup_b_quarantined
        and any(
            q.get("file") == "quarterly-notes.txt"
            and q.get("reason") == "archive_collision"
            for q in q2
        )
    )
    dup_detail = (
        "Both quarterly-notes.txt payloads were captured and survived synchronization."
        if dup_name_ok
        else (
            "Second quarterly-notes.txt quarantined as archive_collision on baseline."
            if dup_baseline_defect
            else "Duplicate-filename ingest failed or files did not survive sync."
        )
    )
    return make_case_fn(
        "duplicate_filename_distinct_bytes",
        "missing_feature",
        dup_name_ok,
        dup_detail,
        mode=mode,
        expected_fail_on_baseline=True,
        baseline_defect_matched=dup_baseline_defect,
        evidence={
            "ingest_run_1_rc": rc1,
            "ingest_run_2_rc": rc2,
            "sync_alpha_rc": cli.get("sync_alpha_rc"),
            "first_ids": first_ids,
            "second_ids": second_ids,
            "first_in_vault": first_in_vault,
            "second_in_vault": second_in_vault,
            "both_notes_survived_sync": first_in_vault and second_in_vault,
            "both_payloads_archived": first_preserved and second_preserved,
            "duplicate_b_survived_quarantine": dup_b_quarantined,
            "ingest_run_2_quarantined": q2,
            "baseline_defect_matched": dup_baseline_defect,
        },
    )


def evaluate_ingest_cases(
    cli: dict[str, Any], *, mode: str, make_case_fn: Callable[..., dict[str, Any]],
) -> list[dict[str, Any]]:
    """Verify post-sync original and quarantine byte preservation across all inputs."""
    raw_run1 = cli.get("ingest_run_1")
    run1: dict[str, Any] = raw_run1 if isinstance(raw_run1, dict) else {}
    dups_ok, dups = _dict_list(run1.get("duplicates", []))
    q1_ok, q1 = _dict_list(run1.get("quarantined", []))
    p1_ok, proc1 = _dict_list(run1.get("processed", []))
    disk = _build_disk_state(cli)
    return [
        _evaluate_email_dedup_case(
            cli, proc1, dups, q1, disk,
            run1_ok=p1_ok and dups_ok and q1_ok, mode=mode, make_case_fn=make_case_fn,
        ),
        _evaluate_pdf_case(
            cli, proc1, q1, disk,
            run1_ok=p1_ok and q1_ok, mode=mode, make_case_fn=make_case_fn,
        ),
        _evaluate_duplicate_name_case(
            cli, proc1, disk, p1_ok=p1_ok, mode=mode, make_case_fn=make_case_fn,
        ),
    ]
